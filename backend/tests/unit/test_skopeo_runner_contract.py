"""vn6jt: exact transport-tool checks cannot follow a moving hosted image."""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]

# The exact skopeo pin every candidate step runs. A failed check names
# itself and the version it saw (enhancedchannelmanager-hxxd9).
SKOPEO_PIN_CHECK = (
    'test "$(skopeo --version)" = "skopeo version 1.13.3" || { echo '
    "\"::error::skopeo version check failed: this runner has "
    "'$(skopeo --version 2>&1 || true)', the candidate steps require "
    "'skopeo version 1.13.3'\"; exit 1; }"
)


@pytest.mark.parametrize("filename", ["build.yml", "alpine-native.yml"])
def test_all_exact_skopeo_guards_use_supported_fixed_runner_family(filename):
    workflow = yaml.safe_load((ROOT / ".github/workflows" / filename).read_text())
    guarded_jobs = 0
    for job_id, job in workflow["jobs"].items():
        commands = "\n".join(step.get("run", "") for step in job["steps"])
        if SKOPEO_PIN_CHECK not in commands:
            continue
        guarded_jobs += 1
        runner = job["runs-on"]
        runners = (
            [row["runner"] for row in job["strategy"]["matrix"]["include"]]
            if runner == "${{ matrix.runner }}" else [runner]
        )
        assert set(runners) <= {"ubuntu-24.04", "ubuntu-24.04-arm"}, job_id
    # alpine-native.yml lost its two skopeo-guarded original-image loads when
    # the expired original-baseline comparison was retired (1bg2c).
    # build.yml gained the MCP isolation gate's candidate loads (bead bt3p3).
    assert guarded_jobs == (7 if filename == "build.yml" else 0)
