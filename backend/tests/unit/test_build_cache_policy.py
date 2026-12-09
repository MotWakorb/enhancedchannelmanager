"""Pin the BuildKit cache policy of the image build workflow.

Bead enhancedchannelmanager-34vey. The repo's Actions cache is capped at 10 GB
and evicts least-recently-used entries when full. A mode=max export of the ECM
image was ~12 GB, so PR runs evicted entries that other runs were still
writing, and builds failed at their very end with "failed to copy: cache entry
no longer exists". The policy pinned here:

* only pushes to dev write cache; pull requests and main pushes never do;
* the export is mode=min (final image layers only), never mode=max;
* the export carries ignore-error=true, so a lost cache entry cannot fail a
  build whose OCI archive is already written;
* each ECM build reads and writes the same per-architecture scope;
* the MCP builds use no layer cache at all (bead enhancedchannelmanager-wf6dq.23):
  BuildKit keys their `apk upgrade` layer on the base digest and the RUN text,
  never on the Alpine package index, so a cached layer skipped Alpine security
  fixes until a scan blocked the publish;
* the cache settings never reach the archive, build args or digest capture.

Run: python -m pytest --no-cov tests/unit/test_build_cache_policy.py
"""

from __future__ import annotations

import copy
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github/workflows"
BUILD_PUSH = "docker/build-push-action@"

# job id -> (cache scope, OCI archive path); a None scope builds uncached.
EXPECTED_BUILDS = {
    "build-amd64": ("amd64", "/tmp/ecm-amd64.oci.tar"),
    "build-arm64": ("arm64", "/tmp/ecm-arm64.oci.tar"),
    "build-mcp-amd64": (None, "/tmp/mcp-amd64.oci.tar"),
    "build-mcp-arm64": (None, "/tmp/mcp-arm64.oci.tar"),
}
CACHED_BUILDS = {job for job, (scope, _) in EXPECTED_BUILDS.items() if scope}

# (event_name, ref, whether this run may write cache)
EVENTS = [
    ("push", "refs/heads/dev", True),
    ("push", "refs/heads/main", False),
    ("pull_request", "refs/pull/1176/merge", False),
    ("pull_request", "refs/heads/dev", False),
    ("workflow_dispatch", "refs/heads/dev", False),
    ("push", "refs/heads/devel", False),
]

_EXPRESSION = re.compile(r"^\$\{\{\s*(?P<body>.*?)\s*\}\}$", re.DOTALL)
_TOKEN = re.compile(
    r"\s*(?:(?P<op>&&|\|\||==|!=|\(|\))|(?P<str>'[^']*')|(?P<ctx>github\.event_name|github\.ref))"
)


def _evaluate_raw(expression: str, event_name: str, ref: str, *, bare: bool = False):
    """Evaluate a cache-to value the way Actions would for this event.

    Only the operators and contexts this policy needs are accepted. Anything
    else fails, so a rewrite into an unfamiliar shape has to update this test
    rather than pass it unexamined.
    """
    match = _EXPRESSION.match(expression.strip())
    if match:
        body = match.group("body")
    elif bare:
        body = expression.strip()  # `if:` may omit the ${{ }} wrapper
    else:
        return expression  # a literal: applies to every event
    parts: list[str] = []
    position = 0
    while position < len(body):
        token = _TOKEN.match(body, position)
        if not token or token.end() == position:
            raise AssertionError(f"unsupported cache-to expression near {body[position:]!r}")
        position = token.end()
        if token.group("op"):
            parts.append({"&&": " and ", "||": " or "}.get(token.group("op"), token.group("op")))
        elif token.group("str"):
            parts.append(repr(token.group("str")[1:-1]))
        else:
            parts.append(repr({"github.event_name": event_name, "github.ref": ref}[token.group("ctx")]))
    # Python's and/or return operands just like Actions' && / || do here.
    return eval("".join(parts), {"__builtins__": {}}, {})  # noqa: S307 - tokens whitelisted above


def evaluate(expression: str, event_name: str, ref: str) -> str:
    """The cache-to value Actions would pass for this event ('' = no flag)."""
    result = _evaluate_raw(expression, event_name, ref)
    return result if isinstance(result, str) else ""


def step_runs(condition: object, event_name: str, ref: str) -> bool:
    """Whether a step with this `if:` runs for the event. No `if:` always runs."""
    if condition is None:
        return True
    return bool(_evaluate_raw(str(condition), event_name, ref, bare=True))


def _spec(value: str) -> dict[str, str]:
    fields = [field for field in value.split(",") if field]
    return dict(field.split("=", 1) for field in fields)


def build_steps(workflow: dict) -> dict[str, dict]:
    steps = {}
    for job_id, job in workflow["jobs"].items():
        for step in job.get("steps", []):
            if str(step.get("uses", "")).startswith(BUILD_PUSH):
                assert job_id not in steps, f"{job_id} has more than one build-push step"
                steps[job_id] = step
    return steps


def policy_violations(workflow: dict) -> list[str]:
    violations = []
    steps = build_steps(workflow)
    if set(steps) != set(EXPECTED_BUILDS):
        violations.append(f"build-push jobs changed: {sorted(steps)}")
    for job_id, step in steps.items():
        scope, archive = EXPECTED_BUILDS.get(job_id, (None, None))
        settings = step.get("with", {})
        if scope is None:
            if settings.get("no-cache") is not True:
                violations.append(f"{job_id}: must build with no-cache: true")
            for key in ("cache-from", "cache-to"):
                if key in settings:
                    violations.append(f"{job_id}: uncached build sets {key}")
        elif settings.get("cache-from") != f"type=gha,scope={scope}":
            violations.append(f"{job_id}: cache-from must read scope {scope}")
        cache_to = str(settings.get("cache-to", ""))
        for event_name, ref, may_write in EVENTS:
            written = evaluate(cache_to, event_name, ref)
            if not may_write or scope is None:
                if written:
                    violations.append(f"{job_id}: {event_name} {ref} writes cache")
                continue
            spec = _spec(written)
            expected = {"type": "gha", "mode": "min", "scope": scope, "ignore-error": "true"}
            if spec != expected:
                violations.append(f"{job_id}: dev push writes {spec}, expected {expected}")
        if settings.get("outputs") != f"type=oci,dest={archive}":
            violations.append(f"{job_id}: archive output changed")
        for key in ("outputs", "build-args", "platforms", "context"):
            if "cache" in str(settings.get(key, "")) or "gha" in str(settings.get(key, "")):
                violations.append(f"{job_id}: cache setting leaked into {key}")
    return violations


@pytest.fixture(scope="module")
def build_workflow() -> dict:
    return yaml.safe_load((WORKFLOWS / "build.yml").read_text())


def test_build_workflow_follows_cache_policy(build_workflow):
    assert policy_violations(build_workflow) == []


@pytest.mark.parametrize("event_name,ref,may_write", EVENTS)
def test_only_dev_pushes_write_cache(build_workflow, event_name, ref, may_write):
    for job_id, step in build_steps(build_workflow).items():
        written = evaluate(str(step["with"].get("cache-to", "")), event_name, ref)
        assert bool(written) is (may_write and job_id in CACHED_BUILDS), job_id


def test_digest_is_captured_from_the_archive_the_build_wrote(build_workflow):
    for job_id, (_, archive) in EXPECTED_BUILDS.items():
        steps = build_workflow["jobs"][job_id]["steps"]
        index = next(i for i, step in enumerate(steps) if str(step.get("uses", "")).startswith(BUILD_PUSH))
        digest = steps[index + 1]
        assert digest.get("id") == "digest", job_id
        assert f"candidate_image.py digest {archive}" in digest["run"], job_id


def _workflow_files() -> dict[str, dict]:
    files = sorted(WORKFLOWS.glob("*.y*ml")) + sorted((ROOT / ".github/actions").glob("*/action.y*ml"))
    return {str(path.relative_to(ROOT)): yaml.safe_load(path.read_text()) for path in files}


def _steps(document: dict):
    for job_id, job in (document.get("jobs") or {}).items():
        for step in job.get("steps") or []:
            yield job_id, step
    for step in (document.get("runs") or {}).get("steps") or []:  # composite actions
        yield "composite", step


def gha_export_violations(documents: dict[str, dict]) -> list[str]:
    """No mode=max anywhere, and no gha cache export a non-dev-push run reaches.

    Covers build-push-action `with: cache-to` and any `run:` step passing
    `--cache-to` (e.g. `docker buildx build --cache-to type=gha,...`). A run
    step that exports gha cache must carry a step-level `if:` that is false for
    every event except a push to dev.
    """
    violations = []
    for name, document in documents.items():
        for job_id, step in _steps(document or {}):
            where = f"{name}:{job_id}:{step.get('name') or step.get('uses') or step.get('id')}"
            cache_to = str((step.get("with") or {}).get("cache-to", ""))
            if "mode=max" in cache_to:
                violations.append(f"{where}: cache-to uses mode=max")
            if "type=gha" in cache_to and name != ".github/workflows/build.yml":
                violations.append(f"{where}: gha cache-to outside build.yml")
            run = str(step.get("run", ""))
            if "--cache-to" not in run:
                continue
            if "mode=max" in run:
                violations.append(f"{where}: run step exports mode=max")
            if "type=gha" not in run:
                continue
            for event_name, ref, may_write in EVENTS:
                try:
                    runs = step_runs(step.get("if"), event_name, ref)
                except AssertionError as error:
                    violations.append(f"{where}: unrecognised guard on a gha cache export ({error})")
                    break
                if runs and not may_write:
                    violations.append(f"{where}: run step exports gha cache on {event_name} {ref}")
    return violations


def test_no_workflow_exports_mode_max_or_unguarded_gha_cache():
    assert gha_export_violations(_workflow_files()) == []


_RUN_EXPORT = "docker buildx build --cache-to type=gha,mode=min,scope=mcp-arm64 --output type=oci,dest=/tmp/x.tar ./mcp-server"


@pytest.mark.parametrize(
    "condition",
    [
        None,  # no guard at all
        "github.ref == 'refs/heads/dev'",  # dev, but PR/dispatch events too
        "${{ github.event_name == 'pull_request' }}",
        "always() && github.event_name == 'push'",  # unrecognised shape fails closed
    ],
)
def test_unguarded_run_step_gha_export_is_rejected(condition):
    documents = _workflow_files()
    mutated = copy.deepcopy(documents)
    step = {"name": "Export cache by hand", "run": _RUN_EXPORT}
    if condition is not None:
        step["if"] = condition
    mutated[".github/workflows/build.yml"]["jobs"]["build-mcp-arm64"]["steps"].append(step)
    assert gha_export_violations(mutated)


@pytest.mark.parametrize(
    "condition",
    [
        "github.event_name == 'push' && github.ref == 'refs/heads/dev'",
        "${{ github.event_name == 'push' && github.ref == 'refs/heads/dev' }}",
    ],
)
def test_dev_push_guarded_run_step_gha_export_is_allowed(condition):
    mutated = copy.deepcopy(_workflow_files())
    mutated[".github/workflows/build.yml"]["jobs"]["build-mcp-arm64"]["steps"].append(
        {"name": "Export cache by hand", "if": condition, "run": _RUN_EXPORT}
    )
    assert gha_export_violations(mutated) == []


def test_run_step_mode_max_is_rejected_even_when_guarded():
    mutated = copy.deepcopy(_workflow_files())
    mutated[".github/workflows/build.yml"]["jobs"]["build-mcp-arm64"]["steps"].append(
        {
            "name": "Export cache by hand",
            "if": "github.event_name == 'push' && github.ref == 'refs/heads/dev'",
            "run": _RUN_EXPORT.replace("mode=min", "mode=max"),
        }
    )
    assert gha_export_violations(mutated)


def _mutate(workflow: dict, job_id: str, key: str, value: object) -> dict:
    mutated = copy.deepcopy(workflow)
    step = build_steps(mutated)[job_id]
    if value is None:
        step["with"].pop(key)
    else:
        step["with"][key] = value
    return mutated


@pytest.mark.parametrize(
    "job_id,key,value",
    [
        # the pre-fix policy: every event writes mode=max
        ("build-amd64", "cache-to", "type=gha,mode=max,scope=amd64"),
        # guarded, but mode=max
        (
            "build-arm64",
            "cache-to",
            "${{ github.event_name == 'push' && github.ref == 'refs/heads/dev' && 'type=gha,mode=max,scope=arm64,ignore-error=true' || '' }}",
        ),
        # guard lets pull requests write
        (
            "build-mcp-amd64",
            "cache-to",
            "${{ github.ref == 'refs/heads/dev' || github.event_name == 'pull_request' && 'type=gha,mode=min,scope=mcp-amd64,ignore-error=true' || '' }}",
        ),
        # a failed export would fail the build again
        (
            "build-mcp-arm64",
            "cache-to",
            "${{ github.event_name == 'push' && github.ref == 'refs/heads/dev' && 'type=gha,mode=min,scope=mcp-arm64' || '' }}",
        ),
        # one architecture writing another's scope
        (
            "build-arm64",
            "cache-to",
            "${{ github.event_name == 'push' && github.ref == 'refs/heads/dev' && 'type=gha,mode=min,scope=amd64,ignore-error=true' || '' }}",
        ),
        ("build-amd64", "cache-from", "type=gha,scope=arm64"),
        ("build-amd64", "outputs", "type=oci,dest=/tmp/ecm-amd64.oci.tar,cache=gha"),
        # the MCP builds reading or writing cache again (bead wf6dq.23)
        ("build-mcp-amd64", "cache-from", "type=gha,scope=mcp-amd64"),
        (
            "build-mcp-arm64",
            "cache-to",
            "${{ github.event_name == 'push' && github.ref == 'refs/heads/dev' && 'type=gha,mode=min,scope=mcp-arm64,ignore-error=true' || '' }}",
        ),
        ("build-mcp-amd64", "no-cache", None),
        ("build-mcp-arm64", "no-cache", False),
        ("build-mcp-amd64", "no-cache", "${{ github.event_name == 'push' }}"),
    ],
)
def test_policy_check_rejects_known_bad_configurations(build_workflow, job_id, key, value):
    assert policy_violations(_mutate(build_workflow, job_id, key, value))
