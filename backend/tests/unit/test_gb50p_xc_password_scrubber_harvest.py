"""The log scrubber learns Dispatcharr users' XC passwords (bead gb50p).

``credential_sentinel.collect_credential_values`` harvests by the same key set
the artifact redactor uses, so adding ``xc_password`` there makes the value a
secret everywhere that set is read. ``DispatcharrClient.get_users`` is where
ECM reads user rows, so it registers their secrets with the process-wide
scrubber, as ``get_m3u_accounts`` does for provider credentials.

It registers secrets only. A Dispatcharr username names an account on the
operator's own instance, and ECM's restore notes and logs name users by it on
purpose; registering it would erase those names from every log line.
"""
import pytest
from unittest.mock import AsyncMock, patch

import httpx

import log_utils
from config import DispatcharrSettings
from credential_sentinel import collect_credential_values
from dispatcharr_client import DispatcharrClient

XC_PASSWORD_VALUE = "zzHarvest.xc-gb50p-5521"
USERNAME_VALUE = "zz-harvest-user-gb50p"


def _user_rows():
    return [
        {
            "id": 9,
            "username": USERNAME_VALUE,
            "custom_properties": {"xc_password": XC_PASSWORD_VALUE, "catchup_enabled": True},
        }
    ]


def _response(json_body):
    resp = AsyncMock(spec=httpx.Response)
    resp.status_code = 200
    resp.json = lambda: json_body
    resp.raise_for_status = lambda: None
    return resp


def test_collect_credential_values_treats_xc_password_as_a_secret():
    secrets, identities = collect_credential_values(_user_rows())
    assert XC_PASSWORD_VALUE in secrets
    assert XC_PASSWORD_VALUE not in identities


@pytest.mark.asyncio
async def test_get_users_registers_xc_passwords_but_not_usernames():
    client = DispatcharrClient(
        DispatcharrSettings(url="http://dispatcharr:8000", auth_method="api_key",
                            dispatcharr_api_key="key-123")
    )
    try:
        with patch.object(client, "_request", AsyncMock(return_value=_response(_user_rows()))):
            users = await client.get_users()
    finally:
        await client.close()
    assert users == _user_rows()
    forms = log_utils.get_registered_sensitive_value_forms()
    assert XC_PASSWORD_VALUE in forms
    assert USERNAME_VALUE not in forms
    scrubbed = log_utils._redact_persistent_string(
        "user %s logged in with %s" % (USERNAME_VALUE, XC_PASSWORD_VALUE)
    )
    assert XC_PASSWORD_VALUE not in scrubbed
    assert USERNAME_VALUE in scrubbed
