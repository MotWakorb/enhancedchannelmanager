"""bead enhancedchannelmanager-aveo9: the reset link is escaped in the HTML email.

THE DEFECT
----------

``send_password_reset_email`` interpolated ``reset_url`` into the HTML
alternative unescaped, once inside ``href="..."`` and once as a text node.
With ``public_base_url`` unset, the link's origin falls back to the
caller-supplied ``X-Forwarded-Proto`` / ``X-Forwarded-Host`` (the posture the
PO accepted on 2026-08-15, bead qsqfv), so an unauthenticated caller could
close the attribute and inject markup into a genuine ECM email, or hand the
victim a ``javascript:`` link.

WHAT IS PINNED HERE
-------------------

* The URL is HTML-escaped for the attribute (``quote=True``) and for the text
  node, so ``"``, ``'``, ``<`` and ``>`` cannot break out or add elements.
* Only ``http`` and ``https`` links are sent. Any other scheme
  (``javascript:``, ``data:``, ``vbscript:``...) is refused before SMTP is
  contacted. Trade-off: refuse rather than rewrite, because a
  rewritten link would still carry a live token to an origin nobody chose.
* A normal URL renders byte-for-byte as before, and the plain-text
  alternative is not HTML-escaped.

Assertions are on the EMITTED message handed to ``smtplib.SMTP.sendmail``,
decoded per MIME part, not on the helper's arguments.
"""
import email
from html.parser import HTMLParser
from unittest.mock import MagicMock, patch

import pytest

import config
from auth.routes import send_password_reset_email
from config import DispatcharrSettings

# Bead nnqqz: the SMTP host is checked, and must resolve, before smtplib connects.
pytestmark = pytest.mark.usefixtures("smtp_host_resolves")

TOKEN = "aveo9TokenAbc_123-xyz"
SMTP_HOST = "smtp.aveo9-mail.example.com"
SMTP_FROM_EMAIL = "ecm@example.com"
NORMAL_ORIGIN = "https://ecm.aveo9.example.com"
USER_PASSWORD = "<synthetic-aveo9-user-password>"

# A host that tries every breakout: close the attribute with either quote,
# close the tag, inject an element and an event handler.
HOSTILE_HOST = "evil.invalid\"><script>alert(1)</script><img src=x onerror='alert(2)'>"

# The tags the template itself emits. Anything else in the parsed HTML was
# injected.
OWN_TAGS = {"html", "head", "style", "body", "div", "h1", "p", "a"}


def _settings(**overrides) -> DispatcharrSettings:
    values = {"smtp_host": SMTP_HOST, "smtp_from_email": SMTP_FROM_EMAIL}
    values.update(overrides)
    return DispatcharrSettings(**values)


@pytest.fixture
def stub_settings():
    def _install(settings: DispatcharrSettings) -> DispatcharrSettings:
        config.clear_settings_cache()
        config._cached_settings = settings
        config._cached_mcp_files_signature = config._mcp_files_cache_signature()
        return settings

    _install(_settings())
    yield _install
    config.clear_settings_cache()


@pytest.fixture
def captured_email():
    sent = {}

    def _sendmail(from_email, to_emails, message):
        sent["message"] = message

    server = MagicMock()
    server.sendmail.side_effect = _sendmail
    with patch("auth.routes.smtplib.SMTP", return_value=server) as smtp:
        sent["smtp"] = smtp
        yield sent


def _parts(captured: dict) -> dict:
    assert "message" in captured, "no email was emitted"
    parsed = email.message_from_string(captured["message"])
    out = {}
    for part in parsed.walk():
        if part.get_content_maintype() == "multipart":
            continue
        out[part.get_content_type()] = part.get_payload(decode=True).decode(
            part.get_content_charset() or "utf-8"
        )
    assert set(out) == {"text/plain", "text/html"}, set(out)
    return out


class _Collector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags = []
        self.anchors = []
        self.data = []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        if tag == "a":
            self.anchors.append(dict(attrs))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_data(self, data):
        self.data.append(data.strip())


def _parse(html_text: str) -> _Collector:
    collector = _Collector()
    collector.feed(html_text)
    collector.close()
    return collector


# ---------------------------------------------------------------------------
# The helper, called directly
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "base_url",
    [
        f"http://{HOSTILE_HOST}",
        "https://evil.invalid'><a href='https://phish.invalid'>x</a>",
        'https://evil.invalid"onmouseover="alert(3)',
    ],
    ids=["double-quote-script", "single-quote-anchor", "attribute-injection"],
)
def test_hostile_url_cannot_break_out_of_the_attribute_or_add_markup(
    stub_settings, captured_email, base_url
):
    reset_url = f"{base_url}/reset-password?token={TOKEN}"
    assert send_password_reset_email("victim@example.com", TOKEN, base_url) is True

    parts = _parts(captured_email)
    parsed = _parse(parts["text/html"])

    injected = set(parsed.tags) - OWN_TAGS
    assert not injected, f"markup injected into the reset email: {injected}"
    assert len(parsed.anchors) == 1, parsed.anchors
    anchor = parsed.anchors[0]
    # The whole URL stayed inside href, and no attribute was added.
    assert anchor["href"] == reset_url
    assert set(anchor) == {"href", "style"}, anchor
    # The footer text node carries the URL as text, not markup.
    assert reset_url in parsed.data
    for raw in ('"><', "'><", "<script", "<img", "<a href='https://phish"):
        if raw in reset_url:
            assert raw not in parts["text/html"], raw


@pytest.mark.parametrize(
    "base_url",
    [
        "javascript:alert(1)//ecm.invalid",
        "JavaScript:alert(1)//ecm.invalid",
        " javascript:alert(1)//ecm.invalid",
        "data:text/html,<script>alert(1)</script>",
        "vbscript:msgbox(1)",
        "ftp://ecm.aveo9.example.com",
        "//ecm.aveo9.example.com",
        "https://",
    ],
)
def test_only_http_and_https_links_are_sent(stub_settings, captured_email, base_url):
    assert send_password_reset_email("victim@example.com", TOKEN, base_url) is False
    assert "message" not in captured_email, "an email with a non-http(s) link was sent"
    captured_email["smtp"].assert_not_called()


def test_normal_url_renders_unchanged(stub_settings, captured_email):
    reset_url = f"{NORMAL_ORIGIN}/reset-password?token={TOKEN}"
    assert send_password_reset_email("victim@example.com", TOKEN, NORMAL_ORIGIN) is True

    parts = _parts(captured_email)
    html_text = parts["text/html"]
    assert f'<a href="{reset_url}" style=' in html_text
    assert f'<p style="word-break: break-all;">{reset_url}</p>' in html_text
    assert f"Click the link below to reset your password:\n{reset_url}\n" in parts["text/plain"]


def test_plain_text_body_is_not_html_escaped(stub_settings, captured_email):
    base_url = f"http://{HOSTILE_HOST}"
    reset_url = f"{base_url}/reset-password?token={TOKEN}"
    assert send_password_reset_email("victim@example.com", TOKEN, base_url) is True

    plain = _parts(captured_email)["text/plain"]
    assert f"Click the link below to reset your password:\n{reset_url}\n" in plain
    for entity in ("&quot;", "&lt;", "&gt;", "&#x27;", "&amp;"):
        assert entity not in plain


# ---------------------------------------------------------------------------
# End to end, through the unconfigured header fallback
# ---------------------------------------------------------------------------
@pytest.fixture
def reset_user(test_session):
    from auth.password import hash_password
    from models import User

    user = User(
        username="aveo9-victim",
        email="aveo9-victim@example.com",
        password_hash=hash_password(USER_PASSWORD),
        auth_provider="local",
        is_admin=False,
        is_active=True,
    )
    test_session.add(user)
    test_session.commit()
    test_session.refresh(user)
    return user


@pytest.mark.asyncio
async def test_forwarded_host_breakout_is_escaped_end_to_end(
    async_client, reset_user, stub_settings, captured_email
):
    response = await async_client.post(
        "/api/auth/forgot-password",
        json={"email": reset_user.email},
        headers={"X-Forwarded-Host": HOSTILE_HOST, "X-Forwarded-Proto": "http"},
    )
    assert response.status_code == 200
    parsed = _parse(_parts(captured_email)["text/html"])
    assert not set(parsed.tags) - OWN_TAGS
    assert len(parsed.anchors) == 1
    assert parsed.anchors[0]["href"].startswith(f"http://{HOSTILE_HOST}/reset-password?token=")


@pytest.mark.asyncio
async def test_forwarded_javascript_proto_sends_no_email(
    async_client, reset_user, stub_settings, captured_email
):
    response = await async_client.post(
        "/api/auth/forgot-password",
        json={"email": reset_user.email},
        headers={"X-Forwarded-Host": "alert(1)", "X-Forwarded-Proto": "javascript"},
    )
    # The endpoint's answer never reveals whether mail went out.
    assert response.status_code == 200
    assert "message" not in captured_email


@pytest.mark.asyncio
async def test_refused_link_issues_no_token_and_consumes_no_cooldown(
    async_client, test_session, reset_user, stub_settings, captured_email
):
    """A refused link must be refused BEFORE a token is issued. Otherwise the
    refused request starts the account's 5-minute cooldown and the user's own
    real reset request right after it is silently suppressed."""
    from models import PasswordResetToken

    refused = await async_client.post(
        "/api/auth/forgot-password",
        json={"email": reset_user.email},
        headers={"X-Forwarded-Host": "alert(1)", "X-Forwarded-Proto": "javascript"},
    )
    assert refused.status_code == 200
    assert refused.json() == (
        await async_client.post("/api/auth/forgot-password", json={"email": "nobody@example.com"})
    ).json(), "the refusal changed the endpoint's generic response"
    assert "message" not in captured_email
    test_session.expire_all()
    assert (
        test_session.query(PasswordResetToken)
        .filter(PasswordResetToken.user_id == reset_user.id)
        .count()
        == 0
    ), "a token was issued for a link that was then refused"

    valid = await async_client.post(
        "/api/auth/forgot-password",
        json={"email": reset_user.email},
        headers={"X-Forwarded-Host": "ecm.aveo9.example.com", "X-Forwarded-Proto": "https"},
    )
    assert valid.status_code == 200
    parsed = _parse(_parts(captured_email)["text/html"])
    assert parsed.anchors[0]["href"].startswith(
        "https://ecm.aveo9.example.com/reset-password?token="
    )
