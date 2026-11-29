"""
Discord alert bodies render provider-controlled text as inert text.

Bead enhancedchannelmanager-0ig8j. Alert titles, messages and metadata carry
third-party values: M3U account and EPG source names, stream and group names
inside event_sync warnings, upstream error text. Every alert message is built
once as plain text and fanned out to the in-app notification, email,
Telegram, ntfy and Discord, so the Discord renderers (``DiscordWebhookMethod``
and the shared-webhook branch of ``_dispatch_to_alert_channels``) escape those
values while ECM's own markdown (bold labels) still renders. Other destinations
get the text unescaped.

Each source test drives the real message builder, then the real Discord
renderer with the HTTP session mocked, and asserts on the JSON ECM posts.
"""
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import sessionmaker

import discord_markdown
from alert_methods import AlertMessage
from alert_methods_discord import DiscordWebhookMethod
from discord_markdown import escape_markdown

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
CONTENT_LIMIT = 2000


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


def _shared_settings(discord=True, telegram=False):
    settings = MagicMock()
    settings.is_discord_configured.return_value = discord
    settings.is_telegram_configured.return_value = telegram
    settings.is_smtp_configured.return_value = False
    settings.discord_webhook_url = FAKE_WEBHOOK
    settings.telegram_bot_token = "t"
    settings.telegram_chat_id = "c"
    return settings


async def _send_via_shared_webhook(**notification_kwargs):
    """Render a notification through the shared-webhook branch; return content."""
    from services.notification_service import _dispatch_to_alert_channels

    session = _mock_session()
    with patch("services.notification_service.get_settings", return_value=_shared_settings()), \
         patch("services.notification_service.get_session", side_effect=RuntimeError("no db")), \
         patch("aiohttp.ClientSession", return_value=session):
        results = await _dispatch_to_alert_channels(
            title=notification_kwargs.get("title"),
            message=notification_kwargs["message"],
            notification_type=notification_kwargs.get("notification_type", "info"),
            source=notification_kwargs.get("source"),
            metadata=notification_kwargs.get("metadata"),
        )
    assert results["discord"] is True
    payload = session.post.call_args.kwargs["json"]
    assert payload["allowed_mentions"] == {"parse": []}
    return payload["content"]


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
        start = time.perf_counter()
        fitted = discord_markdown.escape_to_fit("*" * 5_000_000, limit, multiline=multiline)
        elapsed = time.perf_counter() - start

        assert len(fitted) <= limit
        assert fitted.endswith("\\*\u2026")
        # No scan sees more than the 4 x limit cut, never the 5 MB value.
        assert max(scanned) <= 4 * limit
        assert elapsed < 1.0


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


class TestSharedWebhookRendering:
    async def test_content_escapes_values_and_keeps_ecm_bold_labels(self):
        content = await _send_via_shared_webhook(
            title=f"Task Failed: {PAYLOAD}",
            message=f"Upstream said {PAYLOAD}\n{LINE_PAYLOAD}",
            notification_type="error",
            source="task",
            metadata={"task_name": PAYLOAD, "duration_seconds": 1.25},
        )

        assert content == (
            f"**❌ Task Failed: {PAYLOAD_ESC}**\n\n"
            f"Upstream said {PAYLOAD_ESC}\n{LINE_PAYLOAD_ESC}\n\n"
            f"**Task:** {PAYLOAD_ESC}\n"
            "**Duration:** 1.2s"
        )

    async def test_oversized_content_fits_the_message_limit(self):
        content = await _send_via_shared_webhook(
            title="*" * 1000, message="*" * 5000, metadata={"task_name": "x"},
        )
        assert len(content) <= CONTENT_LIMIT
        assert content.startswith("**ℹ️ \\*")
        assert content.endswith("**Task:** x")

    async def test_telegram_and_generic_methods_get_unescaped_text(self):
        from services.notification_service import _dispatch_to_alert_channels

        session = _mock_session(status=200)
        send_generic = AsyncMock(return_value={})
        settings = _shared_settings(discord=False, telegram=True)
        rows = [SimpleNamespace(method_type="ntfy")]
        db = MagicMock()
        db.query.return_value.filter.return_value.all.return_value = rows
        with patch("services.notification_service.get_settings", return_value=settings), \
             patch("services.notification_service.get_session", return_value=db), \
             patch("aiohttp.ClientSession", return_value=session), \
             patch("alert_methods.send_alert", send_generic):
            await _dispatch_to_alert_channels(
                title="T", message=PAYLOAD, notification_type="info",
                source="task", metadata=None,
            )

        telegram_text = session.post.call_args.kwargs["json"]["text"]
        assert "\\*" not in telegram_text
        assert "**bold**" in telegram_text
        assert send_generic.call_args.kwargs["message"] == PAYLOAD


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
        assert embed["description"] == (
            f"Failed to trigger EPG refresh for source \\(ID: 3\\): {PAYLOAD_ESC}"
        )
        assert {f["name"]: f["value"] for f in embed["fields"]}["Error"] == PAYLOAD_ESC


class TestTaskAlertSource:
    async def test_task_failure_notification_escapes_upstream_error(self):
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
        content = await _send_via_shared_webhook(**kwargs)
        assert content.startswith(f"**❌ Task Failed: Sync {PAYLOAD_ESC}**\n\nUpstream: {PAYLOAD_ESC}")
        assert f"**Task:** Sync {PAYLOAD_ESC}" in content
        _assert_no_raw(content)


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
    async def test_event_sync_warning_escapes_provider_text(self):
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

        content = await _send_via_shared_webhook(**captured.call_args.kwargs)
        assert content == (
            "**⚠️ Event Sync: Pre\\-flight failed \\(rule skipped\\)**\n\n"
            f"event\\_sync rule 'R' skipped: group {PAYLOAD_ESC} is off\n{LINE_PAYLOAD_ESC}"
        )
        _assert_no_raw(content)
