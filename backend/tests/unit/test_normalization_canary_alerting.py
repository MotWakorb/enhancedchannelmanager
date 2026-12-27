"""The normalization canary's divergence alerts are wired to fire, and only there.

Bead enhancedchannelmanager-7dhkl asked whether the Slack step's
``if: failure() && env.SLACK_WEBHOOK_URL != ''`` can ever be true, since the
webhook is set in that same step's ``env:``. It can. GitHub documents ``env``
as available in ``jobs.<job_id>.steps.if`` and says the env context may be
used "in any key in a workflow step except for the ``id`` and ``uses`` keys"
(docs.github.com, Actions "Contexts reference": Context availability, and the
``env`` context). The runner does the same thing: actions/runner
``src/Runner.Worker/StepsRunner.cs`` evaluates the step's ``env:`` into the
``env`` context ("Evaluate and merge step env") before it evaluates the
step's ``if`` (``EvaluateStepIf``). That order holds in v2.280.0, v2.300.0,
v2.320.0 and main as of 2026-12-27.

So the gate stays as it is. This test pins the wiring that makes the alert
work, and keeps the secret where it is:

* the Slack step runs only on failure, and only when the webhook it defines
  from ``secrets.SLACK_WEBHOOK_URL`` is non-empty;
* the webhook is defined in that one step's ``env:``, never in job or workflow
  ``env:``. Raising it there (GitHub's general advice for gating on a secret)
  would hand it to every step in the job, including the dependency install
  and the canary harness, which run repository code;
* rtCamp/action-slack-notify reads every setting from the environment, so
  nothing goes under ``with:`` (bead 5i9kq);
* the GitHub issue fallback runs on every failure, Slack or no Slack.

Run: python -m pytest --no-cov tests/unit/test_normalization_canary_alerting.py
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github/workflows/normalization-canary.yml"
WEBHOOK = "SLACK_WEBHOOK_URL"
SECRET_EXPR = re.compile(r"\$\{\{\s*secrets\.SLACK_WEBHOOK_URL\s*\}\}")


@pytest.fixture(scope="module")
def workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _steps(workflow: dict) -> list[dict]:
    assert list(workflow["jobs"]) == ["canary"]
    return workflow["jobs"]["canary"]["steps"]


def _slack_index(workflow: dict) -> int:
    found = [
        i
        for i, step in enumerate(_steps(workflow))
        if str(step.get("uses", "")).startswith("rtCamp/action-slack-notify@")
    ]
    assert len(found) == 1
    return found[0]


def test_slack_step_gates_on_failure_and_the_webhook_it_defines(workflow):
    step = _steps(workflow)[_slack_index(workflow)]
    condition = step["if"]
    assert condition == f"failure() && env.{WEBHOOK} != ''"
    assert SECRET_EXPR.fullmatch((step.get("env") or {}).get(WEBHOOK, ""))


def test_the_webhook_secret_is_scoped_to_the_slack_step_only(workflow):
    assert WEBHOOK not in (workflow.get("env") or {})
    job = workflow["jobs"]["canary"]
    assert WEBHOOK not in (job.get("env") or {})
    slack = _slack_index(workflow)
    for index, step in enumerate(_steps(workflow)):
        if index == slack:
            continue
        text = yaml.safe_dump(step)
        assert "SLACK_WEBHOOK_URL" not in text, step.get("name")


def test_slack_settings_are_environment_not_inputs(workflow):
    step = _steps(workflow)[_slack_index(workflow)]
    assert "with" not in step
    env = step["env"]
    for key in ("SLACK_COLOR", "SLACK_TITLE", "SLACK_MESSAGE"):
        assert env.get(key), key


def test_alerts_follow_the_canary_and_the_issue_fallback_always_runs(workflow):
    steps = _steps(workflow)
    canary = next(i for i, s in enumerate(steps) if s.get("id") == "canary")
    slack = _slack_index(workflow)
    issue = next(
        i for i, s in enumerate(steps) if "gh issue create" in str(s.get("run", ""))
    )
    assert canary < slack < issue
    assert steps[issue]["if"] == "failure()"
    assert "continue-on-error" not in steps[slack]
