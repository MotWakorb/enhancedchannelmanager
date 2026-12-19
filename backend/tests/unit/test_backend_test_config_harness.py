"""Regression tests for deterministic backend pytest configuration."""

from __future__ import annotations

import configparser
import json
from pathlib import Path

import yaml

from tests._config_harness import cleanup_test_config, initialize_test_config

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_hostile_existing_config_cannot_change_test_baseline(tmp_path):
    """Dangerous mutant: the old harness reused this auth-enabled directory."""
    hostile = tmp_path / "stale-host-config"
    hostile.mkdir()
    (hostile / "auth_settings.json").write_text(
        json.dumps({"setup_complete": True, "require_auth": True}),
        encoding="utf-8",
    )
    environment = {
        "CONFIG_DIR": str(hostile),
        "ECM_TEST_CONFIG_ROOT": str(tmp_path),
    }

    first = initialize_test_config(environment)
    second = initialize_test_config(environment)
    try:
        assert first != second
        assert first != hostile
        assert second != hostile
        assert json.loads((first / "auth_settings.json").read_text()) == {
            "setup_complete": False,
            "require_auth": False,
        }
        assert json.loads((second / "auth_settings.json").read_text()) == {
            "setup_complete": False,
            "require_auth": False,
        }
        assert json.loads((hostile / "auth_settings.json").read_text()) == {
            "setup_complete": True,
            "require_auth": True,
        }
    finally:
        cleanup_test_config(first)
        cleanup_test_config(second)


def test_cleanup_refuses_unmarked_or_non_session_directories(tmp_path):
    unmarked = tmp_path / "ecm-pytest-not-owned"
    unmarked.mkdir()
    cleanup_test_config(unmarked)
    cleanup_test_config(tmp_path)
    assert unmarked.is_dir()


def test_backend_ci_uses_harness_root_and_bounded_timeout():
    workflow = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/test.yml").read_text(encoding="utf-8")
    )
    backend = workflow["jobs"]["backend"]
    # With pytest-xdist the backend suite runs in 16 to 28 minutes on dev
    # (the last serial run took 50.5). 60 gives headroom for slow hosted
    # runners (about 1.7x spread) while still bounding a hung test.
    assert backend["timeout-minutes"] == 60
    # Every log records the runner's hardware class, on both verdicts, before
    # any other step. It is cheap and ungated by design.
    first = backend["steps"][0]
    assert "if" not in first and "uses" not in first
    assert "nproc" in first["run"] and "lscpu" in first["run"]
    pytest_step = next(step for step in backend["steps"] if step.get("id") == "pytest")
    assert pytest_step["env"]["ECM_TEST_CONFIG_ROOT"] == "${{ runner.temp }}"
    assert "CONFIG_DIR" not in pytest_step["env"]
    # Parallel workers each write a .coverage.* file when they finish, while
    # the others still run tests. Inside backend/ those files entered the
    # application-source inventory test_verify_alpine_application_source walks
    # (enhancedchannelmanager-wf6dq.3), so the data file stays outside the
    # checkout whenever the step runs workers.
    if "--numprocesses" in pytest_step["run"] or " -n " in pytest_step["run"]:
        assert pytest_step["env"]["COVERAGE_FILE"].startswith("${{ runner.temp }}/")


def _backend_job():
    workflow = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/test.yml").read_text(encoding="utf-8")
    )
    return workflow["jobs"]["backend"]


def _pip_install_args(run: str) -> list[str]:
    """Every argument of every `pip install` line in a step's script."""
    args: list[str] = []
    for line in run.splitlines():
        tokens = line.split("#", 1)[0].split()
        if tokens[:2] == ["pip", "install"]:
            args.extend(tokens[2:])
    return args


def test_backend_ci_pins_its_workflow_only_test_tools_exactly():
    """CI-only test tools are not in requirements.txt, so the workflow pins them.

    detect-secrets backs the secret-scan tests. An unpinned or loosened install
    lets a new release change the required check without a reviewed diff.
    """
    install = next(
        step for step in _backend_job()["steps"]
        if step.get("name") == "Install dependencies"
    )
    args = _pip_install_args(install["run"])
    assert "detect-secrets==1.5.0" in args, "detect-secrets is not installed with that exact pin"
    spellings = [arg for arg in args if arg.lower().startswith("detect-secrets")]
    assert len(spellings) == 1, f"detect-secrets installed more than once or loosely: {spellings}"


def test_parallel_test_tools_come_only_from_the_lock():
    """pytest-xdist and its transport execnet are locked, not workflow installs.

    They decide how the required check and the backend gate schedule tests
    (enhancedchannelmanager-wf6dq.3). Since enhancedchannelmanager-xo5o3 they
    are exact pins in requirements.txt, which the Alpine Python application
    proof also installs offline with --require-hashes. A second workflow
    install could silently install a different version over the lock's.
    """
    install = next(
        step for step in _backend_job()["steps"]
        if step.get("name") == "Install dependencies"
    )
    args = _pip_install_args(install["run"])
    for name in ("pytest-xdist", "execnet"):
        assert not [arg for arg in args if arg.lower().startswith(name)], (
            f"{name} is installed outside requirements.txt"
        )
    lock = (REPO_ROOT / "backend/requirements.txt").read_text().splitlines()
    assert "pytest-xdist==3.8.0" in lock and "execnet==2.1.2" in lock


def test_backend_ci_uploads_the_coverage_file_pytest_writes():
    """The artifact must name the file COVERAGE_FILE points pytest at.

    COVERAGE_FILE moved out of backend/ (enhancedchannelmanager-wf6dq.3); an
    upload still pointing at backend/.coverage would pass silently, because the
    step sets if-no-files-found: ignore, and the artifact would be empty.
    """
    steps = _backend_job()["steps"]
    pytest_step = next(step for step in steps if step.get("id") == "pytest")
    upload = next(
        step for step in steps
        if step.get("uses", "").startswith("actions/upload-artifact@")
        and step["with"]["name"] == "backend-coverage"
    )
    paths = [line.strip() for line in upload["with"]["path"].splitlines() if line.strip()]
    assert pytest_step["env"]["COVERAGE_FILE"] in paths
    assert "backend/.coverage" not in paths


def test_backend_ci_measures_coverage_with_sys_monitoring():
    """The pytest step selects coverage.py's sysmon core explicitly.

    sys.monitoring needs Python 3.12 or later, and it can measure branches
    only on Python 3.14 or later. CI runs 3.12, so turning on branch coverage
    or dynamic contexts makes coverage.py warn and silently fall back to the
    default core. The workflow sets the core itself, so the inputs that would
    defeat it are pinned here too (enhancedchannelmanager-wf6dq.11).
    """
    steps = _backend_job()["steps"]
    pytest_step = next(step for step in steps if step.get("id") == "pytest")
    assert pytest_step["env"]["COVERAGE_CORE"] == "sysmon"
    setup = next(
        step for step in steps if step.get("uses", "").startswith("actions/setup-python@")
    )
    major, minor = (int(part) for part in str(setup["with"]["python-version"]).split(".")[:2])
    assert (major, minor) >= (3, 12)
    coveragerc = configparser.ConfigParser()
    coveragerc.read(REPO_ROOT / "backend/.coveragerc", encoding="utf-8")
    assert coveragerc.getboolean("run", "branch", fallback=False) is False
    pytest_ini = configparser.ConfigParser()
    pytest_ini.read(REPO_ROOT / "backend/pytest.ini", encoding="utf-8")
    addopts = pytest_ini.get("pytest", "addopts")
    assert "--cov-branch" not in addopts
    assert "--cov-context" not in addopts
