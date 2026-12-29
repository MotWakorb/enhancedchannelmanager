"""Provenance options of scripts/record_dispatcharr_openapi_manifest.py (bead pge24).

A manifest captured from a floating tag cannot be reproduced. The recorder
therefore takes the image reference (pinned by digest) and the literal
``GET /api/core/version/`` reply, and writes both into the capture block.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "record_dispatcharr_openapi_manifest.py"

_SCHEMA = {
    "info": {"version": "1.0.0"},
    "paths": {
        "/api/core/version/": {"get": {}},
        "/api/m3u/accounts/{id}/": {
            "parameters": [{"name": "id", "in": "path", "schema": {"type": "integer"}}],
            "get": {},
            "patch": {},
        },
    },
}
_IMAGE = "ghcr.io/dispatcharr/dispatcharr@sha256:" + "a" * 64


@pytest.fixture(scope="module")
def recorder():
    spec = importlib.util.spec_from_file_location("record_dispatcharr_manifest", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_image_and_version_response_are_recorded(recorder, tmp_path):
    schema_path = tmp_path / "schema.json"
    schema_path.write_text(json.dumps(_SCHEMA))
    output = tmp_path / "manifest.json"

    status = recorder.main([
        "--schema", str(schema_path),
        "--dispatcharr-version", "0.35.1",
        "--captured-at", "2026-12-25",
        "--image", _IMAGE,
        "--version-response", '{"version": "0.35.1", "timestamp": null}',
        "--output", str(output),
    ])

    assert status == 0
    capture = json.loads(output.read_text())["capture"]
    assert capture["image"] == _IMAGE
    assert capture["version_response"] == {"version": "0.35.1", "timestamp": None}
    assert capture["path_count"] == 2


def test_provenance_options_are_optional(recorder):
    manifest = recorder.build_manifest(
        _SCHEMA, dispatcharr_version="0.28.2", captured_at="2026-08-03"
    )
    assert "image" not in manifest["capture"]
    assert "version_response" not in manifest["capture"]


def test_an_image_reference_without_a_digest_is_refused(recorder, tmp_path, capsys):
    schema_path = tmp_path / "schema.json"
    schema_path.write_text(json.dumps(_SCHEMA))

    status = recorder.main([
        "--schema", str(schema_path),
        "--dispatcharr-version", "0.35.1",
        "--image", "ghcr.io/dispatcharr/dispatcharr:latest",
        "--output", str(tmp_path / "manifest.json"),
    ])

    assert status == 1
    assert "digest" in capsys.readouterr().err
    assert not (tmp_path / "manifest.json").exists()


def test_a_version_response_that_disagrees_is_refused(recorder, tmp_path, capsys):
    schema_path = tmp_path / "schema.json"
    schema_path.write_text(json.dumps(_SCHEMA))

    status = recorder.main([
        "--schema", str(schema_path),
        "--dispatcharr-version", "0.35.1",
        "--version-response", '{"version": "0.34.1", "timestamp": null}',
        "--output", str(tmp_path / "manifest.json"),
    ])

    assert status == 1
    assert "0.34.1" in capsys.readouterr().err
