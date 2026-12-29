"""Tests for multi-source attribution surfaces on the Stats API.

bd-r5f0c.4 (parent epic bd-r5f0c) — extends the bd-fm23o Emby-only
suite (``test_stats_emby.py``) to cover Plex + Jellyfin attribution.

Covers the operator-visible read APIs that expose multi-source
attribution:

* ``/api/stats/channels`` (Active Channels): per-channel
  ``emby_user_name`` + ``plex_user_name`` + ``jellyfin_user_name``
  fields populated when the respective resolver attributes a client.
* ``/api/stats/watch-time``: ``attribution_source`` precedence is
  ``"emby" > "plex" > "jellyfin" > "dispatcharr"`` (bd-r5f0c.4
  spec).
* Existing ``emby_user_name`` field path is UNCHANGED — the
  bd-fm23o tests in ``test_stats_emby.py`` are the regression target
  for that and they must stay green.

The :func:`_pick_display_name_and_source` precedence function is
unit-tested below at the pure-function level (no HTTP round-trip
needed for the seven precedence ordered sub-cases).

Synthetic identities only — ``docs/security/threat_model_stats_v2.md``
§7.7.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from models import SessionTelemetry
from routers.stats import _pick_display_name_and_source
from services.emby_resolver import EmbyAttribution
from services.jellyfin_resolver import JellyfinAttribution


def _ms(dt: datetime) -> int:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _add_telemetry(
    session,
    *,
    user_id,
    channel_id: str,
    observed_at_ms: int,
    poll_interval_ms: int = 10_000,
    session_id: str | None = None,
    dispatcharr_username: str | None = None,
    emby_user_id: str | None = None,
    emby_user_name: str | None = None,
    plex_user_id: str | None = None,
    plex_user_name: str | None = None,
    jellyfin_user_id: str | None = None,
    jellyfin_user_name: str | None = None,
) -> None:
    """Insert one ``session_telemetry`` row with optional per-source fields."""
    session.add(
        SessionTelemetry(
            session_id=session_id
            or f"sess-u{user_id}-{channel_id}-{observed_at_ms}",
            observed_at=observed_at_ms,
            user_id=user_id,
            dispatcharr_username=dispatcharr_username,
            provider_id=None,
            channel_id=channel_id,
            bytes_delta=1000,
            buffer_event_count=0,
            poll_interval_ms=poll_interval_ms,
            stream_id=None,
            stream_name=None,
            emby_user_id=emby_user_id,
            emby_user_name=emby_user_name,
            plex_user_id=plex_user_id,
            plex_user_name=plex_user_name,
            jellyfin_user_id=jellyfin_user_id,
            jellyfin_user_name=jellyfin_user_name,
        )
    )


# ---------------------------------------------------------------------------
# _pick_display_name_and_source — pure-function precedence tests
# ---------------------------------------------------------------------------


class TestPickDisplayNameAndSourcePrecedence:
    """The precedence is Emby > Plex > Jellyfin > Dispatcharr (bd-r5f0c.4).

    Each case below pins one rung of the precedence ladder. Together
    they enumerate every spill case the W8 regression matrix will
    exercise end-to-end.
    """

    def test_emby_wins_when_present(self):
        name, source = _pick_display_name_and_source(
            emby_user_name="alice@emby",
            plex_user_name="alice@plex",
            jellyfin_user_name="alice@jellyfin",
            dispatcharr_username="alice@dispatcharr",
        )
        assert (name, source) == ("alice@emby", "emby")

    def test_plex_wins_over_jellyfin_and_dispatcharr(self):
        name, source = _pick_display_name_and_source(
            emby_user_name=None,
            plex_user_name="alice@plex",
            jellyfin_user_name="alice@jellyfin",
            dispatcharr_username="alice@dispatcharr",
        )
        assert (name, source) == ("alice@plex", "plex")

    def test_jellyfin_wins_over_dispatcharr(self):
        name, source = _pick_display_name_and_source(
            emby_user_name=None,
            plex_user_name=None,
            jellyfin_user_name="alice@jellyfin",
            dispatcharr_username="alice@dispatcharr",
        )
        assert (name, source) == ("alice@jellyfin", "jellyfin")

    def test_falls_back_to_dispatcharr_when_no_media_source(self):
        name, source = _pick_display_name_and_source(
            emby_user_name=None,
            plex_user_name=None,
            jellyfin_user_name=None,
            dispatcharr_username="alice@dispatcharr",
        )
        assert (name, source) == ("alice@dispatcharr", "dispatcharr")

    def test_dispatcharr_when_everything_none(self):
        name, source = _pick_display_name_and_source(
            emby_user_name=None,
            plex_user_name=None,
            jellyfin_user_name=None,
            dispatcharr_username=None,
        )
        # Legacy "Unknown viewer" case — both fields null.
        assert (name, source) == (None, "dispatcharr")

    def test_back_compat_signature_emby_only(self):
        """bd-fm23o callers that pass only ``emby_user_name`` +
        ``dispatcharr_username`` (no plex/jellyfin kwargs) still
        resolve correctly — the new kwargs default to ``None``."""
        name, source = _pick_display_name_and_source(
            emby_user_name="alice@emby",
            dispatcharr_username="alice@dispatcharr",
        )
        assert (name, source) == ("alice@emby", "emby")

    def test_back_compat_signature_dispatcharr_only(self):
        name, source = _pick_display_name_and_source(
            emby_user_name=None,
            dispatcharr_username="alice@dispatcharr",
        )
        assert (name, source) == ("alice@dispatcharr", "dispatcharr")


# ---------------------------------------------------------------------------
# Active Channels — per-channel attribution from each source
# ---------------------------------------------------------------------------


def _enabled_all_sources_settings():
    """A settings stub with every media source enabled — for the
    ``_enrich_channels_with_attribution`` path."""
    settings = MagicMock()
    settings.emby_enabled = True
    settings.emby_base_url = "http://192.168.1.50:8096"
    settings.emby_api_key = "emby-key"
    settings.plex_enabled = True
    settings.plex_base_url = "http://192.168.1.50:32400"
    settings.plex_token = "plex-token"
    settings.jellyfin_enabled = True
    settings.jellyfin_base_url = "http://192.168.1.50:8096"
    settings.jellyfin_api_key = "jellyfin-key"
    return settings


def _enabled_plex_only_settings():
    settings = MagicMock()
    settings.emby_enabled = False
    settings.emby_base_url = ""
    settings.emby_api_key = ""
    settings.plex_enabled = True
    settings.plex_base_url = "http://192.168.1.50:32400"
    settings.plex_token = "plex-token"
    settings.jellyfin_enabled = False
    settings.jellyfin_base_url = ""
    settings.jellyfin_api_key = ""
    return settings


def _all_disabled_settings():
    settings = MagicMock()
    settings.emby_enabled = False
    settings.emby_base_url = ""
    settings.emby_api_key = ""
    settings.plex_enabled = False
    settings.plex_base_url = ""
    settings.plex_token = ""
    settings.jellyfin_enabled = False
    settings.jellyfin_base_url = ""
    settings.jellyfin_api_key = ""
    return settings


class TestEnrichChannelsWithAttribution:
    """``_enrich_channels_with_attribution`` mutates the channels list
    in place, adding three nullable ``*_user_name`` fields per channel
    and per client."""

    @pytest.mark.asyncio
    async def test_all_three_sources_populate_when_all_enabled(self):
        """All three resolvers match the same channel/client → all
        three ``*_user_name`` fields populated on the channel AND on
        each client entry."""
        from routers.stats import _enrich_channels_with_attribution

        channels = [
            {
                "channel_id": "ch-1",
                "channel_name": "ESPN",
                "channel_number": 408,
                "stream_name": "US: ESPN FHD",
                "clients": [{"ip_address": "192.168.1.50"}],
            }
        ]

        emby_attr = EmbyAttribution(user_id="e-uid", user_name="emby-alice")
        jellyfin_attr = JellyfinAttribution(user_id="j-uid", user_name="jellyfin-alice")
        with patch("config.get_settings", return_value=_enabled_all_sources_settings()), \
             patch("services.emby_resolver.resolve_emby_user", AsyncMock(return_value=emby_attr)), \
             patch("services.plex_resolver.resolve_plex_user", AsyncMock(return_value="plex-alice")), \
             patch("services.jellyfin_resolver.resolve_jellyfin_user", AsyncMock(return_value=jellyfin_attr)):
            await _enrich_channels_with_attribution(channels)

        ch = channels[0]
        assert ch["emby_user_name"] == "emby-alice"
        assert ch["plex_user_name"] == "plex-alice"
        assert ch["jellyfin_user_name"] == "jellyfin-alice"
        client = ch["clients"][0]
        assert client["emby_user_name"] == "emby-alice"
        assert client["plex_user_name"] == "plex-alice"
        assert client["jellyfin_user_name"] == "jellyfin-alice"

    @pytest.mark.asyncio
    async def test_only_enabled_sources_resolved(self):
        """Plex enabled, Emby + Jellyfin disabled → only the Plex
        field populates; the other two stay None (seeded but never
        resolved)."""
        from routers.stats import _enrich_channels_with_attribution

        channels = [
            {
                "channel_id": "ch-1",
                "channel_name": "ESPN",
                "channel_number": 408,
                "stream_name": "US: ESPN FHD",
                "clients": [{"ip_address": "192.168.1.50"}],
            }
        ]

        emby_mock = AsyncMock(return_value=None)
        jellyfin_mock = AsyncMock(return_value=None)
        with patch("config.get_settings", return_value=_enabled_plex_only_settings()), \
             patch("services.emby_resolver.resolve_emby_user", emby_mock), \
             patch("services.plex_resolver.resolve_plex_user", AsyncMock(return_value="plex-only")), \
             patch("services.jellyfin_resolver.resolve_jellyfin_user", jellyfin_mock):
            await _enrich_channels_with_attribution(channels)

        # Disabled-source resolvers must NOT be called.
        emby_mock.assert_not_awaited()
        jellyfin_mock.assert_not_awaited()

        ch = channels[0]
        assert ch["plex_user_name"] == "plex-only"
        assert ch["emby_user_name"] is None
        assert ch["jellyfin_user_name"] is None

    @pytest.mark.asyncio
    async def test_keys_seeded_when_all_sources_disabled(self):
        """Every source disabled → resolvers NOT called and the three
        nullable keys are STILL seeded on each channel + client so the
        TypeScript shape contract holds (frontend can rely on key
        presence)."""
        from routers.stats import _enrich_channels_with_attribution

        channels = [
            {
                "channel_id": "ch-1",
                "channel_name": "ESPN",
                "channel_number": 408,
                "stream_name": "ESPN HD",
                "clients": [{"ip_address": "192.168.1.50"}],
            }
        ]

        emby_mock = AsyncMock()
        plex_mock = AsyncMock()
        jellyfin_mock = AsyncMock()
        with patch("config.get_settings", return_value=_all_disabled_settings()), \
             patch("services.emby_resolver.resolve_emby_user", emby_mock), \
             patch("services.plex_resolver.resolve_plex_user", plex_mock), \
             patch("services.jellyfin_resolver.resolve_jellyfin_user", jellyfin_mock):
            await _enrich_channels_with_attribution(channels)

        emby_mock.assert_not_awaited()
        plex_mock.assert_not_awaited()
        jellyfin_mock.assert_not_awaited()

        ch = channels[0]
        assert "emby_user_name" in ch and ch["emby_user_name"] is None
        assert "plex_user_name" in ch and ch["plex_user_name"] is None
        assert "jellyfin_user_name" in ch and ch["jellyfin_user_name"] is None
        client = ch["clients"][0]
        assert "emby_user_name" in client and client["emby_user_name"] is None
        assert "plex_user_name" in client and client["plex_user_name"] is None
        assert "jellyfin_user_name" in client and client["jellyfin_user_name"] is None

    @pytest.mark.asyncio
    async def test_emby_only_path_unchanged_for_regression(self):
        """Emby-only enabled (the bd-fm23o baseline) → ``emby_user_name``
        populates exactly as before, and the new ``plex_user_name`` /
        ``jellyfin_user_name`` keys exist with None values (so frontend
        consumers can detect "this source is configured but no
        attribution" vs. absent key).

        This is the existing-API regression target — operators using
        the Emby-only setup today must see exactly the same shape as
        v0.17.1-0039.
        """
        from routers.stats import _enrich_channels_with_attribution

        emby_only = MagicMock()
        emby_only.emby_enabled = True
        emby_only.emby_base_url = "http://192.168.1.50:8096"
        emby_only.emby_api_key = "emby-key"
        emby_only.plex_enabled = False
        emby_only.jellyfin_enabled = False

        channels = [
            {
                "channel_id": "ch-1",
                "channel_name": "ESPN",
                "channel_number": 408,
                "stream_name": "ESPN HD",
                "clients": [{"ip_address": "192.168.1.50"}],
            }
        ]
        emby_attr = EmbyAttribution(user_id="e-uid", user_name="emby-charlie")
        with patch("config.get_settings", return_value=emby_only), \
             patch("services.emby_resolver.resolve_emby_user", AsyncMock(return_value=emby_attr)):
            await _enrich_channels_with_attribution(channels)

        ch = channels[0]
        assert ch["emby_user_name"] == "emby-charlie"
        assert ch["plex_user_name"] is None
        assert ch["jellyfin_user_name"] is None


# ---------------------------------------------------------------------------
# /api/stats/watch-time — attribution_source reflects new precedence
# ---------------------------------------------------------------------------


class TestWatchTimePlexPrecedence:
    """``/api/stats/watch-time`` uses the new multi-source precedence
    (Emby > Plex > Jellyfin > Dispatcharr) when picking the display
    name + ``attribution_source``."""

    @pytest.mark.asyncio
    async def test_plex_wins_over_dispatcharr_when_emby_null(
        self, async_client, test_session
    ):
        """User has only Plex attribution (no Emby) → username surfaces
        as the Plex name and ``attribution_source = "plex"``."""
        observed_at = _ms(datetime(2026, 5, 17, 10, 0, 0, tzinfo=timezone.utc))
        _add_telemetry(
            test_session,
            user_id=100,
            channel_id="ch-a",
            observed_at_ms=observed_at,
            dispatcharr_username="alice@dispatcharr",
            plex_user_name="alice@plex",
        )
        test_session.commit()

        response = await async_client.get("/api/stats/watch-time")
        assert response.status_code == 200
        body = response.json()
        rows = body["data"]
        assert len(rows) == 1
        assert rows[0]["user_id"] == 100
        assert rows[0]["username"] == "alice@plex"
        assert rows[0]["attribution_source"] == "plex"

    @pytest.mark.asyncio
    async def test_jellyfin_wins_over_dispatcharr_when_emby_and_plex_null(
        self, async_client, test_session
    ):
        observed_at = _ms(datetime(2026, 5, 17, 10, 0, 0, tzinfo=timezone.utc))
        _add_telemetry(
            test_session,
            user_id=200,
            channel_id="ch-b",
            observed_at_ms=observed_at,
            dispatcharr_username="bob@dispatcharr",
            jellyfin_user_name="bob@jellyfin",
        )
        test_session.commit()

        response = await async_client.get("/api/stats/watch-time")
        body = response.json()
        rows = body["data"]
        assert len(rows) == 1
        assert rows[0]["username"] == "bob@jellyfin"
        assert rows[0]["attribution_source"] == "jellyfin"

    @pytest.mark.asyncio
    async def test_emby_still_wins_over_plex(self, async_client, test_session):
        """The existing bd-fm23o emby-wins behavior is preserved: a row
        with BOTH emby AND plex names surfaces the Emby name with
        ``attribution_source = "emby"``."""
        observed_at = _ms(datetime(2026, 5, 17, 10, 0, 0, tzinfo=timezone.utc))
        _add_telemetry(
            test_session,
            user_id=300,
            channel_id="ch-c",
            observed_at_ms=observed_at,
            dispatcharr_username="charlie@dispatcharr",
            emby_user_id="e-uid",
            emby_user_name="charlie@emby",
            plex_user_name="charlie@plex",
        )
        test_session.commit()

        response = await async_client.get("/api/stats/watch-time")
        body = response.json()
        rows = body["data"]
        assert len(rows) == 1
        assert rows[0]["username"] == "charlie@emby"
        assert rows[0]["attribution_source"] == "emby"


# ---------------------------------------------------------------------------
# bd-r5f0c.9 multi-viewer: /api/stats/channels and the in-process
# _enrich_channels_with_attribution surface the FULL viewer list per
# source in addition to the legacy singular *_user_name field.
# ---------------------------------------------------------------------------


from services.plex_resolver import PlexAttribution


class TestEnrichChannelsMultiViewer:
    """``_enrich_channels_with_attribution`` populates per-channel and
    per-client ``<source>_viewers`` lists from the plural resolvers in
    addition to the legacy ``<source>_user_name`` field (most-recent
    viewer)."""

    @pytest.mark.asyncio
    async def test_two_emby_viewers_server_proxy_carries_full_list(self):
        """bd-mlcla (preserves bd-r5f0c.9): the single connection IS the Emby
        server IP (192.168.1.50) — the transcoding PROXY. It legitimately
        carries BOTH viewers, so the per-connection ``emby_viewers`` is the
        full [bob, alice] list and the legacy single name is position 0
        (bob). This is the server-mediated multi-viewer case, distinct from
        the browser-direct Option-B rollup."""
        from routers.stats import _enrich_channels_with_attribution

        channels = [
            {
                "channel_id": "ch-1",
                "channel_name": "ESPN",
                "channel_number": 408,
                "stream_name": "US: ESPN FHD",
                "clients": [{"ip_address": "192.168.1.50", "client_id": "c1"}],
            }
        ]

        emby_viewers = [
            EmbyAttribution(user_id="uid-bob", user_name="bob"),
            EmbyAttribution(user_id="uid-alice", user_name="alice"),
        ]
        emby_only = MagicMock()
        emby_only.emby_enabled = True
        emby_only.emby_base_url = "http://192.168.1.50:8096"
        emby_only.emby_api_key = "emby-key"
        emby_only.plex_enabled = False
        emby_only.jellyfin_enabled = False
        emby_only.trusted_media_networks = []
        with patch("config.get_settings", return_value=emby_only), \
             patch("services.emby_resolver.resolve_emby_user",
                   AsyncMock(return_value=emby_viewers[0])), \
             patch("services.emby_resolver.resolve_emby_users",
                   AsyncMock(return_value=emby_viewers)):
            await _enrich_channels_with_attribution(channels)

        ch = channels[0]
        # Channel-level legacy field: top-ranked viewer (bob).
        assert ch["emby_user_name"] == "bob"
        # Channel-level multi-viewer field: full distinct set. bd-7ncci:
        # each viewer dict now carries client_ip (None here — the mocked
        # attributions did not set it).
        assert ch["emby_viewers"] == [
            {"user_id": "uid-bob", "user_name": "bob", "client_ip": None},
            {"user_id": "uid-alice", "user_name": "alice", "client_ip": None},
        ]
        # The server-proxy connection carries the FULL list (bd-r5f0c.9).
        client = ch["clients"][0]
        assert client["emby_user_name"] == "bob"
        assert client["emby_viewers"] == [
            {"user_id": "uid-bob", "user_name": "bob", "client_ip": None},
            {"user_id": "uid-alice", "user_name": "alice", "client_ip": None},
        ]

    @pytest.mark.asyncio
    async def test_keys_seeded_with_empty_viewers_lists_when_no_match(self):
        """No match → channel.emby_viewers / plex_viewers /
        jellyfin_viewers all seeded as empty lists (NOT missing). The
        frontend can rely on key presence."""
        from routers.stats import _enrich_channels_with_attribution

        channels = [
            {
                "channel_id": "ch-1",
                "channel_name": "ESPN",
                "channel_number": 408,
                "stream_name": "ESPN",
                "clients": [{"ip_address": "192.168.1.50"}],
            }
        ]

        with patch("config.get_settings", return_value=_all_disabled_settings()):
            await _enrich_channels_with_attribution(channels)

        ch = channels[0]
        assert ch["emby_viewers"] == []
        assert ch["plex_viewers"] == []
        assert ch["jellyfin_viewers"] == []
        client = ch["clients"][0]
        assert client["emby_viewers"] == []
        assert client["plex_viewers"] == []
        assert client["jellyfin_viewers"] == []

    @pytest.mark.asyncio
    async def test_plex_multi_viewer_populates_viewers_list(self):
        """Plex resolver returns 3 viewers → channel.plex_viewers = 3
        dicts. PlexAttribution.user_id is None today (resolver doesn't
        surface stable upstream IDs)."""
        from routers.stats import _enrich_channels_with_attribution

        channels = [
            {
                "channel_id": "ch-1",
                "channel_name": "ESPN",
                "channel_number": 408,
                "stream_name": "ESPN",
                "clients": [{"ip_address": "192.168.1.50"}],
            }
        ]

        plex_users = [
            PlexAttribution(user_name="alice@plex", user_id=None),
            PlexAttribution(user_name="bob@plex", user_id=None),
            PlexAttribution(user_name="carol@plex", user_id=None),
        ]
        with patch("config.get_settings", return_value=_enabled_plex_only_settings()), \
             patch("services.plex_resolver.resolve_plex_user",
                   AsyncMock(return_value="alice@plex")), \
             patch("services.plex_resolver.resolve_plex_users",
                   AsyncMock(return_value=plex_users)):
            await _enrich_channels_with_attribution(channels)

        ch = channels[0]
        assert ch["plex_user_name"] == "alice@plex"
        assert ch["plex_viewers"] == [
            {"user_id": None, "user_name": "alice@plex", "client_ip": None},
            {"user_id": None, "user_name": "bob@plex", "client_ip": None},
            {"user_id": None, "user_name": "carol@plex", "client_ip": None},
        ]

    @pytest.mark.asyncio
    async def test_legacy_singular_only_mocks_still_work_via_fallback(self):
        """bd-r5f0c.9 dual-call back-compat: when a test mocks ONLY the
        singular function (legacy bd-fm23o test seam) and the plural
        function is unmocked (returns empty in tests), the helper
        wraps the singular result into a 1-element viewers list.

        This preserves the existing single-viewer regression contract
        (tested elsewhere) — the multi-viewer column is still
        populated with the available data.
        """
        from routers.stats import _enrich_channels_with_attribution

        channels = [
            {
                "channel_id": "ch-1",
                "channel_name": "ESPN",
                "channel_number": 408,
                "stream_name": "ESPN HD",
                "clients": [{"ip_address": "192.168.1.50"}],
            }
        ]
        emby_only = MagicMock()
        emby_only.emby_enabled = True
        emby_only.emby_base_url = "http://192.168.1.50:8096"
        emby_only.emby_api_key = "emby-key"
        emby_only.plex_enabled = False
        emby_only.jellyfin_enabled = False
        emby_attr = EmbyAttribution(user_id="e-uid", user_name="emby-only-alice")
        # Mock ONLY singular. Plural unmocked → calls real resolver,
        # which has no cache mocked → returns []. The fallback in
        # _enrich_one_source wraps the singular result.
        with patch("config.get_settings", return_value=emby_only), \
             patch("services.emby_resolver.resolve_emby_user",
                   AsyncMock(return_value=emby_attr)):
            await _enrich_channels_with_attribution(channels)

        ch = channels[0]
        # Legacy field populated.
        assert ch["emby_user_name"] == "emby-only-alice"
        # Multi-viewer field reflects the singular result wrapped.
        assert ch["emby_viewers"] == [
            {"user_id": "e-uid", "user_name": "emby-only-alice", "client_ip": None},
        ]


class TestEnrichChannelsBackCompatPreserved:
    """Regression target: the existing single-viewer behavior is
    UNCHANGED for callers that haven't migrated. ``channel.emby_user_name``
    + ``channel.plex_user_name`` + ``channel.jellyfin_user_name`` keys
    continue to work exactly as in v0.17.1-0042."""

    @pytest.mark.asyncio
    async def test_singular_user_name_field_unchanged_for_two_viewers(self):
        """Even with 2 viewers in the plural list, the legacy
        ``emby_user_name`` field continues to be the most-recent
        viewer's name — pre-W5 frontend renderers see no shape
        change."""
        from routers.stats import _enrich_channels_with_attribution

        channels = [
            {
                "channel_id": "ch-1",
                "channel_name": "ESPN",
                "channel_number": 408,
                "stream_name": "ESPN",
                "clients": [{"ip_address": "192.168.1.50"}],
            }
        ]
        emby_only = MagicMock()
        emby_only.emby_enabled = True
        emby_only.emby_base_url = "http://192.168.1.50:8096"
        emby_only.emby_api_key = "emby-key"
        emby_only.plex_enabled = False
        emby_only.jellyfin_enabled = False
        plural = [
            EmbyAttribution(user_id="e-1", user_name="newest"),
            EmbyAttribution(user_id="e-2", user_name="older"),
        ]
        with patch("config.get_settings", return_value=emby_only), \
             patch("services.emby_resolver.resolve_emby_user",
                   AsyncMock(return_value=plural[0])), \
             patch("services.emby_resolver.resolve_emby_users",
                   AsyncMock(return_value=plural)):
            await _enrich_channels_with_attribution(channels)

        ch = channels[0]
        # Legacy contract: emby_user_name is the most-recent viewer.
        assert ch["emby_user_name"] == "newest"
        assert ch["clients"][0]["emby_user_name"] == "newest"


# ---------------------------------------------------------------------------
# bd-dok7u: per-channel + per-source forensic INFO trace at the enrichment
# layer. Tests lock the log payload format so future "User #0" can be
# diagnosed in one log read.
# ---------------------------------------------------------------------------


class TestEnrichmentForensicLogging:
    """The enrichment helper emits one ``[STATS-ENRICH] channel_trace`` line
    per channel and one ``[STATS-ENRICH] source_dispatch`` line per channel
    that reaches the per-source loop (i.e. didn't short-circuit on
    no_data or no_clients)."""

    @staticmethod
    def _enrich_records(records, marker):
        return [r for r in records if marker in r.getMessage()]

    @pytest.mark.asyncio
    async def test_channel_trace_emitted_with_proceed_decision(self, caplog):
        from routers.stats import _enrich_channels_with_attribution

        channels = [
            {
                "channel_id": "ch-proceed",
                "channel_name": "ESPN",
                "channel_number": 408,
                "stream_name": "US: ESPN FHD",
                "clients": [{"ip_address": "192.168.1.50"}],
            }
        ]
        with patch("config.get_settings",
                   return_value=_enabled_all_sources_settings()), \
             patch("services.emby_resolver.resolve_emby_user",
                   AsyncMock(return_value=None)), \
             patch("services.plex_resolver.resolve_plex_user",
                   AsyncMock(return_value=None)), \
             patch("services.jellyfin_resolver.resolve_jellyfin_user",
                   AsyncMock(return_value=None)):
            with caplog.at_level(logging.INFO, logger="routers.stats"):
                await _enrich_channels_with_attribution(channels)

        traces = self._enrich_records(caplog.records,
                                      "[STATS-ENRICH] channel_trace")
        assert len(traces) == 1
        msg = traces[0].getMessage()
        assert "ch_id='ch-proceed'" in msg or "ch_id=ch-proceed" in msg
        assert "channel_name='ESPN'" in msg
        assert "channel_number=408" in msg
        assert "client_ips=['192.168.1.50']" in msg
        assert "decision=proceed" in msg

    @pytest.mark.asyncio
    async def test_channel_trace_skip_no_data(self, caplog):
        """A channel with neither stream_name nor channel_name nor
        channel_number short-circuits with ``decision=skip:no_data``."""
        from routers.stats import _enrich_channels_with_attribution

        channels = [
            {
                "channel_id": "ch-no-data",
                "channel_name": None,
                "channel_number": None,
                "stream_name": None,
                "clients": [{"ip_address": "192.168.1.50"}],
            }
        ]
        with patch("config.get_settings",
                   return_value=_enabled_all_sources_settings()):
            with caplog.at_level(logging.INFO, logger="routers.stats"):
                await _enrich_channels_with_attribution(channels)

        traces = self._enrich_records(caplog.records,
                                      "[STATS-ENRICH] channel_trace")
        assert len(traces) == 1
        assert "decision=skip:no_data" in traces[0].getMessage()

    @pytest.mark.asyncio
    async def test_channel_trace_skip_no_clients(self, caplog):
        """A channel with no client IPs short-circuits with
        ``decision=skip:no_clients`` — no resolver call is possible
        without an IP to evaluate against the source-server gate."""
        from routers.stats import _enrich_channels_with_attribution

        channels = [
            {
                "channel_id": "ch-no-clients",
                "channel_name": "ESPN",
                "channel_number": 408,
                "stream_name": "ESPN",
                "clients": [],
            }
        ]
        with patch("config.get_settings",
                   return_value=_enabled_all_sources_settings()):
            with caplog.at_level(logging.INFO, logger="routers.stats"):
                await _enrich_channels_with_attribution(channels)

        traces = self._enrich_records(caplog.records,
                                      "[STATS-ENRICH] channel_trace")
        assert len(traces) == 1
        assert "decision=skip:no_clients" in traces[0].getMessage()

    @pytest.mark.asyncio
    async def test_source_dispatch_emitted_on_proceed(self, caplog):
        """When the channel proceeds, the per-source dispatch INFO
        captures which sources are enabled. Operators can tell at a
        glance whether attribution failure was 'disabled' vs 'enabled
        but didn't match'."""
        from routers.stats import _enrich_channels_with_attribution

        channels = [
            {
                "channel_id": "ch-dispatch",
                "channel_name": "ESPN",
                "stream_name": "ESPN",
                "clients": [{"ip_address": "192.168.1.50"}],
            }
        ]
        with patch("config.get_settings",
                   return_value=_enabled_plex_only_settings()), \
             patch("services.plex_resolver.resolve_plex_user",
                   AsyncMock(return_value=None)):
            with caplog.at_level(logging.INFO, logger="routers.stats"):
                await _enrich_channels_with_attribution(channels)

        dispatches = self._enrich_records(caplog.records,
                                          "[STATS-ENRICH] source_dispatch")
        assert len(dispatches) == 1
        msg = dispatches[0].getMessage()
        assert "emby_enabled=False" in msg
        assert "plex_enabled=True" in msg
        assert "jellyfin_enabled=False" in msg

    @pytest.mark.asyncio
    async def test_source_dispatch_absent_on_skip(self, caplog):
        """Channels that short-circuit on no_data / no_clients do NOT
        emit the source_dispatch line — the trace is single-source-of
        truth: if you see channel_trace decision=skip, expect no
        source_dispatch follow-up."""
        from routers.stats import _enrich_channels_with_attribution

        channels = [
            {
                "channel_id": "ch-skip",
                "channel_name": "ESPN",
                "stream_name": "ESPN",
                "clients": [],  # no clients
            }
        ]
        with patch("config.get_settings",
                   return_value=_enabled_all_sources_settings()):
            with caplog.at_level(logging.INFO, logger="routers.stats"):
                await _enrich_channels_with_attribution(channels)

        dispatches = self._enrich_records(caplog.records,
                                          "[STATS-ENRICH] source_dispatch")
        assert dispatches == []


# ---------------------------------------------------------------------------
# bd-mlcla: networking-agnostic reconciliation at the Stats enrich level
# ---------------------------------------------------------------------------


def _emby_only_settings(base_url="http://172.16.0.19:8096"):
    s = MagicMock()
    s.emby_enabled = True
    s.emby_base_url = base_url
    s.emby_api_key = "k"
    s.plex_enabled = False
    s.jellyfin_enabled = False
    s.trusted_media_networks = []
    return s


class TestStatsReconciliationBdMlcla:
    """bd-mlcla brief tests #1, #2, #5, #7 exercised through
    ``_enrich_channels_with_attribution``."""

    @pytest.mark.asyncio
    async def test_bridge_nat_source_attributes(self):
        """#1: a connection NAT'd through the Docker bridge gateway
        (172.18.0.1, NOT the configured Emby server 172.16.0.19) attributes
        to the matched user — the live TSN5/MotWakorb case."""
        from routers.stats import _enrich_channels_with_attribution

        channels = [{
            "channel_id": "ch-nat",
            "channel_name": "TSN5",
            "channel_number": 200,
            "stream_name": "CA: TSN5",
            "url": "http://dispatcharr:9191/proxy/ts/stream/ch-nat",
            "clients": [{"ip_address": "172.18.0.1", "client_id": "browser1"}],
        }]
        viewers = [EmbyAttribution(user_id="uid-mw", user_name="MotWakorb")]
        with patch("config.get_settings", return_value=_emby_only_settings()), \
             patch("services.emby_resolver.resolve_emby_user",
                   AsyncMock(return_value=viewers[0])), \
             patch("services.emby_resolver.resolve_emby_users",
                   AsyncMock(return_value=viewers)):
            await _enrich_channels_with_attribution(channels)
        client = channels[0]["clients"][0]
        assert client["emby_user_name"] == "MotWakorb"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "source_ip",
        ["172.16.0.19", "172.18.0.1", "10.88.0.7", "192.168.1.40"],
    )
    async def test_topology_agnostic_single_viewer(self, source_ip):
        """#2: host IP, bridge gateway, container IP, and configured server
        IP all attribute the single viewer identically."""
        from routers.stats import _enrich_channels_with_attribution

        channels = [{
            "channel_id": f"ch-{source_ip}",
            "channel_name": "CNBC",
            "channel_number": 50,
            "stream_name": "US: CNBC",
            "url": "http://dispatcharr/proxy/ts/stream/x",
            "clients": [{"ip_address": source_ip, "client_id": "c1"}],
        }]
        viewers = [EmbyAttribution(user_id="u1", user_name="viewer")]
        with patch("config.get_settings", return_value=_emby_only_settings()), \
             patch("services.emby_resolver.resolve_emby_user",
                   AsyncMock(return_value=viewers[0])), \
             patch("services.emby_resolver.resolve_emby_users",
                   AsyncMock(return_value=viewers)):
            await _enrich_channels_with_attribution(channels)
        assert channels[0]["clients"][0]["emby_user_name"] == "viewer"

    @pytest.mark.asyncio
    async def test_xc_sourced_channel_still_attributes_via_media_server(self):
        """bd-4w9w6 (call-site regression for the live TSN5/Jellyfin bug):

        A channel whose UPSTREAM provider URL embeds XC credentials
        (``http://provider.tv/live/<user>/<pass>/<id>.ts``) is the common
        case — almost every channel sourced from an Xtream-Codes provider has
        such a URL. That URL is the operator's PROVIDER ACCOUNT, shared by
        every viewer; it is NOT a per-client identity. A viewer watching this
        channel through a media server (Emby/Jellyfin/Plex) MUST still be
        attributed.

        The original bd-mlcla code derived ``has_url_identity`` from this
        channel URL and EXCLUDED the connection from reconciliation,
        silently dropping the match to User #0 — the live bug. This test
        FAILS on pre-fix code (expected ``None``) and PASSES after the fix
        (the media-server user is stamped).
        """
        from routers.stats import _enrich_channels_with_attribution

        channels = [{
            "channel_id": "ch-xc-source",
            "channel_name": "494 | TSN 5",
            "channel_number": 494,
            "stream_name": "CA: TSN 5 FHD",
            # Upstream XC provider URL — the operator's account, NOT the
            # client's identity. Mirrors the live provider.example.invalid URL.
            "url": "http://provider.tv/live/motuser/motpass/85796.ts",
            # The viewer is a NAT'd browser-direct media-server session, not a
            # direct-IPTV client (Dispatcharr proxy connection, no per-client
            # credentials).
            "clients": [{"ip_address": "172.18.0.1", "client_id": "xc1"}],
        }]
        viewers = [EmbyAttribution(user_id="u1", user_name="MotWakorb")]
        with patch("config.get_settings", return_value=_emby_only_settings()), \
             patch("services.emby_resolver.resolve_emby_user",
                   AsyncMock(return_value=viewers[0])), \
             patch("services.emby_resolver.resolve_emby_users",
                   AsyncMock(return_value=viewers)):
            await _enrich_channels_with_attribution(channels)
        assert channels[0]["clients"][0]["emby_user_name"] == "MotWakorb"
        assert channels[0]["emby_user_name"] == "MotWakorb"

    @pytest.mark.asyncio
    async def test_option_b_rollup_for_ambiguous_group(self):
        """#7: 2 indistinguishable connections (same UNKNOWN IP bucket) + 2
        users → each connection row shows the 'N viewers: ...' rollup, not a
        single pinned name."""
        from routers.stats import _enrich_channels_with_attribution

        channels = [{
            "channel_id": "ch-amb",
            "channel_name": "ESPN",
            "channel_number": 408,
            "stream_name": "US: ESPN FHD",
            "url": "http://dispatcharr/proxy/ts/stream/x",
            "clients": [
                {"ip_address": "172.18.0.1", "client_id": "a"},
                {"ip_address": "172.18.0.1", "client_id": "b"},
            ],
        }]
        viewers = [
            EmbyAttribution(user_id="u1", user_name="alice"),
            EmbyAttribution(user_id="u2", user_name="bob"),
        ]
        with patch("config.get_settings", return_value=_emby_only_settings()), \
             patch("services.emby_resolver.resolve_emby_user",
                   AsyncMock(return_value=viewers[0])), \
             patch("services.emby_resolver.resolve_emby_users",
                   AsyncMock(return_value=viewers)):
            await _enrich_channels_with_attribution(channels)
        names = [c["emby_user_name"] for c in channels[0]["clients"]]
        # Both rows show the rollup label.
        assert all(n is not None and n.startswith("2 viewers:") for n in names), names
        assert all("alice" in n and "bob" in n for n in names)

    @pytest.mark.asyncio
    async def test_b1_mixed_proxy_plus_browser_direct_both_attributed(self):
        """bd-mlcla B1 (call-site): a channel with BOTH the server-proxy pull
        (source IP == Emby server 172.16.0.19) AND a browser-direct viewer
        (NAT'd 172.18.0.1) attributes BOTH — the browser-direct gets its
        distinct name, the proxy carries the remainder. Before the B1 fix the
        proxy early-return dropped the browser-direct row to User #0; this is
        the exact regression guard."""
        from routers.stats import _enrich_channels_with_attribution

        channels = [{
            "channel_id": "ch-mixed",
            "channel_name": "TSN5",
            "channel_number": 200,
            "stream_name": "CA: TSN5",
            "url": "http://dispatcharr:9191/proxy/ts/stream/ch-mixed",
            "clients": [
                # The Emby server's own transcoding proxy pull.
                {"ip_address": "172.16.0.19", "client_id": "proxy"},
                # A genuine browser-direct viewer NAT'd through the bridge.
                {"ip_address": "172.18.0.1", "client_id": "browser"},
            ],
        }]
        viewers = [
            EmbyAttribution(user_id="u1", user_name="alice"),
            EmbyAttribution(user_id="u2", user_name="bob"),
        ]
        with patch("config.get_settings", return_value=_emby_only_settings()), \
             patch("services.emby_resolver.resolve_emby_user",
                   AsyncMock(return_value=viewers[0])), \
             patch("services.emby_resolver.resolve_emby_users",
                   AsyncMock(return_value=viewers)):
            await _enrich_channels_with_attribution(channels)

        by_id = {c["client_id"]: c for c in channels[0]["clients"]}
        # Browser-direct viewer is NEVER dropped to User #0.
        assert by_id["browser"]["emby_user_name"] == "alice"
        # Proxy carries the single remaining user (bob).
        assert by_id["proxy"]["emby_user_name"] == "bob"
        # Channel-level full distinct set still present.
        assert {v["user_name"] for v in channels[0]["emby_viewers"]} == {
            "alice", "bob"
        }

    @pytest.mark.asyncio
    async def test_b1_misfire_browser_on_server_ip_does_not_suppress_other(self):
        """bd-mlcla B1 (d) mis-fire at call-site: a browser-direct connection
        whose observed source IP equals the Emby server IP is mis-flagged as
        the proxy (exact-equality, no corroborating signal). A second genuine
        NAT'd viewer is still reconciled first and keeps its own name; the
        mis-flagged row carries only the remainder."""
        from routers.stats import _enrich_channels_with_attribution

        channels = [{
            "channel_id": "ch-misfire",
            "channel_name": "TSN5",
            "channel_number": 200,
            "stream_name": "CA: TSN5",
            "url": "http://dispatcharr:9191/proxy/ts/stream/ch-misfire",
            "clients": [
                # Browser running on the Emby host → mis-flagged as proxy.
                {"ip_address": "172.16.0.19", "client_id": "misfired"},
                # Genuine NAT'd browser-direct viewer.
                {"ip_address": "172.18.0.1", "client_id": "nat"},
            ],
        }]
        viewers = [
            EmbyAttribution(user_id="u1", user_name="alice"),
            EmbyAttribution(user_id="u2", user_name="bob"),
        ]
        with patch("config.get_settings", return_value=_emby_only_settings()), \
             patch("services.emby_resolver.resolve_emby_user",
                   AsyncMock(return_value=viewers[0])), \
             patch("services.emby_resolver.resolve_emby_users",
                   AsyncMock(return_value=viewers)):
            await _enrich_channels_with_attribution(channels)

        by_id = {c["client_id"]: c for c in channels[0]["clients"]}
        # The genuine NAT'd viewer keeps its own distinct name.
        assert by_id["nat"]["emby_user_name"] == "alice"
        # The mis-flagged connection carries the remainder, not User #0.
        assert by_id["misfired"]["emby_user_name"] == "bob"


# ---------------------------------------------------------------------------
# bd-4w9w6: end-to-end regression for the live TSN5/Jellyfin "User #0" bug
#
# The bd-mlcla call-site tests above all used a NON-credentialed Dispatcharr
# proxy URL (``http://dispatcharr/proxy/ts/stream/...``) as the channel
# ``url``. In production, ``ch["url"]`` is the UPSTREAM PROVIDER URL, which
# for an Xtream-Codes provider embeds the operator's account credentials
# (``https://provider/live/<user>/<pass>/<id>.ts``). The old code fed that
# URL to the URL-identity discriminator and EXCLUDED every XC-sourced
# channel from media-server reconciliation, so a Jellyfin viewer watching a
# TSN5 channel sourced from provider.example.invalid was silently dropped to User #0.
# These tests drive the realistic XC upstream URL through the FULL
# multi-source enrich path and assert the match survives.
# ---------------------------------------------------------------------------


def _all_sources_with_trusted_nets():
    """All-sources settings stub with an explicit (empty) trusted-net list.

    ``_enrich_channels_with_attribution`` reads
    ``settings.trusted_media_networks`` for IP ranking; a real list keeps the
    MagicMock from returning a truthy auto-attr that breaks ``isinstance``.
    """
    s = _enabled_all_sources_settings()
    s.trusted_media_networks = []
    return s


class TestStatsBd4w9w6XcUpstreamUrl:
    """bd-4w9w6: an XC-credentialed UPSTREAM channel URL must NOT suppress
    media-server reconciliation of the channel's proxy connections."""

    @pytest.mark.asyncio
    async def test_live_tsn5_jellyfin_match_survives_xc_url_multi_source(self):
        """Reproduces the live bug end-to-end: channel sourced from an XC
        provider (URL embeds creds), watched by a Jellyfin user NAT'd through
        the Docker bridge (172.18.0.1). Emby + Plex run for the channel and
        return NO match; Jellyfin matches MotWakorb. The match must reach the
        connection (NOT User #0), and the other sources' empty results must
        not overwrite it.

        FAILS pre-fix: ``has_url_identity`` (from the XC channel URL)
        excludes the connection, so all three sources stay None.
        PASSES post-fix: jellyfin_user_name == "MotWakorb".
        """
        from routers.stats import _enrich_channels_with_attribution

        channels = [{
            "channel_id": "893c18f3-5aaf-4254-b1d0-3b926deb4c78",
            "channel_name": "494 | TSN 5",
            "channel_number": None,
            "stream_name": "CA: TSN 5 FHD",
            # The actual live upstream URL shape (XC creds in the path).
            "url": "https://provider.example.invalid/live/example-user/00000000/108495.ts",
            "clients": [{
                "ip_address": "172.18.0.1",
                "client_id": "client_1779297136349_7273",
                "connected_at": 1779297136.4891016,
            }],
        }]
        jf = [JellyfinAttribution(
            user_id="72be7fac4ca046cf8198573ad285c963", user_name="MotWakorb"
        )]
        with patch("config.get_settings",
                   return_value=_all_sources_with_trusted_nets()), \
             patch("services.emby_resolver.resolve_emby_user",
                   AsyncMock(return_value=None)), \
             patch("services.emby_resolver.resolve_emby_users",
                   AsyncMock(return_value=[])), \
             patch("services.plex_resolver.resolve_plex_user",
                   AsyncMock(return_value=None)), \
             patch("services.plex_resolver.resolve_plex_users",
                   AsyncMock(return_value=[])), \
             patch("services.jellyfin_resolver.resolve_jellyfin_user",
                   AsyncMock(return_value=jf[0])), \
             patch("services.jellyfin_resolver.resolve_jellyfin_users",
                   AsyncMock(return_value=jf)):
            await _enrich_channels_with_attribution(channels)

        ch = channels[0]
        client = ch["clients"][0]
        # The Jellyfin match reaches the connection.
        assert client["jellyfin_user_name"] == "MotWakorb"
        assert client["jellyfin_viewers"] == [
            {"user_id": "72be7fac4ca046cf8198573ad285c963",
             "user_name": "MotWakorb", "client_ip": None}
        ]
        # Channel-level surface too.
        assert ch["jellyfin_user_name"] == "MotWakorb"
        # The empty Emby/Plex results did NOT overwrite the Jellyfin match.
        assert client.get("emby_user_name") is None
        assert client.get("plex_user_name") is None

    @pytest.mark.asyncio
    async def test_reconcile_result_logging_emitted(self, caplog):
        """bd-4w9w6: the reconciler now emits an INFO ``[RECONCILE]`` result
        line so a future 'matched but User #0' failure is diagnosable. Assert
        it fires with the assignment for the matched user."""
        from routers.stats import _enrich_channels_with_attribution

        channels = [{
            "channel_id": "ch-log",
            "channel_name": "494 | TSN 5",
            "channel_number": None,
            "stream_name": "CA: TSN 5 FHD",
            "url": "https://provider.example.invalid/live/example-user/00000000/108495.ts",
            "clients": [{"ip_address": "172.18.0.1", "client_id": "c-log"}],
        }]
        jf = [JellyfinAttribution(user_id="uid", user_name="MotWakorb")]
        with patch("config.get_settings",
                   return_value=_all_sources_with_trusted_nets()), \
             patch("services.emby_resolver.resolve_emby_user",
                   AsyncMock(return_value=None)), \
             patch("services.emby_resolver.resolve_emby_users",
                   AsyncMock(return_value=[])), \
             patch("services.plex_resolver.resolve_plex_user",
                   AsyncMock(return_value=None)), \
             patch("services.plex_resolver.resolve_plex_users",
                   AsyncMock(return_value=[])), \
             patch("services.jellyfin_resolver.resolve_jellyfin_user",
                   AsyncMock(return_value=jf[0])), \
             patch("services.jellyfin_resolver.resolve_jellyfin_users",
                   AsyncMock(return_value=jf)):
            with caplog.at_level(
                logging.INFO, logger="services.attribution_reconciler"
            ):
                await _enrich_channels_with_attribution(channels)

        recon_lines = [
            r.getMessage() for r in caplog.records
            if "[RECONCILE]" in r.getMessage()
        ]
        assert recon_lines, "expected a [RECONCILE] result log line"
        # At least one line records the MotWakorb assignment.
        assert any(
            "MotWakorb" in m and "unattributed=0" in m for m in recon_lines
        ), recon_lines


# ---------------------------------------------------------------------------
# bd-7ncci — real client device IP surfaced as a separate Stats field
# ---------------------------------------------------------------------------


class TestEnrichChannelsClientIp:
    """``_enrich_channels_with_attribution`` surfaces the real client device
    IP the media server reported as a separate per-connection ``client_ip``
    field, distinct from the Dispatcharr-observed ``ip_address``."""

    @pytest.mark.asyncio
    async def test_attributed_connection_carries_client_ip(self):
        """A single Emby viewer attributed to a connection → the connection
        gets the viewer's real device IP in the new ``client_ip`` field; the
        observed ``ip_address`` is unchanged."""
        from routers.stats import _enrich_channels_with_attribution

        channels = [
            {
                "channel_id": "ch-1",
                "channel_name": "ESPN",
                "channel_number": 408,
                "stream_name": "US: ESPN FHD",
                "clients": [{"ip_address": "172.18.0.1", "client_id": "c1"}],
            }
        ]
        emby_only = MagicMock()
        emby_only.emby_enabled = True
        emby_only.emby_base_url = "http://192.168.1.50:8096"
        emby_only.emby_api_key = "emby-key"
        emby_only.plex_enabled = False
        emby_only.jellyfin_enabled = False
        emby_only.trusted_media_networks = []
        emby_attr = EmbyAttribution(
            user_id="e-uid", user_name="amitb", client_ip="47.203.164.8"
        )
        with patch("config.get_settings", return_value=emby_only), \
             patch("services.emby_resolver.resolve_emby_user",
                   AsyncMock(return_value=emby_attr)), \
             patch("services.emby_resolver.resolve_emby_users",
                   AsyncMock(return_value=[emby_attr])):
            await _enrich_channels_with_attribution(channels)

        client = channels[0]["clients"][0]
        # New separate field carries the REAL device IP.
        assert client["client_ip"] == "47.203.164.8"
        # Existing Dispatcharr connection IP is untouched.
        assert client["ip_address"] == "172.18.0.1"
        # Per-viewer client_ip rides in the viewers list too.
        assert client["emby_viewers"] == [
            {"user_id": "e-uid", "user_name": "amitb", "client_ip": "47.203.164.8"}
        ]

    @pytest.mark.asyncio
    async def test_unattributed_connection_has_blank_client_ip(self):
        """No media-server match → the connection's ``client_ip`` stays blank
        (None) and ``client_ips`` is the empty list."""
        from routers.stats import _enrich_channels_with_attribution

        channels = [
            {
                "channel_id": "ch-1",
                "channel_name": "ESPN",
                "channel_number": 408,
                "stream_name": "ESPN",
                "clients": [{"ip_address": "10.0.0.5", "client_id": "c1"}],
            }
        ]
        with patch("config.get_settings", return_value=_all_disabled_settings()):
            await _enrich_channels_with_attribution(channels)

        client = channels[0]["clients"][0]
        assert client["client_ip"] is None
        assert client["client_ips"] == []

    @pytest.mark.asyncio
    async def test_server_proxy_rolls_up_distinct_client_ips(self):
        """Server-proxy connection carrying 2 viewers → ``client_ips`` is the
        distinct set of the viewers' real device IPs."""
        from routers.stats import _enrich_channels_with_attribution

        channels = [
            {
                "channel_id": "ch-1",
                "channel_name": "ESPN",
                "channel_number": 408,
                "stream_name": "US: ESPN FHD",
                "clients": [{"ip_address": "192.168.1.50", "client_id": "proxy"}],
            }
        ]
        emby_only = MagicMock()
        emby_only.emby_enabled = True
        emby_only.emby_base_url = "http://192.168.1.50:8096"
        emby_only.emby_api_key = "emby-key"
        emby_only.plex_enabled = False
        emby_only.jellyfin_enabled = False
        emby_only.trusted_media_networks = []
        viewers = [
            EmbyAttribution(user_id="u1", user_name="amitb", client_ip="47.203.164.8"),
            EmbyAttribution(user_id="u2", user_name="MotWakorb", client_ip="172.16.0.2"),
        ]
        with patch("config.get_settings", return_value=emby_only), \
             patch("services.emby_resolver.resolve_emby_user",
                   AsyncMock(return_value=viewers[0])), \
             patch("services.emby_resolver.resolve_emby_users",
                   AsyncMock(return_value=viewers)):
            await _enrich_channels_with_attribution(channels)

        client = channels[0]["clients"][0]
        assert client["client_ips"] == ["47.203.164.8", "172.16.0.2"]
