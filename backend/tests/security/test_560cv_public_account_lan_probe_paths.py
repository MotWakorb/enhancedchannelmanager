"""The resdet, playback-sample and bulk-run paths refuse a public account's LAN
stream (bead 560cv, from cwa39).

Bead cwa39 refuses a stream whose address is in the LAN band when its M3U
account's server is public. Every probe runs its fetches inside
``stream_media_source(M3UAccountSource)`` in ``StreamProber.probe_stream``, so
resdet, the playback probe's sample and bulk runs were covered by reading that
code. ``test_cwa39_public_account_lan_stream.py`` drives one ``probe_stream``
call. Here each of the three paths runs on its own, through the real relay
(``validated_subprocess_input``) and the real pinned transport, with names
resolved by cwa39's scripted lookup and the socket layer an
``httpx.MockTransport`` recording every address connected to. Each test proves
the refusal, that nothing connected into the LAN and that no media process
started, and the failure category the path records:

* resdet: the probe result is an ECM-side ``error`` carrying the refusal text,
  the same reason the run's failure breakdown groups;
* the playback sample: the run report lists the stream under
  ``error_streams`` with the refusal text, and it is not counted as a failed
  start (that would mark a healthy stream unstable);
* a bulk run: the saved row is ``error`` with no strike, and the run's failure
  breakdown and history name the refusal.
"""
from __future__ import annotations

import ipaddress
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import stream_prober
from models import StreamStats
from security import ssrf, stream_outbound
from stream_prober import StreamProber
from tasks import playback_probe
from tests._outbound_pin_harness import socket_guard  # noqa: F401 -- fixture
from tests.security.test_cwa39_public_account_lan_stream import (
    CDN_IP,
    PUBLIC_ACCOUNT,
    REFUSED,
    _resolve,
)
from tests.unit.test_playback_probe import (  # noqa: F401 -- fake_ffmpeg is a fixture
    CHANNEL,
    _account as _playback_account,
    _make_task,
    fake_ffmpeg,
)

pytestmark = pytest.mark.usefixtures("vlc_stream_user_agent")

LAN_IP = "192.168.1.66"
LAN_URL = "http://xteve.lan/live.ts"
PUBLIC_SERVER = "http://provider.example:8080"


@pytest.fixture(autouse=True)
def _lan_friendly(monkeypatch, socket_guard):  # noqa: F811 -- the imported fixture
    monkeypatch.setattr(
        ssrf, "_settings_reader", lambda: SimpleNamespace(ssrf_outbound_mode="lan_friendly"),
    )
    monkeypatch.setattr(stream_outbound, "DNS_RETRY_DELAYS", (0.0, 0.0))
    monkeypatch.setattr(ssrf, "_resolve", _resolve)


class _Upstream:
    """The socket layer: records each address connected to, serves bytes."""

    def __init__(self):
        self.connected_to: list[str] = []

    def handler(self, request):
        self.connected_to.append(request.url.host)
        return httpx.Response(200, headers={"Content-Type": "video/mp2t"},
                              content=b"\x47" * 188, request=request)


@pytest.fixture
def upstream():
    serving = _Upstream()
    pinned = stream_outbound.SSRFPinnedTransport
    with patch.object(stream_outbound, "SSRFPinnedTransport", side_effect=lambda **kwargs: pinned(
        inner_factory=lambda: httpx.MockTransport(serving.handler), **kwargs
    )):
        yield serving


def _connected_into_the_lan(upstream) -> list[str]:
    return [
        host for host in upstream.connected_to
        if ipaddress.ip_address(host).is_private
    ]


# -- resdet -----------------------------------------------------------------------


class _FakeFfprobe:
    returncode = 0

    async def communicate(self):
        return b'{"streams": [{"codec_type": "video", "width": 1, "height": 1}], "format": {}}', b""


async def test_resdet_refuses_a_lan_hop_of_a_public_accounts_stream(upstream, monkeypatch, tmp_path):
    """ffprobe's hop reaches the public CDN; the name then answers with a LAN
    address, and resdet's own fetch is refused before it connects or spawns."""
    answers = {"rebind.example": [[CDN_IP], [LAN_IP]]}

    def rebinding(host, port):
        if host in answers:
            queue = answers[host]
            return [ipaddress.ip_address(a) for a in (queue.pop(0) if len(queue) > 1 else queue[0])]
        return _resolve(host, port)

    monkeypatch.setattr(ssrf, "_resolve", rebinding)
    url = "http://rebind.example/live.ts"
    prober = StreamProber(MagicMock(), use_resdet_for_resolution=True,
                          _resdet_lock_path=tmp_path / "resdet.lock")
    prober._save_probe_result = MagicMock(
        side_effect=lambda *args, **kwargs: {"probe_status": args[3], "error_message": args[4]},
    )
    prober._push_stats_to_dispatcharr = AsyncMock()
    prober._measure_stream_bitrate = AsyncMock(return_value=None)
    stream = {"id": 42, "url": url, "m3u_account": PUBLIC_ACCOUNT["id"]}
    prober.client.get_stream = AsyncMock(return_value=dict(stream))
    prober.client.get_m3u_accounts = AsyncMock(return_value=[deepcopy(PUBLIC_ACCOUNT)])
    prober.client.get_channel_stats = AsyncMock(return_value={"channels": []})
    resdet = AsyncMock(wraps=prober._run_resdet_pipeline)
    prober._run_resdet_pipeline = resdet

    spawned: list[str] = []

    async def spawn(*argv, **kwargs):
        spawned.append(argv[0])
        if argv[0] == "ffprobe":
            return _FakeFfprobe()
        raise AssertionError(f"{argv[0]} must not start")

    with patch.object(stream_prober.asyncio, "create_subprocess_exec", side_effect=spawn):
        result = await prober.probe_stream(42, url, "Channel", stream=stream)

    resdet.assert_awaited_once()  # resdet ran, and its own hop was refused
    assert result == {"probe_status": "error", "error_message": REFUSED}
    assert spawned == ["ffprobe"]
    assert upstream.connected_to == [CDN_IP]
    assert _connected_into_the_lan(upstream) == []
    prober._probe_failed_streams = [{"error": result["error_message"]}]
    assert prober._failure_breakdown() == [{"reason": REFUSED, "count": 1}]


# -- the playback probe's sample ----------------------------------------------------


@pytest.fixture
def playback_env(test_session, monkeypatch, fake_ffmpeg):  # noqa: F811 -- the imported fixture
    """The playback task's collaborators that are not under test; the relay is real."""
    monkeypatch.setattr(playback_probe, "get_session", lambda: test_session)
    monkeypatch.setattr(playback_probe, "VIEWER_POLL_SECONDS", 0.05)
    monkeypatch.setattr(
        playback_probe.BandwidthTracker, "get_top_watched_channels",
        staticmethod(lambda limit=10, sort_by="views": [{"channel_id": CHANNEL["uuid"]}]),
    )
    resolver = MagicMock()
    resolver.return_value.resolve = AsyncMock(return_value="TestAgent/1.0")
    monkeypatch.setattr(playback_probe, "StreamUserAgentResolver", resolver)
    return SimpleNamespace(session=test_session, ffmpeg_started=fake_ffmpeg)


def _playback_prober(stream: dict) -> StreamProber:
    account = _playback_account()
    account["server_url"] = PUBLIC_SERVER
    client = MagicMock()
    client.get_m3u_accounts = AsyncMock(return_value=[account])
    client.get_channel_stats = AsyncMock(return_value={"channels": []})
    client.get_channels = AsyncMock(return_value={"results": [CHANNEL], "next": None})
    client.get_channel_streams = AsyncMock(return_value=[stream])
    client.get_stream = AsyncMock(side_effect=lambda stream_id: deepcopy(stream))
    return StreamProber(client, probe_capacity_wait_timeout=0)


async def test_playback_sample_refuses_a_lan_stream_of_a_public_account(playback_env, upstream):
    stream = {"id": 101, "name": "NPO 1 HD", "url": LAN_URL, "m3u_account": 1}
    playback_env.session.add(StreamStats(stream_id=101, stream_name="NPO 1 HD", probe_status="success"))
    playback_env.session.commit()

    result = await _make_task(_playback_prober(stream)).execute()

    assert result.details["error_streams"] == [{"id": 101, "name": "NPO 1 HD", "error": REFUSED}]
    assert result.details["sampled_streams"] == []
    assert upstream.connected_to == []
    assert not playback_env.ffmpeg_started.exists()
    # A policy refusal is not a failed start: the stream is not marked unstable.
    row = playback_env.session.query(StreamStats).filter_by(stream_id=101).one()
    assert (row.playback_samples, row.playback_start_failures) == (None, 0)


# -- a bulk run --------------------------------------------------------------------


async def test_bulk_run_refuses_a_lan_stream_of_a_public_account(
    upstream, test_session, monkeypatch, tmp_path
):
    monkeypatch.setattr(stream_prober, "get_session", lambda: test_session)
    monkeypatch.setattr(stream_prober, "PROBE_HISTORY_FILE", tmp_path / "probe_history.json")
    test_session.add(StreamStats(stream_id=42, stream_name="Channel", probe_status="success"))
    test_session.commit()

    stream = {"id": 42, "name": "Channel", "url": LAN_URL, "m3u_account": PUBLIC_ACCOUNT["id"]}
    client = MagicMock()
    client.get_streams = AsyncMock(return_value={"results": [dict(stream)], "next": None})
    client.get_stream = AsyncMock(return_value=dict(stream))
    client.get_m3u_accounts = AsyncMock(return_value=[deepcopy(PUBLIC_ACCOUNT)])
    client.get_channel_stats = AsyncMock(return_value={"channels": []})
    prober = StreamProber(client)
    prober._create_probe_notification = AsyncMock()
    prober._update_probe_notification = AsyncMock()
    prober._finalize_probe_notification = AsyncMock()
    prober._push_stats_to_dispatcharr = AsyncMock()
    prober.auto_reorder_after_probe = False

    with patch.object(stream_prober.asyncio, "create_subprocess_exec", AsyncMock()) as spawn:
        envelope = await prober.probe_streams_by_ids([42])

    assert envelope["failed"] == 1 and envelope["success"] == 0, envelope
    assert upstream.connected_to == []
    spawn.assert_not_called()
    assert prober._probe_failed_streams == [
        {"id": 42, "name": "Channel", "url": LAN_URL, "error": REFUSED}
    ]
    assert prober._failure_breakdown() == [{"reason": REFUSED, "count": 1}]
    assert prober._probe_history[0]["failure_breakdown"] == [{"reason": REFUSED, "count": 1}]
    # ECM-side error: no strike against the stream.
    test_session.expire_all()
    row = test_session.query(StreamStats).filter_by(stream_id=42).one()
    assert (row.probe_status, row.error_message, row.consecutive_failures) == ("error", REFUSED, 0)
