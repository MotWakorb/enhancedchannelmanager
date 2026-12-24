"""ECM-side probe errors never count toward the strike rule (bead q7yir).

A probe that fails for a reason that says nothing about the stream (ECM's own
URL policy, a failed Dispatcharr settings/user-agent read, resdet failing after
ffprobe succeeded) is saved with ``probe_status == "error"``: the strike count
(``consecutive_failures``) is left exactly as it was, so struck-stream cleanup,
the struck filters and Smart Sort's failed category never act on it.
Timeouts, network-route failures and real ffprobe failures still count.

Real SQLite rows; only the probe subprocesses and the Dispatcharr client are
faked.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import channel_pipeline_engine
import routers.stream_stats as stream_stats_router
import stream_prober as stream_prober_module
from models import StreamStats
from smart_sort_evaluator import health_deprioritization_category
from stream_prober import (
    ProbeNetworkRouteError,
    ResolutionDetectionError,
    StreamProber,
    _prober_stream_facts,
)
from tasks import struck_stream_cleanup

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("vlc_stream_user_agent")]

THRESHOLD = 3
STREAM_ID = 42
URL = "https://provider.invalid/live.ts"
FFPROBE_RESULT = {
    "streams": [{"codec_type": "video", "codec_name": "h264", "width": 1920,
                 "height": 1080, "avg_frame_rate": "25/1"}],
    "format": {"format_name": "mpegts"},
}


def _ecm_side_errors():
    from security.ssrf import DNSResolutionError, SSRFError
    from stream_user_agent import StreamUserAgentError

    return [
        SSRFError("Blocked by ECM outbound policy"),
        # EAI_AGAIN after the outbound DNS retries: the resolver, not the stream.
        DNSResolutionError(transient=True),
        StreamUserAgentError("Dispatcharr stream settings unavailable"),
        ResolutionDetectionError("resdet resolution detection timed out"),
        # FFmpeg refusing a protocol or segment type under ECM's relay policy
        # (GH #1151, bead yupfg).
        stream_prober_module.ProbeRelayPolicyError(
            stream_prober_module.PROBE_SEGMENT_TYPE_REFUSED
        ),
    ]


def _stream_failures():
    from security.ssrf import DNSResolutionError

    return [
        asyncio.TimeoutError(),
        ProbeNetworkRouteError("Provider connection failed"),
        RuntimeError("ffprobe failed: [REDACTED diagnostic]"),
        # NXDOMAIN / no records: the provider's host is gone (expired or
        # rotated domain), which is evidence about the stream.
        DNSResolutionError(transient=False),
        # The provider served non-media bytes as a segment (bead yupfg).
        stream_prober_module.ProbeStreamContentError(
            stream_prober_module.PROBE_SEGMENT_NOT_MEDIA
        ),
    ]


STREAM_FAILURE_IDS = [
    "timeout", "network_route", "ffprobe", "dns_permanent", "segment_not_media",
]


def _settings():
    return SimpleNamespace(
        strike_threshold=THRESHOLD, push_stream_stats_to_dispatcharr=True,
        stream_user_agent="vlc",
    )


@pytest.fixture
def db(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'stats.db'}")
    StreamStats.__table__.create(engine)

    def session_factory():
        return Session(engine)

    for module in (stream_prober_module, struck_stream_cleanup,
                   stream_stats_router, channel_pipeline_engine):
        monkeypatch.setattr(module, "get_session", session_factory)
    for module in (struck_stream_cleanup, stream_stats_router, channel_pipeline_engine):
        monkeypatch.setattr(module, "get_settings", _settings)
    dispatcharr = AsyncMock()
    dispatcharr.get_channels.return_value = {"results": [], "count": 0}
    for module in (struck_stream_cleanup, stream_stats_router):
        monkeypatch.setattr(module, "get_client", lambda: dispatcharr)
    yield engine
    engine.dispose()


def _seed(engine, *, status, failures):
    with Session(engine) as session:
        session.add(StreamStats(
            stream_id=STREAM_ID, stream_name="S", probe_status=status,
            consecutive_failures=failures, resolution="1280x720",
            video_codec="h264", is_black_screen=True, is_low_fps=True,
            is_low_bitrate=True,
        ))
        session.commit()


def _row(engine) -> StreamStats:
    with Session(engine) as session:
        row = session.query(StreamStats).filter_by(stream_id=STREAM_ID).one()
        session.expunge(row)
        return row


def _prober(client=None, *, resdet=False):
    prober = StreamProber(client=client or AsyncMock(), use_resdet_for_resolution=resdet)
    prober._measure_stream_bitrate = AsyncMock(return_value=None)
    return prober


async def _probe(prober):
    with patch("config.get_settings", return_value=_settings()):
        return await prober._probe_stream_admitted(STREAM_ID, URL, "S", stream={"id": STREAM_ID})


async def _struck_everywhere(engine) -> dict:
    """Which strike consumers would act on the stream right now.

    Cleanup runs last: it resets the strikes of the streams it handles.
    """
    listed = await stream_stats_router.get_struck_out_streams()
    fake_engine = SimpleNamespace()
    await channel_pipeline_engine.ChannelPipelineEngine._load_stream_stats(fake_engine)
    cleanup = await struck_stream_cleanup.StruckStreamCleanupTask().execute()
    return {
        "cleanup": cleanup.total_items,
        "struck_endpoint": len(listed["streams"]),
        "pipeline_filter": STREAM_ID in fake_engine._struck_stream_ids,
    }


def _smart_sort_category(row):
    facts = _prober_stream_facts(STREAM_ID, row, {}, {}, set(), set())
    return health_deprioritization_category(
        facts, strategy="priority", deprioritize_failed=True,
        deprioritize_black_screen=True, deprioritize_low_fps=True,
    )


@pytest.mark.parametrize("error", _ecm_side_errors(), ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("prior_status", ["success", "failed"])
async def test_ecm_side_error_leaves_strikes_untouched_and_is_not_struck(db, error, prior_status):
    _seed(db, status=prior_status, failures=THRESHOLD - 1)
    client = AsyncMock()
    prober = _prober(client)
    prober._run_ffprobe = AsyncMock(side_effect=error)

    for _ in range(THRESHOLD + 2):
        result = await _probe(prober)

    row = _row(db)
    assert result["probe_status"] == "error"
    assert row.probe_status == "error"
    assert row.consecutive_failures == THRESHOLD - 1
    # The operator-safe reason is visible (a base SSRFError as fixed text,
    # bead sfmql); nothing about the stream changed.
    assert row.error_message == stream_prober_module.operator_safe_detail(error)
    assert row.error_message is not None
    assert row.resolution == "1280x720"
    assert (row.is_black_screen, row.is_low_fps, row.is_low_bitrate) == (True, True, True)
    assert await _struck_everywhere(db) == {
        "cleanup": 0, "struck_endpoint": 0, "pipeline_filter": False,
    }
    # Not "failed"; the last real measurement (black screen) still applies.
    assert _smart_sort_category(row) == "black_screen"
    # Never reported to Dispatcharr as a dead stream.
    client.update_stream.assert_not_called()


@pytest.mark.parametrize("error", _ecm_side_errors(), ids=lambda e: type(e).__name__)
async def test_ecm_side_error_does_not_reset_existing_strikes(db, error):
    """Strikes earned by real failures stay until a real success clears them."""
    _seed(db, status="failed", failures=THRESHOLD)
    prober = _prober()
    prober._run_ffprobe = AsyncMock(side_effect=error)

    await _probe(prober)

    row = _row(db)
    assert row.probe_status == "error"
    assert row.consecutive_failures == THRESHOLD
    assert (await _struck_everywhere(db))["cleanup"] == 1


async def test_resdet_failure_after_ffprobe_success_keeps_prior_data_and_strikes(db):
    """resdet failing is ECM-side: no strike, and no silent ffprobe fallback.

    The 6cyl3 contract stands: an operator who enabled resdet is never handed
    ffprobe's (possibly upscaled) resolution in its place. The row keeps the
    last measured values and its strike count; the reason is recorded.
    """
    _seed(db, status="success", failures=1)
    prober = _prober(resdet=True)
    prober._run_ffprobe = AsyncMock(return_value=FFPROBE_RESULT)
    prober._run_resdet = AsyncMock(
        side_effect=ResolutionDetectionError("resdet pipeline lock is unavailable"),
    )

    result = await _probe(prober)

    row = _row(db)
    assert result["probe_status"] == "error"
    assert row.consecutive_failures == 1
    assert row.resolution == "1280x720"  # not ffprobe's 1920x1080
    assert row.error_message == "resdet pipeline lock is unavailable"
    prober._measure_stream_bitrate.assert_not_awaited()


@pytest.mark.parametrize("error", _stream_failures(), ids=STREAM_FAILURE_IDS)
async def test_stream_failures_still_count_and_strike(db, error):
    _seed(db, status="success", failures=THRESHOLD - 1)
    client = AsyncMock()
    client.get_stream.return_value = {"id": STREAM_ID, "stream_stats": {"alive": True}}
    prober = _prober(client)
    prober._run_ffprobe = AsyncMock(side_effect=error)

    await _probe(prober)

    row = _row(db)
    expected = "timeout" if isinstance(error, asyncio.TimeoutError) else "failed"
    assert row.probe_status == expected
    assert row.consecutive_failures == THRESHOLD
    assert await _struck_everywhere(db) == {
        "cleanup": 1, "struck_endpoint": 1, "pipeline_filter": True,
    }
    assert _smart_sort_category(row) == "failed"
    sent = client.update_stream.call_args.args[1]["stream_stats"]
    assert sent == {"alive": False}


def _resolver_failure(raised):
    """The DNSResolutionError ECM's real validator builds from a resolver result."""
    from security.ssrf import DNSResolutionError, SSRFMode, validate_outbound_url

    side_effect = (lambda *_args: []) if raised is None else raised
    with patch("security.ssrf._resolve", side_effect=side_effect):
        with pytest.raises(DNSResolutionError) as caught:
            validate_outbound_url("https://provider.example/live.ts", SSRFMode.PUBLIC_ONLY)
    return caught.value


def _permanent_resolver_failures():
    import socket

    cases = [(socket.gaierror(socket.EAI_NONAME, "no such host"), "EAI_NONAME")]
    if hasattr(socket, "EAI_NODATA"):
        cases.append((socket.gaierror(socket.EAI_NODATA, "no address"), "EAI_NODATA"))
    cases += [(None, "no_records"), (UnicodeError("label too long"), "UnicodeError")]
    return [pytest.param(raised, id=name) for raised, name in cases]


def _transient_resolver_failures():
    import socket

    return [
        pytest.param(socket.gaierror(socket.EAI_AGAIN, "try again"), id="EAI_AGAIN"),
        # A resolver answering REFUSED/FORMERR/NOTIMP (e.g. an ACL that does
        # not admit the container network) surfaces as EAI_FAIL.
        pytest.param(socket.gaierror(socket.EAI_FAIL, "non-recoverable"), id="EAI_FAIL"),
        pytest.param(socket.gaierror(socket.EAI_SYSTEM, "system error"), id="EAI_SYSTEM"),
        pytest.param(OSError(24, "Too many open files"), id="OSError"),
        pytest.param(socket.herror(1, "unknown host"), id="herror"),
    ]


@pytest.mark.parametrize("raised", _permanent_resolver_failures())
async def test_known_permanent_dns_failure_strikes_and_pushes(db, raised):
    """Only a definite 'no such host / no address' answer is stream evidence."""
    error = _resolver_failure(raised)
    assert error.transient is False
    _seed(db, status="success", failures=THRESHOLD - 1)
    client = AsyncMock()
    client.get_stream.return_value = {"id": STREAM_ID, "stream_stats": {"alive": True}}
    prober = _prober(client)
    prober._run_ffprobe = AsyncMock(side_effect=error)

    await _probe(prober)

    row = _row(db)
    assert (row.probe_status, row.consecutive_failures) == ("failed", THRESHOLD)
    assert client.update_stream.call_args.args[1]["stream_stats"] == {"alive": False}


@pytest.mark.parametrize("raised", _transient_resolver_failures())
async def test_other_dns_failures_are_ecm_side(db, raised):
    """Resolver or local trouble must never mass-strike healthy streams."""
    error = _resolver_failure(raised)
    assert error.transient is True
    _seed(db, status="success", failures=THRESHOLD - 1)
    client = AsyncMock()
    prober = _prober(client)
    prober._run_ffprobe = AsyncMock(side_effect=error)

    await _probe(prober)

    row = _row(db)
    assert (row.probe_status, row.consecutive_failures) == ("error", THRESHOLD - 1)
    assert (await _struck_everywhere(db))["cleanup"] == 0
    client.update_stream.assert_not_called()


async def test_success_after_ecm_side_error_clears_strikes(db):
    _seed(db, status="error", failures=THRESHOLD - 1)
    client = AsyncMock()
    client.get_stream.return_value = {"id": STREAM_ID, "stream_stats": {}}
    prober = _prober(client)
    prober._run_ffprobe = AsyncMock(return_value=FFPROBE_RESULT)

    await _probe(prober)

    row = _row(db)
    assert row.probe_status == "success"
    assert row.consecutive_failures == 0
    assert row.error_message is None


async def test_stats_summary_counts_ecm_side_errors_separately(db):
    with Session(db) as session:
        session.add_all([
            StreamStats(stream_id=1, probe_status="success"),
            StreamStats(stream_id=2, probe_status="failed"),
            StreamStats(stream_id=3, probe_status="error"),
            StreamStats(stream_id=4, probe_status="error"),
        ])
        session.commit()

    summary = StreamProber.get_stats_summary()

    assert summary["error"] == 2
    assert summary["failed"] == 1
    assert summary["total"] == 4


async def test_status_mapping_is_by_exception_origin():
    """The GH-1062 tuple, except a permanent DNS failure, which is evidence."""
    for error in _ecm_side_errors():
        assert not stream_prober_module.is_probe_stream_evidence(error)
    for error in _stream_failures():
        assert stream_prober_module.is_probe_stream_evidence(error)
