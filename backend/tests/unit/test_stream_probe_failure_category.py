"""Sanitized categories for deterministic ffprobe failures (GH #1151).

Bead ``enhancedchannelmanager-yupfg``. Every probe of an affected provider
failed with ``ffprobe failed: [REDACTED diagnostic]`` and nothing else, so the
reporter had to patch the container to learn that FFmpeg had refused a
protocol or an HLS segment type. ffprobe's text stays private (it can carry
provider URLs and credentials); FFmpeg's own message shape selects one of a
closed set of ECM-written messages instead, raised as an exact operator-safe
type. A protocol or segment-extension refusal is ECM's input policy and not
stream evidence; a segment whose bytes are not media is the provider's, so it
stays stream evidence.
"""

import ast
from contextlib import asynccontextmanager
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import stream_prober
from security.stream_outbound import ValidatedSubprocessInput
from stream_prober import (
    OPERATOR_SAFE_EXCEPTION_TYPES,
    PROBE_FORMAT_REFUSED,
    PROBE_NON_STREAM_EVIDENCE_ERRORS,
    PROBE_PROTOCOL_REFUSED,
    PROBE_SEGMENT_NOT_MEDIA,
    PROBE_SEGMENT_TYPE_REFUSED,
    ProbeRelayPolicyError,
    ProbeStreamContentError,
    StreamProber,
)
from tests.conftest import unlimited_probe_stream

pytestmark = pytest.mark.usefixtures("vlc_stream_user_agent")

USER = "xcuser7391"
PASSWORD = "xcpass8137"
URL = f"https://provider.example/live/{USER}/{PASSWORD}/1151.ts"
# Relay tokens are random hex; this one spells transient status codes.
RELAY = "http://127.0.0.1:41234/resource/" + "5020" * 8 + ".ts"


@pytest.fixture(autouse=True)
def _relay_input():
    @asynccontextmanager
    async def relay(_url, **_kwargs):
        yield ValidatedSubprocessInput(argument=RELAY, is_http_relay=True)

    with patch("stream_prober.validated_subprocess_input", relay):
        yield


def _prober(stderr: str):
    prober = StreamProber(MagicMock(), probe_retry_count=2)
    prober.probe_retry_delay = 0
    process = MagicMock(returncode=1)
    process.communicate = AsyncMock(return_value=(b"", stderr.encode()))
    spawn = AsyncMock(return_value=process)
    return prober, spawn


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stderr", "message"),
    [
        (
            "[https @ 0x55d0c502ee00] Protocol 'https' not on whitelist 'http,tcp,crypto'!\n"
            f"{URL}: Invalid data found when processing input",
            PROBE_PROTOCOL_REFUSED,
        ),
        (
            f"[hls @ 0x7f5020] URL {RELAY} is not in allowed_segment_extensions, "
            "consider updating hls.c and submitting a patch to ffmpeg-devel\n"
            f"{RELAY}: Invalid data found when processing input",
            PROBE_SEGMENT_TYPE_REFUSED,
        ),
    ],
    ids=["protocol", "segment-extension"],
)
async def test_relay_policy_refusal_is_named_once_without_provider_text(stderr, message):
    prober, spawn = _prober(stderr)

    with patch("stream_prober.asyncio.create_subprocess_exec", spawn):
        with pytest.raises(ProbeRelayPolicyError) as exc_info:
            await prober._run_ffprobe(URL)

    assert str(exc_info.value) == message
    # Deterministic: a retry cannot change FFmpeg's policy decision.
    assert spawn.await_count == 1
    for private in (USER, PASSWORD, "provider.example", "cdn.example", "127.0.0.1"):
        assert private not in str(exc_info.value)


@pytest.mark.asyncio
async def test_non_media_segment_is_stream_evidence_with_fixed_text():
    """Review F2: FFmpeg's "detected format X ... mismatches" means the
    provider served bytes that are not media (an offline PNG placeholder, for
    instance). That is the stream's fault, so it stays stream evidence."""
    prober, spawn = _prober(
        "[hls @ 0x7f50] detected format png_pipe extension none mismatches allowed "
        f"extensions in url {RELAY}\n"
        f"[hls @ 0x7f50] Error when loading first segment '{RELAY}'\n"
        f"{RELAY}: Invalid data found when processing input"
    )

    with patch("stream_prober.asyncio.create_subprocess_exec", spawn):
        with pytest.raises(ProbeStreamContentError) as exc_info:
            await prober._run_ffprobe(URL)

    assert str(exc_info.value) == PROBE_SEGMENT_NOT_MEDIA
    assert spawn.await_count == 1
    assert ProbeStreamContentError in OPERATOR_SAFE_EXCEPTION_TYPES
    assert not issubclass(ProbeStreamContentError, PROBE_NON_STREAM_EVIDENCE_ERRORS)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stderr",
    [
        # Marker words inside provider-influenced text, not FFmpeg's message shape.
        f"{RELAY}: Invalid data found when processing input (not on whitelist)",
        "[hls @ 0x7f50] Opening 'seg-not on whitelist-x' for reading\n"
        f"{RELAY}: Invalid data found when processing input",
        "[hls @ 0x7f50] Skipping allowed_segment_extensions.ts\n"
        f"{RELAY}: Invalid data found when processing input",
        "[hls @ 0x7f50] title mismatches allowed extensions in url x\n"
        f"{RELAY}: Invalid data found when processing input",
    ],
    ids=["suffix-text", "opening-name", "loose-segment-marker", "loose-mismatch-marker"],
)
async def test_category_markers_require_ffmpegs_message_shape(stderr):
    """Review F5: only FFmpeg's own message shape selects a category."""
    prober, spawn = _prober(stderr)

    with patch("stream_prober.asyncio.create_subprocess_exec", spawn):
        with pytest.raises(RuntimeError) as exc_info:
            await prober._run_ffprobe(URL)

    assert type(exc_info.value) is RuntimeError
    assert str(exc_info.value) == "ffprobe failed: [REDACTED diagnostic]"


@pytest.mark.asyncio
async def test_relay_token_and_context_pointer_digits_are_not_transient_statuses():
    """Before yupfg, a random relay token or FFmpeg's ``[hls @ 0x...]`` context
    pointer that happened to contain 500/502/503/520 made a permanent failure
    look transient and burned the whole retry budget."""
    prober, spawn = _prober(
        f"[hls @ 0x7f5203c500] Error when loading first segment '{RELAY}'\n"
        f"{RELAY}: Invalid data found when processing input"
    )

    with patch("stream_prober.asyncio.create_subprocess_exec", spawn):
        with pytest.raises(RuntimeError) as exc_info:
            await prober._run_ffprobe(URL)

    assert type(exc_info.value) is RuntimeError
    assert str(exc_info.value) == "ffprobe failed: [REDACTED diagnostic]"
    assert spawn.await_count == 1


@pytest.mark.asyncio
async def test_a_real_server_error_is_still_retried():
    prober, spawn = _prober(
        f"[http @ 0x7f00] HTTP error 503 Service Unavailable\n{RELAY}: Server returned 5XX Server Error reply"
    )

    with patch("stream_prober.asyncio.create_subprocess_exec", spawn):
        with pytest.raises(RuntimeError):
            await prober._run_ffprobe(URL)

    assert spawn.await_count == 3


def test_relay_policy_refusal_is_operator_safe_and_not_stream_evidence():
    assert ProbeRelayPolicyError in OPERATOR_SAFE_EXCEPTION_TYPES
    assert issubclass(ProbeRelayPolicyError, PROBE_NON_STREAM_EVIDENCE_ERRORS)


def test_every_relay_policy_message_is_fixed_text():
    """Structural half: operator safety rests on the message never carrying
    subprocess text, so every raise passes a plain name or constant and every
    name it can hold is one of the fixed module strings."""
    source = Path(stream_prober.__file__).read_text(encoding="utf-8")
    names = {"ProbeRelayPolicyError", "ProbeStreamContentError", "error_type"}
    raises = [
        node for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call)
        and getattr(node.exc.func, "id", None) in names
    ]

    assert raises
    for node in raises:
        assert len(node.exc.args) == 1 and not node.exc.keywords
        assert isinstance(node.exc.args[0], (ast.Name, ast.Constant)), node.lineno
    assert {
        (message, error_type)
        for _, message, error_type in stream_prober._FFPROBE_DIAGNOSTIC_CATEGORIES
    } == {
        (PROBE_PROTOCOL_REFUSED, ProbeRelayPolicyError),
        (PROBE_SEGMENT_TYPE_REFUSED, ProbeRelayPolicyError),
        (PROBE_SEGMENT_NOT_MEDIA, ProbeStreamContentError),
        (PROBE_FORMAT_REFUSED, ProbeRelayPolicyError),
    }


def _failing_prober(error):
    prober = StreamProber(MagicMock())
    prober._run_ffprobe = AsyncMock(side_effect=error)
    prober._push_stats_to_dispatcharr = AsyncMock()
    prober._save_probe_result = MagicMock(side_effect=lambda *args, **kwargs: {
        "probe_status": args[3], "error_message": args[4],
    })
    return prober


@pytest.mark.asyncio
async def test_probe_result_and_log_name_the_relay_policy_category(caplog):
    prober = _failing_prober(ProbeRelayPolicyError(PROBE_SEGMENT_TYPE_REFUSED))

    with caplog.at_level(logging.ERROR, logger="stream_prober"):
        result = await prober.probe_stream(
            1151, URL, "S", stream=unlimited_probe_stream(prober, 1151, URL)
        )

    assert result["error_message"] == PROBE_SEGMENT_TYPE_REFUSED
    assert "segment extension not allowed" in caplog.text
    prober._push_stats_to_dispatcharr.assert_not_awaited()


@pytest.mark.asyncio
async def test_upstream_http_status_is_named_without_the_url(caplog):
    request = httpx.Request("GET", URL)
    error = httpx.HTTPStatusError(
        f"Client error '403 Forbidden' for url '{URL}'",
        request=request,
        response=httpx.Response(403, request=request),
    )
    prober = _failing_prober(error)

    with caplog.at_level(logging.ERROR, logger="stream_prober"):
        result = await prober.probe_stream(
            1151, URL, "S", stream=unlimited_probe_stream(prober, 1151, URL)
        )

    assert result["error_message"] == "Provider returned HTTP 403"
    assert "HTTPStatusError" in caplog.text
    assert "HTTP 403" in caplog.text
    for private in (USER, PASSWORD, "provider.example"):
        assert private not in caplog.text
        assert private not in result["error_message"]
    # Still stream evidence: the provider answered and refused this stream.
    prober._push_stats_to_dispatcharr.assert_awaited_once()
