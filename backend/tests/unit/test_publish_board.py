"""Tests for scripts/publish_board.py: the scrubbed bead-board publish step.

Beads enhancedchannelmanager-c0tw8 (publishing the board needs a secret scrub)
and enhancedchannelmanager-103my (the board went stale with no publish step).

Every credential-shaped value here is made up. Values a real scanner would
match (the AWS-shaped key) are assembled at runtime so this file holds no
literal that a secret scanner would flag.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "publish_board.py"
ALLOWLIST = ROOT / "scripts" / "board_publish_allowlist.json"

FAKE_USER = "example-user"
FAKE_PASSWORD = "fake-test-password"
FAKE_HOST = "provider.example.invalid"
FAKE_SHORT = "00000000"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test Author",
    "GIT_AUTHOR_EMAIL": "author@example.invalid",
    "GIT_COMMITTER_NAME": "Test Committer",
    "GIT_COMMITTER_EMAIL": "committer@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}

FAKE_DS_PYTHON = """#!/bin/sh
# Stands in for a python that has detect-secrets: answers `-m detect_secrets`.
if [ "$1" != "-m" ] || [ "$2" != "detect_secrets" ]; then exit 97; fi
if [ "$3" = "--version" ]; then printf '%s\\n' "${FAKE_DS_VERSION:-1.5.0}"; exit 0; fi
if [ "$3" = "scan" ]; then cat "$FAKE_DS_OUTPUT"; exit 0; fi
exit 98
"""

FAKE_BD = """#!/bin/sh
# Stands in for `bd export -o <path>`.
[ "$1" = "export" ] && [ "$2" = "-o" ] || exit 96
cp "$FAKE_BD_EXPORT" "$3"
echo "Exported fake issues to $3"
"""


@pytest.fixture(scope="module")
def pb():
    spec = importlib.util.spec_from_file_location("publish_board", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolve string annotations through sys.modules.
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return module


def _issue(issue_id: str, **fields) -> dict:
    base = {
        "id": issue_id,
        "title": "ordinary work",
        "description": "nothing sensitive",
        "priority": 2,
        "status": "open",
    }
    base.update(fields)
    return base


def _write_export(path: Path, issues: list[dict]) -> Path:
    path.write_text("".join(json.dumps(i) + "\n" for i in issues), encoding="utf-8")
    return path


def _write_denylist(path: Path, values: list[str]) -> Path:
    path.write_text(
        "# made-up identifiers for tests\n\n" + "".join(v + "\n" for v in values),
        encoding="utf-8",
    )
    return path


def _fake_ds(tmp_path: Path, results: list[dict], monkeypatch) -> Path:
    bin_dir = tmp_path / "dsbin"
    bin_dir.mkdir(exist_ok=True)
    py = bin_dir / "python"
    py.write_text(FAKE_DS_PYTHON, encoding="utf-8")
    py.chmod(0o755)
    out = tmp_path / "ds-output.json"
    out.write_text(json.dumps({"results": {"issues.jsonl": results}}), encoding="utf-8")
    monkeypatch.setenv("FAKE_DS_OUTPUT", str(out))
    return py


def _empty_allowlist(tmp_path: Path) -> Path:
    path = tmp_path / "allow.json"
    path.write_text(json.dumps({"detect_secrets_version": "1.5.0", "entries": []}))
    return path


# --- deny-list layer -----------------------------------------------------


def test_missing_denylist_refuses(pb, tmp_path):
    with pytest.raises(pb.PublishError, match="deny-list"):
        pb.load_denylist(tmp_path / "absent")


def test_empty_denylist_refuses(pb, tmp_path):
    path = tmp_path / "deny"
    path.write_text("# only a comment\n\n", encoding="utf-8")
    with pytest.raises(pb.PublishError, match="no entries"):
        pb.load_denylist(path)


def test_denylist_inside_repo_refuses(pb, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    path = _write_denylist(repo / "deny", [FAKE_USER])
    with pytest.raises(pb.PublishError, match="outside the repository"):
        pb.load_denylist(path, repo_root=repo)


def test_denylist_default_path_and_env_override(pb, monkeypatch, tmp_path):
    monkeypatch.delenv(pb.DENYLIST_ENV, raising=False)
    assert pb.denylist_path() == Path.home() / ".config" / "ecm" / "board-denylist"
    monkeypatch.setenv(pb.DENYLIST_ENV, str(tmp_path / "elsewhere"))
    assert pb.denylist_path() == tmp_path / "elsewhere"


def test_denylist_line_numbers_skip_comments_and_blanks(pb, tmp_path):
    path = _write_denylist(tmp_path / "deny", [FAKE_USER, FAKE_HOST])
    entries = pb.load_denylist(path)
    assert [(e.line_number, e.value) for e in entries] == [(3, FAKE_USER), (4, FAKE_HOST)]


def test_planted_plaintext_identifier_is_found_case_insensitively(pb, tmp_path):
    export = _write_export(
        tmp_path / "issues.jsonl",
        [
            _issue("bd-clean"),
            _issue("bd-leak", notes=f"logged in as {FAKE_USER.upper()} yesterday"),
            _issue(
                "bd-host",
                comments=[{"text": "ok"}, {"text": f"see http://{FAKE_HOST}/get"}],
            ),
        ],
    )
    entries = pb.load_denylist(_write_denylist(tmp_path / "deny", [FAKE_USER, FAKE_HOST]))
    findings = pb.scan_denylist(export, entries)
    assert {(f.bead_id, f.field, f.line_number, f.kind) for f in findings} == {
        ("bd-leak", "notes", 3, "plaintext"),
        ("bd-host", "comments[1].text", 4, "plaintext"),
    }


@pytest.mark.parametrize("length", [8, 12, 64])
def test_sha256_prefix_of_short_secret_is_found(pb, tmp_path, length):
    digest = hashlib.sha256(FAKE_SHORT.encode()).hexdigest()[:length]
    export = _write_export(
        tmp_path / "issues.jsonl",
        [_issue("bd-fp", description=f"rotated; old value fp={digest}, done")],
    )
    entries = pb.load_denylist(_write_denylist(tmp_path / "deny", [FAKE_SHORT]))
    findings = pb.scan_denylist(export, entries)
    assert [(f.bead_id, f.field, f.kind) for f in findings] == [
        ("bd-fp", "description", "sha256-prefix")
    ]


def test_uppercase_fingerprint_and_lowercased_value_digest_are_found(pb, tmp_path):
    digest = hashlib.sha256(FAKE_USER.lower().encode()).hexdigest()[:10].upper()
    export = _write_export(
        tmp_path / "issues.jsonl", [_issue("bd-fp", notes=f"user fp {digest}")]
    )
    entries = pb.load_denylist(_write_denylist(tmp_path / "deny", ["Example-User"]))
    assert [f.kind for f in pb.scan_denylist(export, entries)] == ["sha256-prefix"]


def test_seven_hex_chars_and_unrelated_hex_do_not_match(pb, tmp_path):
    digest = hashlib.sha256(FAKE_SHORT.encode()).hexdigest()
    export = _write_export(
        tmp_path / "issues.jsonl",
        [
            _issue("bd-a", notes=f"short ref {digest[:7]}"),
            _issue("bd-b", notes="commit 0123456789abcdef0123456789abcdef01234567"),
        ],
    )
    entries = pb.load_denylist(_write_denylist(tmp_path / "deny", [FAKE_SHORT]))
    assert pb.scan_denylist(export, entries) == []


# --- detect-secrets layer ------------------------------------------------


def test_new_detect_secrets_hit_is_refused(pb, tmp_path, monkeypatch):
    export = _write_export(
        tmp_path / "issues.jsonl", [_issue("bd-one"), _issue("bd-two")]
    )
    py = _fake_ds(
        tmp_path,
        [{"type": "Secret Keyword", "hashed_secret": "f" * 40, "line_number": 2}],
        monkeypatch,
    )
    hits = pb.run_detect_secrets(export, py)
    assert [(h.bead_id, h.type, h.line_number) for h in hits] == [
        ("bd-two", "Secret Keyword", 2)
    ]
    allowlist = pb.load_allowlist(_empty_allowlist(tmp_path))
    assert pb.unallowlisted(hits, allowlist) == hits


def test_allowlisted_hit_passes_but_same_hit_in_another_bead_fails(
    pb, tmp_path, monkeypatch
):
    export = _write_export(
        tmp_path / "issues.jsonl", [_issue("bd-doc"), _issue("bd-other")]
    )
    secret_hash = "a" * 40
    py = _fake_ds(
        tmp_path,
        [
            {"type": "AWS Access Key", "hashed_secret": secret_hash, "line_number": 1},
            {"type": "AWS Access Key", "hashed_secret": secret_hash, "line_number": 2},
            {"type": "AWS Access Key", "hashed_secret": "b" * 40, "line_number": 1},
        ],
        monkeypatch,
    )
    allow = tmp_path / "allow.json"
    allow.write_text(
        json.dumps(
            {
                "detect_secrets_version": "1.5.0",
                "entries": [
                    {
                        "bead": "bd-doc",
                        "type": "AWS Access Key",
                        "hashed_secret": secret_hash,
                        "reason": "documentation example",
                    }
                ],
            }
        )
    )
    hits = pb.run_detect_secrets(export, py)
    remaining = pb.unallowlisted(hits, pb.load_allowlist(allow))
    assert [(h.bead_id, h.hashed_secret) for h in remaining] == [
        ("bd-other", secret_hash),
        ("bd-doc", "b" * 40),
    ]


def test_wrong_detect_secrets_version_refuses(pb, tmp_path, monkeypatch):
    export = _write_export(tmp_path / "issues.jsonl", [_issue("bd-one")])
    py = _fake_ds(tmp_path, [], monkeypatch)
    monkeypatch.setenv("FAKE_DS_VERSION", "1.4.0")
    with pytest.raises(pb.PublishError, match="1.5.0"):
        pb.run_detect_secrets(export, py)


def test_unusable_detect_secrets_python_refuses(pb, tmp_path):
    export = _write_export(tmp_path / "issues.jsonl", [_issue("bd-one")])
    with pytest.raises(pb.PublishError, match="detect-secrets"):
        pb.run_detect_secrets(export, tmp_path / "no-such-python")


def test_committed_allowlist_is_well_formed_and_documented(pb):
    allowlist = pb.load_allowlist(ALLOWLIST)
    assert allowlist.version == "1.5.0"
    raw = json.loads(ALLOWLIST.read_text(encoding="utf-8"))
    for entry in raw["entries"]:
        assert set(entry) == {"bead", "type", "hashed_secret", "reason"}
        assert len(entry["hashed_secret"]) == 40
        assert entry["reason"].strip()


def _real_ds_python() -> str | None:
    candidate = os.environ.get("ECM_DETECT_SECRETS_PYTHON")
    if not candidate:
        return None
    try:
        out = subprocess.run(
            [candidate, "-m", "detect_secrets", "--version"],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except OSError:
        return None
    return candidate if out.stdout.strip() == "1.5.0" else None


@pytest.mark.skipif(_real_ds_python() is None, reason="detect-secrets 1.5.0 not configured")
def test_real_detect_secrets_finds_planted_aws_shaped_key(pb, tmp_path):
    fake_key = "AKIA" + "Z" * 16
    export = _write_export(
        tmp_path / "issues.jsonl",
        [_issue("bd-clean"), _issue("bd-key", notes=f"aws_access_key_id = {fake_key}")],
    )
    hits = pb.run_detect_secrets(export, Path(_real_ds_python()))
    assert "bd-key" in {h.bead_id for h in hits}
    assert pb.unallowlisted(hits, pb.load_allowlist(ALLOWLIST))


# --- end-to-end publish against a local bare remote ----------------------


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env=os.environ | GIT_ENV,
    ).stdout.strip()


@pytest.fixture
def remote_setup(tmp_path, monkeypatch):
    """A bare `origin` with `dev` and `beads`, and a clone to publish from."""
    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-b", "dev", str(bare))
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", "-q", str(bare), str(seed))
    (seed / "README").write_text("dev\n")
    _git(seed, "add", "README")
    _git(seed, "commit", "-q", "-m", "dev start")
    _git(seed, "push", "-q", "origin", "HEAD:refs/heads/dev")
    _git(seed, "checkout", "-q", "--orphan", "beads")
    _git(seed, "rm", "-q", "-rf", ".")
    (seed / ".beads").mkdir()
    _write_export(seed / ".beads" / "issues.jsonl", [_issue("bd-old")])
    (seed / ".beads" / "other.txt").write_text("kept\n")
    _git(seed, "add", ".beads")
    _git(seed, "commit", "-q", "-m", "old board")
    _git(seed, "push", "-q", "origin", "HEAD:refs/heads/beads")

    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", "-b", "dev", str(bare), str(work))
    # Advance dev on the remote after the clone so the publisher must fetch it.
    _git(seed, "checkout", "-q", "dev")
    (seed / "README").write_text("dev moved\n")
    _git(seed, "commit", "-q", "-am", "dev moved")
    _git(seed, "push", "-q", "origin", "HEAD:refs/heads/dev")
    dev_sha = _git(seed, "rev-parse", "HEAD")

    bin_dir = tmp_path / "bdbin"
    bin_dir.mkdir()
    bd = bin_dir / "bd"
    bd.write_text(FAKE_BD, encoding="utf-8")
    bd.chmod(0o755)
    outside = tmp_path / "config"
    outside.mkdir()
    deny = _write_denylist(outside / "board-denylist", [FAKE_USER, FAKE_SHORT])
    return {
        "bare": bare,
        "work": work,
        "dev_sha": dev_sha,
        "bd": bd,
        "deny": deny,
        "tmp": tmp_path,
    }


def _run_main(pb, setup, export_issues, monkeypatch, *, ds_results=(), extra=()):
    export = _write_export(setup["tmp"] / "export-source.jsonl", export_issues)
    monkeypatch.setenv("FAKE_BD_EXPORT", str(export))
    py = _fake_ds(setup["tmp"], list(ds_results), monkeypatch)
    monkeypatch.chdir(setup["work"])
    argv = [
        "--bd",
        str(setup["bd"]),
        "--denylist",
        str(setup["deny"]),
        "--detect-secrets-python",
        str(py),
        "--allowlist",
        str(_empty_allowlist(setup["tmp"])),
        *extra,
    ]
    return pb.main(argv), export


def test_publish_commits_only_board_file_with_trailer_and_verifies_remote(
    pb, remote_setup, monkeypatch, capsys
):
    old_beads = _git(remote_setup["bare"], "rev-parse", "beads")
    code, export = _run_main(pb, remote_setup, [_issue("bd-new")], monkeypatch)
    out = capsys.readouterr()
    assert code == 0, out.err
    bare = remote_setup["bare"]
    new_beads = _git(bare, "rev-parse", "beads")
    assert new_beads != old_beads
    assert _git(bare, "rev-parse", "beads^") == old_beads
    assert _git(bare, "diff-tree", "--no-commit-id", "--name-only", "-r", old_beads, new_beads) == (
        ".beads/issues.jsonl"
    )
    assert _git(bare, "show", "beads:.beads/other.txt") == "kept"
    blob = subprocess.run(
        ["git", "show", "beads:.beads/issues.jsonl"], cwd=bare, capture_output=True, check=True
    ).stdout
    assert blob == export.read_bytes()
    trailer = _git(
        bare, "log", "-1", "--format=%(trailers:key=Exported-From-Dev,valueonly)", "beads"
    )
    assert trailer == remote_setup["dev_sha"]
    assert "remote matches export" in out.out
    assert "G1a PASS" in out.out


def test_dry_run_builds_and_checks_but_does_not_push(pb, remote_setup, monkeypatch, capsys):
    old_beads = _git(remote_setup["bare"], "rev-parse", "beads")
    code, _ = _run_main(
        pb, remote_setup, [_issue("bd-new")], monkeypatch, extra=["--dry-run"]
    )
    out = capsys.readouterr()
    assert code == 0, out.err
    assert _git(remote_setup["bare"], "rev-parse", "beads") == old_beads
    assert "dry run" in out.out.lower()
    assert "G1a PASS" in out.out


def test_denylist_finding_refuses_without_push_and_never_prints_value(
    pb, remote_setup, monkeypatch, capsys
):
    old_beads = _git(remote_setup["bare"], "rev-parse", "beads")
    fingerprint = hashlib.sha256(FAKE_SHORT.encode()).hexdigest()[:8]
    code, _ = _run_main(
        pb,
        remote_setup,
        [
            _issue("bd-leak", notes=f"login {FAKE_USER} worked"),
            _issue("bd-fp", description=f"old value fp={fingerprint}"),
        ],
        monkeypatch,
    )
    out = capsys.readouterr()
    combined = out.out + out.err
    assert code == 1
    assert _git(remote_setup["bare"], "rev-parse", "beads") == old_beads
    assert "bd-leak" in combined and "notes" in combined
    assert "bd-fp" in combined and "description" in combined
    assert "line 3" in combined and "line 4" in combined
    for secret in (FAKE_USER, FAKE_SHORT, fingerprint):
        assert secret.lower() not in combined.lower()


def test_detect_secrets_finding_refuses_without_push(pb, remote_setup, monkeypatch, capsys):
    old_beads = _git(remote_setup["bare"], "rev-parse", "beads")
    code, _ = _run_main(
        pb,
        remote_setup,
        [_issue("bd-a"), _issue("bd-b")],
        monkeypatch,
        ds_results=[
            {"type": "Basic Auth Credentials", "hashed_secret": "c" * 40, "line_number": 2}
        ],
    )
    out = capsys.readouterr()
    assert code == 1
    assert _git(remote_setup["bare"], "rev-parse", "beads") == old_beads
    assert "bd-b" in out.err and "Basic Auth Credentials" in out.err
    assert "c" * 40 not in out.out + out.err


def test_missing_denylist_refuses_before_export(pb, remote_setup, monkeypatch, capsys):
    remote_setup["deny"].unlink()
    old_beads = _git(remote_setup["bare"], "rev-parse", "beads")
    code, _ = _run_main(pb, remote_setup, [_issue("bd-new")], monkeypatch)
    out = capsys.readouterr()
    assert code == 2
    assert "deny-list" in out.err
    assert _git(remote_setup["bare"], "rev-parse", "beads") == old_beads


def test_non_fast_forward_push_is_rejected_not_forced(pb, remote_setup, monkeypatch, capsys):
    real_git_push = pb._push

    def racing_push(repo, remote, commit):
        # Someone else publishes between our fetch and our push.
        seed = remote_setup["tmp"] / "racer"
        _git(remote_setup["tmp"], "clone", "-q", "-b", "beads", str(remote_setup["bare"]), str(seed))
        (seed / "race").write_text("x")
        _git(seed, "add", "race")
        _git(seed, "commit", "-q", "-m", "racer")
        _git(seed, "push", "-q", "origin", "HEAD:refs/heads/beads")
        return real_git_push(repo, remote, commit)

    monkeypatch.setattr(pb, "_push", racing_push)
    code, _ = _run_main(pb, remote_setup, [_issue("bd-new")], monkeypatch)
    out = capsys.readouterr()
    assert code == 2
    assert _git(remote_setup["bare"], "log", "-1", "--format=%s", "beads") == "racer"
    assert "push" in out.err.lower()
