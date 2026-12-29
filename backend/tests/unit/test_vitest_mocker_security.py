"""The coordinated Vitest 5 family excludes the two mocker advisories.

GHSA-qxg6-89mg-rqv8 and GHSA-xp26-3454-mjgp are fixed on the 5.x line in
@vitest/mocker 5.0.3 (and on 4.x in 4.1.12).
"""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]

# Vitest's istanbul forks are published from vitest-dev/istanbuljs on their own
# version line, so they are not part of the Vitest release family.
SEPARATELY_VERSIONED = frozenset(
    {"@vitest/istanbul-lib-coverage", "@vitest/istanbul-lib-report"}
)


def test_vitest_and_coverage_resolve_one_fixed_patch_family():
    manifest = json.loads((ROOT / "frontend/package.json").read_text())
    lock = json.loads((ROOT / "frontend/package-lock.json").read_text())
    versions = [
        manifest["devDependencies"][name] for name in ("vitest", "@vitest/coverage-v8")
    ]
    assert versions[0] == versions[1]
    assert re.fullmatch(r"5\.\d+\.\d+", versions[0]), (
        "stay on the reviewed major with exact pins"
    )
    assert tuple(map(int, versions[0].split("."))) >= (5, 0, 3)
    packages = lock["packages"]
    assert packages["node_modules/vitest"]["version"] == versions[0]
    assert packages["node_modules/@vitest/mocker"]["version"] == versions[0]
    family = {
        name: record["version"]
        for name, record in packages.items()
        if (name.startswith("node_modules/@vitest/") or "/node_modules/@vitest/" in name)
        and name.split("node_modules/")[-1] not in SEPARATELY_VERSIONED
    }
    assert "node_modules/@vitest/coverage-v8" in family
    assert set(family.values()) == {versions[0]}, family
