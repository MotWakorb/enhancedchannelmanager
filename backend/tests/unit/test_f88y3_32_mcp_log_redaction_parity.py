"""The MCP server's vendored log scrubber stays in step with the backend's.

Bead enhancedchannelmanager-f88y3.32. The MCP image is built from
``mcp-server/`` alone, so ``mcp-server/log_redaction.py`` carries a small
stdlib-only copy of the backend rules instead of importing ``log_utils``.
This test pins each copied pattern and vocabulary to its backend source and
runs one corpus through both scrubbers, in the backend suite, where both are
importable. It catches an edit to a copied rule on either side, and a corpus
shape that either scrubber stops removing. It does NOT catch a new backend
rule that was never copied: the backend scrubs far more shapes than the MCP
copy does, and a shape outside the corpus is not compared.

The secrets are built from patterned parts (docs/pytest_conventions.md).
"""
import importlib.util
from pathlib import Path

import pytest

import credential_sentinel
import log_utils
import obfuscate
from cloud_storage import upload_security

MCP_MODULE_PATH = Path(__file__).resolve().parents[3] / "mcp-server" / "log_redaction.py"


@pytest.fixture(scope="module")
def mcp_redaction():
    spec = importlib.util.spec_from_file_location("ecm_mcp_log_redaction", MCP_MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "mcp_name, backend_module, backend_name",
    [
        ("_AUTH_HEADER_RE", upload_security, "_AUTH_HEADER_RE"),
        ("_BEARER_RE", upload_security, "_BEARER_RE"),
        ("_SECRET_KV_RE", upload_security, "_SECRET_KV_RE"),
        ("_TELEGRAM_BOT_TOKEN_RE", log_utils, "_TELEGRAM_BOT_TOKEN_RE"),
        ("_URL_RE", obfuscate, "_URL_RE"),
        ("_TELEGRAM_BOT_SEGMENT_RE", obfuscate, "_TELEGRAM_BOT_SEGMENT_RE"),
        ("_API_VERSION_SEGMENT_RE", obfuscate, "_API_VERSION_SEGMENT_RE"),
    ],
)
def test_copied_pattern_matches_the_backend(mcp_redaction, mcp_name, backend_module, backend_name):
    ours = getattr(mcp_redaction, mcp_name)
    theirs = getattr(backend_module, backend_name)
    assert (ours.pattern, ours.flags) == (theirs.pattern, theirs.flags)


def test_query_key_vocabulary_matches_the_backend(mcp_redaction):
    assert mcp_redaction.URL_CREDENTIAL_QUERY_KEYS == (
        credential_sentinel.URL_CREDENTIAL_QUERY_KEYS | obfuscate._LOG_EXTRA_QUERY_KEYS
    )


def test_sentinel_matches_the_backend(mcp_redaction):
    assert mcp_redaction.REDACTED == log_utils.REDACTION_SENTINEL


_S = "Pr" * 8 + "32"
CORPUS = {
    "discord webhook": "https://discord.com/api/webhooks/" + "5" * 18 + "/" + _S + "-" + "Qq" * 10,
    "discord webhook v10": "https://discord.com/api/v10/webhooks/" + "5" * 18 + "/" + _S + "Zz" * 8 + "?wait=true",
    "telegram url": "https://api.telegram.org/bot" + "510051005:" + _S + "Tg" * 8 + "/sendMessage",
    "telegram bare": "token " + "510051005:" + _S + "Tg" * 8 + " rejected",
    "basic auth url": "http://operator:" + _S + "@provider.example:8080/get.php",
    "query password": "http://provider.example/get.php?username=operator&password=" + _S,
    "query api_key": "http://provider.example/api?api_key=" + _S + "&page=2",
    "authorization header": "Authorization: Bearer " + _S,
    "bearer": "sent bearer " + _S,
    "kv pair": "login failed password=" + _S,
    "json pair": '{"api_key": "' + _S + '"}',
    "x-api-key header": "X-API-Key: " + _S,
    "xtream path": "http://provider.example/live/operator/" + _S + "/1001.ts",
}


@pytest.mark.parametrize("shape", sorted(CORPUS))
def test_both_scrubbers_remove_the_secret(mcp_redaction, shape):
    text = CORPUS[shape]
    secret_parts = [_S]
    backend = log_utils._redact_persistent_string(text)
    mcp = mcp_redaction.redact_text(text)

    assert [p for p in secret_parts if p in backend] == [], "backend: " + backend
    assert [p for p in secret_parts if p in mcp] == [], "mcp: " + mcp


def test_both_scrubbers_leave_clean_text_alone(mcp_redaction):
    clean = "[MCP] GET /api/channels failed: 404 Not Found http://ecm:6100/api/channels?page=2"
    assert mcp_redaction.redact_text(clean) == clean
    assert log_utils._redact_persistent_string(clean) == clean
