"""The DBAS backup producer publishes its artifact only when complete (bead nk7se).

Before: ``build_backup_artifact`` reserved the final ``ecm-backup-<ts>.zip``
name at the start and streamed the ZIP into it. A kill partway (SIGKILL, the
OOM killer, a lost container) left a truncated ZIP under a name the saved
list, retention and restore all accept. An encrypted build was worse: the
plaintext ZIP sat under the final name while it was encrypted into a ``.enc``
sibling, so a kill then left the unencrypted artifact (credentials included
for a migration artifact) as a saved backup.

Now the ZIP is written to ``<name>.zip.partial`` under an exclusive lock (the
same allocation ``POST /save`` uses), an encrypted build encrypts into a locked
``<name>.zip.enc.partial`` and removes the plaintext, the result is fsynced and
linked to a final name no other file holds, and only then is the sidecar
written. Listing and retention match ``*.zip`` only, and the startup sweep
removes an unlocked ``.zip.partial`` or ``.zip.enc.partial``.

Layer: the real producer against a seeded temp config dir (Dispatcharr, DB
session and settings faked, as in ``test_dbas_passphrase_encryption.py``); a
"kill" is observed as the directory state at the moment the build is
interrupted, which is what a kill at that moment would leave behind.
"""
import fcntl
import os
from pathlib import Path

import pytest

from dbas import artifact_crypto
from routers import backup as backup_mod
from tests.routers.test_dbas_passphrase_encryption import GOOD_PASS, _build


def _backup_names(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir() if p.name.startswith("ecm-backup-"))


def _locked_elsewhere(path: Path) -> bool:
    fd = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _final_zips(names):
    return [n for n in names if backup_mod._BACKUP_ZIP_FILENAME_RE.fullmatch(n)]


@pytest.fixture
def fixed_name(monkeypatch):
    name = "ecm-backup-2026-12-25_010203.zip"
    monkeypatch.setattr(backup_mod, "_get_backup_filename", lambda: name)
    return name


def test_no_final_name_exists_while_the_zip_is_written(tmp_path, monkeypatch, fixed_name):
    seen = {}
    real_manifest = backup_mod._build_artifact_manifest

    def spy(*args, **kwargs):
        # The last step inside the ZIP: everything else is already written.
        names = _backup_names(tmp_path)
        seen["names"] = names
        seen["locked"] = {n: _locked_elsewhere(tmp_path / n) for n in names}
        return real_manifest(*args, **kwargs)

    monkeypatch.setattr(backup_mod, "_build_artifact_manifest", spy)
    art = _build(tmp_path)

    assert seen["names"] == [fixed_name + ".partial"]
    assert seen["locked"] == {fixed_name + ".partial": True}
    assert _final_zips(seen["names"]) == []
    # Finished: the final name, its sidecar, and nothing else.
    assert art.zip_path == tmp_path / fixed_name
    assert _backup_names(tmp_path) == [fixed_name, fixed_name + ".sha256"]
    assert backup_mod.verify_artifact_sha256(art.zip_path, art.sidecar_path)


def test_interrupted_build_leaves_no_final_name(tmp_path, monkeypatch, fixed_name):
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt("killed mid-build")

    monkeypatch.setattr(backup_mod, "_build_artifact_manifest", interrupted)
    with pytest.raises(KeyboardInterrupt):
        _build(tmp_path)
    assert _backup_names(tmp_path) == []


def test_encrypted_build_never_shows_plaintext_under_a_final_name(
    tmp_path, monkeypatch, fixed_name,
):
    seen = {}
    real_encrypt = artifact_crypto.encrypt_file

    def spy(plaintext, passphrase, dest):
        real_encrypt(plaintext, passphrase, dest)
        names = _backup_names(tmp_path)
        seen["names"] = names
        seen["locked"] = {n: _locked_elsewhere(tmp_path / n) for n in names}

    monkeypatch.setattr(artifact_crypto, "encrypt_file", spy)
    art = _build(tmp_path, passphrase=GOOD_PASS, acknowledge_unrecoverable=True)

    assert seen["names"] == [fixed_name + ".enc.partial", fixed_name + ".partial"]
    assert all(seen["locked"].values()), seen["locked"]
    assert _final_zips(seen["names"]) == []
    assert art.zip_path == tmp_path / fixed_name
    assert artifact_crypto.is_encrypted_artifact(art.zip_path)
    assert _backup_names(tmp_path) == [fixed_name, fixed_name + ".sha256"]
    assert backup_mod.verify_artifact_sha256(art.zip_path, art.sidecar_path)


def test_publish_never_replaces_an_existing_backup(tmp_path, monkeypatch, fixed_name):
    existing = tmp_path / fixed_name
    existing.write_bytes(b"an operator's earlier backup")

    art = _build(tmp_path)

    assert existing.read_bytes() == b"an operator's earlier backup"
    assert art.zip_path != existing
    assert backup_mod._BACKUP_ZIP_FILENAME_RE.fullmatch(art.zip_path.name)
    assert art.zip_path.name.startswith(fixed_name[:-len(".zip")] + "-")
    assert backup_mod.verify_artifact_sha256(art.zip_path, art.sidecar_path)


@pytest.mark.parametrize("leftover", [
    "ecm-backup-2026-12-25_010203.zip.partial",
    "ecm-backup-2026-12-25_010203-0a1b2c3d.zip.enc.partial",
])
def test_startup_sweep_removes_an_unlocked_leftover(tmp_path, monkeypatch, leftover):
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / leftover).write_bytes(b"PK\x03\x04 truncated")
    keep = backups / "ecm-backup-2026-12-24_000000.zip"
    keep.write_bytes(b"PK complete")
    monkeypatch.setattr(backup_mod, "BACKUPS_DIR", backups)
    monkeypatch.setattr(backup_mod, "_DBAS_RESTORE_TMP_DIR", tmp_path / "pool")

    backup_mod.sweep_stale_backup_temps()

    assert sorted(p.name for p in backups.iterdir()) == [keep.name]


@pytest.mark.parametrize("leftover", [
    "ecm-backup-2026-12-25_010203.zip.partial",
    "ecm-backup-2026-12-25_010203.zip.enc.partial",
])
def test_listing_and_retention_ignore_partials(leftover):
    from dbas import retention

    assert backup_mod._BACKUP_ZIP_FILENAME_RE.fullmatch(leftover) is None
    # An eligible name would be kept by the last-N floor; a partial is not seen.
    kept, pruned = retention.select_prunable([leftover], 1, 30)
    assert kept == [] and pruned == []
