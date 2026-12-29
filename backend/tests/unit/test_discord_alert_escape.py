"""
Discord alert bodies render provider-controlled text as inert text.

Bead enhancedchannelmanager-0ig8j. Alert titles, messages and metadata carry
third-party values: M3U account and EPG source names, stream and group names
inside event_sync warnings, upstream error text. Every alert message is built
once as plain text and fanned out to the in-app notification, email,
Telegram, ntfy and Discord, so the Discord renderer (``DiscordWebhookMethod``)
escapes those values. Other destinations get the text unescaped.

Since GH #1026 there is no shared-webhook branch: every Discord destination,
including the migrated shared webhook, is an alert-method row reached through
``_dispatch_to_alert_channels`` and the alert manager. The tests that used to
render through the shared-webhook branch now go through that real dispatcher
(``tests/_alert_dispatch_harness.py``), so the escaping guarantee is checked
on the path every alert takes.

Each source test drives the real message builder, then the real Discord
renderer with the HTTP session mocked, and asserts on the JSON ECM posts.
"""
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import sessionmaker

# Imported now, with the real database.get_session: tests here patch
# database.get_session and then construct ChannelPipelineTask, whose
# ``from task_engine import ...`` would otherwise import task_engine for the
# first time under that patch and keep the stand-in as its get_session for
# the rest of the session (bead wf6dq.17).
import task_engine  # noqa: F401
import discord_markdown
from alert_methods import AlertMessage
from alert_methods_discord import DiscordWebhookMethod
from discord_markdown import escape_markdown
from models import Notification
from tests._alert_dispatch_harness import alert_dispatch  # noqa: F401 -- fixture

FAKE_WEBHOOK = "https://discord.com/api/webhooks/" + "0000/" + "x" * 12
ZWSP = "\u200b"

# One provider value carrying every inline construct Discord would render.
PAYLOAD = "**bold** [x](http://evil) `code` @everyone http://evil.example"
PAYLOAD_ESC = (
    "\\*\\*bold\\*\\* \\[x\\]\\(http\\://evil\\) \\`code\\` "
    f"@{ZWSP}everyone http\\://evil.example"
)
RAW_FRAGMENTS = ["**bold**", "[x](http://evil)", "`code`", "@everyone", "http://evil.example"]

# Line-start constructs only bite at the start of a line.
LINE_PAYLOAD = "> quote\n# heading"
LINE_PAYLOAD_ESC = "\\> quote\n\\# heading"

DESCRIPTION_LIMIT = 4096
TITLE_LIMIT = 256
FIELD_VALUE_LIMIT = 1024
EMBED_TOTAL_LIMIT = 6000

# The finding-1 payload from the #1027 review: Discord markdown, an HTML tag
# (Telegram's parse mode), a link and a mass mention in one value.
MIXED = "**bold** <i> [x](http://e) @everyone"
MIXED_DISCORD_ESC = escape_markdown(MIXED)


def _mock_session(status=204):
    response = AsyncMock()
    response.status = status
    response.text = AsyncMock(return_value="")
    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=response)
    ctx.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.post.return_value = ctx
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    return session


def _assert_no_raw(text):
    for raw in RAW_FRAGMENTS:
        assert raw not in text, f"raw provider markdown {raw!r} reached Discord"


async def _send_via_method(**alert_kwargs):
    """Render an alert through the real DiscordWebhookMethod; return the embed."""
    message = AlertMessage(
        title=alert_kwargs["title"],
        message=alert_kwargs["message"],
        notification_type=alert_kwargs.get("notification_type", "info"),
        source=alert_kwargs.get("source"),
        metadata=alert_kwargs.get("metadata"),
    )
    method = DiscordWebhookMethod(1, "ops", {"webhook_url": FAKE_WEBHOOK})
    session = _mock_session()
    with patch("alert_methods_discord.aiohttp.ClientSession", return_value=session):
        assert await method.send(message) is True
    payload = session.post.call_args.kwargs["json"]
    assert payload["allowed_mentions"] == {"parse": []}
    return payload["embeds"][0]


async def _send_via_dispatcher(alert_dispatch, **notification_kwargs):
    """Send a notification through the real dispatcher to one Discord row; return the embed.

    ``_dispatch_to_alert_channels`` -> alert manager -> ``DiscordWebhookMethod``
    with only ``aiohttp`` recorded. One alert in the digest window is posted
    on its own, so the embed is that alert's rendering.
    """
    alert_dispatch.add_discord(FAKE_WEBHOOK)
    results = await alert_dispatch.dispatch(**notification_kwargs)
    assert results["discord"] is True
    payloads = alert_dispatch.outbox.payloads_to(FAKE_WEBHOOK)
    assert len(payloads) == 1
    assert payloads[0]["allowed_mentions"] == {"parse": []}
    return payloads[0]["embeds"][0]


def _fields(embed):
    return {f["name"]: f["value"] for f in embed.get("fields", [])}


# ---------------------------------------------------------------------------
# Helpers in discord_markdown
# ---------------------------------------------------------------------------


def test_payload_constant_matches_the_shipped_escaper():
    assert escape_markdown(PAYLOAD) == PAYLOAD_ESC


class TestEscapeMarkdownLines:
    def test_each_line_is_escaped_and_line_breaks_are_kept(self):
        assert discord_markdown.escape_markdown_lines(f"{PAYLOAD}\n{LINE_PAYLOAD}") == (
            f"{PAYLOAD_ESC}\n{LINE_PAYLOAD_ESC}"
        )

    def test_unicode_line_separators_become_newlines(self):
        assert discord_markdown.escape_markdown_lines("a\u2028# b\r\nc") == "a\n\\# b\nc"


class TestEscapeToFit:
    def test_short_value_is_escaped_whole(self):
        assert discord_markdown.escape_to_fit(PAYLOAD, 1000) == PAYLOAD_ESC

    def test_long_value_fits_the_limit_without_splitting_an_escape(self):
        fitted = discord_markdown.escape_to_fit("*" * 300, 101)
        assert len(fitted) <= 101
        assert fitted.endswith("\u2026")
        # Every "*" keeps its backslash: the text before the ellipsis is whole
        # "\*" pairs, never a dangling backslash.
        body = fitted[:-1]
        assert body == "\\*" * (len(body) // 2)
        # The search keeps as much as fits: 50 pairs is 100 chars plus "…".
        assert len(body) == 100

    def test_multiline_mode_keeps_line_breaks(self):
        fitted = discord_markdown.escape_to_fit("# a\n# b", 100, multiline=True)
        assert fitted == "\\# a\n\\# b"

    def test_long_value_result_matches_the_largest_fitting_cut(self):
        # 50,000 "*" into 1000 chars: 499 escaped pairs plus the ellipsis.
        assert discord_markdown.escape_to_fit("*" * 50_000, 1000) == "\\*" * 499 + "\u2026"

    @pytest.mark.parametrize("multiline", [False, True])
    def test_huge_value_is_cut_before_the_regex_scans(self, multiline, monkeypatch):
        limit = 4096
        scanned = []
        real = discord_markdown._MARKDOWN_SPECIAL_RE

        class Spy:
            def sub(self, repl, text):
                scanned.append(len(text))
                return real.sub(repl, text)

        monkeypatch.setattr(discord_markdown, "_MARKDOWN_SPECIAL_RE", Spy())
        fitted = discord_markdown.escape_to_fit("*" * 5_000_000, limit, multiline=multiline)

        assert len(fitted) <= limit
        assert fitted.endswith("\\*\u2026")
        # No scan sees more than the 4 x limit cut, never the 5 MB value.
        # Bead eskiw: this count is the guard; the 1 s wall-clock bound that
        # sat beside it measured the runner and is gone.
        assert max(scanned) <= 4 * limit


# ---------------------------------------------------------------------------
# Discord renderers
# ---------------------------------------------------------------------------


class TestDiscordWebhookMethodRendering:
    async def test_title_description_and_field_values_are_escaped(self):
        embed = await _send_via_method(
            title=f"M3U Refresh: {PAYLOAD}",
            message=f"Account '{PAYLOAD}' refreshed",
            notification_type="success",
            source="M3U Refresh",
            metadata={"account_name": PAYLOAD, "account_id": 7},
        )

        assert embed["title"] == f"✅ M3U Refresh: {PAYLOAD_ESC}"
        assert embed["description"] == f"Account '{PAYLOAD_ESC}' refreshed"
        fields = {f["name"]: f["value"] for f in embed["fields"]}
        assert fields == {"Account Name": PAYLOAD_ESC, "Account Id": "7"}
        assert embed["footer"] == {"text": "Source: M3U Refresh"}
        _assert_no_raw(embed["title"] + embed["description"] + fields["Account Name"])

    async def test_field_names_from_metadata_keys_are_escaped(self):
        # POST /api/notifications lets an authenticated caller pick the keys.
        embed = await _send_via_method(
            title="T", message="m",
            metadata={"**x**": "v", "[a](http://evil)": "w", "n" * 400: "z"},
        )
        names = [f["name"] for f in embed["fields"]]
        assert names[0] == "\\*\\*X\\*\\*"
        assert names[1] == "\\[A\\]\\(Http\\://Evil\\)"
        assert len(names[2]) <= 256
        assert names[2].endswith("…")
        _assert_no_raw("".join(names))
        assert "[A](Http://Evil)" not in "".join(names)

    async def test_description_keeps_line_breaks_and_escapes_line_starts(self):
        embed = await _send_via_method(title="T", message=LINE_PAYLOAD)
        assert embed["description"] == LINE_PAYLOAD_ESC

    async def test_oversized_embed_fits_discord_limits(self):
        embed = await _send_via_method(
            title="*" * 1000,
            message="*" * 10000,
            metadata={f"key_{i}": "_" * 3000 for i in range(30)},
        )

        assert len(embed["title"]) <= TITLE_LIMIT
        assert len(embed["description"]) <= DESCRIPTION_LIMIT
        assert len(embed["fields"]) <= 25
        assert all(len(f["value"]) <= FIELD_VALUE_LIMIT for f in embed["fields"])
        total = (
            len(embed["title"]) + len(embed["description"])
            + sum(len(f["name"]) + len(f["value"]) for f in embed["fields"])
            + len(embed.get("footer", {}).get("text", ""))
        )
        assert total <= EMBED_TOTAL_LIMIT
        # Truncation never leaves a dangling backslash before the ellipsis.
        assert embed["description"].endswith("\\*\u2026")

    async def test_digest_of_hostile_alerts_is_escaped_per_line(self):
        method = DiscordWebhookMethod(1, "ops", {"webhook_url": FAKE_WEBHOOK})
        session = _mock_session()
        messages = [
            AlertMessage(title=f"EPG Refresh: {PAYLOAD}", message="done", notification_type="success"),
            AlertMessage(title="M3U Refresh", message=LINE_PAYLOAD, notification_type="error"),
        ]
        with patch("alert_methods_discord.aiohttp.ClientSession", return_value=session):
            assert await method.send_digest(messages) is True

        embed = session.post.call_args.kwargs["json"]["embeds"][0]
        assert embed["description"] == (
            f"✅ EPG Refresh: {PAYLOAD_ESC}: done\n"
            "❌ M3U Refresh: \\> quote\n"
            "\\# heading"
        )
        # The emoji prefix is ECM's; the title text after it is escaped whole.
        assert embed["title"] == "❌ ECM Digest \\(1 succeeded, 1 failed\\)"


class TestDispatcherRendering:
    """The real dispatcher path every alert takes since GH #1026.

    These replace the shared-webhook-branch tests: the branch is gone, and
    what the migrated shared webhook now posts is a ``DiscordWebhookMethod``
    embed reached through ``_dispatch_to_alert_channels``.
    """

    async def test_title_description_and_metadata_are_escaped(self, alert_dispatch):
        embed = await _send_via_dispatcher(
            alert_dispatch,
            title=f"Task Failed: {PAYLOAD}",
            message=f"Upstream said {PAYLOAD}\n{LINE_PAYLOAD}",
            notification_type="error",
            source="task",
            metadata={"task_name": PAYLOAD, "duration_seconds": 1.25},
        )

        assert embed["title"] == f"❌ Task Failed: {PAYLOAD_ESC}"
        assert embed["description"] == f"Upstream said {PAYLOAD_ESC}\n{LINE_PAYLOAD_ESC}"
        assert _fields(embed) == {"Task Name": PAYLOAD_ESC, "Duration Seconds": "1.25"}
        _assert_no_raw(embed["title"] + embed["description"] + "".join(_fields(embed).values()))

    async def test_oversized_alert_fits_discord_embed_limits(self, alert_dispatch):
        embed = await _send_via_dispatcher(
            alert_dispatch,
            title="*" * 1000, message="*" * 10000, metadata={"task_name": "x"},
        )
        assert len(embed["title"]) <= TITLE_LIMIT
        assert embed["title"].startswith("ℹ️ \\*")
        assert len(embed["description"]) <= DESCRIPTION_LIMIT
        assert embed["description"].endswith("\\*\u2026")
        assert _fields(embed) == {"Task Name": "x"}

    async def test_mixed_markup_payload_is_inert_on_discord_and_telegram(self, alert_dispatch):
        """Review finding 1 (#1027): ``create_notification_internal`` -> real
        dispatcher -> both destination classes. Discord escapes markdown and
        blocks the ping; Telegram HTML-escapes the tag; neither posts the raw
        value."""
        alert_dispatch.add_discord(FAKE_WEBHOOK)
        alert_dispatch.add_telegram()

        await alert_dispatch.notify(
            notification_type="error",
            title=f"Probe failed: {MIXED}",
            message=f"Stream {MIXED} is down",
            source="stream_prober",
            metadata={"stream_name": MIXED},
            alert_category="probe_failures",
        )

        [discord] = alert_dispatch.outbox.payloads_to(FAKE_WEBHOOK)
        assert discord["allowed_mentions"] == {"parse": []}
        embed = discord["embeds"][0]
        assert embed["title"] == f"❌ Probe failed: {MIXED_DISCORD_ESC}"
        assert embed["description"] == f"Stream {MIXED_DISCORD_ESC} is down"
        assert _fields(embed) == {"Stream Name": MIXED_DISCORD_ESC}
        rendered = embed["title"] + embed["description"] + "".join(_fields(embed).values())
        for raw in ("**bold**", "[x](http://e)", "@everyone"):
            assert raw not in rendered

        [telegram] = alert_dispatch.outbox.telegram_payloads()
        assert telegram["parse_mode"] == "HTML"
        assert "<i>" not in telegram["text"].rsplit("\n", 1)[0]
        assert "&lt;i&gt;" in telegram["text"]

    async def test_telegram_and_the_stored_notification_get_unescaped_text(self, alert_dispatch, test_session):
        alert_dispatch.add_telegram()

        await alert_dispatch.notify(
            title="T", message=PAYLOAD, notification_type="info", source="task",
        )

        [telegram] = alert_dispatch.outbox.telegram_payloads()
        assert "\\*" not in telegram["text"]
        assert "**bold**" in telegram["text"]
        stored = test_session.query(Notification).one()
        assert stored.message == PAYLOAD


# ---------------------------------------------------------------------------
# Alert sources: real builder -> real Discord renderer
# ---------------------------------------------------------------------------


class TestM3UAlertSource:
    async def test_refresh_timeout_alert_escapes_account_name(self):
        import routers.m3u as m3u

        captured = AsyncMock()
        with patch.object(m3u, "get_client", return_value=MagicMock()), \
             patch.object(m3u, "M3U_REFRESH_MAX_WAIT_SECONDS", 0), \
             patch.object(m3u, "send_alert", captured):
            await m3u._poll_m3u_refresh_completion(7, PAYLOAD, None)

        embed = await _send_via_method(**captured.call_args.kwargs)
        assert embed["title"] == f"⚠️ M3U Refresh: {PAYLOAD_ESC}"
        assert embed["description"].startswith(f"M3U refresh for '{PAYLOAD_ESC}' timed out after ")
        assert {f["name"]: f["value"] for f in embed["fields"]}["Account Name"] == PAYLOAD_ESC
        _assert_no_raw(embed["title"] + embed["description"])


class TestEPGAlertSource:
    async def test_refresh_timeout_alert_escapes_source_name(self):
        import routers.epg as epg

        captured = AsyncMock()
        with patch.object(epg, "get_client", return_value=MagicMock()), \
             patch.object(epg, "EPG_REFRESH_MAX_WAIT_SECONDS", 0), \
             patch.object(epg, "send_alert", captured):
            await epg._poll_epg_refresh_completion(3, PAYLOAD, None)

        embed = await _send_via_method(**captured.call_args.kwargs)
        assert embed["title"] == f"⚠️ EPG Refresh: {PAYLOAD_ESC}"
        assert embed["description"].startswith(f"EPG refresh for '{PAYLOAD_ESC}' timed out after ")
        _assert_no_raw(embed["title"] + embed["description"])

    async def test_trigger_failure_alert_escapes_upstream_error_snippet(self):
        import routers.epg as epg

        client = MagicMock()
        client.get_epg_source = AsyncMock(side_effect=RuntimeError(PAYLOAD))
        captured = AsyncMock()
        with patch.object(epg, "get_client", return_value=client), \
             patch.object(epg, "send_alert", captured):
            with pytest.raises(HTTPException):
                await epg.refresh_epg_source(3)

        embed = await _send_via_method(**captured.call_args.kwargs)
        assert embed["title"] == "❌ EPG Refresh Failed"
        # f88y3.14: the alert is stored and sent on, so it carries the safe
        # mapping, not the upstream snippet at all; what remains is escaped.
        stored = "RuntimeError \\(see the server log for details\\)"
        # The lookup itself failed, so the alert says so in words instead of
        # naming the source's ID (enhancedchannelmanager-78qyx).
        assert embed["description"] == (
            "Failed to trigger an EPG refresh; ECM could not read the source's "
            f"name from Dispatcharr: {stored}"
        )
        error_field = {f["name"]: f["value"] for f in embed["fields"]}["Error"]
        assert error_field == stored
        _assert_no_raw(embed["description"] + error_field)


class TestTaskAlertSource:
    async def test_task_failure_notification_escapes_upstream_error(self, alert_dispatch):
        from task_engine import TaskEngine, _error_task_completion_message
        from task_scheduler import TaskResult

        result = TaskResult(
            success=False, message="failed", error=f"Upstream: {PAYLOAD}",
            started_at=datetime(2026, 1, 1), completed_at=datetime(2026, 1, 1, 0, 0, 2),
        )
        captured = AsyncMock(return_value={})
        with patch("task_engine.get_session", side_effect=RuntimeError("no db")), \
             patch("services.notification_service.create_notification_internal", captured):
            await TaskEngine()._notify_task_result(
                task_name=f"Sync {PAYLOAD}",
                task_id="m3u_refresh",
                notification_type="error",
                title=f"Task Failed: Sync {PAYLOAD}",
                message=_error_task_completion_message("m3u_refresh", result),
                result=result,
            )

        kwargs = captured.call_args.kwargs
        embed = await _send_via_dispatcher(alert_dispatch, **kwargs)
        assert embed["title"] == f"❌ Task Failed: Sync {PAYLOAD_ESC}"
        assert embed["description"].startswith(f"Upstream: {PAYLOAD_ESC}")
        assert _fields(embed)["Task Name"] == f"Sync {PAYLOAD_ESC}"
        _assert_no_raw(embed["title"] + embed["description"] + "".join(_fields(embed).values()))


class TestProbeAlertSource:
    @pytest.fixture
    def prober(self, test_engine, monkeypatch, tmp_path):
        from stream_prober import StreamProber

        monkeypatch.setattr("stream_prober.get_session", sessionmaker(bind=test_engine))
        monkeypatch.setattr("stream_prober.PROBE_HISTORY_FILE", tmp_path / "probe_history.json")
        return StreamProber(MagicMock())

    async def test_probe_completion_alert_escapes_failure_reason(self, prober):
        prober._probe_progress_total = 1
        prober._probe_progress_failed_count = 1
        prober._probe_failed_streams = [{"id": 1, "name": PAYLOAD, "error": PAYLOAD}]
        prober._probe_notification_id = 1
        prober._notification_update_callback = AsyncMock()
        captured = AsyncMock()
        with patch("alert_methods.send_alert", captured):
            await prober._finalize_probe_notification(send_alerts=True)

        embed = await _send_via_method(**captured.call_args.kwargs)
        assert embed["title"] == "⚠️ Stream Probe"
        assert embed["description"].endswith(f"most common failure: {PAYLOAD_ESC} \\(1\\)")
        _assert_no_raw(embed["description"])


class TestPipelineAlertSource:
    async def test_event_sync_warning_escapes_provider_text(self, alert_dispatch):
        from tasks.channel_pipeline import ChannelPipelineTask

        warning_text = f"event_sync rule 'R' skipped: group {PAYLOAD} is off\n{LINE_PAYLOAD}"
        execution = MagicMock()
        execution.get_warnings.return_value = [
            {"type": "event_sync_preflight_failed", "message": warning_text},
        ]
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = execution
        captured = AsyncMock(return_value={})
        with patch("database.get_session", return_value=db), \
             patch("services.notification_service.create_notification_internal", captured):
            await ChannelPipelineTask()._notify_event_sync_warnings({"execution_id": 5})

        embed = await _send_via_dispatcher(alert_dispatch, **captured.call_args.kwargs)
        assert embed["title"] == "⚠️ Event Sync: Pre\\-flight failed \\(rule skipped\\)"
        assert embed["description"] == (
            f"event\\_sync rule 'R' skipped: group {PAYLOAD_ESC} is off\n{LINE_PAYLOAD_ESC}"
        )
        _assert_no_raw(embed["title"] + embed["description"])
