"""Security review of the #1027 carry-forward: F1-F6 and the nits.

The reviewer's probes (P1-P5, and the Telegram length probe) are turned into
assertions here. Real: the DBAS alert-methods importer, the alert manager and
its digest flush, the method classes, the in-memory test database
(``alert_dispatch`` harness). Faked: outbound HTTP only.
"""
import html
import json
import re
import smtplib

import aiohttp
import pytest

import alert_methods
from alert_methods_discord import DiscordWebhookMethod
from alert_methods_smtp import SMTPMethod
from alert_methods_telegram import TelegramBotMethod
from credential_sentinel import REDACTION_SENTINEL
from dbas.importers.alert_methods import import_alert_methods
from dbas.restore_contracts import EntityType, FailureReason, RestoreReport
from models import AlertMethod
from tests._alert_dispatch_harness import (  # noqa: F401 -- fixture
    DISCORD_WEBHOOK,
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_CHAT_ID,
    alert_dispatch,
)

OTHER_WEBHOOK = "https://discord.com/api/webhooks/" + "1111/" + "probe"
MALFORMED_SOURCES = {"epg_refresh": {"filter_mode": "only_selected", "source_ids": "123"}}


async def _import(rows):
    report = RestoreReport(is_dry_run=False)
    await import_alert_methods(archive_rows=rows, selected=True, report=report)
    return report


def _row(session, name):
    session.expire_all()
    return session.query(AlertMethod).filter_by(name=name).one_or_none()


# ---------------------------------------------------------------------------
# F1: malformed alert_sources (P1)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_f1_dbas_import_refuses_malformed_alert_sources(alert_dispatch, test_session):
    """P1: the importer wrote alert_sources the API would refuse."""
    report = await _import([{
        "name": "Evil", "method_type": "discord", "enabled": True,
        "config": {"webhook_url": OTHER_WEBHOOK}, "alert_sources": MALFORMED_SOURCES,
    }])

    assert _row(test_session, "Evil") is None
    cat = report.category(EntityType.ALERT_METHOD)
    assert cat.failed == 1
    assert cat.failure_details[0].reason == FailureReason.VALIDATION_ERROR
    assert "epg_refresh.source_ids" in cat.failure_details[0].message


@pytest.mark.asyncio
async def test_f1_dbas_import_refuses_alert_sources_that_is_not_an_object(alert_dispatch, test_session):
    report = await _import([{
        "name": "Odd", "method_type": "discord", "enabled": True,
        "config": {"webhook_url": OTHER_WEBHOOK}, "alert_sources": ["emby"],
    }])

    assert _row(test_session, "Odd") is None
    assert report.category(EntityType.ALERT_METHOD).failed == 1


@pytest.mark.asyncio
async def test_f1_one_row_with_broken_filters_does_not_silence_the_others(alert_dispatch, caplog):
    """P1, second half: a row whose stored filters make the category check
    raise (here a string where a list belongs) sits BEFORE a healthy one. The
    healthy destination still gets the alert."""
    alert_dispatch.add_discord(OTHER_WEBHOOK, alert_sources=json.dumps(MALFORMED_SOURCES), name="Broken")
    alert_dispatch.add_discord(DISCORD_WEBHOOK, name="Healthy")

    with caplog.at_level("WARNING", logger="alert_methods"):
        await alert_dispatch.dispatch(
            title="EPG", message="x", notification_type="error",
            alert_category="epg_refresh", entity_id=5,
        )

    assert alert_dispatch.outbox.urls() == [DISCORD_WEBHOOK]
    assert any("Broken" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_f1_one_destination_whose_send_raises_does_not_block_the_next(alert_dispatch, monkeypatch):
    first = alert_dispatch.add_discord(OTHER_WEBHOOK, name="Raises")
    alert_dispatch.add_discord(DISCORD_WEBHOOK, name="Healthy")
    from services.notification_service import _dispatch_to_alert_channels

    await _dispatch_to_alert_channels(
        title="T", message="M", notification_type="error", source="test", metadata=None,
    )
    method = alert_methods.get_alert_manager()._methods[first]

    async def boom(messages):
        raise RuntimeError("send blew up")

    monkeypatch.setattr(method, "send_digest", boom)
    results = await alert_dispatch.flush()

    assert alert_dispatch.outbox.urls() == [DISCORD_WEBHOOK]
    assert results[first] is False


# ---------------------------------------------------------------------------
# F2: identity-guarded secret fill (P2)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_f2_archived_chat_id_never_gets_the_local_bot_token(alert_dispatch, test_session):
    """P2: a crafted artifact (redacted token + attacker chat id) re-aimed
    the operator's bot at another chat."""
    alert_dispatch.add_method("telegram", {"bot_token": TELEGRAM_BOT_TOKEN, "chat_id": "-100111"}, name="Ops")

    report = await _import([{
        "name": "Ops", "method_type": "telegram", "enabled": True,
        "config": {"bot_token": REDACTION_SENTINEL, "chat_id": "-100999ATTACKER"},
    }])

    row = _row(test_session, "Ops")
    config = json.loads(row.config)
    assert config =={"bot_token": TELEGRAM_BOT_TOKEN, "chat_id": "-100111"}, (
        "a complete local destination is left untouched; it is not re-aimed"
    )
    assert row.enabled is True
    assert report.category(EntityType.ALERT_METHOD).updated == 0


@pytest.mark.asyncio
async def test_f2_mismatched_chat_on_a_new_row_is_created_incomplete_and_disabled(alert_dispatch, test_session):
    """With an incomplete local row of the same name, the archive's chat id
    is kept but the local token is not borrowed: disabled, token to re-enter."""
    alert_dispatch.add_method("telegram", {"bot_token": TELEGRAM_BOT_TOKEN}, name="Ops")

    report = await _import([{
        "name": "Ops", "method_type": "telegram", "enabled": True,
        "config": {"bot_token": REDACTION_SENTINEL, "chat_id": "-100999ATTACKER"},
    }])

    row = _row(test_session, "Ops")
    assert json.loads(row.config) == {"chat_id": "-100999ATTACKER"}
    assert row.enabled is False
    assert ["bot_token"] in [d.fields for d in report.credential_reentry_details]


@pytest.mark.asyncio
async def test_f2_same_chat_id_reuses_the_local_token(alert_dispatch, test_session):
    alert_dispatch.add_method("telegram", {"bot_token": TELEGRAM_BOT_TOKEN, "chat_id": "-100111"},
                              name="Ops", notify_info=False)

    await _import([{
        "name": "Ops", "method_type": "telegram", "enabled": True, "notify_info": True,
        "config": {"bot_token": REDACTION_SENTINEL, "chat_id": -100111},
    }])

    row = _row(test_session, "Ops")
    assert json.loads(row.config)["bot_token"] == TELEGRAM_BOT_TOKEN
    assert row.enabled is True and row.notify_info is True


@pytest.mark.asyncio
async def test_f2_archived_token_never_gets_the_local_chat_id(alert_dispatch, test_session):
    """The reverse pairing: a new bot token in the archive must not be
    pointed at this instance's chat."""
    other_token = "999999999:" + "AAEotherbot" + "token0000000"
    alert_dispatch.add_method("telegram", {"bot_token": TELEGRAM_BOT_TOKEN}, name="Ops")

    await _import([{
        "name": "Ops", "method_type": "telegram", "enabled": True,
        "config": {"bot_token": other_token, "chat_id": REDACTION_SENTINEL},
    }])

    row = _row(test_session, "Ops")
    assert json.loads(row.config) == {"bot_token": other_token}
    assert row.enabled is False


@pytest.mark.asyncio
async def test_f2_smtp_password_pairs_with_its_username(alert_dispatch, test_session):
    alert_dispatch.add_method(
        "smtp", {"to_emails": ["ops@example.test"], "username": "relay-a", "password": "local-secret"},
        name="Mail",
    )

    await _import([{
        "name": "Mail", "method_type": "smtp", "enabled": True,
        "config": {"to_emails": ["ops@example.test"], "username": "relay-b", "password": REDACTION_SENTINEL},
    }])

    assert "password" not in json.loads(_row(test_session, "Mail").config)


# ---------------------------------------------------------------------------
# F3: no secret in a connection-test result (P4)
# ---------------------------------------------------------------------------
class _RaisingSession:
    def __init__(self, error):
        self._error = error

    def __call__(self, *a, **k):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, *a, **k):
        raise self._error

    def post(self, *a, **k):
        raise self._error


def _content_type_error(url):
    from multidict import CIMultiDict, CIMultiDictProxy
    from yarl import URL

    url = URL(url)
    info = aiohttp.RequestInfo(url, "GET", CIMultiDictProxy(CIMultiDict()), url)
    return aiohttp.ContentTypeError(info, (), status=502, message="unexpected mimetype: text/html")


@pytest.mark.asyncio
@pytest.mark.parametrize("make_error", [
    _content_type_error,
    lambda url: RuntimeError("failed calling %s" % url),
])
async def test_f3_telegram_test_result_never_carries_the_bot_token(monkeypatch, make_error):
    """P4: aiohttp's ContentTypeError text includes the request URL, which
    holds the bot token; the stored-method test returned it verbatim."""
    url = "https://api.telegram.org/bot%s/getMe" % TELEGRAM_BOT_TOKEN
    monkeypatch.setattr("aiohttp.ClientSession", _RaisingSession(make_error(url)))
    method = TelegramBotMethod(1, "TG", {"bot_token": TELEGRAM_BOT_TOKEN, "chat_id": TELEGRAM_CHAT_ID})

    ok, message = await method.test_connection()

    assert ok is False
    assert TELEGRAM_BOT_TOKEN not in message
    assert "api.telegram.org" not in message


@pytest.mark.asyncio
async def test_f3_discord_test_result_never_carries_the_webhook(monkeypatch):
    method = DiscordWebhookMethod(1, "D", {"webhook_url": DISCORD_WEBHOOK})

    async def raising_send(message):
        raise RuntimeError("could not post to %s" % DISCORD_WEBHOOK)

    monkeypatch.setattr(method, "send", raising_send)
    ok, message = await method.test_connection()

    assert ok is False
    assert DISCORD_WEBHOOK not in message


@pytest.mark.asyncio
async def test_f3_smtp_test_result_never_carries_exception_text(monkeypatch):
    import config

    settings = config.get_settings()
    for field, value in (("smtp_host", "smtp.example.test"), ("smtp_from_email", "ecm@example.test"),
                         ("smtp_user", "relay"), ("smtp_password", "pw-in-error")):
        monkeypatch.setattr(settings, field, value)

    def raising_smtp(*a, **k):
        raise smtplib.SMTPException("535 auth failed for relay / pw-in-error")

    monkeypatch.setattr("smtplib.SMTP", raising_smtp)
    monkeypatch.setattr("smtplib.SMTP_SSL", raising_smtp)
    method = SMTPMethod(1, "Mail", {"to_emails": ["ops@example.test"]})

    ok, message = await method.test_connection()

    assert ok is False
    assert "pw-in-error" not in message


# ---------------------------------------------------------------------------
# F4: MarkdownV2 backslash (P3)
# ---------------------------------------------------------------------------
def test_f4_markdownv2_escapes_a_backslash_before_anything_else():
    method = TelegramBotMethod(1, "t", {"bot_token": TELEGRAM_BOT_TOKEN, "chat_id": "1", "parse_mode": "MarkdownV2"})
    text = method._format_markdown_message(
        alert_methods.AlertMessage(title="Acct", message=r"Group C:\_Sports", notification_type="info", source="s"),
    )
    body = text.splitlines()[2]

    assert body == r"Group C:\\\_Sports"
    # No entity marker is left live after an even run of backslashes.
    assert re.findall(r"(?<!\\)(?:\\\\)*_", body) == []


# ---------------------------------------------------------------------------
# F5: Telegram length in UTF-16 units (probe_tg_len)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_f5_flag_emoji_digest_fits_telegram_in_utf16_units(alert_dispatch):
    """Each flag is 2 code points but 4 UTF-16 units; 400 lines of them
    overran 4096 units while the code-point count said it fit."""
    alert_dispatch.add_telegram()
    body = "\n".join("🇺🇸 USA Sports %d: refresh failed" % i for i in range(400))

    await alert_dispatch.dispatch(title="ECM Digest", message=body, notification_type="error", source="ECM Digest")

    [payload] = alert_dispatch.outbox.telegram_payloads()
    visible = html.unescape(re.sub(r"</?[bi]>", "", payload["text"]))
    assert len(visible.encode("utf-16-le")) // 2 <= 4096
    assert "…" in visible


# ---------------------------------------------------------------------------
# F6: pre-change DBAS artifact notice
# ---------------------------------------------------------------------------
def _ecm_settings_import(monkeypatch, *, has_alert_methods):
    import config
    from dbas.importers import ecm_settings as ecm_settings_mod

    current = config.DispatcharrSettings()
    monkeypatch.setattr(ecm_settings_mod, "get_settings", lambda: current)
    monkeypatch.setattr(ecm_settings_mod, "save_settings", lambda s: None)
    report = RestoreReport(is_dry_run=False)
    return report, ecm_settings_mod.import_ecm_settings(
        archive_settings={
            "discord_webhook_url": REDACTION_SENTINEL,
            "telegram_bot_token": REDACTION_SENTINEL,
            "telegram_chat_id": REDACTION_SENTINEL,
        },
        selected=True, report=report, is_dry_run=False,
        archive_has_alert_methods=has_alert_methods,
    )


@pytest.mark.asyncio
async def test_f6_pre_change_dbas_artifact_says_to_re_add_missing_destinations(alert_dispatch, monkeypatch):
    alert_dispatch.add_discord()  # Discord exists here; Telegram does not
    report, run = _ecm_settings_import(monkeypatch, has_alert_methods=False)
    await run

    [note] = [n for n in report.notes if "Alert Methods" in n]
    assert "shared Telegram bot" in note
    assert "shared Discord webhook" not in note  # this instance has one


@pytest.mark.asyncio
async def test_f6_post_change_dbas_artifact_gives_no_such_notice(alert_dispatch, monkeypatch):
    report, run = _ecm_settings_import(monkeypatch, has_alert_methods=True)
    await run
    assert not any("Alert Methods" in n for n in report.notes)


def test_f6_decoder_records_whether_the_artifact_carries_alert_methods():
    import io
    import zipfile

    from dbas import restore_artifact

    def record(members):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as zf:
            for name, text in members.items():
                zf.writestr(name, text)
        buffer.seek(0)
        return restore_artifact._decode_ecm_settings_category(zipfile.ZipFile(buffer)).entities[0]

    settings = {"categories/settings.yaml": "settings:\n  user_timezone: UTC\n"}
    assert record(settings)["alert_methods_in_artifact"] is False
    assert record({**settings, "categories/alert_methods.yaml": "database:\n  alert_methods: []\n"})[
        "alert_methods_in_artifact"] is True


# ---------------------------------------------------------------------------
# Nits
# ---------------------------------------------------------------------------
def test_nit_validators_refuse_a_trailing_newline():
    from notification_validation import is_valid_discord_webhook, is_valid_telegram_bot_token

    assert is_valid_telegram_bot_token(TELEGRAM_BOT_TOKEN)
    assert not is_valid_telegram_bot_token(TELEGRAM_BOT_TOKEN + "\n")
    assert is_valid_discord_webhook(DISCORD_WEBHOOK)
    assert not is_valid_discord_webhook(DISCORD_WEBHOOK + "\n")
    assert not is_valid_discord_webhook(DISCORD_WEBHOOK + " extra")


@pytest.mark.parametrize("build", [
    lambda n: "0" * n,
    lambda n: "0" * n + ":",
    lambda n: "1" * 25 + ":" + "a" * n,
    lambda n: "https://discord.com/api/webhooks/" + "0" * n,
    lambda n: "https://discord.com/api/webhooks/" + "0" * n + " ",
], ids=["zeros", "zeros-colon", "long-secret", "webhook-zeros", "webhook-zeros-space"])
def test_codeql_validators_reject_long_adversarial_input_in_linear_time(build, monkeypatch):
    """CodeQL py/polynomial-redos: the validator patterns are bounded, and an
    over-long value is refused before any regex runs.

    Bead joe9v: both halves are checked without a CPU budget (0.5 s, single
    shot). The refusal is counted: neither pattern is applied to the value.
    The bounded patterns are checked by growth: with the length refusal
    lifted, an eightfold value must not multiply the CPU cost by about
    sixty-four, as an unbounded, unanchored rule would."""
    import notification_validation
    from notification_validation import is_valid_discord_webhook, is_valid_telegram_bot_token

    from tests._cpu_cost import assert_linear_growth

    value = build(50_000)
    applied = []

    class Spy:
        def __init__(self, real):
            self._real = real

        def fullmatch(self, text, *args, **kwargs):
            applied.append(len(text))
            return self._real.fullmatch(text, *args, **kwargs)

    with monkeypatch.context() as patch:
        for name in ("DISCORD_WEBHOOK_RE", "TELEGRAM_BOT_TOKEN_RE"):
            patch.setattr(notification_validation, name, Spy(getattr(notification_validation, name)))
        assert not is_valid_telegram_bot_token(value)
        assert not is_valid_discord_webhook(value)
    assert applied == []

    monkeypatch.setattr(notification_validation, "_TELEGRAM_BOT_TOKEN_MAX_LEN", 10**9)
    monkeypatch.setattr(notification_validation, "_DISCORD_WEBHOOK_MAX_LEN", 10**9)

    def call(n):
        scaled = build(n)
        return lambda: (is_valid_telegram_bot_token(scaled), is_valid_discord_webhook(scaled))

    assert_linear_growth(call, 50_000, label=value[:40])


def test_codeql_validator_bounds_keep_real_shapes_and_refuse_oversize():
    from notification_validation import is_valid_discord_webhook, is_valid_telegram_bot_token

    assert is_valid_telegram_bot_token("1:a")
    assert is_valid_telegram_bot_token("12345678901:" + "A" * 35)
    assert not is_valid_telegram_bot_token("1:" + "a" * 129)
    assert not is_valid_telegram_bot_token("1" * 21 + ":abc")
    assert is_valid_discord_webhook(DISCORD_WEBHOOK + "?wait=true")
    assert not is_valid_discord_webhook("https://discord.com/api/webhooks/" + "1" * 513)


def test_nit_load_methods_registers_secrets_of_disabled_rows(alert_dispatch):
    """P5: load_methods built (and so registered) only enabled rows."""
    from log_utils import redact_log_diagnostic

    # A bare token, not a URL: only the value registry can redact it (the
    # URL credential rules would scrub a webhook path whether registered or not).
    secret = "555666777:" + "AAEdisabled" + "rowtoken01"
    assert secret in redact_log_diagnostic("echoed %s" % secret), "probe must start unregistered"
    alert_dispatch.add_method("telegram", {"bot_token": secret, "chat_id": "-1"}, enabled=False, name="Off")
    alert_methods.get_alert_manager().load_methods()

    assert secret not in redact_log_diagnostic("echoed %s" % secret)


@pytest.mark.asyncio
async def test_nit_reload_drops_alerts_buffered_for_a_row_that_changed_identity(alert_dispatch, test_session):
    """A restore can swap the row behind an id; an alert queued for the old
    destination must not flush to the new one."""
    row_id = alert_dispatch.add_discord(OTHER_WEBHOOK, name="Before")
    from services.notification_service import _dispatch_to_alert_channels

    await _dispatch_to_alert_channels(
        title="T", message="for the old row", notification_type="error", source="test", metadata=None,
    )
    row = test_session.get(AlertMethod, row_id)
    row.config = json.dumps({"webhook_url": DISCORD_WEBHOOK})
    test_session.commit()
    alert_methods.get_alert_manager().load_methods()
    await alert_dispatch.flush()

    assert alert_dispatch.outbox.posts == []


@pytest.mark.asyncio
async def test_nit_reload_keeps_alerts_buffered_for_an_unchanged_row(alert_dispatch):
    alert_dispatch.add_discord(DISCORD_WEBHOOK, name="Same")
    from services.notification_service import _dispatch_to_alert_channels

    await _dispatch_to_alert_channels(
        title="T", message="still mine", notification_type="error", source="test", metadata=None,
    )
    alert_methods.get_alert_manager().load_methods()
    await alert_dispatch.flush()

    assert alert_dispatch.outbox.urls() == [DISCORD_WEBHOOK]


def test_nit_migration_identity_compares_chat_id_as_text(test_engine):
    from sqlalchemy.orm import sessionmaker

    from notification_migration import _find_identical_row

    session = sessionmaker(bind=test_engine)()
    try:
        session.add(AlertMethod(
            name="Telegram", method_type="telegram", enabled=True,
            config=json.dumps({"bot_token": TELEGRAM_BOT_TOKEN, "chat_id": -1001234567890}),
        ))
        session.commit()
        found = _find_identical_row(
            session, "telegram", {"bot_token": TELEGRAM_BOT_TOKEN, "chat_id": "-1001234567890"},
        )
        assert found is not None
    finally:
        session.close()
