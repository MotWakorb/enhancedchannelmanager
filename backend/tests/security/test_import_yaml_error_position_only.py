"""The tag and normalization imports report a YAML parse error by position
only (enhancedchannelmanager-f88y3.5, follow-up).

Both routes answered an unparseable body with ``f"Invalid YAML: {e}"``, which
carries PyYAML's quoted snippet of the input. A credential URL in that snippet
reached the response raw, and scrubbing would not be enough: PyYAML cuts the
snippet with ``" ... "``, splitting the URL so the URL rules no longer see a
whole path. The detail is now ``yaml_safety.yaml_error_detail``: the parser's
problem plus line and column, with no snippet, as the pipeline and dummy-EPG
imports already do.
"""
from __future__ import annotations

import re

import pytest

ROUTES = ("/api/tags/import", "/api/normalization/import")

CASES = [
    (
        "a: b\n  c: http://tnuser:tnpw55f8@h.invalid/get.php?password=tnpw55f8\n",
        "Invalid YAML: mapping values are not allowed here (line 2, column 4)",
        ("tnpw55f8", "tnuser", "h.invalid"),
    ),
    # The " ... " cut shapes the f88y3.2 review found.
    (
        'groups:\n - name: x\n   : "http://h.invalid/U/PWsecretT/12345.ts',
        "Invalid YAML: expected <block end>, but found ':' (line 3, column 4)",
        ("PWs", "/U/", "h.invalid"),
    ),
    (
        'groups:\n - name: x\n   : "http://h.invalid:8080/live/XCuserT5/XCpassT5/12345.ts',
        None,
        ("XCu", "XCp", "h.invalid"),
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    ("yaml_content", "expected", "secrets"), CASES,
    ids=["userinfo", "xc-shape", "xc-live"],
)
async def test_invalid_import_yaml_detail_carries_no_snippet(
    async_client, route, yaml_content, expected, secrets,
):
    response = await async_client.post(route, json={"yaml_content": yaml_content})

    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert re.fullmatch(r"Invalid YAML: [^\n]+ \(line \d+, column \d+\)", detail), detail
    if expected is not None:
        assert detail == expected
    for secret in secrets:
        assert secret not in response.text, f"{secret!r} leaked: {detail!r}"
