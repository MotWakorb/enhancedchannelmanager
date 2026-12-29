"""A failed compensation write never puts raw upstream text in the 424 or the
stored evidence (enhancedchannelmanager-f88y3.5, security review F3).

``replay_write_plan`` built each ``compensation_errors`` entry as
``f"{method}: {compensation_exc}"``. That list rides on the
``POST /run/commit`` 424 body, the execution log and the snapshot evidence,
and an httpx error names the URL it was talking to. Each entry is now the
method plus ``upstream_error_detail`` or ``scrub_upstream_error_text`` (URLs
dropped, credentials masked); the full chain is logged through
``redact_exception``.

Driven through the real router, the real ``DispatcharrClient`` over an
``httpx.MockTransport``, the real replay and its compensation pass, and the
real persistence, reusing the GH #1009 harness.
"""
from __future__ import annotations

import json

import httpx
import pytest

from tests.integration.test_gh1009_commit_partial_failure_evidence import (
    Upstream,
    _commit,
    _payload,
    _persisted,
)

XC_USER = "synthetic-xc-user-f88y35-c0mp"
XC_PASS = "synthetic-xc-pass-f88y35-9e1d"
PROVIDER = "prov-f88y35-comp.invalid"
CREDENTIAL_URL = f"http://{XC_USER}:{XC_PASS}@{PROVIDER}:8080/live/{XC_USER}/{XC_PASS}/9.ts"
SECRETS = (XC_USER, XC_PASS, PROVIDER)


def _connect_error_naming_a_credential_url(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError(f"connection to {CREDENTIAL_URL} refused", request=request)


@pytest.mark.asyncio
async def test_compensation_error_carries_no_upstream_url(async_client, test_engine, caplog):
    upstream = Upstream()
    upstream.script[("PATCH", "/api/channels/channels/101/")] = Upstream.reject(400)
    upstream.script[("DELETE", "/api/channels/channels/101/")] = (
        _connect_error_naming_a_credential_url
    )
    payload = _payload([
        {"method": "create_channel", "args": [{"name": "New"}]},
        {"method": "update_channel", "args": [-1, {"streams": [5]}]},
    ])

    with caplog.at_level("DEBUG"):
        response, _ = await _commit(async_client, test_engine, upstream, payload)

    assert response.status_code == 424, response.text
    detail = response.json()["detail"]
    assert len(detail["compensation_errors"]) == 1
    # The entry still says which compensation failed, so the orphan is findable.
    assert detail["compensation_errors"][0].startswith("create_channel: ")

    execution, log_entry, evidence = _persisted(test_engine, detail["execution_id"])
    surfaces = {
        "response": response.text,
        "execution_log": json.dumps(log_entry),
        "snapshot_evidence": json.dumps(evidence),
        "error_message": execution.error_message or "",
        "log": "\n".join(record.getMessage() for record in caplog.records),
    }
    for surface, text in surfaces.items():
        for secret in SECRETS:
            assert secret not in text, f"{secret!r} reached the {surface}"
    for record in caplog.records:
        assert record.exc_text is None or not any(s in record.exc_text for s in SECRETS)
