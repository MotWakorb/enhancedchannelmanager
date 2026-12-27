"""
Abstract base class and data types for cloud storage adapters.

Split out from the historical ``cloud_storage.base`` module so concrete
adapters can depend on the ABC + dataclasses without forming an import
cycle with the factory (which imports the concrete adapters). See bead
wlvxh for context. It imports nothing from the package.

The local file being uploaded (bead dn77m). The DBAS backup task uploads the
artifact it just built to each cloud target. The adapters used to re-open it
by path, so a name swapped for a symlink between the build and an upload
(which needs write access to the backups folder) sent another file under the
backup's name. Now the file is opened once, by :func:`open_upload_file`,
without following a link and only if it is a regular file, and every adapter
reads from that open file. Reads are positional (``os.pread``) at offsets
the adapter tracks, so one open file serves several uploads in turn without
anyone seeking it, and no read is larger than the caller's chunk.
"""
from __future__ import annotations

import asyncio
import errno
import io
import logging
import os
import stat
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import AsyncIterator, BinaryIO

logger = logging.getLogger(__name__)

# Bytes per read when a request body streams from the open file. httpx sends
# each piece as it comes, so at most one piece is held in memory.
STREAM_CHUNK_BYTES = 1024 * 1024

# What a failed upload says about the local file. Fixed: never the path.
REFUSED_TEXT = (
    "The backup file is a symbolic link or not a regular file, so it was not uploaded"
)
LOCAL_OPEN_FAILED_TEXT = "The backup file could not be opened for upload"
SHRANK_TEXT = "the backup file shrank during its upload"


class UploadFileRefusedError(OSError):
    """The file to upload is a symlink or not a regular file. Fixed text."""

    def __init__(self) -> None:
        super().__init__(REFUSED_TEXT)


def open_upload_file(path: str | os.PathLike) -> BinaryIO:
    """Open ``path`` for reading without following a symlink; refuse anything but a regular file.

    ``O_NOFOLLOW`` refuses a link in the last component, ``O_NONBLOCK``
    keeps a FIFO with the backup's name from blocking the open, and the
    ``fstat`` of the open descriptor refuses a directory, FIFO or device.

    Raises:
        UploadFileRefusedError: a symlink or not a regular file.
        OSError: the file could not be opened for another reason.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise UploadFileRefusedError() from None
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise UploadFileRefusedError()
        return os.fdopen(fd, "rb")
    except (Exception, asyncio.CancelledError):
        os.close(fd)
        raise


def upload_file_size(handle: BinaryIO) -> int:
    """The size of the open file, from ``fstat``; refuse anything but a regular file.

    Raises:
        UploadFileRefusedError: the open file is not a regular file.
    """
    info = os.fstat(handle.fileno())
    if not stat.S_ISREG(info.st_mode):
        raise UploadFileRefusedError()
    return info.st_size


def read_at(handle: BinaryIO, offset: int, size: int) -> bytes:
    """Read up to ``size`` bytes at ``offset`` without moving the file position."""
    return os.pread(handle.fileno(), size, offset)


class PositionalReader(io.RawIOBase):
    """A read-only, seekable view of the first ``size`` bytes of an open file.

    It keeps its own position and reads with ``os.pread``, so a library that
    seeks and tells (boto3's ``upload_fileobj`` does) neither moves nor
    depends on the shared file's position. Closing the view does not close
    the file.
    """

    def __init__(self, handle: BinaryIO, size: int) -> None:
        super().__init__()
        self._fd = handle.fileno()
        self._size = size
        self._pos = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self._pos, io.SEEK_END: self._size}[whence]
        target = base + offset
        if target < 0:
            raise ValueError("negative seek position")
        self._pos = target
        return target

    def readinto(self, buffer) -> int:
        want = min(len(buffer), max(0, self._size - self._pos))
        if want == 0:
            return 0
        data = os.pread(self._fd, want, self._pos)
        buffer[: len(data)] = data
        self._pos += len(data)
        return len(data)


async def iter_file_chunks(
    handle: BinaryIO, size: int, chunk_bytes: int | None = None,
) -> AsyncIterator[bytes]:
    """Yield the first ``size`` bytes of the open file, one bounded read at a time.

    Each read runs in a worker thread. Stops at ``size`` even if the file
    has grown since, so the body matches the ``Content-Length`` sent with it.

    Raises:
        OSError: the file ended before ``size`` bytes.
    """
    step = chunk_bytes or STREAM_CHUNK_BYTES
    offset = 0
    while offset < size:
        piece = await asyncio.to_thread(read_at, handle, offset, min(step, size - offset))
        if not piece:
            raise OSError(SHRANK_TEXT)
        offset += len(piece)
        yield piece


@dataclass
class UploadResult:
    success: bool
    remote_url: str = ""
    file_size: int = 0
    duration_ms: int = 0
    error: str = ""


@dataclass
class ConnectionTestResult:
    success: bool
    message: str = ""
    provider_info: dict = field(default_factory=dict)


class CloudStorageAdapter(ABC):
    """Abstract base class for cloud storage providers."""

    async def upload(
        self, source: BinaryIO | str | os.PathLike, remote_path: str,
    ) -> UploadResult:
        """Upload a local file to the cloud storage.

        Adapters read the open file, never a path (bead dn77m). The DBAS task
        opens the artifact once and passes that file to every target. A path
        is still accepted for other callers; it is opened here the same way,
        with :func:`open_upload_file`, and closed when the upload ends.

        Args:
            source: An open binary regular file (read positionally; its file
                position is not used or moved), or a path to open.
            remote_path: Destination path in the cloud storage.

        Returns:
            UploadResult with success status and details. A symlink or a
            file that is not regular is a failed result with fixed text,
            before any connection.
        """
        start = time.time()
        if isinstance(source, (str, os.PathLike)):
            try:
                handle = open_upload_file(source)
            except OSError as exc:
                return self._local_file_failure(exc, start)
            with handle:
                return await self._upload_checked(handle, remote_path, start)
        return await self._upload_checked(source, remote_path, start)

    async def _upload_checked(self, handle: BinaryIO, remote_path: str, start: float) -> UploadResult:
        try:
            size = upload_file_size(handle)
        except OSError as exc:
            return self._local_file_failure(exc, start)
        return await self._upload_open(handle, size, remote_path)

    def _local_file_failure(self, exc: OSError, start: float) -> UploadResult:
        refused = isinstance(exc, UploadFileRefusedError)
        logger.warning(
            "[CLOUD] %s upload not started: the local file %s",
            type(self).__name__,
            "is a symbolic link or not a regular file" if refused
            else "could not be opened (%s)" % type(exc).__name__,
        )
        return UploadResult(
            success=False,
            error=REFUSED_TEXT if refused else LOCAL_OPEN_FAILED_TEXT,
            duration_ms=int((time.time() - start) * 1000),
        )

    @abstractmethod
    async def _upload_open(self, handle: BinaryIO, size: int, remote_path: str) -> UploadResult:
        """Upload the first ``size`` bytes of the open regular file ``handle``.

        Read with :func:`read_at`, :func:`iter_file_chunks` or a
        :class:`PositionalReader`, in bounded pieces at offsets from 0;
        never re-open the file by name.
        """

    @abstractmethod
    async def test_connection(self) -> ConnectionTestResult:
        """Test the connection to the cloud storage.

        Returns:
            ConnectionTestResult with success status and provider info.
        """

    @abstractmethod
    async def delete(self, remote_path: str) -> bool:
        """Delete a file from cloud storage.

        Args:
            remote_path: Path to the file in cloud storage.

        Returns:
            True if deleted successfully, False otherwise.
        """

    @abstractmethod
    async def list_files(self, remote_path: str = "") -> list[str]:
        """List files in a cloud storage path.

        Args:
            remote_path: Directory path to list.

        Returns:
            List of file names/paths.
        """
