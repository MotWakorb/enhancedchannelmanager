"""The Channel Pipeline router's logs and error details never carry raw
exception text (enhancedchannelmanager-f88y3.5).

f88y3.2 scrubbed the engine. ``routers/channel_pipeline.py`` beside it still
had about sixty log calls passing a bare exception or using
``logger.exception`` (which appends the original, unscrubbed traceback to the
console, ring and persistent logs), the bundle analyzer echoed ``{e}`` in three
400 details, and the debug bundle wrote ``"<Type>: {e}"`` into its job error
and several of its JSON members. A Dispatcharr error can quote a provider URL
with credentials, and its ``__cause__`` can carry more.

Each site now follows the 3hob5 pattern: ``redact_exception(e)`` where a
traceback was kept, ``redact_log_diagnostic(str(e))`` for message text, a fixed
message (or the router's ``_safe_failure_message``) for anything a caller or a
bundle reader sees, and the rules.yaml parse error carries the parser's problem
and position only, as f88y3.2 did for the YAML import.

Two AST guards cover the whole file: the shared 3hob5 log guard, and a sibling
that also finds exception text interpolated outside a redaction call, which
the log guard cannot see (``f"...{e}"`` in a detail or a dict). Both have bite
tests.
"""
from __future__ import annotations

import io
import re
import tarfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from tests.security._exception_text_ast import LOCAL_TEXT_MARKER, Module
from tests.security.test_channels_router_log_redaction import (
    REGISTERED,
    SECRETS,
    UNREGISTERED_URL,
    _error,
    _raw_exception_log_calls,
)

ROUTER_SOURCE = (
    Path(__file__).resolve().parents[2] / "routers" / "channel_pipeline.py"
)
LOGGER_NAME = "routers.channel_pipeline"
BUNDLE_PATH = "/api/channel-pipeline/rules/analyze/from-bundle"

# A site whose exception is raised by ECM itself with fixed, credential-free
# text (a plan-store refusal, an id-only drift message, an operator's own
# YAML field error) may echo it, but only when the line says so and why
# (``LOCAL_TEXT_MARKER``). The redactor list and the shapes recognised live in
# ``_exception_text_ast``.


def _raw_exception_text(source: str) -> list[str]:
    """Exception text rendered outside a redactor anywhere in ``source``:
    ``str()``/``repr()``, an f-string field, ``%``, ``.format``, ``detail=e``
    or a ``traceback.format_*`` call (see ``_exception_text_ast``)."""
    module = Module(source)
    offenders = {
        f"{lineno}: {label}" for lineno, label in module.unsafe_renderings(module.tree)
    }
    return sorted(offenders, key=lambda s: (int(s.split(":")[0]), s))


def test_text_guard_detects_raw_exception_text():
    """The instrument bites on each shape it claims to find, and spares the
    approved ones."""
    sample = (
        "try:\n    pass\nexcept Exception as e:\n"
        "    raise HTTPException(400, detail=f'bad: {e}')\n"
        "    entry['error'] = f'{type(e).__name__}: {e}'\n"
        "    blob = {'error': str(e)}\n"
        "    other = repr(e)\n"
        "    ok1 = redact_log_diagnostic(str(e))\n"
        "    ok2 = _safe_failure_message(e)\n"
        "    ok3 = f'x {redact_log_diagnostic(str(e))}'\n"
        "    ok4 = f'{type(e).__name__}'\n"
        "    ok5 = str(e)  # local-exception-text: plan-store refusal\n"
    )
    assert _raw_exception_text(sample) == [
        "4: f-string {e}", "5: f-string {e}", "6: str(e)", "7: repr(e)",
    ]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # The f88y3.5 security review's probe shapes (probe_guard.py).
        ("x = 'bad: %s' % e", ["4: % e"]),
        ("x = 'bad: %s' % (e,)", ["4: % e"]),
        ("x = 'bad: {}'.format(e)", ["4: format(e)"]),
        ("x = {'error': e.args[0]}", ["4: e.args"]),  # args IS the message text
        ("x = f'{e.args}'", ["4: f-string {e.args}"]),
        ("x = str(e.__cause__)", ["4: str(e.__cause__)"]),
        ("x = f'{e.__context__}'", ["4: f-string {e.__context__}"]),
        ("err = e\n    x = f'{err}'", ["5: f-string {err}"]),
        ("raise HTTPException(500, detail=traceback.format_exc())",
         ["4: traceback.format_exc()"]),
        ("raise HTTPException(400, detail=e)", ["4: detail=e"]),
        ("logging.exception(f'x {e}')", ["4: f-string {e}"]),
        ("x = f'{e!r}'", ["4: f-string {e}"]),
        # A marker on another line of the same statement does not exempt it.
        ("x = (\n        str(e)\n    )  # local-exception-text: whatever", ["5: str(e)"]),
        # A redactor beside, not around, the rendering does not exempt it.
        ("x = limit_message('a', 'b', e) + str(e)", ["4: str(e)"]),
        # Approved shapes stay quiet.
        ("x = redact_log_diagnostic('%s' % e)", []),
        ("x = e.status_code", []),
    ],
    ids=[
        "percent", "percent_tuple", "format", "args_value", "args_fstring",
        "cause_str", "context_fstring", "rebind", "traceback", "detail_bare",
        "logging_exception_fstr", "repr_fstring", "marker_other_line",
        "redactor_beside", "ok_redacted", "ok_other_attr",
    ],
)
def test_text_guard_detects_each_widened_shape(body, expected):
    sample = f"try:\n    pass\nexcept Exception as e:\n    {body}\n"
    assert _raw_exception_text(sample) == expected


def test_rebinding_outside_the_handler_is_still_followed():
    """``last_exc = e`` inside the handler, rendered after the loop."""
    sample = (
        "def f():\n"
        "    for _ in range(3):\n"
        "        try:\n            pass\n"
        "        except Exception as e:\n"
        "            last_exc = e\n"
        "    raise RuntimeError(f'gave up: {last_exc}')\n"
    )
    assert _raw_exception_text(sample) == ["7: f-string {last_exc}"]


def test_no_channel_pipeline_router_log_passes_a_raw_exception():
    """The 3hob5 log guard, pointed at this router. Its bite test is
    ``test_guard_detects_raw_exception_logging``."""
    assert _raw_exception_log_calls(ROUTER_SOURCE.read_text()) == []


def test_no_channel_pipeline_router_text_carries_a_raw_exception():
    assert _raw_exception_text(ROUTER_SOURCE.read_text()) == []


def test_every_local_text_exemption_names_its_reason():
    """A bare marker would make the exemption free; each must say why."""
    marked = [
        line for line in ROUTER_SOURCE.read_text().splitlines()
        if LOCAL_TEXT_MARKER in line
    ]
    assert marked, "the exemption is exercised, so its rule is pinned"
    assert all(line.split(LOCAL_TEXT_MARKER, 1)[1].strip() for line in marked)


# ---------------------------------------------------------------------------
# Logs, through the real app
# ---------------------------------------------------------------------------
def _router_records(caplog) -> list:
    return [r for r in caplog.records if r.name == LOGGER_NAME]


def _assert_records_scrubbed(caplog) -> None:
    for record in _router_records(caplog):
        message = record.getMessage()
        for secret in SECRETS:
            assert secret not in message, f"{secret!r} leaked: {message[:400]!r}"
        assert record.exc_info is None or record.exc_info == (None, None, None)
        assert record.exc_text is None


@pytest.mark.asyncio
async def test_route_failure_logs_a_scrubbed_chain(async_client, caplog):
    with patch("routers.channel_pipeline.get_session", side_effect=_error()), \
            caplog.at_level("DEBUG", logger=LOGGER_NAME):
        response = await async_client.get("/api/channel-pipeline/rules")

    assert response.status_code == 500, response.text
    for secret in SECRETS:
        assert secret not in response.text
    _assert_records_scrubbed(caplog)
    failure = [
        r.getMessage() for r in _router_records(caplog)
        if r.getMessage().startswith("[AUTO-CREATE] Failed to get auto-creation rules")
    ]
    assert len(failure) == 1
    # The diagnostic survives, cause included.
    assert "Traceback" in failure[0]
    assert "outer-marker" in failure[0] and "cause-marker" in failure[0]


# ---------------------------------------------------------------------------
# The bundle analyzer's 400 details
# ---------------------------------------------------------------------------
def _bundle(rules_yaml: str) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = rules_yaml.encode()
        info = tarfile.TarInfo("rules.yaml")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


async def _post_bundle(client, payload: bytes):
    return await client.post(
        BUNDLE_PATH,
        files={"file": ("bundle.tar.gz", payload, "application/gzip")},
    )


@pytest.mark.asyncio
async def test_bundle_read_failure_detail_is_fixed(async_client, caplog):
    with patch("routers.channel_pipeline._read_upload_capped",
               new=AsyncMock(side_effect=_error())), \
            caplog.at_level("DEBUG", logger=LOGGER_NAME):
        response = await _post_bundle(async_client, b"irrelevant")

    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "Failed to read the uploaded file."
    _assert_records_scrubbed(caplog)


@pytest.mark.asyncio
async def test_bundle_archive_failure_detail_is_fixed(async_client, caplog):
    error = tarfile.TarError(f"outer-marker {REGISTERED} {UNREGISTERED_URL}")
    with patch("routers.channel_pipeline._scan_debug_bundle", side_effect=error), \
            caplog.at_level("DEBUG", logger=LOGGER_NAME):
        response = await _post_bundle(async_client, b"irrelevant")

    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "Uploaded file is not a valid tar.gz archive."
    _assert_records_scrubbed(caplog)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rules_yaml", "expected", "secrets"),
    [
        (
            "a: b\n  c: http://f5user:f5pw88y3@h.invalid/get.php?password=f5pw88y3\n",
            "rules.yaml is not valid YAML: mapping values are not allowed here "
            "(line 2, column 4)",
            ("f5pw88y3", "f5user", "h.invalid"),
        ),
        # PyYAML cuts its snippet with " ... ", splitting the URL so the URL
        # rules no longer see a whole path (the f88y3.2 review shapes).
        (
            'rules:\n - name: x\n   : "http://h.invalid/U/PWsecret5/12345.ts',
            "rules.yaml is not valid YAML: expected <block end>, but found ':' "
            "(line 3, column 4)",
            ("PWs", "/U/", "h.invalid"),
        ),
        (
            'rules:\n - name: x\n   : "http://h.invalid:8080/live/XCuser55/XCpass55/12345.ts',
            None,
            ("XCu", "XCp", "h.invalid"),
        ),
    ],
    ids=["userinfo", "xc-shape", "xc-live"],
)
async def test_bundle_rules_yaml_error_carries_no_snippet(
    async_client, rules_yaml, expected, secrets,
):
    response = await _post_bundle(async_client, _bundle(rules_yaml))

    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert re.fullmatch(
        r"rules\.yaml is not valid YAML: [^\n]+ \(line \d+, column \d+\)", detail
    ), detail
    if expected is not None:
        assert detail == expected
    for secret in secrets:
        assert secret not in detail, f"{secret!r} leaked: {detail!r}"


# ---------------------------------------------------------------------------
# The debug bundle's job error
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_debug_bundle_job_error_is_scrubbed(caplog):
    from routers import channel_pipeline as cp

    job = cp._DebugBundleJob(owner_key="f88y3-5")
    cp._DEBUG_BUNDLE_JOBS["f88y3-5-job"] = job
    try:
        with patch("routers.channel_pipeline._build_debug_bundle",
                   new=AsyncMock(side_effect=_error())), \
                caplog.at_level("DEBUG", logger=LOGGER_NAME):
            await cp._run_debug_bundle_job("f88y3-5-job")

        assert job.status == "failed"
        assert job.error.startswith("RuntimeError: ")
        for secret in SECRETS:
            assert secret not in job.error, f"{secret!r} leaked: {job.error!r}"
        _assert_records_scrubbed(caplog)
        failure = [
            r.getMessage() for r in _router_records(caplog)
            if "Debug bundle job f88y3-5-job failed" in r.getMessage()
        ]
        assert len(failure) == 1 and "cause-marker" in failure[0]
    finally:
        cp._clear_debug_bundle_jobs_for_tests()
