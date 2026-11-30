# Finding & fixing mis-linked channels

## The problem this catches

Every channel can be linked to exactly one EPG row (its `epg_data_id`). When two
channels are linked to the **same** EPG row, they show identical listings, even
though they are different feeds.

The classic case: a **West** feed (e.g. *USA Network West*) gets linked to its
**East** counterpart's EPG row. The guide then shows the East schedule three
hours early. Nothing looks broken (the channel *has* a guide), so the mis-link
is easy to miss until a viewer notices the times are wrong.

This is a **linkage** problem, not a normalization problem: the channel names
and streams are fine; only the EPG pointer is wrong.

## Run the audit

The audit is **read-only**. It inspects your channels and reports; it never
changes anything.

The audit runs inside the [Bulk EPG Assignment](channel-to-epg-matching.md)
dialog, every time you match:

1. In **Channel Manager** (Edit Mode), select the channels to check, then
   click **Assign EPG** and **Match N Channels**.
2. If two or more of the selected channels are linked to the same EPG row,
   the review step shows a warning above the results, headed
   **N channels share one EPG entry** (or **N channels share M EPG
   entries** when there is more than one shared row).

The check compares the selected channels with each other only. A West
channel selected on its own is never flagged, even when its East
counterpart, which you did not select, points at the same row. Select both
channels of a suspected pair, a whole group, or every channel for a full
sweep.

> **Correction (2026-07-31, resolved 2026-11-29):** an earlier version of
> this page said the match preview "now includes a shared EPG links summary"
> while the dialog did not yet display one. The warning described here is
> that summary, and it now ships.

Each line of the warning tells you:

- the shared **EPG row** by name and `tvg_id` (or `EPG entry #<id>` when
  the row is not in the sources you matched against), and
- **which channels** are linked to it.

Channels with **no** EPG link are *not* reported. They are unlinked, not
mis-linked. Only genuine sharing (two or more channels on one EPG row) surfaces.
No warning means none of the selected channels share a row.

**Example warning**

```
2 channels share one EPG entry
  • USA Network East (USANetwork.us): USA Network, USA Network West
```

Here `USA Network West` is wrongly pointed at the East EPG row.

**Scripts and the assistant.** The same audit over every channel, with no
selection step, is available as `GET /api/epg/audit-duplicates` and as the
assistant's `audit_epg_duplicates` tool.

## Fix a flagged channel

For each channel that is on the **wrong** EPG row:

1. Find the correct EPG entry for that feed. For a West feed, look for a
   Pacific guide entry (e.g. `USANetwork(Pacific)(USAP).us`). The same
   review step that shows the warning lists each channel's candidates.
2. **Re-link** the channel to the correct entry: in that review step (pick
   the entry for the channel in the matched, review or unmatched list, then
   click **Assign N Channels**), via the channel's own EPG picker, or with
   the assistant's `link_channel_epg` tool (supply the channel and the
   chosen `tvg_id` or `epg_data_id`).
3. In Edit Mode, **Assign N Channels** and the EPG picker only stage the
   change. Click **Done → Apply All** to commit it; until then the warning
   still shows. (`link_channel_epg` writes straight away.)
4. Select the same channels again and match to confirm the warning is gone.

> **Tip:** The matcher is now [timezone/region-aware](channel-to-epg-matching.md#timezone-and-region-awareness).
> Re-matching a West channel today should rank its Pacific entry correctly in
> most cases, so re-matching (instead of manually re-linking) is often enough to
> clear a flagged group. If a regional entry still doesn't rank well after
> re-matching, that's a matcher-scoring gap worth reporting. Either way, the
> audit's job is to *find* mis-links; re-linking (or re-matching) is the fix.
