# Release Security Governance

> **The automated audit is gone.** `.github/workflows/security-governance-audit.yml`
> and the `Security Governance Audit` job that invoked it on every push to
> `dev` were removed in the CI gate reduction. Nothing verifies the live
> control surfaces on a schedule any more. The cadence below is retained as
> the owner's manual checklist; the "verified evidence" it used to produce
> does not exist unless someone gathers it by hand.

**Owner:** Security Engineer persona. **Backup owner:** Project Engineer persona.
The owner checks the control surfaces below on the first day of January,
April, July, and October. A control found missing is a release blocker until
its absence is explained or the control is restored.

The checks are against the live settings rather than documentation:

- `main` requires the four test/CodeQL contexts plus `Release Cut Gate`;
- `dev` requires those same four test/CodeQL contexts. The ADR-001 image and
  Trivy gates were never made required contexts and still are not, though
  `build-amd64` and all four Trivy scans do run and do block publication;
  the DAST gate was removed outright and is no longer expected;
- administrator enforcement is on and force pushes are off on both branches;
- the remote `beads` branch exists as the current board source;
- Dependabot vulnerability alerts are enabled, and Dependabot automated
  security-update PRs are disabled (see "Dependabot" below); and
- every secret-scanning alert has been dispositioned.

The owner records what was checked, what it showed, and any settings change in
the audit bead. This supplements the committed protection snapshots; it does
not treat a historical snapshot as proof of current state.

## Dependabot

**Dependabot opens no pull requests.** By PO decision of 2026-08-30 (bead
`enhancedchannelmanager-0m06f.2.2`, commit `d5e91a37`, PR #957), automated
Dependabot PR creation is disabled. That decision's close receipt records:
the version-update configuration absent from the default branch, automated
security-update PRs disabled, vulnerability alerts, secret scanning and push
protection still enabled, and zero Dependabot PRs open. Passive vulnerability
alerts and secret scanning are separate controls and stay on; they report, they
do not open PRs.

Version updates are switched off by the absence of `.github/dependabot.yml`
from `main`, the default branch. `dev` kept a copy after that decision, which
the next release merge would have carried back onto `main`, re-enabling weekly
version-update PRs. Bead `enhancedchannelmanager-ws5q0` deleted it from `dev`
as well. Do not re-add the file to either branch without a new PO decision.

Read-only readings on 2026-11-29 (bead `ws5q0`):
`gh api repos/MotWakorb/enhancedchannelmanager/automated-security-fixes`
returned `{"enabled":false,"paused":false}`;
`gh api repos/MotWakorb/enhancedchannelmanager/vulnerability-alerts` returned
`204` (alerts enabled); and
`gh api 'repos/MotWakorb/enhancedchannelmanager/contents/.github/dependabot.yml?ref=main'`
returned `404`. Open PR counts were not rechecked.

Dependency upgrades are therefore raised by hand. Compatible minor/patch
changes may be grouped; major updates remain separate under ADR-001. Upgrade
PRs target `dev`. A dependency bump merges on `Backend Tests`, `Frontend Tests` and CodeQL. The
image build and the four Trivy scans are not absent from the PR — `build.yml`
runs on every pull request to `dev`, and a dependency manifest is a code path
by `scripts/classify_changed_paths.py`, so `build-amd64` and all four scans do
execute there. What ADR-001 asked for and never got is for them to *block* that
merge: they are advisory on the PR, not required contexts. The DAST gate was
removed outright. On the push to `dev` after the merge the same four scans run
again and gate publication, which is where they do block.

## Default-branch automation inventory

Disposition of each input in the original default-branch automation inventory
(bead `ws5q0`):

- **Dependabot**: disabled for PRs, alerts retained. See "Dependabot" above.
- **`workflow_run` triggers**: one, in `.github/workflows/publish-images.yml`
  (on completion of `Tests` and `Build and Push Docker Image`). A
  `workflow_run` workflow runs from the default branch's copy, which is why dev
  image publication stopped; bead `enhancedchannelmanager-0dsa4` (PR #913)
  repaired that, and the dev path is now a `workflow_call`. Nothing further is
  open here.
- **Scheduled triggers**: one, `.github/workflows/normalization-canary.yml`
  (daily cron plus `workflow_dispatch`). A schedule also runs only from the
  default branch.
- **CODEOWNERS**: absent from the repository, intentionally. ECM has a single
  maintainer, so a code-owner review requirement would name only the author
  and could only block their own merges. Revisit when there is a second
  maintainer, together with the "PR reviews are NOT required" rule in
  `docs/shipping.md` → "Branch Protection on Main".
- **Branch protection**: `enforce_admins` is `true` on both `main` and `dev`
  (read 2026-11-29 with
  `gh api repos/MotWakorb/enhancedchannelmanager/branches/<branch>/protection -q .enforce_admins.enabled`).
  The required contexts are listed at the top of this document and in
  `docs/shipping.md`.

## Bootstrap actions after this change lands

These are repository settings and are intentionally performed separately by
the PO/SRE after reviewing this PR:

1. Publish the current board export on the configured `beads` sync branch and
   keep `bd sync` in the board-change landing workflow. The release gate fails
   closed while that remote branch is absent.
2. Add `Release Cut Gate` to `main` required status checks.
3. Enable Dependabot alerts. Done: the 2026-11-29 reading above returned
   `204` (enabled). Automated security fixes, which this item once described as
   already enabled, were deliberately disabled on 2026-08-30 and read
   `{"enabled":false}` on 2026-11-29; leave them off.
4. Resolve secret-scanning alert #1 as `used_in_tests`: both locations are
   synthetic Telegram-token-shape fixtures, not an issued credential. Preserve
   that rationale in the alert comment.
5. Record the manual control review in bead
   `enhancedchannelmanager-04c0u.11` as bootstrap evidence. (The
   `Security Governance Audit` workflow that used to produce this evidence
   automatically has been removed.)
