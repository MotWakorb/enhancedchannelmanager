"""The legacy YAML backup routes report a parse error by position only
(enhancedchannelmanager-f88y3.5, security review F2).

``POST /api/backup/validate`` and ``POST /api/backup/restore-yaml`` share
``routers.backup._parse_yaml_export``, which answered an unparseable upload
with ``"Invalid YAML: %s" % str(e)``: PyYAML's quoted snippet of the upload,
cut with ``" ... "`` where the URL rules cannot see a whole credential URL.
It now uses ``yaml_safety.yaml_error_detail``.
"""
from __future__ import annotations

import re

import pytest

from tests.security.test_import_yaml_error_position_only import CASES


async def _validate(client, content: bytes):
    return await client.post(
        "/api/backup/validate",
        files={"file": ("export.yaml", content, "text/yaml")},
    )


async def _restore(client, content: bytes):
    return await client.post(
        "/api/backup/restore-yaml",
        files={"file": ("export.yaml", content, "text/yaml")},
        data={"sections": '["tag_groups"]'},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("send", [_validate, _restore], ids=["validate", "restore-yaml"])
@pytest.mark.parametrize(
    ("yaml_content", "expected", "secrets"), CASES,
    ids=["userinfo", "xc-shape", "xc-live"],
)
async def test_invalid_backup_yaml_detail_carries_no_snippet(
    async_client, send, yaml_content, expected, secrets,
):
    response = await send(async_client, yaml_content.encode())

    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert re.fullmatch(r"Invalid YAML: [^\n]+ \(line \d+, column \d+\)", detail), detail
    if expected is not None:
        assert detail == expected
    for secret in secrets:
        assert secret not in response.text, f"{secret!r} leaked: {detail!r}"
