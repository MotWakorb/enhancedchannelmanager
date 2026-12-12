"""M3U digest headers name the account, not its ID number (enhancedchannelmanager-ly1ns).

Every digest email (HTML and plain text) and Discord message used to head each
account's section "M3U Account #7". The operator-facing rule (78qyx): text an
operator reads names the account; the ID stays in machine fields (the webhook
metadata keeps ``account_id``). With no usable name the header says so in
words, with no number.
"""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from m3u_digest_template import M3UDigestTemplate
from models import M3UChangeLog, M3UDigestSettings

SINCE = datetime(2026, 1, 2, 3, 4, 5)
ACCOUNT_ID = 7


def _change(account_id=ACCOUNT_ID):
    change = M3UChangeLog(
        m3u_account_id=account_id,
        change_type="group_added",
        group_name="Sports",
        count=3,
        enabled=False,
    )
    return change


def _renders(account_names):
    template = M3UDigestTemplate(account_names=account_names)
    changes = [_change()]
    return {
        "html": template.render_html(changes, SINCE, show_detailed_list=True),
        "plain": template.render_plain(changes, SINCE, show_detailed_list=True),
        "discord": "".join(template.render_discord(changes, SINCE, show_detailed_list=True)),
    }


def _no_account_number(text):
    return "#7" not in text and "#{}".format(ACCOUNT_ID) not in text


@pytest.mark.parametrize("fmt", ["html", "plain", "discord"])
def test_header_names_the_account(fmt):
    text = _renders({ACCOUNT_ID: "Acme IPTV"})[fmt]
    assert "Acme IPTV" in text
    assert _no_account_number(text)


@pytest.mark.parametrize("fmt", ["html", "plain", "discord"])
@pytest.mark.parametrize("name", [None, "", "   "])
def test_header_for_an_account_with_no_name(fmt, name):
    text = _renders({ACCOUNT_ID: name})[fmt]
    assert "M3U account with no name" in text
    assert _no_account_number(text)


@pytest.mark.parametrize("fmt", ["html", "plain", "discord"])
@pytest.mark.parametrize("account_names", [None, {}, {99: "Other"}])
def test_header_when_the_name_could_not_be_read(fmt, account_names):
    """Lookup failed (None) or the account is gone from Dispatcharr."""
    text = _renders(account_names)[fmt]
    assert "M3U account whose name ECM could not read" in text
    assert _no_account_number(text)


def test_html_header_escapes_the_name():
    html = _renders({ACCOUNT_ID: "<b>Acme</b> & Co"})["html"]
    assert "&lt;b&gt;Acme&lt;/b&gt; &amp; Co" in html
    assert "<b>Acme</b>" not in html


def test_discord_header_escapes_the_name():
    discord = _renders({ACCOUNT_ID: "**Acme** @everyone"})["discord"]
    assert "**Acme** @everyone" not in discord
    assert "Acme" in discord


# ---------------------------------------------------------------------------
# The task fetches the names and passes them to the template.
# ---------------------------------------------------------------------------


class _NoCloseSession:
    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        return getattr(self._real, name)

    def close(self):
        pass


def _seed(session):
    settings = M3UDigestSettings(
        enabled=True, frequency="weekly", include_group_changes=True,
        include_stream_changes=True, show_detailed_list=True, min_changes_threshold=1,
    )
    settings.set_email_recipients(["ops@example.com"])
    session.add(settings)
    change = _change()
    change.change_time = datetime.utcnow() - timedelta(minutes=5)
    session.add(change)
    session.commit()


async def _run_digest(test_session, client):
    from tasks import m3u_digest as digest_mod
    from tasks.m3u_digest import M3UDigestTask

    _seed(test_session)
    send = AsyncMock(return_value=True)
    with patch.object(digest_mod, "get_session", return_value=_NoCloseSession(test_session)), \
         patch.object(digest_mod, "get_client", return_value=client), \
         patch.object(M3UDigestTask, "_send_digest_email", new=send):
        result = await M3UDigestTask().execute()
    assert result.success is True
    send.assert_awaited_once()
    return send.await_args.kwargs


@pytest.mark.asyncio
async def test_digest_task_names_the_account_in_the_email(test_session):
    client = MagicMock()
    client.get_m3u_accounts = AsyncMock(return_value=[{"id": ACCOUNT_ID, "name": "Acme IPTV"}])

    sent = await _run_digest(test_session, client)

    for body in (sent["html_content"], sent["plain_content"]):
        assert "Acme IPTV" in body
        assert _no_account_number(body)


@pytest.mark.asyncio
async def test_digest_still_sends_when_the_account_lookup_fails(test_session):
    client = MagicMock()
    client.get_m3u_accounts = AsyncMock(side_effect=RuntimeError("Dispatcharr down"))

    sent = await _run_digest(test_session, client)

    assert "M3U account whose name ECM could not read" in sent["plain_content"]
    assert _no_account_number(sent["plain_content"])
