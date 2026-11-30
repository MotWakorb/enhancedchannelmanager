"""Bulk EPG matching for network-plus-city channel names (bead
enhancedchannelmanager-h2noa).

Reported case (doc-test run 2, fresh install): channels "ABC New York" and
"NBC New York", whose streams are "NY | New York | ABC 7 WABC" and
"NY | New York | NBC WNBC", came back "0 matched, 0 need review, 2 unmatched"
against a populated guide, while the dialog's manual search found WABC.

Root cause: every candidate generator in find_epg_matches_with_lookup keys
on the CHANNEL NAME (whole-key exact, whole-key prefix, call sign parsed from
the channel name, parenthetical acronym, league). US local guide rows are
keyed by station call sign ("WABC-DT (ABC)", tvg_id "WABC-DT.us"). A channel
named network + city has no call sign and shares no whole-key prefix with
such a row, so no generator fires. The call sign that identifies the station
IS on the attached stream, but streams only fed country detection.

The guide rows below follow the US-local shapes already pinned from field
reports in test_epg_matching.py (TestOtaPrimaryFeedRanking: "KABC-DT (ABC)" /
"KABC-DT.us", "TW BAK KABC B/O (ABC)", "-DT2 (<diginet>)" subchannels), plus
same-network stations in other markets so a network-only signal would be
visibly wrong.
"""
import pytest

from epg_matching import batch_find_epg_matches
from normalization_engine import (
    NormalizationEngine,
    _tag_group_cache,
    clear_abbreviation_cache,
)
from tests.fixtures.factories import create_tag, create_tag_group


@pytest.fixture(autouse=True)
def clear_caches():
    _tag_group_cache.clear()
    NormalizationEngine._tag_group_id_cache.clear()
    clear_abbreviation_cache()
    yield
    _tag_group_cache.clear()
    NormalizationEngine._tag_group_id_cache.clear()
    clear_abbreviation_cache()


@pytest.fixture
def engine(test_session):
    """Engine with the tag groups the matching-mode key consults."""
    quality = create_tag_group(test_session, name="Quality Tags")
    for tag in ["HD", "FHD", "UHD", "4K", "SD"]:
        create_tag(test_session, group_id=quality.id, value=tag)
    tz = create_tag_group(test_session, name="Timezone Tags")
    for tag in ["EAST", "WEST"]:
        create_tag(test_session, group_id=tz.id, value=tag)
    return NormalizationEngine(test_session)


def _epg(id, name, tvg_id):
    return {
        "id": id,
        "name": name,
        "tvg_id": tvg_id,
        "epg_source": {"id": 1, "name": "XMLTV"},
    }


# Representative US-local guide rows: the two New York stations, their own
# diginet subchannels, the same networks in Los Angeles and Chicago, and
# national network rows whose names start with the network word.
GUIDE = [
    _epg(1, "WABC-DT (ABC)", "WABC-DT.us"),
    _epg(2, "WABC-DT2 (LOCALISH)", "WABC-DT2.us"),
    _epg(3, "KABC-DT (ABC)", "KABC-DT.us"),
    _epg(4, "TW BAK KABC B/O (ABC)", "KABC.us"),
    _epg(5, "WLS-DT (ABC)", "WLS-DT.us"),
    _epg(6, "WNBC-DT (NBC)", "WNBC-DT.us"),
    _epg(7, "WNBC-DT2 (COZI)", "WNBC-DT2.us"),
    _epg(8, "KNBC-DT (NBC)", "KNBC-DT.us"),
    _epg(9, "ABC News Live", "ABCNewsLive.us"),
    _epg(10, "NBC News Now", "NBCNewsNow.us"),
    _epg(11, "ESPN", "ESPN.us"),
]

ABC_NY = {"id": 100, "name": "ABC New York", "streams": [1]}
NBC_NY = {"id": 101, "name": "NBC New York", "streams": [2]}
STREAMS = [
    {"id": 1, "name": "NY | New York | ABC 7 WABC", "channel_group_name": ""},
    {"id": 2, "name": "NY | New York | NBC WNBC", "channel_group_name": ""},
]


def _match(engine, channels, streams, guide=GUIDE):
    results = batch_find_epg_matches(
        channels=channels, all_streams=streams, epg_data=guide, engine=engine,
    )
    return {r.channel_id: r for r in results}


def _names(result):
    return [m.epg_name for m in result.matches]


class TestNetworkCityChannelsMatchTheirStation:
    def test_abc_new_york_matches_wabc_from_its_stream(self, engine):
        result = _match(engine, [ABC_NY], STREAMS)[100]

        assert result.best_match is not None
        assert result.best_match.epg_name == "WABC-DT (ABC)"
        assert result.best_match.match_type == "callsign"

    def test_nbc_new_york_matches_wnbc_from_its_stream(self, engine):
        result = _match(engine, [NBC_NY], STREAMS)[101]

        assert result.best_match is not None
        assert result.best_match.epg_name == "WNBC-DT (NBC)"

    def test_only_the_streams_station_is_offered(self, engine):
        # Precision: the candidates are WABC's own rows. Other ABC
        # affiliates (KABC, WLS) and the national ABC News Live row are not.
        result = _match(engine, [ABC_NY], STREAMS)[100]

        assert sorted(_names(result)) == ["WABC-DT (ABC)", "WABC-DT2 (LOCALISH)"]

    def test_primary_feed_outranks_the_diginet(self, engine):
        result = _match(engine, [ABC_NY], STREAMS)[100]

        assert _names(result) == ["WABC-DT (ABC)", "WABC-DT2 (LOCALISH)"]

    def test_stream_call_sign_match_is_not_auto_matched(self, engine):
        # Below the 80% auto-match threshold, so the operator reviews it
        # ("need review"), matching the guide's description of that bucket.
        result = _match(engine, [ABC_NY], STREAMS)[100]

        assert result.best_match.confidence < 80


class TestStreamCallSignPrecisionGuards:
    def test_channel_name_call_sign_wins_over_the_stream(self, engine):
        # A call sign in the channel name is the operator's own statement;
        # a different one on a stream must not add that station.
        channel = {"id": 1, "name": "ABC KABC Los Angeles", "streams": [1]}
        result = _match(engine, [channel], STREAMS)[1]

        assert "WABC-DT (ABC)" not in _names(result)
        assert result.best_match.epg_name == "KABC-DT (ABC)"

    def test_streams_naming_different_stations_add_nothing(self, engine):
        channel = {"id": 1, "name": "ABC New York", "streams": [1, 2]}
        streams = [
            {"id": 1, "name": "NY | ABC WABC", "channel_group_name": ""},
            {"id": 2, "name": "LA | ABC KABC", "channel_group_name": ""},
        ]
        result = _match(engine, [channel], streams)[1]

        assert result.matches == []

    def test_streams_agreeing_on_one_station_are_used(self, engine):
        channel = {"id": 1, "name": "ABC New York", "streams": [1, 2, 3]}
        streams = [
            {"id": 1, "name": "NY | ABC WABC", "channel_group_name": ""},
            {"id": 2, "name": "US: WABC-DT HD", "channel_group_name": ""},
            {"id": 3, "name": "ABC New York backup", "channel_group_name": ""},
        ]
        result = _match(engine, [channel], streams)[1]

        assert result.best_match is not None
        assert result.best_match.epg_name == "WABC-DT (ABC)"

    def test_title_case_word_in_a_stream_is_not_a_call_sign(self, engine):
        # "Kids" and "West" fit the K/W letter pattern. In a stream name only
        # an all-caps token counts, so ordinary words add no candidates.
        guide = GUIDE + [_epg(20, "Nick Kids", "NickKids.us"), _epg(21, "AMC West", "AMCWest.us")]
        channel = {"id": 1, "name": "Cartoon Toons", "streams": [1]}
        streams = [{"id": 1, "name": "US | Toons for Kids West", "channel_group_name": ""}]
        result = _match(engine, [channel], streams, guide)[1]

        assert result.matches == []

    def test_region_word_in_caps_is_not_a_call_sign(self, engine):
        guide = GUIDE + [_epg(21, "AMC WEST", "AMCWest.us")]
        channel = {"id": 1, "name": "Cartoon Toons", "streams": [1]}
        streams = [{"id": 1, "name": "US | CARTOON TOONS WEST", "channel_group_name": ""}]
        result = _match(engine, [channel], streams, guide)[1]

        assert result.matches == []
