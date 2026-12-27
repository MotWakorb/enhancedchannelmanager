"""The connection test warns when ECM's Dispatcharr user is not an admin.

Bead enhancedchannelmanager-lkckr. Dispatcharr answers a user below admin
(``user_level`` < 10) with ``200`` and simply leaves fields out, so probing,
backup, restore and sync quietly work from less data. What it leaves out
depends on the release, read from the upstream serializers per tag:

* every release ECM supports (0.28 on): the M3U account ``password``;
* 0.33 on: the stream ``url``;
* 0.35 on: the M3U account ``server_url`` and ``username``, and the EPG source
  ``url``, ``username`` and ``custom_properties``.

The warning names what is missing for the reported version, names the user by
username rather than by id, and says nothing when the level cannot be read.
"""
import pytest

from dispatcharr_client import dispatcharr_login_level_warning


STREAM_URLS = "stream URLs"
M3U_ADDRESSES = "M3U account server addresses"
EPG_ADDRESSES = "EPG source addresses and credentials"
M3U_PASSWORDS = "M3U account passwords"


def _user(level, username="ecm-bot"):
    return {"id": 7, "username": username, "user_level": level}


class TestSilence:
    @pytest.mark.parametrize("level", [10, 11, 99])
    def test_an_admin_gets_no_warning(self, level):
        assert dispatcharr_login_level_warning(_user(level), "0.35.1") is None

    @pytest.mark.parametrize(
        "user",
        [
            None,
            "admin",
            [],
            {},
            {"username": "x"},
            {"user_level": None},
            {"user_level": "1"},
            {"user_level": True},
            {"user_level": 1.5},
        ],
    )
    def test_an_unreadable_level_gets_no_warning(self, user):
        """Only a level Dispatcharr actually reported below admin can warn."""
        assert dispatcharr_login_level_warning(user, "0.35.1") is None


class TestWhatIsMissingByVersion:
    def test_035_names_stream_urls_and_m3u_and_epg_addresses(self):
        warning = dispatcharr_login_level_warning(_user(1), "0.35.1")

        assert STREAM_URLS in warning
        assert "stream probing" in warning
        assert "M3U account server addresses, usernames and passwords" in warning
        assert EPG_ADDRESSES in warning
        assert "backups, restores and sync" in warning
        assert "Dispatcharr 0.35.1" in warning

    def test_a_newer_release_is_treated_like_035(self):
        warning = dispatcharr_login_level_warning(_user(1), "0.36.0")

        assert STREAM_URLS in warning
        assert M3U_ADDRESSES in warning
        assert EPG_ADDRESSES in warning

    @pytest.mark.parametrize("version", ["0.33.0", "v0.34.1"])
    def test_033_and_034_name_stream_urls_and_m3u_passwords_only(self, version):
        warning = dispatcharr_login_level_warning(_user(1), version)

        assert STREAM_URLS in warning
        assert M3U_PASSWORDS in warning
        assert M3U_ADDRESSES not in warning
        assert "EPG" not in warning

    @pytest.mark.parametrize("version", ["0.28.2", "0.32.0"])
    def test_before_033_only_m3u_passwords_are_missing(self, version):
        """0.28 through 0.32 already withheld the M3U password, nothing else."""
        warning = dispatcharr_login_level_warning(_user(1), version)

        assert M3U_PASSWORDS in warning
        assert STREAM_URLS not in warning
        assert "probing" not in warning
        assert "EPG" not in warning

    @pytest.mark.parametrize("version", [None, "", "unknown", 35])
    def test_an_unknown_version_names_everything_and_says_it_depends(self, version):
        warning = dispatcharr_login_level_warning(_user(1), version)

        assert STREAM_URLS in warning
        assert M3U_ADDRESSES in warning
        assert EPG_ADDRESSES in warning
        assert "depends on the Dispatcharr version" in warning


class TestOperatorText:
    def test_the_user_is_named_by_username_not_id(self):
        warning = dispatcharr_login_level_warning(
            {"id": 4242, "username": "kitchen-tv", "user_level": 1}, "0.35.1"
        )

        assert '"kitchen-tv"' in warning
        assert "4242" not in warning

    def test_a_streamer_level_user_is_warned_too(self):
        warning = dispatcharr_login_level_warning(_user(0), "0.35.1")

        assert "not an admin" in warning

    def test_the_warning_says_the_connection_still_saves_and_how_to_fix_it(self):
        warning = dispatcharr_login_level_warning(_user(1), "0.35.1")

        assert "Admin" in warning
        assert "can be saved" in warning

    def test_a_missing_username_still_warns(self):
        warning = dispatcharr_login_level_warning({"user_level": 1}, "0.35.1")

        assert "The Dispatcharr user ECM connects as is not an admin" in warning

    def test_a_hostile_username_is_clamped_to_one_short_line(self):
        hostile = "bob" + "A" * 5000 + "\nINJECTED"
        warning = dispatcharr_login_level_warning(_user(1, hostile), "0.35.1")

        assert "\n" not in warning and "\r" not in warning
        assert "INJECTED" not in warning
        assert len(warning) < 900

    def test_no_em_dashes(self):
        for version in ("0.28.2", "0.33.0", "0.35.1", None):
            warning = dispatcharr_login_level_warning(_user(1), version)
            assert "—" not in warning
