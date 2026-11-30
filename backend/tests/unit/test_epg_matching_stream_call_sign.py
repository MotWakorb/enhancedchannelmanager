"""Bulk EPG matching for network-plus-city channel names (bead
enhancedchannelmanager-h2noa).

Reported case (doc-test run 2, fresh install): channels "ABC New York" and
"NBC New York", whose streams are "NY | New York | ABC 7 WABC" and
"NY | New York | NBC WNBC", came back "0 matched, 0 need review, 2 unmatched"
against a populated guide, while the dialog's manual search found WABC.

Root cause: every candidate generator in find_epg_matches_with_lookup keys
on the CHANNEL NAME. US local guide rows are keyed by station call sign
("WABC-DT (ABC)", tvg_id "WABC-DT.us"), so a channel named network + city
reached none of them. The call sign that identifies the station is on the
attached stream, but streams only fed country detection.

Contract after review (DEFAULTED, PO to review):
- a stream-derived call sign only SEEDS call-sign candidates; it never adds
  the +10 call-sign score to any candidate, so name/exact/prefix scores and
  rankings are exactly what they were without it;
- every candidate it seeds carries match_source "stream_call_sign", and a
  channel whose best match is one is flagged requires_review whatever its
  score, because the auto-match threshold is configurable;
- a seeded candidate must share a token with the channel name other than
  the call sign itself (city words count; leads are review-only);
- only a real-looking call sign counts: all caps, four letters (or three
  with a -DT/-TV style suffix), not a region word, not on the stoplist of
  common all-caps words, and exactly one distinct across the streams.

The probe cases (A..Q) are the reviewer's, from review-uxb1/probe_tokens.py
and probe_rank.py, run on the same legacy engine-less path the probes used.
The guide rows otherwise follow the US-local shapes already pinned from
field reports in test_epg_matching.py.
"""
import pytest

import epg_matching as em
from epg_matching import batch_find_epg_matches, extract_stream_call_sign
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
    def test_abc_new_york_finds_wabc_flagged_for_review(self, engine):
        result = _match(engine, [ABC_NY], STREAMS)[100]

        assert result.best_match is not None
        assert result.best_match.epg_name == "WABC-DT (ABC)"
        assert result.best_match.match_type == "callsign"
        assert result.best_match.match_source == "stream_call_sign"
        assert result.requires_review is True

    def test_nbc_new_york_finds_wnbc_flagged_for_review(self, engine):
        result = _match(engine, [NBC_NY], STREAMS)[101]

        assert result.best_match is not None
        assert result.best_match.epg_name == "WNBC-DT (NBC)"
        assert result.requires_review is True

    def test_only_rows_sharing_a_name_token_are_offered(self, engine):
        # WABC-DT2 (LOCALISH) is the same station's diginet but shares no
        # token with "ABC New York". KABC, WLS and ABC News Live are
        # other stations or national rows. Only the primary feed is offered.
        result = _match(engine, [ABC_NY], STREAMS)[100]

        assert _names(result) == ["WABC-DT (ABC)"]


class TestStreamCallSignExtraction:
    """probe_tokens.py: which stream names yield a call sign."""

    @pytest.mark.parametrize("stream_name,expected", [
        ("US: ABC 7 WABC", "WABC"),
        ("US| WFLA NBC TAMPA", "WFLA"),
        ("US: NBC (WNBC) | Backup WNBC-DT", "WNBC"),
        ("US: FOX 5 WNYW HD / NEW YORK", "WNYW"),
        ("US: WGN-TV CHICAGO", "WGN"),
    ])
    def test_real_call_signs_are_read(self, stream_name, expected):
        assert extract_stream_call_sign([{"name": stream_name}]) == expected

    @pytest.mark.parametrize("stream_name", [
        "US: HD ESPN", "UK: SKY KIDS HD", "US: NAT GEO WILD HD", "WWE NETWORK",
        "KBS WORLD", "US: WNBA LEAGUE PASS", "BBC WORLD NEWS", "US: WETV",
        "4K | WOW PRESENTS", "US: KIDS & FAMILY", "PPV | WWE RAW", "VIP | KTV",
        "USA: CNN", "CA: CBC TORONTO CBLT", "MX: XEW CANAL 2", "UK: ITV WALES",
        "US: WGN AMERICA", "AR: MBC KSA", "US: WEATHER NATION", "IN: ZEE WORLD",
        "US: FOX WEST", "NFL: KC CHIEFS", "US | WILD EAST", "US: KIDS WEST",
        "USA | WOMEN'S SPORTS", "US: WEEKEND PASS",
    ])
    def test_common_words_and_bare_three_letters_are_not_call_signs(self, stream_name):
        assert extract_stream_call_sign([{"name": stream_name}]) is None

    def test_streams_naming_different_stations_give_none(self):
        streams = [{"name": "NY | ABC WABC"}, {"name": "LA | ABC KABC"}]
        assert extract_stream_call_sign(streams) is None


# --- probe_rank.py, legacy engine-less path, as the reviewer ran it -------

def _e(i, n, t):
    return {"id": i, "name": n, "tvg_id": t, "epg_source": {"id": 1, "name": "X"}}


def _run(chname, snames, guide, fallback=True, monkeypatch=None):
    streams = [{"id": i + 1, "name": s, "channel_group_name": ""} for i, s in enumerate(snames)]
    ch = {"id": 1, "name": chname, "streams": [s["id"] for s in streams]}
    if not fallback:
        monkeypatch.setattr(em, "extract_stream_call_sign", lambda s: None)
    return batch_find_epg_matches(channels=[ch], all_streams=streams, epg_data=guide, engine=None)[0]


def _scored(result):
    return [(m.epg_name, m.confidence, m.match_type) for m in result.matches]


G1 = [_e(1, "Nat Geo", "NatGeo.us"), _e(2, "Nat Geo Wild", "NatGeoWild.us")]
G2 = [_e(1, "BBC News", "BBCNews.uk"), _e(2, "BBC World News", "BBCWorldNews.uk"), _e(3, "Zee World", "ZeeWorld.za")]
G3 = [_e(1, "Nickelodeon", "Nickelodeon.uk"), _e(2, "Sky Kids", "SkyKids.uk"), _e(3, "Pop Kids", "PopKids.uk")]
G4 = [_e(1, "ABC News Live", "ABCNewsLive.us"), _e(2, "WABC-DT (ABC)", "WABC-DT.us"), _e(3, "WWE Network", "WWE.us")]
G5 = [_e(1, "Peacock", "Peacock.us"), _e(2, "WWE Network", "WWE.us")]
G6 = [_e(1, "ESPN", "ESPN.us"), _e(2, "WNBA League Pass", "WNBA.us"), _e(3, "ESPN2", "ESPN2.us")]
G7 = [_e(1, "ITV", "ITV.uk"), _e(2, "ITV Wales", "ITVWales.uk"), _e(3, "S4C Wales", "S4C.uk"), _e(4, "BBC One Wales", "BBCOneWales.uk")]

NO_NEW_NOISE = {
    "A": ("Nat Geo", ["US: NAT GEO WILD HD", "US: NAT GEO HD"], G1),
    "B": ("BBC News", ["UK: BBC NEWS HD", "BBC WORLD NEWS"], G2),
    "C": ("Nickelodeon", ["UK: NICKELODEON KIDS HD"], G3),
    "D": ("Peacock", ["US: PEACOCK WWE"], G5),
    "E": ("ESPN", ["US: ESPN WNBA"], G6),
    "F": ("ITV", ["UK: ITV WALES HD"], G7),
    "H": ("Cartoon Toons", ["US: KIDS & FAMILY"], G3),
    "I": ("ABC News", ["US: ABC NEWS WWE PROMO"], G4),
    "J": ("Nat Geo", ["US: NAT GEO WILD HD"], [_e(2, "Nat Geo Wild", "NatGeoWild.us")]),
    "N": ("Kids Central", ["US: KIDS CENTRAL"], [_e(1, "Kids Central HD", "x.us")]),
    "P": ("Sportsnet", ["CA: SPORTSNET HD", "CA: SPORTSNET (WORLD FEED)"],
          [_e(1, "Sportsnet One", "SN1.ca"), _e(2, "Sportsnet World", "SNW.ca")]),
    "Q": ("ESPN", ["US: ESPN", "US: ESPN | WNBA LIVE"],
          [_e(1, "ESPN HD", "ESPN.us"), _e(2, "ESPN WNBA", "x.us")]),
}


class TestReviewerProbes:
    @pytest.mark.parametrize("probe", sorted(NO_NEW_NOISE))
    def test_probe_matches_the_behaviour_without_the_stream_fallback(self, probe, monkeypatch):
        chname, snames, guide = NO_NEW_NOISE[probe]
        new = _scored(_run(chname, snames, guide))
        old = _scored(_run(chname, snames, guide, fallback=False, monkeypatch=monkeypatch))

        assert new == old

    def test_probe_j_stays_below_the_default_threshold(self):
        result = _run("Nat Geo", ["US: NAT GEO WILD HD"], [_e(2, "Nat Geo Wild", "NatGeoWild.us")])

        assert _scored(result) == [("Nat Geo Wild", 75, "prefix")]
        assert result.requires_review is False

    def test_probe_p_keeps_the_old_tie(self):
        result = _run(
            "Sportsnet", ["CA: SPORTSNET HD", "CA: SPORTSNET (WORLD FEED)"],
            [_e(1, "Sportsnet One", "SN1.ca"), _e(2, "Sportsnet World", "SNW.ca")],
        )

        assert _scored(result) == [
            ("Sportsnet One", 63, "prefix"), ("Sportsnet World", 63, "prefix"),
        ]

    def test_probe_k_is_forced_to_review_whatever_its_score(self):
        result = _run("ABC New York", ["US: ABC 7 WABC"], [_e(1, "WABC ABC New York HD", "WABC.us")])

        assert _names(result) == ["WABC ABC New York HD"]
        assert result.best_match.match_source == "stream_call_sign"
        assert result.requires_review is True
        # The review probe measured 87 with the stream sign's +10. The lead is
        # scored without it, so it cannot outrank a name candidate by it.
        assert result.best_match.confidence == 77

    def test_stream_sign_adds_nothing_to_a_name_candidate(self, monkeypatch):
        # The row is a PREFIX candidate by name and carries the stream's call
        # sign. Its score must not gain the +10 call-sign term.
        guide = [_e(1, "ABC New York (WABC)", "x.us")]
        new = _run("ABC New York", ["US: ABC 7 WABC"], guide)
        old = _run("ABC New York", ["US: ABC 7 WABC"], guide, fallback=False, monkeypatch=monkeypatch)

        assert _scored(new) == _scored(old)
        assert new.best_match.match_source == "name"
        assert new.requires_review is False

    def test_name_call_sign_keeps_its_score_bonus(self):
        # Unchanged behaviour: a call sign in the channel NAME still adds +10
        # and its candidates are ordinary name candidates.
        result = _run("ABC WABC New York", [], [_e(1, "WABC-DT (ABC)", "WABC-DT.us")])

        assert result.best_match.match_source == "name"
        assert result.requires_review is False


class TestStreamCallSignPrecisionGuards:
    def test_channel_name_call_sign_wins_over_the_stream(self, engine):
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

    def test_a_station_row_sharing_no_name_token_is_not_offered(self, engine):
        channel = {"id": 1, "name": "Local News Seven", "streams": [1]}
        streams = [{"id": 1, "name": "US: ABC 7 WABC", "channel_group_name": ""}]
        result = _match(engine, [channel], streams)[1]

        assert result.matches == []
