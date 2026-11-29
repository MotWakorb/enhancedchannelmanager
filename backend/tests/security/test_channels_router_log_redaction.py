"""Channels router logs never carry raw exception text
(enhancedchannelmanager-3hob5).

After #1050 and #1047, ``routers/channels.py`` still had 23
``logger.exception(...)`` calls and 16 log lines passing a bare exception.
A Dispatcharr error can quote a provider URL with credentials, and its
``__cause__`` can carry more. ``logger.exception`` appends the original,
unscrubbed traceback to the console, ring and persistent logs. Each site now
logs ``redact_exception(e)`` (the whole chain, scrubbed, as a normal
argument) where it kept a traceback, and ``redact_log_diagnostic(str(e))``
for message text, following ``docs/security/credential-error-boundaries.md``.

Each exception carries a registered credential and an unregistered
credential URL, in both the exception and its cause.
"""
from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from log_utils import register_sensitive_values

REGISTERED = "Reg1steredSecret-3hob5-9f2a"
CAUSE_REGISTERED = "Reg1steredCause-3hob5-41dd"
UNREGISTERED_URL = (
    "http://u3hob5:p3hob5pw@prov-3hob5.invalid/live/xc3hob5user/xc3hob5pass/7.ts"
    "?password=q3hob5pw"
)
CAUSE_URL = "rtmp://c3hob5:c3hob5pw@cause-3hob5.invalid/app?token=t3hob5tok"
SECRETS = (
    REGISTERED, CAUSE_REGISTERED, "p3hob5pw", "xc3hob5user", "xc3hob5pass",
    "q3hob5pw", "c3hob5pw", "t3hob5tok", "prov-3hob5.invalid", "cause-3hob5.invalid",
)

register_sensitive_values(REGISTERED, CAUSE_REGISTERED)


def _error() -> Exception:
    try:
        try:
            raise ValueError(f"cause-marker {CAUSE_REGISTERED} {CAUSE_URL}")
        except ValueError as cause:
            raise RuntimeError(f"outer-marker {REGISTERED} {UNREGISTERED_URL}") from cause
    except RuntimeError as error:
        return error


class _FailingClient:
    """Every client coroutine raises the chained error."""

    def __getattr__(self, name):
        return AsyncMock(side_effect=_error())


def _channels_records(caplog) -> list:
    return [r for r in caplog.records if r.name == "routers.channels"]


def _assert_scrubbed_chain(caplog, prefix: str) -> None:
    records = _channels_records(caplog)
    matching = [r for r in records if r.getMessage().startswith(prefix)]
    assert matching, [r.getMessage()[:120] for r in records]
    for record in records:
        message = record.getMessage()
        for secret in SECRETS:
            assert secret not in message, f"{secret!r} leaked: {message[:400]!r}"
        # No raw traceback rides alongside the scrubbed one.
        assert record.exc_info is None or record.exc_info == (None, None, None)
        assert record.exc_text is None
    message = matching[0].getMessage()
    # The diagnostic survives, including the cause.
    assert "Traceback" in message
    assert "outer-marker" in message and "cause-marker" in message


ROUTES = [
    ("get", "/api/channels", None, "[CHANNELS] Failed to retrieve channels"),
    ("get", "/api/channels/logos", None, "[CHANNELS-LOGO] Failed to fetch logos"),
    ("get", "/api/channels/logos/5", None, "[CHANNELS-LOGO] Failed to fetch logo id=5"),
    ("patch", "/api/channels/logos/5", {"name": "x"}, "[CHANNELS-LOGO] Failed to update logo id=5"),
    ("delete", "/api/channels/logos/5", None, "[CHANNELS-LOGO] Failed to delete logo id=5"),
    ("get", "/api/channels/export-csv", None, "[CHANNELS-CSV] CSV export failed"),
    ("get", "/api/channels/5", None, "[CHANNELS] Failed to fetch channel id=5"),
    ("get", "/api/channels/5/streams", None, "[CHANNELS] Failed to fetch streams for channel id=5"),
    ("get", "/api/channels/5/normalize-preview", None, "[CHANNELS] Failed normalize-preview for id=5"),
    ("delete", "/api/channels/5", None, "[CHANNELS] Failed to delete channel 5"),
    ("post", "/api/channels/5/add-stream", {"stream_id": 9}, "[CHANNELS] Failed to add stream 9 to channel 5"),
    ("post", "/api/channels/5/add-streams", {"stream_ids": [9]}, "[CHANNELS] Failed to add streams to channel 5"),
    ("post", "/api/channels/5/remove-stream", {"stream_id": 9}, "[CHANNELS] Failed to remove stream 9 from channel 5"),
    ("post", "/api/channels/find-duplicates", {}, "[CHANNELS] find-duplicates failed"),
    ("post", "/api/channels/clear-auto-created", {"group_ids": [1]}, "[CHANNELS] Failed to clear auto_created flags"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path", "body", "prefix"), ROUTES,
                         ids=[f"{m} {p}" for m, p, _, _ in ROUTES])
async def test_route_failure_logs_a_scrubbed_chain(async_client, caplog, method, path, body, prefix):
    kwargs = {"json": body} if body is not None else {}
    with patch("routers.channels.get_client", return_value=_FailingClient()), \
            caplog.at_level("DEBUG", logger="routers.channels"):
        response = await async_client.request(method.upper(), path, **kwargs)

    assert response.status_code == 500, response.text
    for secret in SECRETS:
        assert secret not in response.text
    _assert_scrubbed_chain(caplog, prefix)


@pytest.mark.asyncio
async def test_clear_auto_created_per_channel_failure_is_scrubbed(async_client, caplog):
    client = MagicMock()
    client.get_channels = AsyncMock(return_value={
        "results": [{"id": 7, "name": "Seven", "channel_group_id": 1, "auto_created": True}],
        "next": None,
    })
    client.update_channel = AsyncMock(side_effect=_error())
    with patch("routers.channels.get_client", return_value=client), \
            caplog.at_level("DEBUG", logger="routers.channels"):
        response = await async_client.post("/api/channels/clear-auto-created", json={"group_ids": [1]})

    assert response.status_code == 200, response.text
    records = _channels_records(caplog)
    failure = [r for r in records if "Failed to clear auto_created flag from channel 7" in r.getMessage()]
    assert len(failure) == 1
    assert "outer-marker" in failure[0].getMessage()
    for record in records:
        for secret in SECRETS:
            assert secret not in record.getMessage()


def test_journal_flush_failure_logs_a_scrubbed_chain(caplog):
    from routers.channels import flush_journal_rows_on_exit

    def flush():
        raise _error()

    with caplog.at_level("DEBUG", logger="routers.channels"):
        flush_journal_rows_on_exit(flush, log_tag="CHANNELS", context="a test", unwinding=True)

    _assert_scrubbed_chain(caplog, "[CHANNELS] Journal flush failed while leaving a test")


@pytest.mark.asyncio
async def test_csv_preview_parse_error_is_scrubbed(async_client, caplog):
    from csv_handler import CSVParseError

    with patch("routers.channels.parse_csv", side_effect=CSVParseError(f"bad row {UNREGISTERED_URL} {REGISTERED}")), \
            caplog.at_level("DEBUG", logger="routers.channels"):
        response = await async_client.post("/api/channels/preview-csv", json={"content": "x"})

    assert response.status_code == 200
    records = [r for r in _channels_records(caplog) if "CSV parse error" in r.getMessage()]
    assert len(records) == 1
    assert "bad row" in records[0].getMessage()
    for secret in SECRETS:
        assert secret not in records[0].getMessage()


def _raw_exception_log_calls(source: str) -> list[str]:
    """Logger calls that pass an exception raw: ``logger.exception``,
    ``exc_info``, a bare name bound by an ``except ... as`` clause, or
    ``str()``/``repr()`` of one."""
    tree = ast.parse(source)
    bound = {
        node.name for node in ast.walk(tree)
        if isinstance(node, ast.ExceptHandler) and node.name
    }
    offenders = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "logger"):
            continue
        if node.func.attr == "exception":
            offenders.append(f"{node.lineno}: logger.exception")
        if any(kw.arg == "exc_info" for kw in node.keywords):
            offenders.append(f"{node.lineno}: exc_info")
        for arg in node.args[1:]:
            if isinstance(arg, ast.Name) and arg.id in bound:
                offenders.append(f"{node.lineno}: bare {arg.id}")
            if (isinstance(arg, ast.Call) and isinstance(arg.func, ast.Name)
                    and arg.func.id in ("str", "repr") and arg.args
                    and isinstance(arg.args[0], ast.Name) and arg.args[0].id in bound):
                offenders.append(f"{node.lineno}: {arg.func.id}({arg.args[0].id})")
    return offenders


def test_guard_detects_raw_exception_logging():
    """The instrument bites on each shape it claims to find."""
    sample = (
        "try:\n    pass\nexcept Exception as e:\n"
        "    logger.exception('x %s', e)\n"
        "    logger.warning('x %s', e)\n"
        "    logger.error('x %s', str(e))\n"
        "    logger.error('x', exc_info=True)\n"
        "    logger.error('x %s', redact_exception(e))\n"
    )
    assert _raw_exception_log_calls(sample) == [
        "4: logger.exception", "4: bare e", "5: bare e", "6: str(e)", "7: exc_info",
    ]


def test_no_channels_router_log_passes_a_raw_exception():
    source = (Path(__file__).resolve().parents[2] / "routers" / "channels.py").read_text()
    assert _raw_exception_log_calls(source) == []
