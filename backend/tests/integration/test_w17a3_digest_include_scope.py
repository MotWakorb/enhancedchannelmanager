"""M3U digest include scoping end to end (GH #1069, bead enhancedchannelmanager-w17a3).

Real: ``M3UDigestTask.execute`` over the in-memory database, the settings
router, and (for the webhook copy) ``WebhookMethod`` on the production
``SSRFPinnedTransport`` with only DNS and the socket faked, as in the
0m06f.7.2 digest-webhook suite. Email and Discord delivery are mocked at the
task's own send methods so the rendered content they would send can be read.
"""
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text

import database
from tests._alert_dispatch_harness import alert_dispatch  # noqa: F401 -- fixture
from tests.integration.test_0m06f72_m3u_digest_webhook import (  # noqa: F401 -- fixture
    HOOK_A, _bodies, _change, _run, _settings, receiver,
)

MIGRATION = "0063"


def _included_settings(session, **overrides):
    values = dict(send_to_webhook=False)
    values.update(overrides)
    include_groups = values.pop("include_groups", [])
    include_streams = values.pop("include_streams", [])
    exclude_groups = values.pop("exclude_groups", [])
    exclude_streams = values.pop("exclude_streams", [])
    row = _settings(session, **values)
    row.set_include_group_patterns(include_groups)
    row.set_include_stream_patterns(include_streams)
    row.set_exclude_group_patterns(exclude_groups)
    row.set_exclude_stream_patterns(exclude_streams)
    session.commit()
    return row


def _seed_mixed_changes(session):
    _change(session, 7, "group_added", "Sports HD", 4, minutes_ago=20)
    _change(session, 7, "group_added", "Movies", 9, minutes_ago=19)
    _change(session, 7, "streams_added", "News", 3, names=["ESPN News", "CNN", "BBC"], minutes_ago=18)
    _change(session, 7, "streams_removed", "Sports PPV", 1, names=["Fight Night"], minutes_ago=17)


# --- every delivery path reports the same scoped change set -------------------

async def test_webhook_digest_carries_only_included_changes(receiver, test_session):
    dispatch, state = receiver
    dispatch.add_method("webhook", {"webhook_url": HOOK_A})
    _included_settings(
        test_session, send_to_webhook=True,
        include_groups=["^Sports"], include_streams=["ESPN"], exclude_groups=["PPV"],
    )
    _seed_mixed_changes(test_session)

    result = await _run()

    [body] = _bodies(state)
    meta = body["metadata"]
    assert meta["change_count"] == 2
    assert [(c["change_type"], c["group_name"], c["count"], c["stream_names"]) for c in meta["changes"]] == [
        ("streams_added", "News", 1, ["ESPN News"]),
        ("group_added", "Sports HD", 4, []),
    ]
    assert result.success is True


async def test_email_and_discord_digests_carry_only_included_changes(
    alert_dispatch, test_session, monkeypatch,  # noqa: F811 -- fixture points get_session at the test DB
):
    from tasks.m3u_digest import M3UDigestTask

    _included_settings(
        test_session, email_recipients='["ops@example.com"]', send_to_discord=True,
        include_groups=["^Sports"], include_streams=["ESPN"], exclude_groups=["PPV"],
    )
    _seed_mixed_changes(test_session)
    task = M3UDigestTask()
    email = AsyncMock(return_value=True)
    discord = AsyncMock(return_value=True)
    monkeypatch.setattr(task, "_send_digest_email", email)
    monkeypatch.setattr(task, "_send_digest_discord", discord)

    result = await task.execute()

    assert result.success is True
    plain = email.call_args.kwargs["plain_content"]
    html = email.call_args.kwargs["html_content"]
    # The News change is cut to its one included stream (ESPN News).
    assert "* News: 1 streams" in plain
    for rendered in (plain, html):
        assert "Sports HD" in rendered
        for out_of_scope in ("Movies", "CNN", "BBC", "Sports PPV", "Fight Night"):
            assert out_of_scope not in rendered
    discord_changes = discord.call_args.kwargs["changes"]
    assert sorted((c.group_name, c.count) for c in discord_changes) == [("News", 1), ("Sports HD", 4)]
    discord_text = "\n".join(discord.call_args.kwargs["discord_content"])
    assert "Sports HD" in discord_text
    for out_of_scope in ("Movies", "CNN", "BBC", "Sports PPV", "Fight Night"):
        assert out_of_scope not in discord_text


async def test_without_include_patterns_the_digest_is_unchanged(receiver, test_session):
    dispatch, state = receiver
    dispatch.add_method("webhook", {"webhook_url": HOOK_A})
    _included_settings(test_session, send_to_webhook=True, exclude_groups=["PPV"])
    _seed_mixed_changes(test_session)

    await _run()

    [body] = _bodies(state)
    assert sorted(c["group_name"] for c in body["metadata"]["changes"]) == ["Movies", "News", "Sports HD"]


async def test_threshold_counts_changes_after_include_scoping(receiver, test_session):
    dispatch, state = receiver
    dispatch.add_method("webhook", {"webhook_url": HOOK_A})
    _included_settings(
        test_session, send_to_webhook=True, min_changes_threshold=2, include_groups=["^Sports HD$"],
    )
    _seed_mixed_changes(test_session)

    result = await _run()

    assert state["received"] == []
    assert result.success is True
    assert "only 1 changes" in result.message


# --- settings API --------------------------------------------------------------

async def test_settings_route_round_trips_include_patterns(async_client):
    body = {"include_group_patterns": [r"^Sports\b"], "include_stream_patterns": [r"ESPN\+", "(?!PPV)UFC"]}
    with patch("routers.m3u_digest.journal"):
        put = await async_client.put("/api/m3u/digest/settings", json=body)
    assert put.status_code == 200
    assert put.json()["include_group_patterns"] == [r"^Sports\b"]
    assert put.json()["include_stream_patterns"] == [r"ESPN\+", "(?!PPV)UFC"]

    got = (await async_client.get("/api/m3u/digest/settings")).json()
    assert got["include_group_patterns"] == [r"^Sports\b"]
    assert got["include_stream_patterns"] == [r"ESPN\+", "(?!PPV)UFC"]

    # Omitting the fields leaves them alone; an empty list clears them.
    with patch("routers.m3u_digest.journal"):
        untouched = await async_client.put("/api/m3u/digest/settings", json={"enabled": True})
        cleared = await async_client.put("/api/m3u/digest/settings", json={"include_group_patterns": []})
    assert untouched.json()["include_group_patterns"] == [r"^Sports\b"]
    assert cleared.json()["include_group_patterns"] == []
    assert cleared.json()["include_stream_patterns"] == [r"ESPN\+", "(?!PPV)UFC"]


@pytest.mark.parametrize("field", ["include_group_patterns", "include_stream_patterns"])
@pytest.mark.parametrize("pattern", ["[unclosed", "a" * 501], ids=["invalid", "oversize"])
async def test_settings_route_rejects_an_unsafe_include_pattern(async_client, field, pattern):
    with patch("routers.m3u_digest.journal"):
        bad = await async_client.put("/api/m3u/digest/settings", json={field: ["ok", pattern]})
    assert bad.status_code == 400
    assert "include regex" in bad.json()["detail"]
    got = (await async_client.get("/api/m3u/digest/settings")).json()
    assert got[field] == []


# --- migration -------------------------------------------------------------------

def test_migration_adds_empty_include_patterns_to_existing_settings(tmp_path):
    url = f"sqlite:///{tmp_path / 'digest.db'}"
    config = Config(str(Path(database.ALEMBIC_INI_PATH)))
    config.set_main_option("sqlalchemy.url", url)
    previous = ScriptDirectory.from_config(config).get_revision(MIGRATION).down_revision
    command.upgrade(config, previous)
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO m3u_digest_settings (enabled, frequency, include_group_changes, "
            "include_stream_changes, show_detailed_list, min_changes_threshold, send_to_discord, "
            "exclude_group_patterns, created_at, updated_at) "
            "VALUES (1, 'daily', 1, 1, 1, 1, 0, '[\"PPV\"]', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ))

    command.upgrade(config, MIGRATION)
    with engine.connect() as connection:
        row = connection.execute(text(
            "SELECT include_group_patterns, include_stream_patterns, exclude_group_patterns "
            "FROM m3u_digest_settings"
        )).one()
    assert tuple(row) == (None, None, '["PPV"]')

    command.upgrade(config, "head")
    assert database._schema_matches_head(engine) is True
    command.downgrade(config, previous)
    columns = {c["name"] for c in inspect(engine).get_columns("m3u_digest_settings")}
    assert not {"include_group_patterns", "include_stream_patterns"} & columns
    assert "exclude_group_patterns" in columns
    command.upgrade(config, MIGRATION)
    command.upgrade(config, MIGRATION)  # idempotent re-run is a no-op
    engine.dispose()
