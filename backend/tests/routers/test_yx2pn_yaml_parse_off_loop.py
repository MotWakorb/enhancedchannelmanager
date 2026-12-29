"""YAML import, restore and backup parses run off the event loop (bead yx2pn).

The bounded parser is pure Python: a large but in-budget document took about
15 s for 1M nodes, and every import route parsed it synchronously inside its
``async def``, freezing every other request for the whole parse. Each parse
and budget measure now runs in a worker thread through ``asyncio.to_thread``.

Two kinds of proof:

* one timing test through the real tags import route: a ticker coroutine keeps
  running while a near-ceiling document is parsed;
* per call site, a recording wrapper around the parser asserts it ran with no
  event loop in its thread (``asyncio.get_running_loop`` raises there). This
  is deterministic, so every site is covered without a slow document each.
"""

import asyncio
import io
import json
import tarfile
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from yaml_safety import IMPORT_MAX_NODES


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _recorder(original, calls: list):
    """Wrap ``original``, appending whether each call ran on the event loop."""

    def wrapper(*args, **kwargs):
        calls.append(_on_event_loop())
        return original(*args, **kwargs)

    return wrapper


@pytest.mark.asyncio
async def test_event_loop_keeps_ticking_during_a_large_in_budget_parse(async_client):
    import routers.tags as tags

    # Composes to just under IMPORT_MAX_NODES, so the budget admits it and the
    # full parse runs; the handler then refuses it as structurally wrong.
    document = (
        "tags: {groups: not-a-list}\npad: ["
        + ",".join(["0"] * (IMPORT_MAX_NODES - 10))
        + "]\n"
    )
    parse_seconds = []
    original = tags.safe_load_bounded

    def timed(*args, **kwargs):
        start = time.perf_counter()
        try:
            return original(*args, **kwargs)
        finally:
            parse_seconds.append(time.perf_counter() - start)

    gaps = []
    stop = asyncio.Event()

    async def ticker():
        last = time.perf_counter()
        while not stop.is_set():
            await asyncio.sleep(0.01)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    with patch.object(tags, "safe_load_bounded", timed):
        task = asyncio.create_task(ticker())
        try:
            response = await async_client.post(
                "/api/tags/import", json={"yaml_content": document}
            )
        finally:
            stop.set()
            await task

    assert response.status_code == 400
    assert parse_seconds and parse_seconds[0] > 0.5, parse_seconds
    # Blocking the loop would make one gap as long as the whole parse.
    assert max(gaps) < parse_seconds[0] / 2, (max(gaps), parse_seconds[0])


JSON_IMPORT_ROUTES = [
    ("/api/tags/import", "routers.tags"),
    ("/api/normalization/import", "routers.normalization"),
    ("/api/dummy-epg/profiles/import/yaml", "routers.dummy_epg"),
    ("/api/channel-pipeline/import/yaml", "routers.channel_pipeline"),
    ("/api/auto-creation/import/yaml", "routers.channel_pipeline"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("route,module_name", JSON_IMPORT_ROUTES)
async def test_json_import_routes_parse_off_the_loop(async_client, route, module_name):
    import importlib

    module = importlib.import_module(module_name)
    calls = []
    with patch.object(module, "safe_load_bounded", _recorder(module.safe_load_bounded, calls)):
        await async_client.post(route, json={"yaml_content": "unexpected: shape\n"})
    assert calls == [False]


def _legacy_export() -> bytes:
    return b"ecm_export: {version: '0.18.2', sections_included: []}\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/api/backup/validate", "/api/backup/restore-yaml"])
async def test_legacy_yaml_routes_parse_off_the_loop(async_client, route):
    import routers.backup as backup

    calls = []
    form = {"sections": json.dumps(["tag_groups"])} if route.endswith("yaml") else {}
    with patch.object(backup, "safe_load_bounded", _recorder(backup.safe_load_bounded, calls)):
        await async_client.post(
            route,
            files={"file": ("export.yaml", _legacy_export(), "application/x-yaml")},
            data=form,
        )
    assert calls == [False]


@pytest.mark.asyncio
async def test_bundle_analysis_parses_off_the_loop(async_client):
    import routers.channel_pipeline as channel_pipeline

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        blob = b"rules: []\n"
        info = tarfile.TarInfo(name="rules.yaml")
        info.size = len(blob)
        archive.addfile(info, io.BytesIO(blob))
    calls = []
    with patch.object(
        channel_pipeline,
        "safe_load_bounded",
        _recorder(channel_pipeline.safe_load_bounded, calls),
    ):
        await async_client.post(
            "/api/channel-pipeline/rules/analyze/from-bundle",
            files={"file": ("bundle.tar.gz", buf.getvalue(), "application/gzip")},
        )
    assert calls == [False]


@pytest.mark.asyncio
async def test_rule_editor_save_parses_off_the_loop(async_client):
    import pipeline_yaml_editor

    calls = []
    with patch.object(pipeline_yaml_editor, "_parse", _recorder(pipeline_yaml_editor._parse, calls)):
        await async_client.put(
            "/api/channel-pipeline/rules/yaml",
            json={"yaml_content": "version: 1\nrules: []\n", "revision": "stale"},
        )
    assert calls == [False]


def _backup_harness(tmp_path):
    """The DBAS producer's patch set from the budget round-trip tests."""
    import routers.backup as backup_mod
    from tests.dbas.test_restore_roundtrip import _mock_engine, _seed_journal_db
    from tests.dbas.test_yaml_budget_roundtrip import _client

    journal = tmp_path / "journal.db"
    _seed_journal_db(journal)
    (tmp_path / "settings.json").write_text("{}")
    session = MagicMock()
    session.query.return_value.all.return_value = []
    session.query.return_value.filter_by.return_value.all.return_value = []
    session.query.return_value.filter_by.return_value.order_by.return_value.all.return_value = []
    session.query.return_value.filter.return_value.order_by.return_value.all.return_value = []
    settings = MagicMock()
    settings.model_dump.return_value = {"url": "http://x", "username": "a"}
    return [
        patch.object(backup_mod, "CONFIG_DIR", tmp_path),
        patch.object(backup_mod, "CONFIG_FILE", tmp_path / "settings.json"),
        patch.object(backup_mod, "JOURNAL_DB_FILE", journal),
        patch.object(backup_mod, "get_engine", return_value=_mock_engine()),
        patch.object(backup_mod, "get_settings", return_value=settings),
        patch.object(backup_mod, "get_session", return_value=session),
        patch.object(backup_mod, "get_client", return_value=_client(5)),
    ]


@pytest.mark.asyncio
async def test_backup_creation_parse_measure_and_dump_run_off_the_loop(tmp_path):
    import contextlib

    import routers.backup as backup_mod

    parses, measures, dumps = [], [], []
    with contextlib.ExitStack() as stack:
        for p in _backup_harness(tmp_path):
            stack.enter_context(p)
        stack.enter_context(patch.object(
            backup_mod, "safe_load_bounded", _recorder(backup_mod.safe_load_bounded, parses)
        ))
        stack.enter_context(patch.object(
            backup_mod, "measure_object", _recorder(backup_mod.measure_object, measures)
        ))
        stack.enter_context(patch.object(
            backup_mod, "_safe_dump_export", _recorder(backup_mod._safe_dump_export, dumps)
        ))
        categories, _degraded, _unresolved = await backup_mod._gather_redacted_categories()

    assert categories
    assert parses and not any(parses)
    assert measures and not any(measures)
    assert dumps and not any(dumps)


@pytest.mark.asyncio
async def test_legacy_export_measure_and_dump_run_off_the_loop(tmp_path):
    import contextlib

    import routers.backup as backup_mod

    measures, dumps = [], []
    with contextlib.ExitStack() as stack:
        for p in _backup_harness(tmp_path):
            stack.enter_context(p)
        stack.enter_context(patch.object(
            backup_mod, "measure_object", _recorder(backup_mod.measure_object, measures)
        ))
        stack.enter_context(patch.object(
            backup_mod, "_safe_dump_export", _recorder(backup_mod._safe_dump_export, dumps)
        ))
        text = await backup_mod.build_yaml_export({"tag_groups"})

    assert "ecm_export" in text
    assert measures == [False]
    assert dumps == [False]


@pytest.mark.asyncio
async def test_dbas_restore_decode_parses_off_the_loop(tmp_path, restore_pool_is_tmp_path):
    import dbas.restore_artifact as restore_artifact
    from tests.dbas.test_yaml_budget_roundtrip import _alias_fanout_category, _write_artifact
    from tests.tasks.test_dbas_restore_task import _make_task

    path = _write_artifact(tmp_path, {"categories/channels.yaml": _alias_fanout_category()})
    task = _make_task(path, confirm_apply=False)
    calls = []
    with (
        patch.object(
            restore_artifact,
            "safe_load_bounded",
            _recorder(restore_artifact.safe_load_bounded, calls),
        ),
        patch("dispatcharr_client.get_client", MagicMock()),
        patch("dbas.restore_orchestrator.run_dry_run", AsyncMock()),
    ):
        result = await task.execute()

    # The refusal itself is unchanged; only where the parse runs moved.
    assert result.success is False
    assert "exceeds the backup size limit" in result.message
    assert calls and not any(calls)
