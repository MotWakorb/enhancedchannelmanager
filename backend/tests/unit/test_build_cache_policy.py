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
* each build reads and writes the same per-image, per-architecture scope;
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

# job id -> (cache scope, OCI archive path)
EXPECTED_BUILDS = {
    "build-amd64": ("amd64", "/tmp/ecm-amd64.oci.tar"),
    "build-arm64": ("arm64", "/tmp/ecm-arm64.oci.tar"),
    "build-mcp-amd64": ("mcp-amd64", "/tmp/mcp-amd64.oci.tar"),
    "build-mcp-arm64": ("mcp-arm64", "/tmp/mcp-arm64.oci.tar"),
}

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


def evaluate(expression: str, event_name: str, ref: str) -> str:
    """Evaluate a cache-to value the way Actions would for this event.

    Only the operators and contexts this policy needs are accepted. Anything
    else fails, so a rewrite into an unfamiliar shape has to update this test
    rather than pass it unexamined.
    """
    match = _EXPRESSION.match(expression.strip())
    if not match:
        return expression  # a literal: applies to every event
    body = match.group("body")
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
    result = eval("".join(parts), {"__builtins__": {}}, {})  # noqa: S307 - tokens whitelisted above
    return result if isinstance(result, str) else ""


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
        if settings.get("cache-from") != f"type=gha,scope={scope}":
            violations.append(f"{job_id}: cache-from must read scope {scope}")
        cache_to = str(settings.get("cache-to", ""))
        for event_name, ref, may_write in EVENTS:
            written = evaluate(cache_to, event_name, ref)
            if not may_write:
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
        assert bool(written) is may_write, job_id


def test_digest_is_captured_from_the_archive_the_build_wrote(build_workflow):
    for job_id, (_, archive) in EXPECTED_BUILDS.items():
        steps = build_workflow["jobs"][job_id]["steps"]
        index = next(i for i, step in enumerate(steps) if str(step.get("uses", "")).startswith(BUILD_PUSH))
        digest = steps[index + 1]
        assert digest.get("id") == "digest", job_id
        assert f"candidate_image.py digest {archive}" in digest["run"], job_id


def test_no_workflow_exports_mode_max_or_unguarded_gha_cache():
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        workflow = yaml.safe_load(path.read_text())
        for job_id, job in (workflow.get("jobs") or {}).items():
            for step in job.get("steps", []):
                settings = step.get("with") or {}
                cache_to = str(settings.get("cache-to", ""))
                assert "mode=max" not in cache_to, f"{path.name}:{job_id}"
                if "type=gha" in cache_to:
                    assert path.name == "build.yml", f"{path.name}:{job_id} writes gha cache"
                run = str(step.get("run", ""))
                assert "--cache-to" not in run or "mode=max" not in run, f"{path.name}:{job_id}"


def _mutate(workflow: dict, job_id: str, key: str, value: str) -> dict:
    mutated = copy.deepcopy(workflow)
    step = build_steps(mutated)[job_id]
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
    ],
)
def test_policy_check_rejects_known_bad_configurations(build_workflow, job_id, key, value):
    assert policy_violations(_mutate(build_workflow, job_id, key, value))
