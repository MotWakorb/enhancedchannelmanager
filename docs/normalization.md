# Normalization

> How ECM collapses noisy stream names into the channel names you want, across Test Rules (the preview you try before saving) and the Channel Pipeline (the engine that actually makes channels). This guide is dual-audience: the first half is for operators authoring rules; the [Developer reference](#developer-reference) at the bottom is for engineers integrating with the engine.

## Overview

Normalization is the step between "raw name from an M3U line" and "channel name on disk." It runs in four places:

- **Test Rules**: Settings → Channel Normalization → the preview panel where you paste a sample name and see what the current rule set produces. Safe to use freely; no side effects.
- **Channel Pipeline**: the Channel Pipeline reads the stream's raw name, passes it through the same rule set, and uses the output as the channel name (or as the lookup key for matching an existing channel).
- **Re-normalize Existing Channels**: a one-time bulk rewrite that reapplies the current rule set to channels already on disk. Manual, gated, undoable.
- **The Create Channels dialog**: the operator-facing **Normalization Rules** toggle, described in [Create Channels: the "Normalization Rules" toggle is also the merge key](#create-channels-the-normalization-rules-toggle-is-also-the-merge-key) below. It resolves through `POST /api/normalization/normalize`, so it is the same engine and the same rule set.

The first three paths **must produce the same output for the same input**. That is the *parity contract*, added in bd-eio04.1 and enforced by a nightly canary ([SLO-5 in `docs/sre/slos.md`](sre/slos.md#slo-5-normalization-correctness)). If a user reports "Test Rules says one thing and my auto-created channel got a different name," that is a canary-level bug. Follow [the divergence runbook](runbooks/normalization-canary-divergence.md) instead of working around it with a rule change. The Create Channels path is **not** a canary leg (`backend/scripts/normalization_canary.py` exercises `POST /api/normalization/test-batch` and a direct `engine.normalize` call), but its endpoint `POST /api/normalization/normalize` dispatches to `engine.test_rules_batch`, which is the same call `test-batch` makes.

### When does normalization run?

- **Test Rules**: on demand, when you click "Test" in the rules UI or call `POST /api/normalization/test` / `test-batch`.
- **Channel Pipeline**: on every stream name processed by a Channel Pipeline rule that has a normalization group configured. If no group is configured on the rule, normalization is **skipped**. `ecm_auto_creation_channels_created_total{normalized="skipped"}` increments.
- **Re-normalize Existing Channels**: only when an operator explicitly runs it via the Settings UI or `POST /api/normalization/apply-to-channels`. Never automatic.
- **Create Channels dialog**: when the dialog's **Normalization Rules** toggle is on, once for the preview (debounced 250 ms) and once more at submit time, both through `resolveCreateChannelNames` in `frontend/src/services/streamNormalization.ts`. With the toggle off it does not run and the raw provider names are used. If the engine cannot be reached, the create proceeds with raw names and reports a **Normalization failed** notification rather than passing them off as a clean result.

### What normalization is not

- It is not search. `GET /api/channels?search=foo` does its own matching without invoking the normalization rule set.
- It is not EPG matching. EPG match uses channel name + TVG-ID against EPG data; normalization affects the channel name that feeds into EPG match but is not itself EPG logic.
- It is not a regex sandbox. Regex rules run under `safe_regex` (100 ms timeout, bounded pattern size); pathological patterns fail fast with `[SAFE_REGEX]` WARN in logs and are rejected at save time by the linter.
- It is not the **fold match key** (GH #645). The opt-in per-rule flag `fold_match_key` (Channel Pipeline rule editor: *"Ignore spacing & case differences when matching"*) and the Find Duplicates *"Ignore spacing differences"* toggle compare names by a canonical key: casefold + strip ALL whitespace, one shared helper (`backend/match_fold.py`) for both surfaces, all **without ever rewriting the visible channel name**. Normalization rules transform stored names; the fold only changes how names are *compared* during `create_channel` `if_exists: merge`, `merge_streams` `target: auto`, and duplicate grouping. Exact normalized identity still wins; a folded `merge_streams` identity is accepted only when exactly one eligible channel remains after group scope and manual-channel protections. Because the fold never touches stored names, the parity contract below is unaffected by it. Caveat: with the fold on, genuinely distinct channels whose names differ only by spacing/case merge too, including spacing inside digit runs ("Canal 5 2" vs "Canal 52" fold to the same key) and word boundaries ("Sky Cinema" vs "SkyCinema"). That is why it is opt-in and off by default.

## Quick start

### Your first rule

1. Open **Settings → Channel Normalization**.
2. Pick a rule group (or create one). Groups are ordering buckets: rules within a group run in priority order, groups run in group-priority order.
3. Click **Add rule**. Choose a condition and an action.
4. Expand the **Test Rules** panel above the rule groups, paste a sample raw name (one per line), and click **Run Test**.
5. Review the output. If it matches your intent, **Save**. If not, iterate on the rule before saving. You don't pay for retries on the preview path.

![Settings → Channel Normalization showing the Normalization Rules Engine header, the Test Rules panel expanded with sample inputs, and the Results list showing Original → Normalized with a rule-trace line under each entry](images/normalization/normalization-test-rules.png)

### Testing a rule before you commit

Test Rules is the single source of truth for "what will the Channel Pipeline do with this input." If Test Rules shows the output you want, the Channel Pipeline will produce that same output. If it does not, **do not** work around the rule. File a bug: divergence between the two paths is the exact failure class the parity contract and SLO-5 canary exist to catch.

- `POST /api/normalization/test`: single rule, single input. Useful when authoring one rule at a time.
- `POST /api/normalization/test-batch`: all enabled rules, multiple inputs. Use this to preview a batch (e.g., pasting 50 raw names from a new M3U).

## Concepts

### Create Channels: the "Normalization Rules" toggle is also the merge key

The **Normalization Rules** toggle in the Create Channels dialog (Channel Manager → Edit Mode → select streams → **Create** or **Create in…**) used to drive only the preview: names were normalized whichever way it was set, and the toggle's value was dropped before it reached the wire. It now decides the question, once, before anything is staged, and the name it produces is final. Nothing downstream normalizes again, which matters because the resolved name already carries the channel-number and country prefixes applied on top of the engine's output; a second pass would normalize an already-normalized name.

The consequence that surprises operators is not about spelling. **The resolved name is the key the bulk create merges streams on**, so the toggle changes how many channels a create produces:

| Toggle | Streams `US: CNN` and `CNN`, with a rule that strips `US:` | Result |
|-|-|-|
| On | Both resolve to `CNN` | **One** channel carrying two streams |
| Off | They stay `US: CNN` and `CNN` | **Two** separate channels |

The toggle's starting position comes from **Settings → Channel Normalization → Default Behavior → "Apply normalization by default when creating channels"** (`normalize_on_channel_create`, default `false`). It is per-operation from there: changing it in the dialog does not change the setting.

Because the count changes, so does everything sized from it: which channel numbers the batch claims, how the push-down conflict plan is sized when those numbers collide, and the number range the dialog shows. Every one of those surfaces now reads the same resolution the create uses, so the preview count and the staged count cannot disagree. Before, the dialog counted from the raw provider names whatever the toggle said, so with normalization on it could promise two channels and stage one. See [Assign Streams to Channels](user_guide/channels-streams/assign-streams-to-channels.md) for the operator-facing walk-through.

Three further behaviours worth knowing:

- **A failure is reported, not swallowed.** An unreachable engine used to return every name mapped to itself, which is byte-for-byte identical to turning the toggle off, so the two were indistinguishable at every layer above. The create now raises a **Normalization failed** notification and the dialog's preview says it could not reach the engine instead of claiming "no names will change". The channels are still created, under the raw names.
- **Manual entry offers the control too.** Creating a channel by typing a name rather than from a stream renders the same toggle, with a live preview of the typed name (debounced 250 ms). It was briefly removed on the grounds that manual entry has no provider name to normalize; the typed name is a name, and the control is wired to it instead.
- **Duplicate detection does not depend on it.** The interactive dedup matcher receives the *raw* provider name, before the dialog exists, and applies its own cleaner. Turning the toggle off does not weaken duplicate protection. See [Stream Deduplication](user_guide/channels-streams/stream-dedup.md).

REST and MCP callers get the same disclosure through the `normalization` object on `POST /api/channels` and the `normalizationFailures` list on `POST /api/channels/bulk-commit`. See [`docs/api.md` §Channels](api.md#channels).

### Rule groups and ordering

Rules live in groups. Groups run in **group priority** order (lowest number first). Within a group, rules run in **rule priority** order (lowest first). A rule's output feeds into the next rule's input. It's a pipeline, not a set of independent matchers.

Consequences:

- A rule later in the pipeline sees the *output* of earlier rules, not the raw input. If rule 1 strips `HD` and rule 2 matches `HD`, rule 2 will not fire against the original input.
- Groups are a coarse bucket for sharing across Channel Pipeline rules. You can assign one group to many Channel Pipeline rules; the same group applied twice will produce the same output (idempotent).

**Stop Processing After Match** makes a matching rule's exact action output
final for that name, including when the action makes no change. Remaining
rules, later groups, repeat passes, legacy tags, and final whitespace cleanup
are skipped. This replaces the earlier group-local matched stop (GH858).
Unmatched conditions do not trigger the global stop; an executed else action
still stops only its own group for the current pass. Preferred-name mappings
still take precedence before rules run. See
[Rule groups and ordering](user_guide/normalization/rule-groups-and-ordering.md#stop-processing-after-match).

### NormalizationPolicy: the Unicode preprocessor

Before any user-authored rule runs, a **policy** preprocesses the input. The policy is not configurable per rule. It applies uniformly to every code path. Under the default `ECM_NORMALIZATION_UNIFIED_POLICY=true` (bd-eio04.1), the policy does three things in order:

1. **NFC canonicalization.** NFD-decomposed input (`e` + U+0301) collapses to pre-composed form (`é` = U+00E9). NFC, *not* NFKC: ligatures (`ﬁ`), fullwidth digits (`１`), and Roman-numeral compatibility forms are preserved because users who typed them intended them.
2. **Cf-whitelist stripping.** `U+200B` ZWSP, `U+200C` ZWNJ, `U+200D` ZWJ, and `U+FEFF` BOM are removed. RTL/LTR bidi marks (`U+200F`, `U+202E`) are **preserved**. Some right-to-left channel names need them.
3. **Full superscript conversion.** Letter-superscripts (`ᴴᴰ` → `HD`, `ᴿᴬᵂ` → `RAW`) and numeric-superscripts (`²` → `2`, `⁶⁰` → `60`) both convert to ASCII. Both, always.
4. **(Opt-in)** **Confusables fold**: see [Confusables fold](#confusables-fold-opt-in-bd-sc5s4) below. Off by default; enable when homoglyph attacks are part of your threat model.

The policy is a [frozen dataclass](#developer-reference) applied at the same call site by Test Rules, the Channel Pipeline, and Re-normalize Existing Channels. It is not extensible from rule configuration: if you need a different Unicode preprocessing step, file a bead.

### Confusables fold (opt-in, bd-sc5s4)

Unicode contains many characters that render identically across scripts but occupy distinct code points. For example, Cyrillic `а` (U+0430) and Latin `a` (U+0061) look the same on screen but are byte-distinct. An attacker can register a stream named `chаnnel` (with a Cyrillic `а`) that visually matches a legitimate `channel`, defeating dedup, rule matching, and Channel Pipeline collision detection.

ECM ships with an opt-in **confusables fold** that maps a curated subset of Unicode TR39 confusables to Latin/ASCII *after* NFC + Cf-strip + superscript conversion. The fold is **off by default** because it is aggressive. It collapses characters that some operators want kept distinct (e.g. Greek alphabet channels, math-italic letters used as branding).

**Enable it** by setting `ECM_NORMALIZATION_CONFUSABLES_FOLD=true` and restarting the container. Once on, the fold applies uniformly to Test Rules, the Channel Pipeline, and Re-normalize Existing Channels. The parity contract is preserved.

**What gets folded** (curated subset, not the full ~6000-entry TR39 table):

| Class | Example input | After fold |
|-|-|-|
| Cyrillic look-alikes | `chаnnel` (а=U+0430) | `channel` |
| Greek capitals | `ΑBC` (Α=U+0391) | `ABC` |
| Math italic letters | `\U0001D44E` MATHEMATICAL ITALIC SMALL A | `a` |
| Math bold digits | `\U0001D7CE` MATHEMATICAL BOLD DIGIT ZERO | `0` |
| Fullwidth Latin | `ＡＢＣ１` | `ABC1` |

**What does NOT fold** (intentionally):

- Accented Latin letters (`é`, `ñ`, `ü`): these are content, not confusables.
- Digit/letter look-alikes O/0, I/1/l: these collide more often than they prevent attacks.
- The full TR39 6000-entry table: operators who need broader coverage should layer their own normalization rules or file a bead.

**Rollback semantic**: with `ECM_NORMALIZATION_UNIFIED_POLICY=false` (legacy rollback path), the confusables fold is suppressed unconditionally. The rollback switch retains its byte-for-byte semantic. To use the fold, the unified policy must also be enabled (which is the default).

**When to enable**: enable only if (a) you have evidence of homoglyph-based collisions in your feed, or (b) you operate a multi-tenant deployment where stream names come from untrusted sources. For single-operator / trusted-feed deployments the default-off behavior is correct. The false-positive risk (collapsing a legitimate Cyrillic channel name into Latin) outweighs the attack surface.

### Letter vs numeric superscripts: both now strip

Before bd-eio04.1, numeric superscripts were preserved (the `preserve_superscripts=True` carve-out). After bd-eio04.1, both letter and numeric superscripts strip, on every path. This was the root cause of GH #104: one path preserved `²`, another stripped it, and channels created on different paths got different names.

If a channel name created before the bd-eio04.1 cutover still carries `²`, `³`, or `ᴴᴰ`, its stored name is pre-fix data. New channels created after the cutover will have ASCII digits. To reconcile, run [Re-normalize Existing Channels](#re-normalize-existing-channels).

### Unicode handling: what survives, what does not

| Class | Example input | After policy |
|-|-|-|
| ASCII | `ESPN HD` | `ESPN HD` (unchanged) |
| NFD decomposed accent | `Café` | `Café` (NFC) |
| Letter-superscript | `ESPN ᴴᴰ` | `ESPN HD` |
| Numeric-superscript | `ESPN²` | `ESPN2` |
| ZWSP / ZWNJ / ZWJ | `RTL​HD` | `RTLHD` |
| BOM | `﻿ESPN` | `ESPN` |
| RTL/LTR bidi marks | `‏ESPN‮` | preserved |
| Ligature | `ﬁrst` | `ﬁrst` (preserved; NFC, not NFKC) |
| Fullwidth digit | `ESPN１` | `ESPN１` (preserved; NFC) |

## Mapped Channels

Use **Settings > Channel Normalization > Mapped channels** to add, review, edit
or remove reusable preferred-name mappings. The **On this page** rail links to
the section. Its bookmark is
`#settings/normalization?section=settings-normalization-section-mapped-channels`;
older `#mapped-channels` bookmarks redirect there. **Save mapping** and **Remove**
persist immediately, independently of **Save Settings**. Mapping writes still
require an administrator when authentication is enabled.

In Channel Manager, select streams on the right and choose **Add
mapping**, then **Existing** (a mapping, not a Dispatcharr channel) or **Add new**.
Selected stream names prefill the alternatives; enter one literal name per line.

Examples:

| Preferred name | Alternative names |
| --- | --- |
| Polonia | Polonia, Polonia 1, Polonia1, Polonia.1 |
| Stars TV | Stars TV, Stars.TV, Stars-TV |
| TVN | TVN, TVN HD, TVN-HD |

Matching is case-insensitive whole-name equality across providers. Punctuation
is literal: `Stars.TV` does not match `StarsXTV`; `TVN` does not match `TVN24`.
The preferred name matches itself. Repeated aliases within a mapping are
deduplicated; names owned by another mapping are rejected with a visible error.

Mappings take precedence over normalization rules for matched original names,
including when Create's Normalization Rules toggle or Pipeline normalization
groups are off. The preferred spelling is not stripped for quality grouping.
Unmapped names still follow the existing normalization options. Existing Pipeline
`if_exists` choices and manual-channel / target-group safeguards still apply;
use the existing merge behavior when you want matching streams attached together.

Saving does not assign streams immediately. Definitions are used by subsequent
explicit Create / Pipeline runs and already-configured automation. Removing a
mapping removes only the definition, not channels or attachments. This feature
does not clean up existing duplicates or install refresh automation.

## Authoring rules

### Condition types

A rule carries one condition (`condition_type`, `condition_value`, `case_sensitive`) or, in compound mode, a `conditions[]` list. The supported `condition_type` values are exactly these six (`backend/normalization_engine.py`, `_match_single_condition` and `_match_rule`). Matching is case-insensitive unless the rule is case-sensitive.

- **`contains`**: the pattern appears anywhere in the name.
- **`starts_with`**: the name begins with the pattern **and** the next character is a separator (space, tab, `:`, `-`, `|` or `/`). `ES` does not match `ESPN`. It also does not match when the pattern is the entire name.
- **`ends_with`**: the name ends with the pattern **and** the character before it is one of the same separators. `HD` does not match `ADHD`. It also does not match when the pattern is the entire name.
- **`regex`**: a regular expression run through `safe_regex` (100 ms timeout, patterns over 500 characters are not run). Patterns run against the post-policy input.
- **`tag_group`**: matches when any tag in the tag group `tag_group_id` appears at `tag_match_position` (`prefix`, `suffix` or `contains`, the default). `require_delimiter` makes a prefix or suffix match demand a strong delimiter (`:`, `-`, `|`, `/`) instead of a bare space. This type is evaluated only as a rule's single condition. Inside `conditions[]` the engine does not evaluate it, so it never matches there.
- **`always`**: matches every name. Its pattern is ignored.
- For literal preferred-name aliases, use **Mapped channels**, not an `equals` condition (unsupported).
- **Compound**: `conditions[]` is a list of `{type, value, negate, case_sensitive}` entries combined by `condition_logic` (`AND`, the default, or `OR`). When `conditions` is set it takes precedence over the single-condition fields. Entry types are the five above other than `tag_group`. Useful when one rule needs to match multiple unrelated suffixes.

### Action types

The supported `action_type` values are exactly these seven (`_apply_action`):

- **`strip_prefix`**: remove the matched text from the start, plus any separators right after it. Does nothing unless the match begins at the start of the name. Refused (the name is left unchanged) when what remains is a single generic word such as `Network`.
- **`strip_suffix`**: remove the matched text from the end, plus any separators right before it. Does nothing unless the match ends at the end of the name. The same generic-word refusal applies.
- **`remove`**: replace the matched portion with the empty string.
- **`replace`**: replace the matched portion with the literal `action_value`.
- **`regex_replace`**: a regex substitution over the whole name using the rule's `condition_value` as the pattern. It requires `condition_type` to be `regex`; with any other condition type the rule does nothing. `$1`-style backreferences in `action_value` are converted to Python's `\1`.
- **`normalize_prefix`**: keep the matched prefix but standardize the separator after it. `action_value` is the separator, defaulting to ` | `. Does nothing unless the match begins at the start of the name.
- **`capitalize`**: recase the whole name. `action_value` is `upper`, `lower`, `sentence` or (the default, also used for any other value) smart title case.
- For an authoritative preferred spelling, use **Mapped channels**, not a `set` action (unsupported).
- **Conditional else-action**: `else_action_type` / `else_action_value` run when the condition does *not* match. Useful for "strip suffix if present, pass through otherwise." In the else branch `replace` replaces the entire name, `remove` and `normalize_prefix` do nothing (they need a matched span), and `strip_prefix` / `strip_suffix` strip only leading or trailing separators and whitespace.

`action_value` and `else_action_value` are literal templates. They are **not** regexes and **not** linted for regex safety. In particular, normalization does not check `$N` references in a `regex_replace` replacement against the pattern's capture groups at save time.

### Pattern linting: what gets rejected and why

Regex patterns go through two checks:

- **Runtime**: `safe_regex.search/match/sub` with a 100 ms timeout (bd-eio04.5). A pattern that takes longer raises a `[SAFE_REGEX]` WARN log line and the rule acts as if it did not match for that input (no crash, no partial result).
- **Write-time linter**: `POST /api/normalization/rules` and `PATCH /api/normalization/rules/{id}` run the rule's regex through the lint scanner (bd-eio04.7) and reject it with HTTP 422 before it lands on disk. Two things are linted: `condition_value` when `condition_type` is `regex`, and the `value` of every `regex` entry in `conditions[]`. `action_value` and `else_action_value` are never linted. The linter runs three checks, in this order, and stops at the first that fails:
  1. **Length**: the pattern is longer than 500 characters.
  2. **Compile**: the pattern does not compile.
  3. **Nested quantifier**: an unbounded repetition (`+`, `*`, `{n,}`) wraps a group that itself contains an unbounded repetition, and something after it can force a failure and backtracking. `(a+)+$` and `(.*)*x` are the classic ReDoS shapes. Bounded repetitions, lookarounds and long literals are not rejected on their own merits; only the 500-character cap applies to them.

See the Regex section in [`docs/style_guide.md`](style_guide.md) for the full style rules and rewrites for the common rejected shapes. <!-- pending bd-eio04.8: style_guide.md is in-flight as of 2026-04-22. -->

### Error messages and fixes

A rejected save returns HTTP 422 with `detail.error.code` set to `REGEX_VALIDATION_ERROR`, `detail.error.message` set to the first violation's message, and `detail.error.details[]` holding one entry per violation (`field`, `code`, `message`, `severity`, `detail`). The rule is not saved. In the rule editor the save fails and shows an error notification titled "Normalization"; the per-violation `code` is in the response body.

| `details[].code` | What it means | Fix |
|-|-|-|
| `REGEX_TOO_LONG` | Pattern is longer than 500 characters (`detail` carries `pattern_len` and `max_pattern_len`) | Split into multiple rules chained through the pipeline. |
| `REGEX_COMPILE_ERROR` | The pattern does not compile (`detail.compile_error` carries the compiler's message) | Check bracket/paren balance, escape special characters. |
| `REGEX_NESTED_QUANTIFIER` | A repetition inside a repetition followed by a terminator (ReDoS shape) | Replace the inner group with a character class, or remove the inner repetition. |

Other codes you may see in `regex_lint.py` do not come from normalization saves:

- `REGEX_GROUP_REF_OUT_OF_RANGE` is raised for the Channel Pipeline name transform on Create Channel / Create Group actions, when the replacement references a capture group (`$N`) the pattern does not define. Normalization does not check replacement templates.
- `REGEX_TRIVIALLY_MATCHES_ALL`, `REGEX_REDUNDANT_ESCAPE_CARET` and `OPERATOR_VALUE_LOOKS_LIKE_REGEX` are warning-level advisories from the Channel Pipeline rule analyzer. They never block a save.

A pattern that times out is not a save-time error. At runtime it logs `[SAFE_REGEX] pattern timed out` and the rule acts as if it did not match (see [`[SAFE_REGEX]` log entries](#safe_regex-log-entries)). Rewrite the pattern (see the style guide Regex section), then re-save.

To list already-saved rules that would now fail the linter (for example, a rule saved before the linter existed), call `GET /api/normalization/lint-findings`. A scan that runs at every ECM startup records the findings, and the endpoint returns the normalization ones, so a rule you fix shows as cleared only after the next restart. This is a view-only scan. It does not disable or modify rules. The web UI does not call this endpoint and has no **Flagged** badge, so the API is the only way to see these findings today.

## Re-normalize existing channels

### When to use it

After a rule change, your new rules apply only to *new* auto-created channels. Channels already on disk keep their pre-change names. Re-normalize Existing Channels rewrites stored names to match what the current rule set would produce if run against their stored raw names.

Use it when:

- You added a rule to collapse a suffix class and want existing channels to pick up the collapse.
- You fixed a pathological rule (Resolution C in the [duplicate-channels runbook](runbooks/duplicate-channels-unicode-suffix.md)) and need the already-stored names to catch up.
- You imported rules from a YAML export and want their effect to apply retroactively.

Do **not** use it to force a one-off rename of a single channel. Edit the channel directly; Re-normalize is a bulk operation and leaves a journal trail for every row it touches.

### Dry-run preview walkthrough

1. Settings → Channel Normalization → **Apply to existing channels**.
2. The modal opens in **dry-run** mode by default. ECM computes the diff and shows one row per channel with a proposed new name.

   ![Apply Normalization to Existing Channels modal with the rule-trace drawer expanded on the first row, showing the current name, proposed name, rules-fired count, and a trace panel listing each rule that fired with its input and output](images/normalization/apply-to-channels-dry-run.png)

3. For each row you see:
   - `current_name`: what's stored today.
   - `proposed_name`: what the current rule set would produce.
   - `collision`: `true` if `proposed_name` matches another existing channel's name (`collision_target_id` and `collision_target_name` identify it). In this case, `rename` is not a legal action; `merge` (into the colliding channel) or `skip` are the choices. `suggested_action` is `merge` for a collision and `rename` otherwise.
   - Rule-trace drawer: click to expand and see the `transformations` list: which `rule_id`s fired, in order, with the `before` and `after` text at each step.

4. If the row is correct and the output is what you want, select **rename** (or **merge** if there's a collision you want to fold into an existing channel).
5. If the row is wrong, select **skip**. Unspecified rows default to **skip**. The endpoint will not touch a channel unless you explicitly asked.

### Per-row skip / accept / merge

The execute call takes an `actions[]` array keyed by `channel_id`. Only the channels listed are acted on; everything else is skipped. This is intentional. A bulk rewrite without per-row confirmation is the exact shape of every "we accidentally renamed 500 channels" postmortem.

### What happens to channel numbers, groups, and history

- **Channel numbers**: preserved. A rename does not renumber; a merge folds the source channel's streams into the target and deletes the source, so the source's number becomes available.
- **Channel groups**: preserved on rename; the merged channel stays in its original group on merge.
- **Watch history / stats**: preserved on rename (same `channel_id`); on merge, the source's history is deleted with the source row. The target's history is not backfilled.
- **Journal**: normalization writes no entries under a `normalization` category. Every execute run writes under the **`channel`** category:
  - one `rename` entry per renamed channel (`before_value.name` and `after_value.name`; description ends "via normalization apply-to-channels");
  - one `merge` entry per merged channel (source and target channel ids, names and stream counts in `before_value`; `streams_added` and `deleted_source_id` in `after_value`);
  - one `bulk_apply_normalization` summary entry for the run, whose `before_value.rule_set_hash` is the hash computed at execute time and whose `after_value` holds the renamed, merged, skipped and error counts. The per-row `rename` and `merge` entries do not carry the hash.

  Use the **Journal** page, or `GET /api/journal?category=channel&action_type=bulk_apply_normalization` for the run summaries, to audit. Add `search=normalization apply-to-channels` (matched against the description) to list the per-row entries; `action_type=rename` or `action_type=merge` narrows them further. A query with `category=normalization` returns nothing.

### Undo via journal, rollback

- A journal entry records what is needed to reverse the action by hand: for a rename, the channel's `entity_id` and its name before and after (`before_value.name`, `after_value.name`); for a merge, the source and target channel ids and names and the stream counts. The Journal has no undo button.
- The undo path is **manual**. There is no "undo all" button today. To reverse a rename, edit the channel back to its `before_value.name` via the channels UI or `PATCH /api/channels/{id}`. To reverse a merge, you must recreate the source channel and re-link its streams; that is non-trivial and is the reason dry-run + per-row review is mandatory.
- If you need to roll back a whole run, the fastest path is a DB restore from backup (see [`docs/runbooks/v0.16.0-rollback.md`](runbooks/v0.16.0-rollback.md) for the rollback mechanics, though that runbook is for release rollback, not data rollback). File a bead before restoring so the scope is recorded.
- To roll back the *policy* (not data): flip `ECM_NORMALIZATION_UNIFIED_POLICY` back to `false` and restart per [`docs/runbooks/normalization-unified-policy.md`](runbooks/normalization-unified-policy.md).

## Troubleshooting

### "My rule doesn't match this input"

Work this checklist in order:

1. **NFC mismatch.** Is the input NFD-decomposed and your pattern composed (or vice versa)? The policy NFCs the input before rules run, but if your *pattern* was typed with composed characters and an older input had NFD, they now match; if your pattern has NFD and the input is now NFC (post-policy), they no longer match. Recompose the pattern.
2. **Homoglyph.** Cyrillic `А` (U+0410) and Latin `A` (U+0041) render identically. The default policy does NOT normalize homoglyphs: copy the exact bytes from the raw input into your pattern, OR enable the [confusables fold](#confusables-fold-opt-in-bd-sc5s4) (`ECM_NORMALIZATION_CONFUSABLES_FOLD=true`) so Cyrillic / Greek / math / fullwidth look-alikes collapse to Latin/ASCII before matching.
3. **Cf code point you didn't see.** `​` (ZWSP) is invisible. If the policy strips it, your pattern against `RTL HD` won't see the `​` that was in the raw input, which is correct behavior, but if you're testing against a pre-policy byte stream, the pattern will miss. Always use Test Rules (which applies the policy) for debugging, not raw-byte regex checks.
4. **Rule ordering.** Does an earlier rule in the pipeline already transform the input away from what your pattern expects? The Test Rules trace drawer shows the intermediate values; read it top-down.
5. **Regex timeout.** Check logs for a `[SAFE_REGEX]` WARN whose `pattern_excerpt` matches your pattern (the line carries no rule id). If present, the pattern is timing out on this input. Rewrite per style guide.

### "Channel Pipeline stopped stripping country prefixes / quality suffixes after upgrade" (bd-0tryb)

Symptom: channels land with the full raw stream name (e.g., `DE: RTL 3840P` instead of `RTL`, or `RX: RELAX TROPICAL BEACH ᵁᴴᴰ 3840P` instead of `RELAX TROPICAL BEACH`). Test Rules shows the expected normalized output, so the engine is healthy.

Cause: per-rule normalization. The legacy `normalize_names: true` boolean was replaced in v0.16.0 by `normalization_group_ids` (a list of `NormalizationRuleGroup` IDs to apply on this rule). The migration sets `normalization_group_ids` to all enabled groups for any rule that had `normalize_names=true`; rules that had `normalize_names=false` (the default for new rules created before the migration) end up with `normalization_group_ids = NULL`, which means **normalization is skipped on that rule**, and so does the `merge_streams` core-name fallback that strips country/quality tags before channel lookup (see `channel_pipeline_executor.py` _merge_streams core-name branch).

Fix:

1. **UI**: Channel Pipeline page → edit the rule → **Normalization Groups** picker → select the groups you want this rule to apply (typically all enabled groups). Save. Re-run the rule.
2. **API**: `PUT /api/channel-pipeline/rules/{id}` with body `{"normalization_group_ids": [<ids>]}`. To list available group IDs: `GET /api/normalization/groups`.

Pre-existing channels created before you set the groups are not retroactively renamed by this change. They were stored with their original raw names. Use [Re-normalize existing channels](#re-normalize-existing-channels) (Settings UI or `POST /api/normalization/apply-to-channels`) for a one-shot cleanup.

Verification:

- Test Rules with the raw stream name should already show the desired normalized output (proof the engine and tag groups are correct).
- After enabling `normalization_group_ids`, run the rule in **dry-run mode** first and inspect the execution log for `Normalization applied` entries. These confirm the new behavior on the actual streams.

### "Auto-creation created duplicate channels that differ only by spacing" (GH #645)

Symptom: a rule with `if_exists: merge` produced several channels for the same logical channel, e.g. `eurosport 2`, `Eurosport 2`, `Eurosport2`, `eurosport2`.

Cause: the merge lookup compares names case-insensitively but does **not** collapse whitespace, so `Eurosport 2` and `Eurosport2` are different names. Enabling normalization groups on the rule does not change this. User normalization rules collapse *runs* of whitespace to one space but never remove single interior spaces.

Fix (two halves, both opt-in):

1. **Stop new duplicates**: edit the rule → enable **"Ignore spacing & case differences when matching"** (`fold_match_key`). Future runs compare names by a folded key (casefold + strip all whitespace) so all four spellings merge into whichever channel exists first. Stored names are never rewritten.
2. **Clean up existing duplicates**: Channel Manager → select the channels → Find Duplicates → enable **"Ignore spacing differences"**. The same folded key groups the existing spelling variants so you can bulk-merge them.

Leave both off if your provider uses spacing/case to distinguish genuinely different channels. Note that digit runs collide too ("Canal 5 2" and "Canal 52" fold to the same key).

### `[SAFE_REGEX]` log entries

```
[SAFE_REGEX] pattern timed out pattern_sha256=<sha256> pattern_excerpt='<first part of the pattern>' text_len=48 timeout_ms=100 caller=<calling function>
[SAFE_REGEX] oversize pattern rejected pattern_sha256=<sha256> pattern_excerpt='<first part of the pattern>' text_len=48 pattern_len=612 max_pattern_len=500 caller=<calling function>
[SAFE_REGEX] compile error at search pattern_sha256=<sha256> pattern_excerpt='<first part of the pattern>' error=<compiler message> caller=<calling function>
```

The lines identify the pattern by its SHA-256 and a short excerpt, never the full pattern, and they do not carry a rule id. To find the rule, match the excerpt against your rules.

- **Timeout**: the pattern exceeded 100 ms against a specific input. The rule *did not match* for that input; the log is the only signal. Rewrite the pattern and re-save.
- **Oversize**: the pattern is longer than 500 characters. Caught at runtime as a secondary defense; the write-time linter should have caught it first (`REGEX_TOO_LONG`). If you see this without a matching 422 on save, file a bead.
- **Compile error**: pattern is malformed. The write-time linter should reject these (`REGEX_COMPILE_ERROR`); a compile error at runtime means the pattern was stored before the linter existed.

### Pre-lint rows with findings

`GET /api/normalization/lint-findings` returns one entry per finding on a saved rule that would fail the current linter. Rows are not disabled or modified automatically. The scan is view-only, and the web UI does not show these findings (there is no **Flagged** badge or other marker in the rule list).

To clear a finding: edit the rule, fix the pattern per style guide, save. The linter runs on save and rejects the save until the pattern passes. The stored finding itself is only rewritten by the startup scan, so it stays in the endpoint's output until the next ECM restart.

### Self-serve diagnosis: `trace_id` + metrics

Every HTTP request carries a `trace_id` (from the `X-Request-ID` response header, or generated if absent). Structured logs tag every line with the trace_id, so a user report of "Test Rules gave me a weird output at 14:23 UTC" can be pinned to the exact sequence of log lines.

Dashboard metrics to watch during a normalization incident:

- `ecm_normalization_rule_matches_total{rule_category}`: rate of matches per rule category. A rule category that dropped to 0 after a change is a strong signal the change broke matching.
- `ecm_normalization_no_change_total`: count of `normalize()` calls that produced no output change. A spike here post-rule-edit means the new rules are passing inputs through unchanged.
- `ecm_normalization_duration_seconds`: histogram of single-call duration. P99 over ~10 ms is a ReDoS smell.
- `ecm_normalization_canary_divergence_total`: SLO-5 SLI numerator. Non-zero is an immediate [canary runbook](runbooks/normalization-canary-divergence.md) trigger.

## Developer reference

### `NormalizationPolicy` dataclass

`backend/normalization_engine.py`:

```python
@dataclass(frozen=True)
class NormalizationPolicy:
    unified_enabled: bool = True       # latched from ECM_NORMALIZATION_UNIFIED_POLICY
    confusables_fold: bool = False     # latched from ECM_NORMALIZATION_CONFUSABLES_FOLD (bd-sc5s4)

    def apply_to_text(self, text: str) -> str:
        # Under unified_enabled=True:
        #   1. NFC canonicalize
        #   2. strip whitelisted Cf code points
        #   3. convert superscripts (letters + numerics)
        #   4. (opt-in) confusables fold (Cyrillic/Greek/math/fullwidth -> ASCII)
        # Under unified_enabled=False: only step 3 (legacy behavior)
        # The confusables fold is suppressed under legacy regardless of the flag.
```

The instance is process-global. Read it via `get_default_policy()`; mutate it via the env var + container restart. There is no per-request override.

### Engine entrypoints

- `NormalizationEngine.normalize(text)`: the Channel Pipeline and apply-to-channels path.
- `NormalizationEngine.test_rule(text, rule)`: single-rule preview.
- `NormalizationEngine.test_rules_batch(texts)`: all-rules multi-input preview.

All three call `get_default_policy().apply_to_text(...)` at the same position at the top of their pipelines. The parity tests in `backend/tests/unit/test_normalization_parity.py` enforce this by fixture sweep; the nightly canary (`backend/scripts/normalization_canary.py`) enforces it end-to-end.

Single-rule preview accepts `stop_processing` (default `false`) through
`POST /api/normalization/test`. A match with this flag skips final whitespace
cleanup, just as saved-rule execution does. Unmatched/else cleanup is unchanged.
The global-stop regressions are in
`backend/tests/routers/test_normalization_stop_processing.py`.

### Metrics (`ecm_normalization_*`)

Defined in `backend/observability.py`:

| Metric | Type | Labels | Purpose |
|-|-|-|-|
| `ecm_normalization_rule_matches_total` | Counter | `rule_category` | Per-category match rate. Per-rule detail goes to sampled INFO log, not metrics, for cardinality. |
| `ecm_normalization_no_change_total` | Counter | None | Count of `normalize()` calls that returned the input unchanged. |
| `ecm_normalization_duration_seconds` | Histogram | None | Per-call duration. Buckets cover sub-millisecond regime. |
| `ecm_normalization_canary_divergence_total` | Counter | None | SLI numerator for SLO-5. Non-zero = breach. |
| `ecm_auto_creation_channels_created_total` | Counter | `normalized ∈ {true, false, skipped}` | Per-Channel-Pipeline outcome. `skipped` = no normalization group on the rule. |

SLO-5 ties the canary counter to zero-tolerance. See [`docs/sre/slos.md` §SLO-5](sre/slos.md#slo-5-normalization-correctness).

### API reference

See [`docs/api.md` §Normalization](api.md#normalization) for the full endpoint list. The endpoints this guide references most often:

- `POST /api/normalization/test`
- `POST /api/normalization/test-batch`
- `POST /api/normalization/normalize`
- `POST /api/normalization/apply-to-channels`: admin-gated, rate-limited 5/minute.
- `GET /api/normalization/lint-findings`: view-only scan of already-saved rules.

## Related

- [`docs/runbooks/normalization-unified-policy.md`](runbooks/normalization-unified-policy.md): `ECM_NORMALIZATION_UNIFIED_POLICY` flag, rollback switch.
- [`docs/runbooks/normalization-canary-divergence.md`](runbooks/normalization-canary-divergence.md): nightly canary and SLO-5.
- [`docs/runbooks/duplicate-channels-unicode-suffix.md`](runbooks/duplicate-channels-unicode-suffix.md): triage path for operator-reported duplicates.
- [`docs/style_guide.md`](style_guide.md): Regex section for rule-pattern hygiene. <!-- pending bd-eio04.8 -->
- [`docs/sre/slos.md`](sre/slos.md#slo-5-normalization-correctness): SLO-5 Normalization Correctness.
- [`docs/api.md`](api.md#normalization): full Normalization endpoint list.
- [`docs/versioning.md`](versioning.md): how to verify whether a given normalization fix is in your running build.
- bd-eio04: epic under which the parity contract, unified policy, canary, linter, and this documentation were built.
