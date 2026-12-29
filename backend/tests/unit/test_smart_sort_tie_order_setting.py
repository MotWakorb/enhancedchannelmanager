"""The Smart Sort tie-order setting (bead ghevq, GH #1065 follow-up).

``stream_sort_tie_order`` decides how streams that tie on every chosen
criterion are ordered:

* ``"current_order"`` (default): they keep their current order in the channel
  (the behaviour since build 0.18.2-0147, bead qjb3e).
* ``"stream_id"``: they are ordered by ascending stream ID, the rule before
  0147.

The setting is applied in the shared evaluator, so every caller follows it.
This file drives each caller in both modes: the evaluator, the post-probe
group and bulk reorders, ``POST /api/stream-stats/compute-sort``, Channel
Pipeline Smart Sort, and an Event Sync rule's Smart Sort reorder. It also
covers the settings model, the prober's live update and construction sites,
and that backups and DBAS restores carry the value.
"""
from __future__ import annotations

import ast
import json
import random
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

import config
from channel_pipeline_engine import (
    ChannelPipelineEngine,
    _reorder_streams_for_rule,
    _smart_sort_streams,
)
from config import DispatcharrSettings
from models import StreamStats
from smart_sort_evaluator import (
    DEFAULT_FAILED_STREAM_SORT_ORDER,
    TIE_ORDER_CURRENT,
    TIE_ORDER_STREAM_ID,
    PointRule,
    StreamFacts,
    _priority_sort_key,
    evaluate_points,
    sort_streams,
    sort_streams_by_points,
    sort_streams_by_priority,
)
from stream_prober import StreamProber, smart_sort_streams

BACKEND = Path(__file__).resolve().parents[2]
MODES = [TIE_ORDER_CURRENT, TIE_ORDER_STREAM_ID]


def _facts(stream_id: int, height: int = 1080, **overrides) -> StreamFacts:
    values = {
        "probe_succeeded": True,
        "resolution_height": height,
        "video_bitrate": 5_000_000,
        "bitrate": 6_000_000,
        "framerate": 30.0,
        "failed": False,
        "black_screen": False,
        "low_fps": False,
    }
    values.update(overrides)
    return StreamFacts(stream_id=stream_id, **values)


# --- Constants and settings model -----------------------------------------


def test_tie_order_values_are_the_documented_strings():
    assert TIE_ORDER_CURRENT == "current_order"
    assert TIE_ORDER_STREAM_ID == "stream_id"


def test_settings_type_accepts_exactly_the_evaluator_tie_orders():
    from typing import get_args

    from config import StreamSortTieOrder
    from smart_sort_evaluator import TIE_ORDERS

    assert get_args(StreamSortTieOrder) == TIE_ORDERS


def test_settings_default_keeps_current_order():
    assert DispatcharrSettings().stream_sort_tie_order == "current_order"


def test_settings_accept_stream_id_and_reject_unknown_values():
    assert (
        DispatcharrSettings(stream_sort_tie_order="stream_id").stream_sort_tie_order
        == "stream_id"
    )
    with pytest.raises(ValidationError):
        DispatcharrSettings(stream_sort_tie_order="random")


@pytest.fixture
def isolated_settings(tmp_path, monkeypatch):
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", settings_file)
    monkeypatch.setattr(config, "MCP_SECRETS_DIR", tmp_path)
    monkeypatch.setattr(config, "MCP_KEY_FILE", tmp_path / config.MCP_KEY_FILENAME)
    config.clear_settings_cache()
    yield settings_file
    config.clear_settings_cache()


def test_settings_file_without_the_key_loads_current_order(isolated_settings):
    isolated_settings.write_text(json.dumps({"theme": "light"}))

    assert config.load_settings().stream_sort_tie_order == "current_order"


def test_settings_file_round_trip_keeps_stream_id(isolated_settings):
    config.save_settings(DispatcharrSettings(stream_sort_tie_order="stream_id"))

    assert json.loads(isolated_settings.read_text())["stream_sort_tie_order"] == "stream_id"
    config.clear_settings_cache()
    assert config.load_settings().stream_sort_tie_order == "stream_id"


# --- Shared evaluator -----------------------------------------------------


def test_priority_ties_follow_the_tie_order():
    streams = [_facts(30), _facts(10), _facts(20)]

    assert sort_streams_by_priority(streams, ["resolution"]) == [30, 10, 20]
    assert sort_streams_by_priority(
        streams, ["resolution"], tie_order=TIE_ORDER_CURRENT
    ) == [30, 10, 20]
    assert sort_streams_by_priority(
        streams, ["resolution"], tie_order=TIE_ORDER_STREAM_ID
    ) == [10, 20, 30]


def test_points_ties_follow_the_tie_order():
    streams = [_facts(30, 1080), _facts(20, 720), _facts(10, 1080)]
    rules = [PointRule("resolution", ">=", 1080, 5)]

    assert sort_streams_by_points(streams, rules) == [30, 10, 20]
    assert sort_streams_by_points(
        streams, rules, tie_order=TIE_ORDER_STREAM_ID
    ) == [10, 30, 20]


@pytest.mark.parametrize("strategy", ["priority", "points"])
def test_sort_streams_passes_the_tie_order_to_both_strategies(strategy):
    streams = [_facts(30), _facts(10), _facts(20)]

    assert sort_streams(
        streams, strategy=strategy, priority_criteria=["resolution"]
    ) == [30, 10, 20]
    assert sort_streams(
        streams,
        strategy=strategy,
        priority_criteria=["resolution"],
        tie_order=TIE_ORDER_STREAM_ID,
    ) == [10, 20, 30]


def test_stream_id_mode_ignores_an_explicit_current_order():
    streams = [_facts(10), _facts(20), _facts(30)]

    for strategy in ("priority", "points"):
        assert sort_streams(
            streams,
            strategy=strategy,
            priority_criteria=["resolution"],
            current_order=[30, 20, 10],
            tie_order=TIE_ORDER_STREAM_ID,
        ) == [10, 20, 30]


def test_stream_id_mode_orders_health_bucket_ties_by_id():
    streams = [
        _facts(5, probe_succeeded=False, failed=True),
        _facts(1),
        _facts(4, probe_succeeded=False, failed=True),
        _facts(9, black_screen=True),
        _facts(2, black_screen=True),
    ]

    assert sort_streams_by_priority(
        streams, ["resolution"], tie_order=TIE_ORDER_STREAM_ID
    ) == [1, 4, 5, 2, 9]


def test_unknown_tie_order_is_rejected():
    with pytest.raises(ValueError, match="tie order"):
        sort_streams(
            [_facts(1), _facts(2)],
            strategy="priority",
            priority_criteria=["resolution"],
            tie_order="random",
        )


def _random_facts(rng: random.Random, stream_id: int) -> StreamFacts:
    failed = rng.random() < 0.15
    return _facts(
        stream_id,
        rng.choice([720, 1080, 2160]),
        probe_succeeded=not failed,
        failed=failed,
        bitrate=rng.choice([3_000_000, 6_000_000]),
        video_bitrate=None,
        framerate=rng.choice([25.0, 50.0]),
        black_screen=rng.random() < 0.1,
        low_fps=rng.random() < 0.1,
        stalled=rng.random() < 0.1,
        unstable=rng.random() < 0.1,
    )


def test_stream_id_mode_reproduces_the_pre_0147_order_exactly():
    """Pre-0147 key: health-then-criteria, then ascending stream ID (priority);
    points descending, then ascending stream ID (points)."""
    rng = random.Random(1065)
    criteria = ("resolution", "bitrate", "framerate")
    rules = (
        PointRule("resolution", ">=", 1080, 10),
        PointRule("bitrate", ">=", 5_000_000, 5),
        PointRule("failed", "==", True, -40),
    )
    failed_rank = {c: i for i, c in enumerate(DEFAULT_FAILED_STREAM_SORT_ORDER)}
    for _ in range(200):
        ids = rng.sample(range(1, 500), rng.randint(2, 12))
        streams = [_random_facts(rng, sid) for sid in ids]
        flags = {
            "deprioritize_failed": True,
            "deprioritize_black_screen": True,
            "deprioritize_low_fps": True,
            "deprioritize_low_bitrate": False,
            "deprioritize_unstable": True,
            "deprioritize_stalled": True,
        }
        legacy_priority = [
            f.stream_id
            for f in sorted(
                streams,
                key=lambda f: _priority_sort_key(f, criteria, failed_rank, **flags)
                + (f.stream_id,),
            )
        ]
        legacy_points = [
            f.stream_id
            for f in sorted(streams, key=lambda f: (-evaluate_points(f, rules), f.stream_id))
        ]
        assert sort_streams_by_priority(
            streams, criteria, tie_order=TIE_ORDER_STREAM_ID, **flags
        ) == legacy_priority
        assert sort_streams_by_points(
            streams, rules, tie_order=TIE_ORDER_STREAM_ID
        ) == legacy_points
        # Deterministic: the input order makes no difference in stream-ID mode.
        shuffled = list(streams)
        rng.shuffle(shuffled)
        assert sort_streams_by_priority(
            shuffled, criteria, tie_order=TIE_ORDER_STREAM_ID, **flags
        ) == legacy_priority
        # Deterministic in current-order mode too: a re-sort changes nothing.
        once = sort_streams_by_priority(streams, criteria, **flags)
        by_id = {f.stream_id: f for f in streams}
        assert sort_streams_by_priority(
            [by_id[s] for s in once], criteria, **flags
        ) == once


# --- Prober: module function, live update, post-probe reorders ------------


def _stat(stream_id: int, resolution: str = "1920x1080") -> SimpleNamespace:
    return SimpleNamespace(
        stream_id=stream_id,
        stream_name=f"Stream {stream_id}",
        probe_status="success",
        resolution=resolution,
        bitrate=5_000_000,
        video_bitrate=None,
        bitrate_media_seconds=None,
        fps=30.0,
        video_codec="h264",
        audio_channels=2,
        is_black_screen=False,
        is_low_fps=False,
        is_low_bitrate=False,
    )


@pytest.mark.parametrize("mode, expected", [
    (TIE_ORDER_CURRENT, [30, 10, 20]),
    (TIE_ORDER_STREAM_ID, [10, 30, 20]),
])
def test_prober_smart_sort_streams_follows_the_tie_order(mode, expected):
    stats = {30: _stat(30), 10: _stat(10), 20: _stat(20, "1280x720")}

    assert smart_sort_streams(
        [30, 20, 10], stats, stream_sort_tie_order=mode
    ) == expected


def test_prober_snapshot_and_live_update_carry_the_tie_order():
    prober = StreamProber(MagicMock())
    assert prober._sort_settings_snapshot()["stream_sort_tie_order"] == "current_order"

    prober = StreamProber(MagicMock(), stream_sort_tie_order="stream_id")
    assert prober._sort_settings_snapshot()["stream_sort_tie_order"] == "stream_id"

    prober.update_sort_settings(
        ["resolution"], {"resolution": True}, {},
        stream_sort_tie_order="current_order",
    )
    assert prober._sort_settings_snapshot()["stream_sort_tie_order"] == "current_order"
    # Omitted on a later update: the stored value stays.
    prober.update_sort_settings(["resolution"], {"resolution": True}, {})
    assert prober._sort_settings_snapshot()["stream_sort_tie_order"] == "current_order"


def _probe_session(*stats):
    session = MagicMock()
    session.__enter__.return_value.query.return_value.filter.return_value.all.return_value = list(stats)
    return session


@pytest.mark.parametrize("strategy", ["priority", "points"])
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.asyncio
async def test_post_probe_group_reorder_follows_the_tie_order(strategy, mode):
    client = AsyncMock()
    client.get_channels.return_value = {
        "results": [{"id": 1, "name": "Manual", "streams": [20, 10]}],
        "next": None,
    }
    client.get_channel.return_value = {"streams": [20, 10]}
    prober = StreamProber(
        client=client,
        stream_sort_strategy=strategy,
        stream_sort_point_rules=(
            (PointRule("resolution", "gte", 1080, 10),) if strategy == "points" else ()
        ),
        stream_sort_tie_order=mode,
    )

    with patch("stream_prober.get_session", return_value=_probe_session(_stat(20), _stat(10))), patch(
        "stream_prober.journal.log_entry"
    ):
        reordered = await prober._auto_reorder_channels()

    if mode == TIE_ORDER_CURRENT:
        assert reordered == []
        client.update_channel.assert_not_awaited()
    else:
        client.update_channel.assert_awaited_once_with(1, {"streams": [10, 20]})


@pytest.mark.parametrize("mode, expected", [
    (TIE_ORDER_CURRENT, [30, 10]),
    (TIE_ORDER_STREAM_ID, [10, 30]),
])
@pytest.mark.asyncio
async def test_bulk_probe_reorder_follows_the_tie_order(mode, expected):
    client = AsyncMock()
    client.get_channels.return_value = {
        "results": [{"id": 1, "name": "Mixed", "streams": [20, 30, 10]}],
        "next": None,
    }
    prober = StreamProber(client=client, stream_sort_tie_order=mode)

    with patch(
        "stream_prober.get_session",
        return_value=_probe_session(_stat(20, "1280x720"), _stat(30), _stat(10)),
    ), patch("stream_prober.journal.log_entry"):
        await prober._auto_reorder_channels_for_streams([10])

    client.update_channel.assert_awaited_once_with(1, {"streams": expected + [20]})


def test_ensure_prober_builds_the_prober_with_the_stored_tie_order(monkeypatch):
    import stream_prober

    settings = DispatcharrSettings(
        url="http://dispatcharr.invalid", username="u", password="p",
        stream_sort_tie_order="stream_id",
    )
    monkeypatch.setattr(stream_prober, "_prober", None)
    with patch("config.get_settings", return_value=settings), patch(
        "dispatcharr_client.get_client", return_value=MagicMock()
    ), patch.object(StreamProber, "reclassify_unstable_best_effort", return_value=None):
        prober = stream_prober.ensure_prober()
    try:
        assert prober is not None
        assert prober._sort_settings_snapshot()["stream_sort_tie_order"] == "stream_id"
    finally:
        monkeypatch.setattr(stream_prober, "_prober", None)


def _settings_driven_prober_calls() -> list[tuple[str, int, set[str]]]:
    """Every production ``StreamProber(...)`` built from saved settings."""
    calls = []
    for path in [BACKEND / "main.py", BACKEND / "stream_prober.py", BACKEND / "routers" / "settings.py"]:
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "StreamProber"
            ):
                keywords = {kw.arg for kw in node.keywords if kw.arg}
                if "stream_sort_strategy" in keywords:
                    calls.append((path.name, node.lineno, keywords))
    return calls


def test_every_settings_driven_prober_construction_passes_the_tie_order():
    """Startup, the self-healing ``ensure_prober`` and the service restart
    each build the prober from saved settings; a site that forgot the tie
    order would sort with the default until the next settings save."""
    calls = _settings_driven_prober_calls()
    assert {name for name, _, _ in calls} == {"main.py", "stream_prober.py", "settings.py"}
    missing = [(name, line) for name, line, kw in calls if "stream_sort_tie_order" not in kw]
    assert missing == []


# --- POST /api/stream-stats/compute-sort -----------------------------------


def _endpoint_settings(mode: str) -> DispatcharrSettings:
    return DispatcharrSettings(
        stream_sort_priority=["resolution", "bitrate", "framerate"],
        stream_sort_enabled={"resolution": True, "bitrate": True, "framerate": True},
        stream_sort_tie_order=mode,
    )


def _seed_stats(test_session):
    for sid in (1, 2, 3):
        test_session.add(StreamStats(
            stream_id=sid,
            stream_name=f"Stream {sid}",
            resolution="1920x1080" if sid != 2 else "1280x720",
            bitrate=5_000_000,
            fps="30",
            probe_status="success",
        ))
    test_session.commit()


@pytest.mark.parametrize("request_mode", ["smart", "resolution"])
@pytest.mark.parametrize("mode, expected, changed", [
    (TIE_ORDER_CURRENT, [3, 1, 2], False),
    (TIE_ORDER_STREAM_ID, [1, 3, 2], True),
])
@pytest.mark.asyncio
async def test_compute_sort_follows_the_tie_order(
    async_client, test_session, request_mode, mode, expected, changed
):
    _seed_stats(test_session)

    with patch("routers.stream_stats.get_settings", return_value=_endpoint_settings(mode)):
        response = await async_client.post("/api/stream-stats/compute-sort", json={
            "channels": [{"channel_id": 1, "stream_ids": [3, 1, 2]}],
            "mode": request_mode,
        })

    assert response.status_code == 200, response.text
    assert response.json()["results"] == [
        {"channel_id": 1, "sorted_stream_ids": expected, "changed": changed}
    ]


# --- Channel Pipeline and Event Sync Smart Sort ----------------------------


def _stats_dict(stream_id, resolution="1920x1080"):
    return {
        "stream_id": stream_id,
        "stream_name": f"Stream {stream_id}",
        "resolution": resolution,
        "fps": "30",
        "bitrate": 5_000_000,
        "probe_status": "success",
        "is_black_screen": False,
        "is_low_fps": False,
    }


@pytest.mark.parametrize("strategy", ["priority", "points"])
@pytest.mark.parametrize("mode", MODES)
def test_pipeline_smart_sort_follows_the_tie_order(strategy, mode):
    stats = {30: _stats_dict(30), 10: _stats_dict(10), 20: _stats_dict(20, "1280x720")}
    settings = DispatcharrSettings(
        stream_sort_priority=["resolution", "bitrate", "framerate"],
        stream_sort_enabled={"resolution": True, "bitrate": True, "framerate": True},
        stream_sort_strategy=strategy,
        stream_sort_point_rules=[],
        stream_sort_tie_order=mode,
    )
    rule = SimpleNamespace(stream_sort_field="smart_sort", stream_sort_order="asc")

    if strategy == "priority":
        expected = [30, 10, 20] if mode == TIE_ORDER_CURRENT else [10, 30, 20]
    else:  # no point rules: every stream ties on 0 points
        expected = [30, 20, 10] if mode == TIE_ORDER_CURRENT else [10, 20, 30]
    assert _smart_sort_streams([30, 20, 10], stats, {}, settings=settings) == expected
    assert _reorder_streams_for_rule(
        [30, 20, 10], rule, stats, {}, "pipeline", settings
    ) == expected


MASTER_GROUP = 10
OWNER = 1
MASTER_SID = 9001
SEC_LOW_ID = 7001
SEC_HIGH_ID = 7002
EVENT_STREAMS = {
    MASTER_SID: {"id": MASTER_SID, "name": "Derby @ Dec 4", "m3u_account": OWNER,
                 "channel_group": MASTER_GROUP},
    SEC_LOW_ID: {"id": SEC_LOW_ID, "name": "A: Derby", "m3u_account": 2,
                 "channel_group": 20},
    SEC_HIGH_ID: {"id": SEC_HIGH_ID, "name": "B: Derby", "m3u_account": 3,
                  "channel_group": 30},
}


def _event_sync_rule() -> MagicMock:
    rule = MagicMock(id=1)
    rule.name = "Event Rule"
    rule.is_event_sync.return_value = True
    rule.get_event_sync_config.return_value = {
        "master_group_id": MASTER_GROUP,
        "secondary_group_ids": [20, 30],
        "enabled": True,
        "pin_master_stream_first": True,
    }
    rule.stream_sort_field = "smart_sort"
    rule.stream_sort_order = "asc"
    rule.quality_tie_break_order = "desc"
    rule.quality_m3u_tie_break_enabled = True
    return rule


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.asyncio
async def test_event_sync_smart_sort_reorder_follows_the_tie_order(mode):
    """Both secondaries have the same M3U priority, so they tie."""
    channel = {
        "id": 100, "name": "Derby", "channel_group_id": 50,
        "auto_created": True, "auto_created_by": OWNER,
        "streams": [MASTER_SID, SEC_HIGH_ID, SEC_LOW_ID],
    }
    client = MagicMock()
    client.update_channel = AsyncMock(return_value={})
    client.get_streams_by_ids = AsyncMock(
        side_effect=lambda ids: [dict(EVENT_STREAMS[i]) for i in ids if i in EVENT_STREAMS]
    )
    engine = ChannelPipelineEngine(client)
    engine._existing_channels = [channel]
    settings = DispatcharrSettings(
        m3u_account_priorities={"1": 1, "2": 5, "3": 5},
        stream_sort_priority=["m3u_priority"],
        stream_sort_enabled={"m3u_priority": True},
        stream_sort_tie_order=mode,
    )
    rule = _event_sync_rule()

    await engine._reorder_channel_streams(
        [rule], {rule.id: [100]}, {"execution_log": [], "dry_run_results": []},
        dry_run=False, settings=settings,
        stream_m3u_map={sid: s["m3u_account"] for sid, s in EVENT_STREAMS.items()},
    )

    if mode == TIE_ORDER_CURRENT:
        client.update_channel.assert_not_awaited()
    else:
        client.update_channel.assert_awaited_once_with(
            100, {"streams": [MASTER_SID, SEC_LOW_ID, SEC_HIGH_ID]},
        )


# --- Backup (ZIP / YAML) and DBAS restore ----------------------------------


def test_backup_gather_carries_the_tie_order():
    from routers.backup import _gather_settings

    with patch(
        "routers.backup.get_settings",
        return_value=DispatcharrSettings(stream_sort_tie_order="stream_id"),
    ):
        data = _gather_settings()

    assert data["stream_sort_tie_order"] == "stream_id"


def test_legacy_zip_restore_merge_restores_the_tie_order(tmp_path, monkeypatch):
    import routers.backup as backup

    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps(DispatcharrSettings().model_dump(mode="json")))
    monkeypatch.setattr(backup, "CONFIG_FILE", settings_file)
    archived = DispatcharrSettings(stream_sort_tie_order="stream_id").model_dump(mode="json")

    merged = json.loads(backup._merge_settings_preserving_redacted(json.dumps(archived).encode()))

    assert merged["stream_sort_tie_order"] == "stream_id"


@pytest.mark.parametrize("archived, current", [
    ("stream_id", "current_order"),
    ("current_order", "stream_id"),
])
@pytest.mark.asyncio
async def test_dbas_ecm_settings_restore_applies_the_tie_order(monkeypatch, archived, current):
    from dbas.importers import ecm_settings as ecm_settings_mod
    from dbas.restore_contracts import RestoreReport

    live = DispatcharrSettings(url="http://live:9191", stream_sort_tie_order=current)
    saved: dict = {}
    monkeypatch.setattr(ecm_settings_mod, "get_settings", lambda: live)
    monkeypatch.setattr(ecm_settings_mod, "save_settings", lambda s: saved.update(s.model_dump()))

    applied = await ecm_settings_mod.import_ecm_settings(
        archive_settings={"stream_sort_tie_order": archived},
        selected=True,
        report=RestoreReport(is_dry_run=False),
    )

    assert applied == 1
    assert saved["stream_sort_tie_order"] == archived


def _archive_without_tie_order() -> dict:
    """A backup taken before the setting existed: every other key, not this one."""
    archived = DispatcharrSettings().model_dump(mode="json")
    del archived["stream_sort_tie_order"]
    return archived


def _restore_via_zip(tmp_path, monkeypatch, archived: dict) -> str:
    import routers.backup as backup

    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps(
        DispatcharrSettings(stream_sort_tie_order="stream_id").model_dump(mode="json")
    ))
    monkeypatch.setattr(backup, "CONFIG_FILE", settings_file)
    merged = json.loads(backup._merge_settings_preserving_redacted(json.dumps(archived).encode()))
    return merged["stream_sort_tie_order"]


def _restore_via_yaml(tmp_path, monkeypatch, archived: dict) -> str:
    import routers.backup as backup

    saved: dict = {}
    monkeypatch.setattr(
        backup, "get_settings",
        lambda: DispatcharrSettings(stream_sort_tie_order="stream_id"),
    )
    monkeypatch.setattr(backup, "save_settings", lambda s: saved.update(s.model_dump()))
    monkeypatch.setattr(backup, "clear_settings_cache", lambda: None)
    monkeypatch.setattr("notification_migration.migrate_after_settings_restore", lambda: None)
    backup._restore_settings(archived)
    return saved["stream_sort_tie_order"]


def _restore_via_dbas(tmp_path, monkeypatch, archived: dict) -> str:
    import asyncio

    from dbas.importers import ecm_settings as ecm_settings_mod
    from dbas.restore_contracts import RestoreReport

    live = DispatcharrSettings(url="http://live:9191", stream_sort_tie_order="stream_id")
    monkeypatch.setattr(ecm_settings_mod, "get_settings", lambda: live)
    monkeypatch.setattr(ecm_settings_mod, "save_settings", lambda s: None)
    monkeypatch.setattr("notification_migration.migrate_after_settings_restore", lambda: None)
    asyncio.run(ecm_settings_mod.import_ecm_settings(
        archive_settings=archived, selected=True, report=RestoreReport(is_dry_run=False),
    ))
    return live.stream_sort_tie_order


@pytest.mark.parametrize("restore", [_restore_via_zip, _restore_via_yaml, _restore_via_dbas],
                         ids=["zip", "yaml", "dbas"])
def test_restoring_an_archive_without_the_key_keeps_the_stored_tie_order(
    tmp_path, monkeypatch, restore
):
    """A backup from before this setting must not reset a stored "stream_id"."""
    assert restore(tmp_path, monkeypatch, _archive_without_tie_order()) == "stream_id"
