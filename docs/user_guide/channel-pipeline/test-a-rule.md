# Test a Rule Before Enabling It (Dry Run)

Every rule in the **Rules** table has a per-rule **Test** button that runs
the rule as a dry run. It evaluates every stream against the rule's
conditions and actions and reports what would happen, without creating,
merging, or deleting anything. This is the fast, safe way to check a rule
before you flip it on for real.

## Common tasks

### Test a single rule

1. Find the rule's row in the **Rules** table on the Channel Pipeline page.
   Each row has a run of icon buttons in the **Actions** column: **Run**
   (▶), **Test** (the eye icon), **Toggle enabled**, **Edit**,
   **Duplicate**, and **Delete**.

   ![A Rules table row with its Actions column icons visible: Run, Test (eye), Toggle, Edit, Duplicate, Delete](../../images/user_guide/channel-pipeline/1-rule-row-action-icons.png)

2. Click the **Test** (eye) icon: its tooltip reads "Test (dry run)".
   You do not need to save changes first if you're testing a rule you just
   built in the dialog; save it, then test the saved version.
3. Watch **Execution History**, further down the page. A new entry appears
   immediately with status **RUNNING** and kind **Dry Run**.

**Result:** the entry's status becomes **COMPLETED** and shows a match
count, e.g. *"0 matched"* or *"47 matched"*. Nothing in your channel lineup
changed. A dry run only ever reads streams and evaluates conditions.

### Read the result

![Rules table and Execution History showing a completed Dry Run entry reading "126 matched, 124 created, 2 skipped"](../../images/user_guide/channel-pipeline/2-execution-history-dry-run.png)

- **A non-zero match count** means the rule's conditions found streams that
  qualify. A completed dry run breaks this down further (e.g. *"126 would
  match, 124 would create, 2 would skip"*). A live run reports the same
  counts as actual outcomes (*"126 matched, 124 created, 2 skipped"*).
  Execution Details uses the same split: a dry run labels each count as a
  prediction (*"Channels That Would Be Created"*), a live run states what
  happened (*"Channels Created"*). The screenshot above was captured before
  this wording change and shows the older dry-run phrasing.
- **"Would create" means nothing was created.** A dry run performs
  zero writes. This is enforced the same way for both the per-rule Test
  button and the pipeline-wide **Dry Run** toolbar button. The counts in a
  dry-run result describe what a live Run would do if you ran it right now
  with the same data, not something that already happened. If you want to
  double-check, look the target group up in Channel Manager. A dry run
  never adds anything there.
- **`0 matched`** most often means a condition typo, an operator mismatch
  (e.g. `Matches (Regex)` selected but the value isn't actually a regex), or
  a `Never` condition left over from disabling the rule earlier. Before
  assuming the streams themselves are the problem, run the **rule
  analyzer**. It catches the "this rule can never match anything" class of
  bug in seconds without needing sample data. See
  [Debugging rules](debugging-rules.md) for the full diagnostic flow and
  the eight finding codes it checks for.
- Click the **info** icon on an Execution History entry to see the run's
  details.

**Result:** you know whether to trust the rule as written, or go fix a
condition before enabling it.

## Test vs. the rule analyzer vs. Run

| | Test (this page) | Rule analyzer | Run |
|-|-|-|-|
| **Scope** | One rule, against live streams | All saved rules, static config only | One rule or the whole rule set, for real |
| **Touches the DB?** | Read-only | Read-only (or nothing, in bundle mode) | Writes: creates/merges/deletes channels |
| **Catches** | "This rule doesn't match the streams I expected" | "This rule can never work, regardless of streams" | N/A: this is the live run |
| **When to use it** | After the analyzer is clean, to confirm the rule matches what you expect | First: cheap, catches structural bugs before you touch real data | Once Test confirms the expected matches |

The Channel Pipeline page's toolbar also has a whole-pipeline **Dry Run**
button (there is no menu to open it from; it sits alongside Run, Import,
Export, and Pipeline Debug Bundle, always visible), which previews every
enabled rule together in one pass. This is useful when rule order and
interaction matter, not just one rule in isolation.

### Dry Run as M3U Refresh

The toolbar has a second preview button next to **Dry Run**: **Dry Run as M3U
Refresh**. Both are dry runs and neither changes anything. They answer
different questions:

| | Dry Run | Dry Run as M3U Refresh |
|-|-|-|
| **Predicts** | A manual **Run** | The automatic run that follows an M3U refresh |
| **Rules it runs** | Every enabled rule | Only rules with **Run on M3U refresh** turned on, plus Event Sync rules opted into auto-run, each inside its active date window |
| **Pending merges** | Never predicts a deferral, because a manual Run never waits on the Pending Merges queue | Predicts the streams the refresh would hold back behind a pending merge instead of creating a channel |
| **History row shows** | Mode **Dry Run**, trigger manual | Mode **Dry Run**, trigger `m3u_refresh` |

Use it when you want to know what the next refresh will do, especially
whether streams will wait in Pending Merges (see [Previewing what the next
M3U refresh will defer](../channels-streams/stream-dedup.md#previewing-what-the-next-m3u-refresh-will-defer)).
Everything it reports is a prediction. If no enabled rule is set to run on
M3U refresh, or the refresh would not run right now (the auto-creation task is
disabled, or the circuit breaker is tripped), the button shows the reason and
starts no run. If the task is limited to certain M3U accounts, so is the preview.

## Going deeper

- [Debugging rules](debugging-rules.md): the rule analyzer, its eight
  finding codes, and when to reach for it instead of (or before) a dry run.
- [Rules overview](rules-overview.md): the rule dialog and its Logic,
  Targeting, and Output & Run tabs.
- [Bulk-edit multiple rules](bulk-rule-settings.md).
- [`docs/api.md`](https://github.com/MotWakorb/enhancedchannelmanager/blob/main/docs/api.md): the `/channel-pipeline/run` endpoint's
  `dry_run` parameter, for testing via the API or MCP directly.
