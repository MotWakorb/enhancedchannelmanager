"""Bead enhancedchannelmanager-lqfds.5: Saved Backups is described by what writes it.

``GET /api/backup/saved`` lists every ``ecm-backup-*.yaml`` and
``ecm-backup-*.zip`` in ``/config/backups/``. Three producers write there:

* the DBAS Backup task (``dbas_backup``) writes a DBAS ``.zip`` plus a
  ``.sha256`` sidecar. The Configuration Backup and Encrypted Backup cards,
  its schedule and the ``create_dbas_backup`` MCP tool all run it;
* ``POST /api/backup/save`` (the ``create_backup`` MCP tool) writes a full
  backup ``.zip`` with no sidecar;
* the YAML Backup task (``yaml_backup``) writes a ``.yaml`` export.

Both ``.zip`` kinds come from ``_get_backup_filename``, so the list cannot
tell them apart. The user guide said the card lists only DBAS zips and that
its caption was still a stale YAML one; the route docstring said every
``.zip`` came from ``POST /save``.
"""
from __future__ import annotations

from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
TAKE_A_BACKUP = REPO / "docs" / "user_guide" / "backup-restore" / "take-a-backup.md"


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    end = text.find("\n## ", start + len(heading))
    nested = text.find("\n### ", start + len(heading))
    stops = [i for i in (end, nested) if i != -1]
    return text[start:min(stops)] if stops else text[start:]


@pytest.mark.docs_content
def test_listing_section_names_every_producer():
    section = _section(TAKE_A_BACKUP.read_text(), "### Listing saved backups")
    assert "still reads" not in section
    assert "lists the DBAS `.zip` artifacts that" not in section
    assert "DBAS Backup" in section
    assert "`create_backup` MCP tool" in section
    assert "YAML Backup" in section
    assert "`.yaml`" in section


@pytest.mark.docs_content
def test_sidecar_is_not_claimed_for_every_zip():
    section = _section(TAKE_A_BACKUP.read_text(), "## Where backups are stored")
    assert "written alongside each `.zip`" not in section
    assert "`create_backup` MCP tool" in section


@pytest.mark.docs_content
def test_status_bullet_does_not_call_the_list_dbas_only():
    section = _section(TAKE_A_BACKUP.read_text(), "## Checking backup status")
    assert "lists the DBAS `.zip` artifacts themselves" not in section


def test_saved_route_docstring_names_both_zip_producers():
    from routers.backup import list_saved_backups

    doc = " ".join((list_saved_backups.__doc__ or "").split())
    assert "DBAS" in doc
    assert "POST /save" in doc
