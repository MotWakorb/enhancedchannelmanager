"""Shared base-URL normalization vectors (bead ivxuv).

``frontend/src/utils/outboundBaseUrlVectors.json`` is read by this file AND by
``frontend/src/utils/outboundBaseUrl.test.ts``, so the Settings page asks for a
media server's key exactly when ``POST /api/settings`` sees a new base URL.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from routers.settings import _base_url_syntax

VECTORS = json.loads(
    (
        Path(__file__).resolve().parents[3]
        / "frontend" / "src" / "utils" / "outboundBaseUrlVectors.json"
    ).read_text()
)["vectors"]


def test_there_are_vectors_to_check():
    assert len(VECTORS) > 20


@pytest.mark.parametrize("vector", VECTORS, ids=[repr(v["input"]) for v in VECTORS])
def test_backend_normalization_matches_the_shared_vector(vector):
    normalized, error = _base_url_syntax(vector["input"])
    assert normalized == vector["normalized"]
    assert (error is None) == (vector["normalized"] is not None)
