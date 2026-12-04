"""Probe health state pushed into Dispatcharr ``stream_stats`` (GH #1062).

With **Reflect stream stats to Dispatcharr** on, ECM writes two keys that
downstream consumers (Dispatcharr ``stats_metric`` ordering rules, Teamarr's
``measured_dead_or_blank``) read:

* ``alive``: ``True`` on every successful probe; ``False`` once a stream's
  consecutive probe failures reach the strike threshold (never on a single
  failure, never for skipped / capacity-deferred / cancelled probes).
* ``blank_detected``: the definitive black-screen result of a successful probe
  or of the Black Screen Scan task; never written for an indeterminate result.

Health-only writes are change-only: no PATCH when Dispatcharr already holds the
values, and no GET either when this process already confirmed them.

The Dispatcharr client is mocked; the payload shape mirrors the existing
GET-merge-PATCH contract in ``test_stream_prober_push.py``.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from stream_prober import StreamProber
from tests.unit.test_black_screen_scan_fanout import scan_env  # noqa: F401 - pytest fixture
from tests.unit.test_stream_probe_capacity import (  # noqa: F401 - pytest fixtures
    capacity_probe,
    unlimited_probe,
)

pytestmark = pytest.mark.asyncio

TECH = {
    "resolution": "1920x1080",
    "fps": "25",
    "video_codec": "h264",
    "audio_codec": "aac",
    "audio_channels": 2,
    "video_bitrate": 5000000,
    "stream_type": None,
}


def _settings(push=True, strike_threshold=3):
    # stream_user_agent: the probe path's UA resolver reads it from the same
    # patched get_settings(); "vlc" needs no Dispatcharr reads.
    return SimpleNamespace(
        push_stream_stats_to_dispatcharr=push, strike_threshold=strike_threshold,
        stream_user_agent="vlc",
    )


def _client(stream_stats=None):
    client = AsyncMock()
    client.get_stream.return_value = {"id": 42, "stream_stats": dict(stream_stats or {})}
    return client


def _failed(consecutive_failures, status="failed"):
    return {"probe_status": status, "consecutive_failures": consecutive_failures}


def _sent_stats(client):
    sent_id, payload = client.update_stream.await_args.args
    assert sent_id == 42
    return payload


# ---------------------------------------------------------------------------
# Failure path: strike threshold
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("status", ["failed", "timeout"])
async def test_failure_reaching_strike_threshold_pushes_alive_false_and_preserves_keys(status):
    client = _client({"pixel_format": "yuv420p", "audio_bitrate": 128000, "alive": True})
    prober = StreamProber(client=client)

    with patch("config.get_settings", return_value=_settings(strike_threshold=3)):
        await prober._push_stats_to_dispatcharr(42, _failed(3, status))

    client.get_stream.assert_awaited_once_with(42)
    client.update_stream.assert_awaited_once()
    payload = _sent_stats(client)
    assert payload["stream_stats"] == {
        "pixel_format": "yuv420p", "audio_bitrate": 128000, "alive": False,
    }
    # A failure carries no fresh tech measurement, so the tech-stats timestamp
    # is left alone.
    assert "stream_stats_updated_at" not in payload


async def test_failure_beyond_strike_threshold_still_pushes_alive_false():
    """Reaching is >=, so a push lost at the threshold is retried next failure."""
    client = _client({})
    prober = StreamProber(client=client)

    with patch("config.get_settings", return_value=_settings(strike_threshold=3)):
        await prober._push_stats_to_dispatcharr(42, _failed(5))

    assert _sent_stats(client)["stream_stats"] == {"alive": False}


@pytest.mark.parametrize("failures", [0, 1, 2])
async def test_failure_below_strike_threshold_makes_no_calls(failures):
    client = _client({"alive": True})
    prober = StreamProber(client=client)

    with patch("config.get_settings", return_value=_settings(strike_threshold=3)):
        await prober._push_stats_to_dispatcharr(42, _failed(failures))

    client.get_stream.assert_not_called()
    client.update_stream.assert_not_called()


async def test_failure_with_strike_rule_disabled_makes_no_calls():
    """strike_threshold 0 disables the strike rule, so no stream is ever 'dead'."""
    client = _client({})
    prober = StreamProber(client=client)

    with patch("config.get_settings", return_value=_settings(strike_threshold=0)):
        await prober._push_stats_to_dispatcharr(42, _failed(50))

    client.get_stream.assert_not_called()
    client.update_stream.assert_not_called()


@pytest.mark.parametrize("status", ["skipped", "cancelled", "pending", None])
async def test_non_measurement_statuses_never_push(status):
    client = _client({})
    prober = StreamProber(client=client)

    with patch("config.get_settings", return_value=_settings(strike_threshold=1)):
        await prober._push_stats_to_dispatcharr(
            42, {"probe_status": status, "consecutive_failures": 9},
        )

    client.get_stream.assert_not_called()
    client.update_stream.assert_not_called()


# ---------------------------------------------------------------------------
# Success path: recovery
# ---------------------------------------------------------------------------

async def test_success_pushes_alive_true_and_clears_blank_detected():
    client = _client({"alive": False, "blank_detected": True, "pixel_format": "yuv420p"})
    prober = StreamProber(client=client)

    with patch("config.get_settings", return_value=_settings()):
        await prober._push_stats_to_dispatcharr(
            42, {"probe_status": "success", **TECH}, blank_detected=False,
        )

    merged = _sent_stats(client)["stream_stats"]
    assert merged["alive"] is True
    assert merged["blank_detected"] is False
    assert merged["pixel_format"] == "yuv420p"
    assert merged["video_codec"] == "h264"


async def test_success_with_black_screen_pushes_blank_detected_true():
    client = _client({})
    prober = StreamProber(client=client)

    with patch("config.get_settings", return_value=_settings()):
        await prober._push_stats_to_dispatcharr(
            42, {"probe_status": "success", **TECH}, blank_detected=True,
        )

    merged = _sent_stats(client)["stream_stats"]
    assert merged["alive"] is True
    assert merged["blank_detected"] is True


async def test_success_without_definitive_black_screen_leaves_blank_detected_alone():
    """Detection off or indeterminate (None): keep whatever Dispatcharr has."""
    client = _client({"blank_detected": True})
    prober = StreamProber(client=client)

    with patch("config.get_settings", return_value=_settings()):
        await prober._push_stats_to_dispatcharr(42, {"probe_status": "success", **TECH})

    merged = _sent_stats(client)["stream_stats"]
    assert merged["alive"] is True
    assert merged["blank_detected"] is True


async def test_success_ignores_stored_is_black_screen_in_ecm_stats():
    """The saved row's is_black_screen may be stale; only the probe's own result counts."""
    client = _client({})
    prober = StreamProber(client=client)

    with patch("config.get_settings", return_value=_settings()):
        await prober._push_stats_to_dispatcharr(
            42, {"probe_status": "success", "is_black_screen": True, **TECH},
        )

    assert "blank_detected" not in _sent_stats(client)["stream_stats"]


async def test_success_with_unchanged_health_and_no_tech_stats_makes_no_patch():
    client = _client({"alive": True, "blank_detected": False})
    prober = StreamProber(client=client)

    with patch("config.get_settings", return_value=_settings()):
        await prober._push_stats_to_dispatcharr(
            42, {"probe_status": "success"}, blank_detected=False,
        )

    client.get_stream.assert_awaited_once_with(42)
    client.update_stream.assert_not_called()


# ---------------------------------------------------------------------------
# Change detection
# ---------------------------------------------------------------------------

async def test_unchanged_failure_state_is_not_patched():
    client = _client({"alive": False, "resolution": "1280x720"})
    prober = StreamProber(client=client)

    with patch("config.get_settings", return_value=_settings(strike_threshold=3)):
        await prober._push_stats_to_dispatcharr(42, _failed(3))

    client.get_stream.assert_awaited_once_with(42)
    client.update_stream.assert_not_called()


async def test_repeated_failures_after_confirmed_state_make_no_calls():
    """Once alive:false is written (or seen), later failures cost nothing."""
    client = _client({})
    prober = StreamProber(client=client)

    with patch("config.get_settings", return_value=_settings(strike_threshold=3)):
        await prober._push_stats_to_dispatcharr(42, _failed(3))
        await prober._push_stats_to_dispatcharr(42, _failed(4))
        await prober._push_stats_to_dispatcharr(42, _failed(5))

    assert client.get_stream.await_count == 1
    assert client.update_stream.await_count == 1


async def test_recovery_after_failure_state_is_pushed_and_failure_after_recovery_is_pushed_again():
    client = _client({})
    prober = StreamProber(client=client)

    with patch("config.get_settings", return_value=_settings(strike_threshold=1)):
        await prober._push_stats_to_dispatcharr(42, _failed(1))
        client.get_stream.return_value = {"id": 42, "stream_stats": {"alive": False}}
        await prober._push_stats_to_dispatcharr(42, {"probe_status": "success", **TECH})
        assert _sent_stats(client)["stream_stats"]["alive"] is True
        client.get_stream.return_value = {"id": 42, "stream_stats": {"alive": True}}
        await prober._push_stats_to_dispatcharr(42, _failed(1))

    assert _sent_stats(client)["stream_stats"] == {"alive": False}
    assert client.update_stream.await_count == 3


async def test_failed_patch_is_not_remembered_as_written():
    client = _client({})
    client.update_stream.side_effect = [Exception("patch failed"), None]
    prober = StreamProber(client=client)

    with patch("config.get_settings", return_value=_settings(strike_threshold=1)):
        await prober._push_stats_to_dispatcharr(42, _failed(1))
        await prober._push_stats_to_dispatcharr(42, _failed(2))

    assert client.get_stream.await_count == 2
    assert client.update_stream.await_count == 2


async def test_failed_get_makes_no_patch_and_is_swallowed():
    client = _client({})
    client.get_stream.side_effect = Exception("boom")
    prober = StreamProber(client=client)

    with patch("config.get_settings", return_value=_settings(strike_threshold=1)):
        await prober._push_stats_to_dispatcharr(42, _failed(1))

    client.update_stream.assert_not_called()


async def test_turning_the_setting_off_forgets_confirmed_state():
    """Off then on again re-reads Dispatcharr instead of trusting old memory."""
    client = _client({})
    prober = StreamProber(client=client)

    with patch("config.get_settings", return_value=_settings(strike_threshold=1)):
        await prober._push_stats_to_dispatcharr(42, _failed(1))
    with patch("config.get_settings", return_value=_settings(push=False, strike_threshold=1)):
        await prober._push_stats_to_dispatcharr(42, _failed(2))
    with patch("config.get_settings", return_value=_settings(strike_threshold=1)):
        await prober._push_stats_to_dispatcharr(42, _failed(3))

    assert client.get_stream.await_count == 2


# ---------------------------------------------------------------------------
# Setting off: no calls at all
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("stats,blank", [
    (_failed(10), None),
    ({"probe_status": "success", **TECH}, True),
    ({"probe_status": "success"}, False),
])
async def test_setting_off_makes_no_calls(stats, blank):
    client = _client({})
    prober = StreamProber(client=client)

    with patch("config.get_settings", return_value=_settings(push=False, strike_threshold=1)):
        await prober._push_stats_to_dispatcharr(42, stats, blank_detected=blank)
        await prober.push_blank_detected_to_dispatcharr(42, True)

    client.get_stream.assert_not_called()
    client.update_stream.assert_not_called()


# ---------------------------------------------------------------------------
# Black Screen Scan push helper
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("is_black", [True, False])
async def test_blank_detected_push_writes_only_that_key(is_black):
    client = _client({"alive": True, "resolution": "1920x1080"})
    prober = StreamProber(client=client)

    with patch("config.get_settings", return_value=_settings()):
        await prober.push_blank_detected_to_dispatcharr(42, is_black)

    payload = _sent_stats(client)
    assert payload["stream_stats"] == {
        "alive": True, "resolution": "1920x1080", "blank_detected": is_black,
    }
    assert "stream_stats_updated_at" not in payload


async def test_blank_detected_push_refuses_indeterminate_result():
    client = _client({"blank_detected": True})
    prober = StreamProber(client=client)

    with patch("config.get_settings", return_value=_settings()):
        await prober.push_blank_detected_to_dispatcharr(42, None)

    client.get_stream.assert_not_called()
    client.update_stream.assert_not_called()


async def test_blank_detected_push_skips_unchanged_value():
    client = _client({"blank_detected": False})
    prober = StreamProber(client=client)

    with patch("config.get_settings", return_value=_settings()):
        await prober.push_blank_detected_to_dispatcharr(42, False)
        await prober.push_blank_detected_to_dispatcharr(42, False)

    assert client.get_stream.await_count == 1
    client.update_stream.assert_not_called()


# ---------------------------------------------------------------------------
# Probe path wiring (_probe_stream_admitted)
# ---------------------------------------------------------------------------

def _admitted_prober(saved):
    prober = StreamProber(client=AsyncMock())
    prober._push_stats_to_dispatcharr = AsyncMock()
    prober._save_probe_result = MagicMock(return_value=saved)
    prober._measure_stream_bitrate = AsyncMock(return_value=None)
    return prober


@pytest.mark.usefixtures("vlc_stream_user_agent")
@pytest.mark.parametrize("error", [Exception("ffprobe died"), asyncio.TimeoutError()])
async def test_failed_probe_hands_saved_failure_to_push(error):
    saved = _failed(3, "timeout" if isinstance(error, asyncio.TimeoutError) else "failed")
    prober = _admitted_prober(saved)
    prober._run_ffprobe = AsyncMock(side_effect=error)

    result = await prober._probe_stream_admitted(
        42, "https://provider.invalid/live.ts", "S", stream={"id": 42},
    )

    assert result is saved
    prober._push_stats_to_dispatcharr.assert_awaited_once_with(42, saved)


def _non_evidence_errors():
    from security.ssrf import DNSResolutionError, SSRFError
    from stream_prober import (
        PROBE_SEGMENT_TYPE_REFUSED,
        ProbeRelayPolicyError,
        ResolutionDetectionError,
    )
    from stream_user_agent import StreamUserAgentError

    return [
        SSRFError("Blocked by ECM outbound policy"),
        DNSResolutionError(transient=True),  # resolver trouble, not the stream
        StreamUserAgentError("Dispatcharr stream settings unavailable"),
        ResolutionDetectionError("resdet timed out"),
        ProbeRelayPolicyError(PROBE_SEGMENT_TYPE_REFUSED),
    ]


@pytest.mark.usefixtures("vlc_stream_user_agent")
@pytest.mark.parametrize("error", _non_evidence_errors(), ids=lambda e: type(e).__name__)
async def test_ecm_side_failure_at_strike_threshold_never_pushes_alive_false(error):
    """ECM policy, Dispatcharr API and resdet failures are not stream evidence.

    The row is saved as "error", which never counts toward the strike rule
    (q7yir), and Dispatcharr must not be told the stream was measured dead.
    The saved row is mocked here as a struck failure to prove the push is
    gated on the error's origin, not only on the saved status.
    """
    client = _client({"alive": True})
    prober = StreamProber(client=client)
    prober._save_probe_result = MagicMock(return_value=_failed(3))
    prober._measure_stream_bitrate = AsyncMock(return_value=None)
    prober._run_ffprobe = AsyncMock(side_effect=error)

    with patch("config.get_settings", return_value=_settings(strike_threshold=3)):
        result = await prober._probe_stream_admitted(
            42, "https://provider.invalid/live.ts", "S", stream={"id": 42},
        )

    assert result["probe_status"] == "failed"
    prober._save_probe_result.assert_called_once()
    assert prober._save_probe_result.call_args.args[3] == "error"
    client.get_stream.assert_not_called()
    client.update_stream.assert_not_called()


@pytest.mark.usefixtures("vlc_stream_user_agent")
@pytest.mark.parametrize("error", [
    asyncio.TimeoutError(),
    __import__("stream_prober").ProbeNetworkRouteError("Provider connection failed"),
    RuntimeError("ffprobe exited 1"),
    # Permanent DNS failure (expired/rotated provider domain) is stream
    # evidence (q7yir review F1).
    __import__("security.ssrf", fromlist=["DNSResolutionError"]).DNSResolutionError(transient=False),
    __import__("stream_prober").ProbeStreamContentError(
        __import__("stream_prober").PROBE_SEGMENT_NOT_MEDIA
    ),
], ids=["timeout", "network_route", "ffprobe", "dns_permanent", "segment_not_media"])
async def test_stream_failure_at_strike_threshold_pushes_alive_false(error):
    client = _client({"alive": True})
    prober = StreamProber(client=client)
    status = "timeout" if isinstance(error, asyncio.TimeoutError) else "failed"
    prober._save_probe_result = MagicMock(return_value=_failed(3, status))
    prober._measure_stream_bitrate = AsyncMock(return_value=None)
    prober._run_ffprobe = AsyncMock(side_effect=error)

    with patch("config.get_settings", return_value=_settings(strike_threshold=3)):
        await prober._probe_stream_admitted(
            42, "https://provider.invalid/live.ts", "S", stream={"id": 42},
        )

    assert _sent_stats(client)["stream_stats"] == {"alive": False}


async def test_probe_without_url_hands_saved_failure_to_push():
    saved = _failed(3)
    prober = _admitted_prober(saved)

    result = await prober._probe_stream_admitted(42, None, "S")

    assert result is saved
    prober._push_stats_to_dispatcharr.assert_awaited_once_with(42, saved)


@pytest.mark.usefixtures("vlc_stream_user_agent")
@pytest.mark.parametrize("enabled,detected,expected", [
    (True, True, True),
    (True, False, False),
    (True, None, None),
    (False, None, None),
])
async def test_successful_probe_hands_definitive_black_screen_result_to_push(enabled, detected, expected):
    saved = {"probe_status": "success", **TECH}
    prober = _admitted_prober(saved)
    prober.black_screen_detection_enabled = enabled
    prober._run_ffprobe = AsyncMock(return_value={"streams": []})
    prober._detect_black_screen = AsyncMock(return_value=detected)

    await prober._probe_stream_admitted(
        42, "https://provider.invalid/live.ts", "S", stream={"id": 42},
    )

    prober._push_stats_to_dispatcharr.assert_awaited_once_with(42, saved, blank_detected=expected)


@pytest.mark.usefixtures("vlc_stream_user_agent")
@pytest.mark.parametrize("why", ["capacity", "cancelled"])
async def test_skipped_probe_never_pushes_failure_state(capacity_probe, why):
    """A capacity-deferred or cancelled probe is not a measurement: no write."""
    from tests.unit.test_stream_probe_capacity import URL, viewers

    prober, _, _ = capacity_probe
    prober._push_stats_to_dispatcharr = StreamProber._push_stats_to_dispatcharr.__get__(prober)
    kwargs = {}
    if why == "capacity":
        viewers(prober, 2)
    else:
        kwargs["_cancel_check"] = lambda: True

    with patch("config.get_settings", return_value=_settings(strike_threshold=1)):
        result = await prober.probe_stream(7, URL, "Test", **kwargs)

    assert result["probe_status"] == "skipped"
    prober._save_probe_result.assert_not_called()
    prober.client.update_stream.assert_not_called()


# ---------------------------------------------------------------------------
# Black Screen Scan task wiring
# ---------------------------------------------------------------------------

async def test_scan_pushes_definitive_results_only(scan_env):
    from tests.unit.test_black_screen_scan_fanout import _scan

    prober, _, load = scan_env
    streams = load(3, account_ids=(11,))
    verdicts = dict(zip((s["id"] for s in streams), (True, False, None)))

    async def detect(url, *, stream_id, **kwargs):
        return verdicts[stream_id]

    prober._detect_black_screen = detect
    prober.push_blank_detected_to_dispatcharr = AsyncMock()

    await _scan(prober).execute()

    pushed = {c.args for c in prober.push_blank_detected_to_dispatcharr.await_args_list}
    assert pushed == {(sid, v) for sid, v in verdicts.items() if v is not None}


async def test_scan_deferred_streams_are_not_pushed(scan_env):
    from tests.unit.test_black_screen_scan_fanout import _saturate, _scan

    prober, state, load = scan_env
    load(2, account_ids=(11,))
    _saturate(prober, 11, wait=0)
    prober.push_blank_detected_to_dispatcharr = AsyncMock()

    result = await _scan(prober).execute()

    assert result.error == "PROBE_DEFERRED"
    assert not state["detected"]
    prober.push_blank_detected_to_dispatcharr.assert_not_awaited()


async def test_scan_with_setting_off_makes_no_dispatcharr_writes(scan_env):
    from tests.unit.test_black_screen_scan_fanout import _scan

    prober, _, load = scan_env
    load(3, account_ids=(11,))

    async def detect(url, *, stream_id, **kwargs):
        return True

    prober._detect_black_screen = detect

    with patch("config.get_settings", return_value=_settings(push=False)):
        await _scan(prober).execute()

    prober.client.update_stream.assert_not_called()


async def test_black_screen_only_probe_never_pushes():
    prober = _admitted_prober({})
    prober._detect_black_screen = AsyncMock(return_value=True)

    await prober._probe_stream_admitted(
        42, "https://provider.invalid/live.ts", "S", black_screen_only=True,
    )

    prober._push_stats_to_dispatcharr.assert_not_awaited()
