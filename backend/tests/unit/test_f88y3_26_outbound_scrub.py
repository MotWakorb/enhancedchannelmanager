"""Provider-supplied text is scrubbed on every outbound notification channel.

enhancedchannelmanager-f88y3.26. M3U group and stream names, account names and
upstream error text come from the provider and can carry a credential-bearing
URL. The M3U digest (email HTML, email plain text, Discord) rendered them with
no scrubbing, and an alert's title, message and metadata reached Discord,
Telegram, ntfy, SMTP and the generic webhook unscrubbed (only the webhook's
metadata was scrubbed). Every channel now runs the shared
``log_utils.redact_stored_credentials``. No secret is registered here, so a
pass proves the structural rules caught it.
"""
from datetime import datetime

import pytest

import log_utils
from alert_methods import AlertMessage

USER = "digUserK4"
PW = "digPassW8q"
SENTINEL = "***REDACTED***"

LEAKY = {
    "userinfo": f"Sports http://{USER}:{PW}@prov.example:8080/",
    "schemeless": f"Sports {USER}:{PW}@prov.example.com",
    "xc-path": f"Sports http://prov.example/live/{USER}/{PW}/",
    "encoded": f"Sports http%3A%2F%2F{USER}%3A{PW}%40prov.example%2F",
}


@pytest.fixture(autouse=True)
def _no_registered_secrets():
    log_utils._reset_sensitive_values_for_tests()
    yield
    log_utils._reset_sensitive_values_for_tests()


def _assert_clean(text):
    assert USER not in text, text
    assert PW not in text, text


# ---------------------------------------------------------------------------
# M3U digest template (email HTML, email plain text, Discord)
# ---------------------------------------------------------------------------

def _change(change_type, group_name, stream_names=None, count=3):
    from models import M3UChangeLog

    change = M3UChangeLog(
        m3u_account_id=7,
        change_type=change_type,
        group_name=group_name,
        count=count,
        enabled=False,
    )
    if stream_names is not None:
        change.set_stream_names(stream_names)
    return change


def _renders(changes):
    from m3u_digest_template import M3UDigestTemplate

    template = M3UDigestTemplate()
    since = datetime(2026, 1, 2, 3, 4, 5)
    return {
        "html": template.render_html(changes, since, show_detailed_list=True),
        "plain": template.render_plain(changes, since, show_detailed_list=True),
        "discord": "".join(template.render_discord(changes, since, show_detailed_list=True)),
    }


@pytest.mark.parametrize("name", LEAKY.values(), ids=LEAKY.keys())
def test_digest_group_name_is_scrubbed_in_every_format(name):
    for fmt, text in _renders([_change("group_added", name)]).items():
        _assert_clean(text)


@pytest.mark.parametrize("name", LEAKY.values(), ids=LEAKY.keys())
def test_digest_stream_names_are_scrubbed_in_every_format(name):
    changes = [_change("streams_added", "Sports", stream_names=["ESPN", name])]
    for fmt, text in _renders(changes).items():
        _assert_clean(text)


def test_digest_keeps_ordinary_names():
    changes = [
        _change("group_added", "US: Sports (HD)"),
        _change("streams_added", "News", stream_names=["CNN HD", "Fox News 10:30@venue"]),
    ]
    renders = _renders(changes)
    assert "US: Sports (HD)" in renders["plain"]
    assert "Fox News 10:30@venue" in renders["html"]


def test_digest_scrubs_before_truncating_for_discord():
    # A long name is cut to 100 characters for Discord; the credential must be
    # gone before the cut, or a partial secret could survive it.
    name = "x" * 60 + f" http://{USER}:{PW}@prov.example/"
    text = _renders([_change("group_added", name)])["discord"]
    _assert_clean(text)
    assert PW[:4] not in text


# ---------------------------------------------------------------------------
# Alert messages (Discord, Telegram, ntfy, SMTP, webhook)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("leak", LEAKY.values(), ids=LEAKY.keys())
def test_alert_message_scrubs_title_message_source_and_metadata(leak):
    metadata = {
        "account_name": leak,
        "nested": {"detail": [leak, 5]},
        "failed_count": 3,
        "ok": True,
    }
    message = AlertMessage(
        title=f"M3U Refresh: {leak}",
        message=f"Refresh failed: {leak}",
        notification_type="error",
        source=leak,
        metadata=metadata,
    )
    _assert_clean(message.title)
    _assert_clean(message.message)
    _assert_clean(message.source)
    _assert_clean(repr(message.metadata))
    assert message.metadata["failed_count"] == 3
    assert message.metadata["ok"] is True
    assert message.metadata["nested"]["detail"][1] == 5
    # The caller's own dict is not rewritten in place.
    assert metadata["account_name"] == leak


def test_alert_message_keeps_ordinary_text():
    message = AlertMessage(
        title="EPG Refresh: Schedules Direct",
        message="Refreshed 42 channels at 10:30 from https://epg.example.com/guide.xml",
        metadata={"source_name": "Schedules Direct", "count": 4},
    )
    assert message.title == "EPG Refresh: Schedules Direct"
    assert message.message == "Refreshed 42 channels at 10:30 from https://epg.example.com/guide.xml"
    assert message.metadata == {"source_name": "Schedules Direct", "count": 4}


def test_alert_message_without_metadata_still_works():
    message = AlertMessage(title=None, message=None)
    assert message.title is None and message.message is None
    assert message.metadata == {}


def _leaky_message():
    leak = LEAKY["userinfo"]
    return AlertMessage(
        title=f"M3U Refresh: {leak}",
        message=f"failed: {leak}",
        notification_type="error",
        source="M3U Refresh",
        metadata={"account_name": leak},
        alert_category="m3u_refresh",
    )


def test_webhook_payload_title_and_message_are_scrubbed():
    from alert_methods_webhook import build_payload

    payload = build_payload(_leaky_message(), version="test")
    _assert_clean(repr(payload))


def test_discord_embed_is_scrubbed():
    from alert_methods_discord import DiscordWebhookMethod as DiscordMethod

    method = DiscordMethod(1, "d", {"webhook_url": "https://discord.com/api/webhooks/1/x"})
    _assert_clean(repr(method._build_embed(_leaky_message())))


def test_telegram_text_is_scrubbed():
    from alert_methods_telegram import TelegramBotMethod as TelegramMethod

    method = TelegramMethod(1, "t", {"bot_token": "1:x", "chat_id": "1"})
    _assert_clean(method._format_html_message(_leaky_message()))


def test_smtp_bodies_are_scrubbed():
    from alert_methods_smtp import SMTPMethod

    method = SMTPMethod(1, "s", {"to_emails": ["ops@example.com"]})
    _assert_clean(method._build_html_message(_leaky_message()))
    _assert_clean(method._build_plain_message(_leaky_message()))


def test_digest_of_alerts_is_scrubbed():
    from alert_methods_discord import DiscordWebhookMethod as DiscordMethod

    method = DiscordMethod(1, "d", {"webhook_url": "https://discord.com/api/webhooks/1/x"})
    digest = method._build_digest([_leaky_message(), _leaky_message()])
    _assert_clean(digest.title)
    _assert_clean(digest.message)
