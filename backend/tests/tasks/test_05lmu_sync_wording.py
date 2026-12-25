"""Operator wording for a stopped sync and for ECM setting names (bead 05lmu).

* A sync cycle a gate stopped wrote a ``"sync aborted: <reason>"`` note, which
  read as developer text. It now reads ``"Sync stopped before changing
  anything on the sync target: <reason>"``. No reader matches on the note's
  wording (they read ``aborted_by_gate`` and ``destination_read_failures``).
* Settings labels a restore shows for ECM settings follow the words the
  Settings page and the docs already use for the same setting.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from credential_sentinel import settings_field_label

STOPPED = "Sync stopped before changing anything on the sync target: "


def _target():
    return SimpleNamespace(
        id=7, name="replica-b", base_url="https://b.example.net", credentials="{}",
        enabled=True, token_revoked_at=None, credential_version=1, insecure=False,
        fuzzy_stream_matching=False, sync_logos=False,
    )


@pytest.mark.asyncio
async def test_a_freshness_stop_reads_as_operator_text():
    from tasks import dbas_sync_engine

    with patch.object(dbas_sync_engine, "sync_freshness_reason", return_value="the target is disabled"), \
            patch.object(dbas_sync_engine, "_journal_sync_run"):
        report = await dbas_sync_engine.run_sync(_target(), session=object())

    assert STOPPED + "the target is disabled" in report.notes
    assert not [n for n in report.notes if n.lower().startswith("sync aborted")]
    assert report.aborted_by_gate == "freshness"


@pytest.mark.asyncio
async def test_a_destination_read_stop_reads_as_operator_text():
    from tasks import dbas_sync_engine

    reason = "authentication to the destination was rejected (HTTP 401)"
    with patch.object(dbas_sync_engine, "make_remote_client", return_value=object()), \
            patch.object(dbas_sync_engine, "destination_read_reason", new=AsyncMock(return_value=reason)), \
            patch.object(dbas_sync_engine, "_journal_sync_run"):
        report = await dbas_sync_engine.run_sync(_target())

    assert STOPPED + reason in report.notes
    assert report.aborted_by_gate == "destination_read"


@pytest.mark.parametrize("key, label", [
    # As the Channel Pipeline settings page words them.
    ("auto_creation_exclude_auto_sync_groups", "Exclude streams in Auto Channel Sync groups"),
    ("auto_creation_excluded_terms", "Channel Pipeline stream name exclusions"),
    ("auto_creation_excluded_groups", "Channel Pipeline M3U group exclusions"),
    ("auto_creation_run_on_refresh_disabled",
     "Channel Pipeline circuit breaker (Run on M3U refresh paused)"),
    ("normalize_on_channel_create", "Apply normalization by default when creating channels"),
    ("event_sync_team_aliases", "Event Sync team aliases"),
    # Units, as the other numeric labels give them.
    ("backend_log_file_max_bytes", "Backend log file size limit (bytes)"),
    ("stream_provider_cache_ttl", "Stream provider cache lifetime (seconds)"),
    ("user_username_cache_ttl", "Dispatcharr username cache lifetime (seconds)"),
    ("telemetry_write_interval", "Telemetry write interval (seconds)"),
])
def test_settings_labels_use_the_ui_vocabulary(key, label):
    assert settings_field_label(key) == label
