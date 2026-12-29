"""
The Discord M3U digest posts a bounded number of messages and honours 429s.

Bead enhancedchannelmanager-tikjr. After ga5r3, ``render_discord`` splits an
oversized section so no message passes Discord's limit, which means a
provider with many long punctuation-heavy names can turn one account's digest
into dozens of messages. ``_send_digest_discord`` now posts at most
``DISCORD_DIGEST_MAX_MESSAGES`` chunks followed by one truncation notice, and
on a 429 it waits for Retry-After (repeatedly) within a total wait budget,
stopping with a logged reason once the budget is spent.

The HTTP session and ``asyncio.sleep`` are mocked; assertions are on the JSON
ECM posts and the waits it asked for.
"""
import logging
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import tasks.m3u_digest as m3u_digest
from m3u_digest_template import M3UDigestTemplate
from models import M3UChangeLog
from tasks.m3u_digest import M3UDigestTask
from tests._alert_dispatch_harness import alert_dispatch  # noqa: F401 -- fixture

FAKE_WEBHOOK = "https://discord.com/api/webhooks/" + "0000/" + "x" * 12
SINCE = datetime(2026, 1, 2, 3, 4, 5)
CAP = 10
BUDGET_SECONDS = 30
INTER_MESSAGE_DELAY = 0.5


def _notice(remaining):
    plural = "s" if remaining != 1 else ""
    return (
        "**M3U Changes (truncated)**\n"
        f"_...digest truncated: {remaining} more message{plural} not sent. "
        "See M3U Changes in ECM for the full digest._"
    )


def _change(change_type, group_name, stream_names=None, count=3, account_id=7):
    change = M3UChangeLog(
        m3u_account_id=account_id,
        change_type=change_type,
        group_name=group_name,
        count=count,
        enabled=False,
    )
    if stream_names is not None:
        change.set_stream_names(stream_names)
    return change


def _hostile_chunks():
    """A real render of a provider with many long punctuation-heavy names."""
    changes = []
    for account_id in range(1, 5):
        for change_type in ("group_added", "group_removed", "streams_added", "streams_removed"):
            for i in range(15):
                name = "#" * 90 + str(i)
                if change_type.startswith("group"):
                    changes.append(_change(change_type, name, account_id=account_id))
                else:
                    changes.append(_change(
                        change_type, name, stream_names=["#" * 90] * 5,
                        count=5, account_id=account_id,
                    ))
    return M3UDigestTemplate().render_discord(changes, SINCE, show_detailed_list=True)


def _response(status, retry_after=None):
    response = AsyncMock()
    response.status = status
    response.headers = {} if retry_after is None else {"Retry-After": retry_after}
    response.text = AsyncMock(return_value="")
    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=response)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


def _session(responses):
    session = MagicMock()
    session.post.side_effect = responses
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    return session


@pytest.fixture(autouse=True)
def _discord_destination(alert_dispatch):
    """One enabled Discord alert-method row that accepts the digest.

    Since GH #1026 the digest reads its webhook from Alert Methods rows, not
    the retired ``settings.discord_webhook_url``; before, these tests mocked
    that settings field. The row takes every severity and has no category
    filter, as a migrated shared webhook does.
    """
    alert_dispatch.add_discord(FAKE_WEBHOOK)


async def _send(discord_content, responses):
    session = _session(responses)
    sleep = AsyncMock()
    with patch("aiohttp.ClientSession", return_value=session), \
         patch("asyncio.sleep", new=sleep):
        ok = await M3UDigestTask()._send_digest_discord([], discord_content=discord_content)
    payloads = [c.kwargs["json"] for c in session.post.call_args_list]
    waits = [c.args[0] for c in sleep.call_args_list]
    return ok, payloads, waits


def _rate_limit_waits(waits):
    return [w for w in waits if w != INTER_MESSAGE_DELAY]


class TestChunkCap:
    def test_cap_and_budget_constants(self):
        assert m3u_digest.DISCORD_DIGEST_MAX_MESSAGES == CAP
        assert m3u_digest.DISCORD_RATE_LIMIT_BUDGET_SECONDS == BUDGET_SECONDS
        assert m3u_digest.DISCORD_MAX_RETRIES_PER_MESSAGE == 3
        assert m3u_digest.DISCORD_MAX_POSTS_PER_MESSAGE_IN_RUN == 3

    async def test_hostile_digest_posts_cap_plus_one_notice(self):
        chunks = _hostile_chunks()
        assert len(chunks) > CAP + 1, "fixture must overflow the cap"

        ok, payloads, _ = await _send(chunks, [_response(204)] * (CAP + 1))

        assert ok is True
        assert len(payloads) == CAP + 1
        assert [p["content"] for p in payloads[:CAP]] == chunks[:CAP]
        assert payloads[-1]["content"] == _notice(len(chunks) - CAP)
        assert all(p["allowed_mentions"] == {"parse": []} for p in payloads)
        assert all(p["username"] == "ECM M3U Digest" for p in payloads)

    async def test_one_chunk_over_cap_names_one_message(self):
        chunks = [f"chunk {i}" for i in range(CAP + 1)]
        ok, payloads, _ = await _send(chunks, [_response(204)] * (CAP + 1))
        assert ok is True
        assert payloads[-1]["content"] == _notice(1)
        assert payloads[-1]["allowed_mentions"] == {"parse": []}

    async def test_digest_at_the_cap_has_no_notice(self):
        chunks = [f"chunk {i}" for i in range(CAP)]
        ok, payloads, _ = await _send(chunks, [_response(204)] * CAP)
        assert ok is True
        assert [p["content"] for p in payloads] == chunks

    async def test_normal_digest_is_posted_byte_for_byte(self):
        changes = [
            _change("group_added", "News"),
            _change("streams_added", "Sports", stream_names=["A", "B"], count=2),
            _change("group_removed", "Old", account_id=9),
        ]
        chunks = M3UDigestTemplate().render_discord(changes, SINCE, show_detailed_list=True)

        ok, payloads, waits = await _send(chunks, [_response(204)] * len(chunks))

        assert ok is True
        assert [p["content"] for p in payloads] == chunks
        assert _rate_limit_waits(waits) == []


class TestRetryAfter:
    async def test_repeated_429s_wait_for_each_retry_after(self):
        responses = [
            _response(429, "2.5"), _response(429, "1"), _response(204),
            _response(429, "3"), _response(204),
        ]
        ok, payloads, waits = await _send(["first", "second"], responses)

        assert ok is True
        assert [p["content"] for p in payloads] == ["first", "first", "first", "second", "second"]
        assert _rate_limit_waits(waits) == [2.5, 1.0, 3.0]
        assert all(p["allowed_mentions"] == {"parse": []} for p in payloads)

    async def test_missing_or_bad_retry_after_waits_one_second(self):
        responses = [_response(429), _response(429, "soon"), _response(204)]
        ok, payloads, waits = await _send(["only"], responses)
        assert len(payloads) == 3
        assert ok is True
        assert _rate_limit_waits(waits) == [1.0, 1.0]

    @pytest.mark.parametrize("header", ["0", "0.001", "-5"])
    async def test_tiny_or_negative_retry_after_is_floored_at_one_second(self, header):
        responses = [_response(429, header), _response(204)]
        ok, payloads, waits = await _send(["only"], responses)
        assert ok is True
        assert len(payloads) == 2
        assert _rate_limit_waits(waits) == [1.0]

    @pytest.mark.parametrize("header", ["0", "0.001", "-5"])
    async def test_endless_429_on_one_message_stops_at_the_run_attempt_cap(self, header, caplog):
        # One message: the run may post at most 3 x 1 = 3 times in total.
        responses = [_response(429, header) for _ in range(50)]
        with caplog.at_level(logging.WARNING, logger="tasks.m3u_digest"):
            ok, payloads, waits = await _send(["only"], responses)

        assert ok is False
        assert len(payloads) == 3
        assert _rate_limit_waits(waits) == [1.0, 1.0]
        messages = [r.getMessage() for r in caplog.records]
        assert any("attempt cap" in m and "0/1" in m for m in messages), messages

    @pytest.mark.parametrize("header", ["0", "0.001", "-5"])
    async def test_endless_429_on_a_later_message_stops_at_the_retry_cap(self, header, caplog):
        # Three messages allow 9 posts in the run, so the per-message cap of
        # 3 retries binds first: 1 post for "first", then 1 + 3 for "second".
        responses = [_response(204)] + [_response(429, header) for _ in range(50)]
        with caplog.at_level(logging.WARNING, logger="tasks.m3u_digest"):
            ok, payloads, waits = await _send(["first", "second", "third"], responses)

        assert ok is False
        assert [p["content"] for p in payloads] == ["first"] + ["second"] * 4
        assert _rate_limit_waits(waits) == [1.0, 1.0, 1.0]
        messages = [r.getMessage() for r in caplog.records]
        assert any("retry cap" in m and "1/3" in m for m in messages), messages

    async def test_exhausted_budget_stops_cleanly_with_logged_reason(self, caplog):
        responses = [
            _response(204),
            _response(429, "20"),
            _response(429, "20"),
        ]
        with caplog.at_level(logging.WARNING, logger="tasks.m3u_digest"):
            ok, payloads, waits = await _send(["first", "second", "third"], responses)

        assert ok is False
        # The second wait would pass the 30 s budget, so ECM stops instead of
        # sleeping, and the third chunk is never posted.
        assert _rate_limit_waits(waits) == [20.0]
        assert [p["content"] for p in payloads] == ["first", "second", "second"]
        messages = [r.getMessage() for r in caplog.records]
        assert any(
            "rate-limit wait budget" in m and "1/3" in m for m in messages
        ), messages
