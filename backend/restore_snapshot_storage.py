"""Private saved-restore storage with cross-process leases.

Only the known flat snapshot layout is reclaimed; no recursive deletion is used
by the sweeper. The config parent must remain trusted against same-UID writers.
"""

import fcntl
import os
import re
import stat
import tempfile
import weakref
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Optional

_DIRECTORY_RE = re.compile(r"ecm-saved-restore-[a-z0-9_]{8}\Z")
# Both names match tempfile.mkstemp output (8 characters from its a-z0-9_
# alphabet): the snapshot copy and the decrypt gate's plaintext temp.
_ARTIFACT_RE = re.compile(r"ecm-restore-[a-z0-9_]{8}\.zip\Z")
_PLAINTEXT_RE = re.compile(r"ecm-restore-dec-[a-z0-9_]{8}\.zip\Z")
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def prepare_private_parent(parent: Path) -> None:
    """Create or tighten the snapshot parent to an owned, no-follow 0700 directory.

    ``mkdir(mode=0o700, exist_ok=True)`` leaves an EXISTING parent's mode alone.
    A group/world-writable parent would let another writer rename a 0700
    snapshot directory and plant a replacement before the task reopens it by
    path, so an owned parent is tightened in place and a symlinked or
    foreign-owned parent is refused (``OSError``/``PermissionError``).
    Regression coverage: tests/routers/test_saved_restore_binding.py
    (``*_private_parent_*``). Ancestors above ``parent`` remain trusted config.
    """
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(parent, _DIRECTORY_FLAGS)
    try:
        info = os.fstat(descriptor)
        if info.st_uid != os.geteuid():
            raise PermissionError("restore snapshot parent is not owned by ECM")
        if stat.S_IMODE(info.st_mode) & 0o077:
            os.fchmod(descriptor, 0o700)
    finally:
        os.close(descriptor)


def _pool_location(parent: Path, path: Path) -> Optional[tuple[str, str]]:
    """``(resolved directory, final name)`` when ``path`` lies in the pool.

    The directory is resolved with ``realpath`` (never lexically), so ``..``
    segments and symlinked directories are judged by where the kernel would
    actually land. The final component is returned unresolved so the caller
    can refuse a symlink there. ``None`` means outside ``parent``.
    """
    candidate = Path(path)
    name = candidate.name
    if name in ("", ".", ".."):
        return None
    pool = os.path.realpath(parent)
    directory = os.path.realpath(candidate.parent)
    if os.path.commonpath([pool, directory]) != pool:
        return None
    return directory, name


def _open_pool_file_directory(
    parent: Path, path: Path
) -> Optional[tuple[int, str, str]]:
    """A no-follow descriptor of the in-pool directory, that directory, and the name.

    ``None`` when the location is outside the pool or the final component is
    a symlink or anything but a regular file. The caller closes the
    descriptor. A missing file raises ``FileNotFoundError``.
    """
    location = _pool_location(parent, path)
    if location is None:
        return None
    directory, name = location
    directory_fd = os.open(directory, _DIRECTORY_FLAGS)
    try:
        info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except BaseException:
        os.close(directory_fd)
        raise
    if not stat.S_ISREG(info.st_mode):
        os.close(directory_fd)
        return None
    return directory_fd, directory, name


def bind_pool_file(parent: Path, path: Path) -> Optional[Path]:
    """The resolved path of a regular, non-symlink file inside the pool, or ``None``.

    The restore task calls this before it opens its artifact, so whatever
    channel configured the path, nothing outside the pool is read. The
    returned path has its directory resolved; the caller opens that, not the
    string it was given. A missing file raises ``FileNotFoundError``. Like
    the sweeper, this trusts the pool's 0700 parent against same-UID writers
    between this check and the open.
    Regression coverage: tests/routers/test_iuf0f_restore_artifact_pool.py.
    """
    opened = _open_pool_file_directory(parent, path)
    if opened is None:
        return None
    directory_fd, directory, name = opened
    os.close(directory_fd)
    return Path(directory) / name


def unlink_pool_file(parent: Path, path: Path) -> bool:
    """Unlink ``path`` only when it is a regular file inside the restore pool.

    Returns ``False``, removing nothing, under exactly the conditions
    :func:`bind_pool_file` refuses. The final component is checked and
    unlinked relative to a no-follow descriptor of the resolved directory. A
    missing file raises ``FileNotFoundError``.
    Regression coverage: tests/routers/test_iuf0f_restore_artifact_pool.py.
    """
    opened = _open_pool_file_directory(parent, path)
    if opened is None:
        return False
    directory_fd, _directory, name = opened
    try:
        os.unlink(name, dir_fd=directory_fd)
    finally:
        os.close(directory_fd)
    return True


class PrivateRestoreSnapshot(AbstractContextManager):
    """Keep an advisory directory lease until wrapper/callback cleanup finishes."""

    def __init__(self, parent: Path):
        self._temporary = tempfile.TemporaryDirectory(
            prefix="ecm-saved-restore-", dir=parent
        )
        self.name = self._temporary.name
        descriptor = None
        try:
            descriptor = os.open(self.name, _DIRECTORY_FLAGS)
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._release = weakref.finalize(self, os.close, descriptor)
        except BaseException:
            if descriptor is not None:
                os.close(descriptor)
            self._temporary.cleanup()
            raise

    def cleanup(self):
        try:
            self._temporary.cleanup()
        finally:
            self._release()

    def __exit__(self, *exc):
        self.cleanup()


def sweep_private_restore_snapshots(parent: Path, cutoff: float) -> None:
    """Remove old unlocked private snapshots, refusing unknown/unsafe layouts.

    Triggered by the existing restore sweep, including saved-restore requests.
    Fresh files and directories, live leases, symlinks and unexpected entries are
    preserved. The router's best-effort sweep boundary handles filesystem errors.
    """
    root_fd = os.open(parent, _DIRECTORY_FLAGS)
    try:
        root = os.fstat(root_fd)
        if root.st_uid != os.geteuid() or root.st_mode & 0o022:
            return
        for name in os.listdir(root_fd):
            if not _DIRECTORY_RE.fullmatch(name):
                continue
            try:
                _reclaim(root_fd, name, cutoff)
            except OSError:
                # A raced, leased, inaccessible or malformed candidate is not
                # permission to broaden deletion or block a legitimate restore.
                continue
    finally:
        os.close(root_fd)


def _private(info, mode: int) -> bool:
    return info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == mode


def _reclaim(root_fd: int, name: str, cutoff: float) -> None:
    directory_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=root_fd)
    try:
        fcntl.flock(directory_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        directory = os.fstat(directory_fd)
        if not _private(directory, 0o700) or directory.st_mtime >= cutoff:
            return
        names = os.listdir(directory_fd)
        # A producer creates at most one snapshot ZIP and, for an encrypted
        # artifact, at most one decrypted plaintext temp beside it. A kill
        # mid-restore can leave either or both (task cleanup unlinks the ZIP
        # before the plaintext); interrupted pre-copy creation can leave an
        # empty directory. Anything else is outside our ownership claim.
        artifacts = [n for n in names if _ARTIFACT_RE.fullmatch(n)]
        plaintexts = [n for n in names if _PLAINTEXT_RE.fullmatch(n)]
        if (
            len(artifacts) > 1
            or len(plaintexts) > 1
            or len(artifacts) + len(plaintexts) != len(names)
        ):
            return
        for entry in names:
            info = os.stat(entry, dir_fd=directory_fd, follow_symlinks=False)
            if (
                not stat.S_ISREG(info.st_mode)
                or not _private(info, 0o600)
                or info.st_nlink != 1
                or info.st_mtime >= cutoff
            ):
                return
        for entry in names:
            os.unlink(entry, dir_fd=directory_fd)
        # Never remove a replacement name after a directory rename/rebind.
        current = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        if (current.st_dev, current.st_ino) == (directory.st_dev, directory.st_ino):
            os.rmdir(name, dir_fd=root_fd)
    finally:
        os.close(directory_fd)
