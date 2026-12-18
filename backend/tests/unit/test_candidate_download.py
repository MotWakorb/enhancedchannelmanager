"""A candidate download must arrive whole before the candidate is judged.

Bead enhancedchannelmanager-wf6dq.30. In Build run 49150097722 three jobs
failed with "CANDIDATE DENIED: invalid OCI candidate archive: unexpected end of
data". The artifact was fine; the download was cut short by a connection
reset, and the pinned actions/download-artifact step still ended in success:
its log stops after "Starting download of artifact" with no digest line, no
"Artifact download completed successfully" and no "Total of 1 artifact(s)".
Its own digest comparison never ran, and on a mismatch it only warns.

scripts/candidate_download.py checks every download against the size and
SHA-256 digest the artifact service recorded at upload, retries a bad one with
a fresh request a bounded number of times, and fails with an error that names
the download, not the candidate, when it never arrives whole.

Run: python -m pytest --no-cov tests/unit/test_candidate_download.py
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "candidate_download.py"

REPO = "owner/repo"
RUN_ID = "4242"
NAME = "ecm-amd64-candidate"
MEMBER = "ecm-amd64.oci.tar"
# Incompressible, so the zip is large enough to cut short at any offset used below.
PAYLOAD = b"".join(hashlib.sha256(i.to_bytes(4, "big")).digest() for i in range(4096))
TOKEN = "ghs_not-a-real-token-value"


@pytest.fixture(scope="module")
def download():
    spec = importlib.util.spec_from_file_location("candidate_download", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # @dataclass resolves its module through sys.modules.
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    yield module
    sys.modules.pop(spec.name, None)


def _zip(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, value in members.items():
            archive.writestr(name, value)
    return buffer.getvalue()


GOOD_ZIP = _zip({MEMBER: PAYLOAD})
assert len(GOOD_ZIP) > 100_000


def _record(blob: bytes, **overrides) -> dict:
    record = {
        "id": 17,
        "name": NAME,
        "size_in_bytes": len(blob),
        "digest": "sha256:" + hashlib.sha256(blob).hexdigest(),
        "expired": False,
        "created_at": "2026-12-17T19:28:48Z",
    }
    record.update(overrides)
    return record


class FakeTransport:
    """The artifact service, with one scripted blob response per attempt.

    Each entry in ``blobs`` is either bytes (what the blob host sends before
    the stream ends) or an exception the read raises part-way, as a
    connection reset does.
    """

    def __init__(self, blobs, record=None):
        self.blobs = list(blobs)
        self.record = record if record is not None else _record(GOOD_ZIP)
        self.listings = 0
        self.redirects = 0
        self.blob_requests = 0
        self.json_urls: list[str] = []

    def get_json(self, url):
        self.json_urls.append(url)
        self.listings += 1
        return {"total_count": 1, "artifacts": [self.record]}

    def redirect_location(self, url):
        self.redirects += 1
        assert url.endswith(f"/actions/artifacts/{self.record['id']}/zip"), url
        return f"https://blob.example/artifact.zip?sig=attempt{self.redirects}"

    def open_blob(self, url):
        self.blob_requests += 1
        response = self.blobs.pop(0)
        if isinstance(response, BaseException):
            return _ResettingStream(GOOD_ZIP[: len(GOOD_ZIP) // 3], response)
        return io.BytesIO(response)


class _ResettingStream(io.BytesIO):
    def __init__(self, prefix: bytes, error: BaseException):
        super().__init__(prefix)
        self.error = error

    def read(self, size=-1):
        chunk = super().read(size)
        if not chunk:
            raise self.error
        return chunk


def _fetch(download, transport, tmp_path, attempts=3):
    sleeps: list[float] = []
    messages: list[str] = []
    result = download.fetch(
        transport,
        repo=REPO,
        run_id=RUN_ID,
        name=NAME,
        directory=tmp_path,
        attempts=attempts,
        sleep=sleeps.append,
        log=messages.append,
    )
    return result, sleeps, messages


def test_intact_download_extracts_the_candidate_on_the_first_attempt(download, tmp_path):
    transport = FakeTransport([GOOD_ZIP])
    path, sleeps, _ = _fetch(download, transport, tmp_path)
    assert path == tmp_path / MEMBER
    assert path.read_bytes() == PAYLOAD
    assert transport.blob_requests == 1 and sleeps == []
    assert sorted(p.name for p in tmp_path.iterdir()) == [MEMBER]
    assert transport.json_urls == [
        f"https://api.github.com/repos/{REPO}/actions/runs/{RUN_ID}/artifacts?name={NAME}&per_page=100"
    ]


@pytest.mark.parametrize(
    "first",
    [
        GOOD_ZIP[: len(GOOD_ZIP) // 2],  # the stream ended early, quietly
        ConnectionResetError(104, "Connection reset by peer"),  # it raised
        GOOD_ZIP[:-1] + bytes([GOOD_ZIP[-1] ^ 0xFF]),  # right size, wrong bytes
    ],
    ids=["truncated", "reset", "corrupted"],
)
def test_bad_download_is_retried_with_a_fresh_request_then_passes(download, tmp_path, first):
    transport = FakeTransport([first, GOOD_ZIP])
    path, sleeps, messages = _fetch(download, transport, tmp_path)
    assert path.read_bytes() == PAYLOAD
    # A fresh request: the record and the signed blob URL are fetched again.
    assert transport.blob_requests == 2 and transport.redirects == 2
    assert transport.listings == 2
    assert len(sleeps) == 1
    warnings = [m for m in messages if m.startswith("::warning::")]
    assert len(warnings) == 1
    assert "download" in warnings[0] and "attempt 1 of 3" in warnings[0]
    assert sorted(p.name for p in tmp_path.iterdir()) == [MEMBER]


def test_persistently_truncated_download_fails_naming_the_download(download, tmp_path):
    short = GOOD_ZIP[:1000]
    transport = FakeTransport([short, short, short])
    with pytest.raises(download.DownloadError) as caught:
        _fetch(download, transport, tmp_path)
    message = str(caught.value)
    assert transport.blob_requests == 3
    assert "download" in message.lower()
    assert "not a rejected candidate" in message
    assert f"received 1000 of {len(GOOD_ZIP)} bytes" in message
    assert NAME in message and RUN_ID in message
    # Nothing half-written is left for a later step to mistake for the candidate.
    assert list(tmp_path.iterdir()) == []


def test_attempts_are_bounded(download, tmp_path):
    transport = FakeTransport([GOOD_ZIP[:10]] * 5)
    with pytest.raises(download.DownloadError):
        _fetch(download, transport, tmp_path, attempts=2)
    assert transport.blob_requests == 2


def test_main_reports_a_download_failure_as_an_actions_error(download, tmp_path, monkeypatch, capsys):
    transport = FakeTransport([GOOD_ZIP[:10]] * 3)
    monkeypatch.setattr(download, "GitHubTransport", lambda token: transport)
    monkeypatch.setattr(download.time, "sleep", lambda _seconds: None)
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    code = download.main(
        ["fetch", "--repo", REPO, "--run-id", RUN_ID, "--name", NAME, "--dir", str(tmp_path)]
    )
    output = capsys.readouterr()
    assert code == 1
    errors = [line for line in output.out.splitlines() if line.startswith("::error::")]
    assert errors and "Candidate download failed" in errors[-1]
    assert "CANDIDATE DENIED" not in output.out + output.err
    assert TOKEN not in output.out + output.err
    assert "sig=" not in output.out + output.err


def test_main_refuses_to_run_without_a_token(download, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GH_TOKEN", raising=False)
    code = download.main(
        ["fetch", "--repo", REPO, "--run-id", RUN_ID, "--name", NAME, "--dir", str(tmp_path)]
    )
    assert code == 1
    assert "GH_TOKEN" in capsys.readouterr().out


@pytest.mark.parametrize(
    "record",
    [
        _record(GOOD_ZIP, digest=None),
        _record(GOOD_ZIP, digest="md5:abc"),
        _record(GOOD_ZIP, size_in_bytes=0),
        _record(GOOD_ZIP, expired=True),
        _record(GOOD_ZIP, name="ecm-arm64-candidate"),
    ],
    ids=["no-digest", "bad-digest", "no-size", "expired", "other-name"],
)
def test_an_unusable_artifact_record_is_never_trusted(download, tmp_path, record):
    transport = FakeTransport([GOOD_ZIP] * 3, record=record)
    with pytest.raises(download.DownloadError):
        _fetch(download, transport, tmp_path)
    assert transport.blob_requests == 0


def test_the_newest_record_of_a_rerun_build_is_used(download):
    old = _record(b"old", id=1, created_at="2026-12-17T10:00:00Z")
    new = _record(GOOD_ZIP, id=2, created_at="2026-12-17T11:00:00Z")
    chosen = download.select_artifact({"artifacts": [new, old]}, NAME)
    assert chosen.id == 2 and chosen.size == len(GOOD_ZIP)


@pytest.mark.parametrize(
    "members",
    [
        {MEMBER: PAYLOAD, "extra": b"x"},
        {"ecm-arm64.oci.tar": PAYLOAD},
        {f"../{MEMBER}": PAYLOAD},
        {},
    ],
    ids=["extra-member", "wrong-member", "traversal", "empty"],
)
def test_an_intact_artifact_with_unexpected_contents_is_refused(download, tmp_path, members):
    blob = _zip(members)
    transport = FakeTransport([blob], record=_record(blob))
    with pytest.raises(download.ArtifactContentError):
        _fetch(download, transport, tmp_path)
    # The download itself was fine, so it is not retried.
    assert transport.blob_requests == 1
    assert not (tmp_path / MEMBER).exists()


@pytest.mark.parametrize(
    "name", ["ecm-amd64", "../ecm-amd64-candidate", "verified-image-candidates", "x-amd64-candidate"]
)
def test_only_image_candidate_artifacts_are_accepted(download, name):
    with pytest.raises(ValueError):
        download.member_for(name)


@pytest.mark.parametrize("arch", ["amd64", "arm64"])
@pytest.mark.parametrize("image", ["ecm", "mcp"])
def test_member_names_match_the_build_archives(download, image, arch):
    assert download.member_for(f"{image}-{arch}-candidate") == f"{image}-{arch}.oci.tar"


def test_the_blob_request_never_carries_the_token(download, monkeypatch):
    """The signed blob URL needs no credential; the token stays with api.github.com."""
    seen = []

    class Opener:
        def __init__(self, label):
            self.label = label

        def open(self, request, timeout=None):
            seen.append((self.label, request.full_url, dict(request.header_items())))
            raise download.urllib.error.HTTPError(request.full_url, 302, "Found", {"Location": "https://blob.example/x?sig=s"}, None)

    transport = download.GitHubTransport(TOKEN)
    transport._api = Opener("api")
    transport._blob = Opener("blob")
    assert transport.redirect_location("https://api.github.com/repos/o/r/actions/artifacts/1/zip") == (
        "https://blob.example/x?sig=s"
    )
    with pytest.raises(download.urllib.error.HTTPError):
        transport.open_blob("https://blob.example/x?sig=s")
    api_headers = {k.lower(): v for k, v in seen[0][2].items()}
    blob_headers = {k.lower(): v for k, v in seen[1][2].items()}
    assert api_headers["authorization"] == f"Bearer {TOKEN}"
    assert "authorization" not in blob_headers


def test_a_non_https_redirect_is_refused(download):
    class Opener:
        def open(self, request, timeout=None):
            raise download.urllib.error.HTTPError(request.full_url, 302, "Found", {"Location": "http://blob.example/x"}, None)

    transport = download.GitHubTransport(TOKEN)
    transport._api = Opener()
    with pytest.raises(download.DownloadAttemptError):
        transport.redirect_location("https://api.github.com/repos/o/r/actions/artifacts/1/zip")


# ─── Every consumer of a candidate artifact uses the checked download ─────

import re  # noqa: E402

import yaml  # noqa: E402

WORKFLOWS = ROOT / ".github" / "workflows"
FETCH_ACTION = "./.github/actions/fetch-candidate"
ACTION_FILE = ROOT / ".github/actions/fetch-candidate/action.yml"
CANDIDATE = re.compile(r"\b(?:ecm|mcp)-(?:amd64|arm64)-candidate\b")

# workflow -> {job: [(artifact name, directory, run-id input or None)]}
EXPECTED_CONSUMERS = {
    "build.yml": {
        "native-runtime-amd64": [("ecm-amd64-candidate", "/tmp", None)],
        "native-runtime-arm64": [("ecm-arm64-candidate", "/tmp", None)],
        "mcp-isolation-amd64": [
            ("ecm-amd64-candidate", "/tmp", None),
            ("mcp-amd64-candidate", "/tmp", None),
        ],
        "trivy-scan": [("ecm-amd64-candidate", "/tmp", None)],
        "trivy-scan-arm64": [("ecm-arm64-candidate", "/tmp", None)],
        "trivy-scan-mcp-amd64": [("mcp-amd64-candidate", "/tmp", None)],
        "trivy-scan-mcp-arm64": [("mcp-arm64-candidate", "/tmp", None)],
    },
    "publish-images.yml": {
        job: [
            (f"{image}-{arch}-candidate", "/tmp/candidates", "${{ needs.authorize.outputs.build_run_id }}")
            for image in ("ecm", "mcp")
        ]
        for job, arch in (("publish-amd64", "amd64"), ("publish-arm64", "arm64"))
    },
}


def _workflows() -> dict[str, dict]:
    return {path.name: yaml.safe_load(path.read_text()) for path in sorted(WORKFLOWS.glob("*.y*ml"))}


def candidate_fetch_violations(workflows: dict[str, dict]) -> list[str]:
    violations = []
    found: dict[str, dict[str, list]] = {}
    for file, workflow in workflows.items():
        for job_id, job in ((workflow or {}).get("jobs") or {}).items():
            for step in (job or {}).get("steps") or []:
                uses = str(step.get("uses", ""))
                settings = step.get("with") or {}
                where = f"{file}:{job_id}"
                if uses == FETCH_ACTION:
                    found.setdefault(file, {}).setdefault(job_id, []).append(
                        (settings.get("name"), settings.get("path"), settings.get("run-id"))
                    )
                    for key in ("continue-on-error", "if"):
                        if key in step:
                            violations.append(f"{where}: candidate fetch sets {key}")
                    permissions = job.get("permissions") or {}
                    if permissions.get("actions") != "read":
                        violations.append(f"{where}: needs explicit actions: read to list artifacts")
                elif uses.startswith("actions/download-artifact@") and CANDIDATE.search(str(settings)):
                    violations.append(f"{where}: downloads a candidate without the size/digest check")
                elif "gh run download" in str(step.get("run", "")) and CANDIDATE.search(str(step.get("run"))):
                    violations.append(f"{where}: gh run download of a candidate bypasses the check")
    if found != EXPECTED_CONSUMERS:
        violations.append(f"candidate consumers changed: {found}")
    return violations


def test_every_candidate_consumer_uses_the_checked_download():
    assert candidate_fetch_violations(_workflows()) == []


@pytest.mark.parametrize(
    "mutation",
    ["download-artifact", "gh-run-download", "continue", "no-permission", "drop-consumer"],
)
def test_candidate_consumer_check_rejects_unchecked_downloads(mutation):
    workflows = _workflows()
    build = workflows["build.yml"]["jobs"]
    publish = workflows["publish-images.yml"]["jobs"]
    if mutation == "download-artifact":
        build["trivy-scan"]["steps"][1] = {
            "uses": "actions/download-artifact@634f93cb2916e3fdff6788551b99b062d0335ce0",
            "with": {"name": "ecm-amd64-candidate", "path": "/tmp"},
        }
    elif mutation == "gh-run-download":
        publish["publish-amd64"]["steps"].insert(
            1, {"run": "gh run download 1 --name ecm-amd64-candidate --dir /tmp/candidates"}
        )
    elif mutation == "continue":
        build["native-runtime-amd64"]["steps"][1]["continue-on-error"] = True
    elif mutation == "no-permission":
        build["trivy-scan-mcp-arm64"]["permissions"] = {"contents": "read"}
    else:
        del build["mcp-isolation-amd64"]["steps"][2]
    assert candidate_fetch_violations(workflows)


def test_fetch_action_runs_the_checked_download_with_the_job_token():
    action = yaml.safe_load(ACTION_FILE.read_text())
    assert set(action["inputs"]) == {"name", "path", "run-id"}
    assert action["inputs"]["name"]["required"] is True
    assert action["inputs"]["path"]["required"] is True
    assert action["runs"]["using"] == "composite"
    (step,) = action["runs"]["steps"]
    assert step["shell"] == "bash"
    assert step["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert step["env"]["CANDIDATE_RUN_ID"] == "${{ inputs.run-id || github.run_id }}"
    assert "continue-on-error" not in step and "if" not in step
    run = " ".join(step["run"].split())
    assert 'python3 "$GITHUB_WORKSPACE/scripts/candidate_download.py" fetch' in run
    for flag in ('--name "$CANDIDATE_NAME"', '--dir "$CANDIDATE_DIR"', '--run-id "$CANDIDATE_RUN_ID"'):
        assert flag in run
    # Inputs reach the shell only through env, never by ${{ }} interpolation.
    assert "${{" not in step["run"]
