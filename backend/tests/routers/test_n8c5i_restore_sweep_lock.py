"""The age-floored restore sweep keeps a copy whose lock it cannot take (bead n8c5i, part 2).

``_sweep_stale_restore_temps`` removes ``ecm-restore-*.zip`` copies older
than six hours. Its glob also matches the ``ecm-restore-up-`` and
``ecm-restore-dec-`` copies a running restore holds an exclusive ``flock``
on for their whole life (beads uzoii and 52tym), and it unlinked by age
alone. It now takes the lock first: a copy another holder has locked is
kept, and so is one whose lock state cannot be read (a filesystem that
refuses ``flock``), because the sweep cannot prove nobody is using it.
"""
from __future__ import annotations

import errno
import fcntl
import os
import time

import pytest

from routers import backup as backup_mod
from routers.backup import _sweep_stale_restore_temps

STALE = backup_mod._DBAS_RESTORE_TMP_MAX_AGE_SECONDS + 60
NAMES = ["ecm-restore-up-abcd1234.zip", "ecm-restore-dec-abcd1234.zip", "ecm-restore-abcd1234.zip"]


def _make(directory, name, age_seconds):
    path = directory / name
    path.write_bytes(b"PK\x03\x04 copy")
    past = time.time() - age_seconds
    os.utime(path, (past, past))
    return path


@pytest.mark.parametrize("name", NAMES)
def test_keeps_a_stale_copy_another_holder_has_locked(tmp_path, name):
    copy = _make(tmp_path, name, STALE)
    holder = os.open(copy, os.O_RDONLY)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        _sweep_stale_restore_temps(tmp_path)
        assert copy.exists()
    finally:
        os.close(holder)


@pytest.mark.parametrize("err", [errno.ENOLCK, errno.EOPNOTSUPP, errno.EIO])
def test_keeps_a_stale_copy_whose_lock_state_cannot_be_read(tmp_path, monkeypatch, err):
    copy = _make(tmp_path, NAMES[0], STALE)

    def refuse(fd, op):
        raise OSError(err, os.strerror(err))

    monkeypatch.setattr(backup_mod.fcntl, "flock", refuse)
    _sweep_stale_restore_temps(tmp_path)

    assert copy.exists()


@pytest.mark.parametrize("name", NAMES)
def test_still_removes_a_stale_unlocked_copy(tmp_path, name):
    copy = _make(tmp_path, name, STALE)

    _sweep_stale_restore_temps(tmp_path)

    assert not copy.exists()


def test_keeps_a_fresh_unlocked_copy(tmp_path):
    copy = _make(tmp_path, NAMES[0], 10)

    _sweep_stale_restore_temps(tmp_path)

    assert copy.exists()


def test_does_not_follow_a_symlink(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    target = _make(outside, "precious.zip", STALE)
    pool = tmp_path / "pool"
    pool.mkdir()
    link = pool / NAMES[0]
    link.symlink_to(target)

    _sweep_stale_restore_temps(pool)

    assert target.exists()
