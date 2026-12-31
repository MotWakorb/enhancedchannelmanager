"""Dispatcharr feature gates by version (beads 2qhk4 and h7xxj.1).

A Dispatcharr too old for a feature ignores the unknown field or has no such
route, so ECM must say the feature is unavailable rather than send a request
that silently does nothing. ``dispatcharr_feature_gates`` decides that from
the version Dispatcharr reports, and says why when the answer is no.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from dispatcharr_feature_gates import (
    CHANNEL_PROFILE_START_EMPTY,
    FEATURE_GATES,
    M3U_AUTO_CREATED_CHANNELS_COUNT,
    dispatcharr_feature_support,
    feature_support_for_version,
)


def _client(version_payload=None, error=None):
    client = MagicMock()
    if error is not None:
        client.get_version = AsyncMock(side_effect=error)
    else:
        client.get_version = AsyncMock(return_value=version_payload)
    return client


class TestTheTable:

    def test_start_empty_needs_030(self):
        assert FEATURE_GATES[CHANNEL_PROFILE_START_EMPTY].since == (0, 30)

    def test_auto_created_count_needs_035(self):
        assert FEATURE_GATES[M3U_AUTO_CREATED_CHANNELS_COUNT].since == (0, 35)


class TestForVersion:

    @pytest.mark.parametrize("version", ["0.30.0", "0.35.1", "0.36.0", "1.0.0"])
    def test_supported_at_or_after_the_version(self, version):
        support = feature_support_for_version(version, CHANNEL_PROFILE_START_EMPTY)
        assert support.supported is True
        assert support.reason is None
        assert support.dispatcharr_version == version

    @pytest.mark.parametrize("version", ["0.28.2", "0.29.0"])
    def test_unsupported_before_the_version_names_both_versions(self, version):
        support = feature_support_for_version(version, CHANNEL_PROFILE_START_EMPTY)
        assert support.supported is False
        assert "0.30" in support.reason
        assert version in support.reason

    def test_count_unsupported_on_034(self):
        support = feature_support_for_version("0.34.2", M3U_AUTO_CREATED_CHANNELS_COUNT)
        assert support.supported is False
        assert "0.35" in support.reason

    @pytest.mark.parametrize("version", [None, "", "unknown", 35, "x" * 500])
    def test_unknown_version_is_unsupported_and_says_why(self, version):
        support = feature_support_for_version(version, CHANNEL_PROFILE_START_EMPTY)
        assert support.supported is False
        assert support.version_known is False
        assert "could not read the Dispatcharr version" in support.reason

    def test_as_dict_shape(self):
        support = feature_support_for_version("0.28.2", CHANNEL_PROFILE_START_EMPTY)
        assert support.as_dict() == {
            "supported": False,
            "reason": support.reason,
            "dispatcharr_version": "0.28.2",
            "min_dispatcharr_version": "0.30",
        }


@pytest.mark.asyncio
class TestReadsTheVersion:

    async def test_reads_the_reported_version(self):
        client = _client({"version": "0.35.1", "timestamp": None})
        support = await dispatcharr_feature_support(client, CHANNEL_PROFILE_START_EMPTY)
        assert support.supported is True
        client.get_version.assert_awaited_once()
        # Best effort: a version read never spends a login on a 401 retry.
        assert client.get_version.await_args.kwargs.get("retry_on_401") is False

    async def test_a_failed_read_is_unknown_not_supported(self):
        client = _client(error=RuntimeError("connection refused"))
        support = await dispatcharr_feature_support(client, CHANNEL_PROFILE_START_EMPTY)
        assert support.supported is False
        assert support.version_known is False

    async def test_a_malformed_body_is_unknown(self):
        client = _client(["not", "a", "dict"])
        support = await dispatcharr_feature_support(client, CHANNEL_PROFILE_START_EMPTY)
        assert support.supported is False

    async def test_the_version_is_reused_for_the_same_client(self):
        client = _client({"version": "0.35.1"})
        await dispatcharr_feature_support(client, CHANNEL_PROFILE_START_EMPTY)
        await dispatcharr_feature_support(client, M3U_AUTO_CREATED_CHANNELS_COUNT)
        assert client.get_version.await_count == 1

    async def test_a_failed_read_is_not_reused(self):
        client = _client(error=RuntimeError("timeout"))
        await dispatcharr_feature_support(client, CHANNEL_PROFILE_START_EMPTY)
        client.get_version = AsyncMock(return_value={"version": "0.35.1"})
        support = await dispatcharr_feature_support(client, CHANNEL_PROFILE_START_EMPTY)
        assert support.supported is True

    async def test_a_new_client_reads_again(self):
        first = _client({"version": "0.28.2"})
        second = _client({"version": "0.35.1"})
        assert (await dispatcharr_feature_support(first, CHANNEL_PROFILE_START_EMPTY)).supported is False
        assert (await dispatcharr_feature_support(second, CHANNEL_PROFILE_START_EMPTY)).supported is True
