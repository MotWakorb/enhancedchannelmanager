"""bead enhancedchannelmanager-ws5q0: no Dependabot version-update config on any branch.

By PO decision of 2026-08-30 (bead 0m06f.2.2, commit d5e91a37, PR #957)
Dependabot opens no pull requests. Version updates are switched off by the
absence of ``.github/dependabot.yml`` from the default branch, ``main``. A copy
left on ``dev`` would be carried back onto ``main`` by the next release merge
and silently re-enable weekly version-update PRs, reversing that decision, so
this guard runs on every branch.

Passive vulnerability alerts and secret scanning are repository settings, not
files, and are out of this test's reach. See
``docs/security/release-security-governance.md`` → "Dependabot".

Re-adding the file needs a new PO decision; change this test only with it.
"""
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("name", ["dependabot.yml", "dependabot.yaml"])
def test_no_dependabot_config_is_committed(name):
    path = ROOT / ".github" / name
    assert not path.exists(), (
        f"{path.relative_to(ROOT)} re-enables Dependabot version-update PRs, "
        "which the PO disabled on 2026-08-30 (bead 0m06f.2.2). Remove it, or "
        "record a new PO decision first."
    )


@pytest.mark.docs_content
def test_governance_doc_does_not_describe_dependabot_prs_as_active():
    """Narrow negative check only: the doc must not claim, as it once did,
    that Dependabot runs on a weekly schedule or that automated security fixes
    are on. Any rewording that keeps those claims out passes."""
    doc = " ".join(
        (ROOT / "docs" / "security" / "release-security-governance.md").read_text().split()
    ).lower()
    assert "dependabot checks" not in doc
    assert "automated security fixes are already enabled" not in doc
