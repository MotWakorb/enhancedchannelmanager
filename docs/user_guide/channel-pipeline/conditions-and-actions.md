# Build Conditions and Actions

A Standard rule's Logic step has two lists: **Conditions** decide which
streams the rule applies to, and **Actions** decide what happens to a
matching stream. This page is the catalogue tour. See
[Rules overview](rules-overview.md) for how the Logic step fits into the
rest of the rule dialog.

## Common tasks

### Add a condition to target the right streams

1. In the rule dialog's **1 Logic** step, click **Add Condition**.
2. Pick a **field** from the first dropdown: what to compare. The full
   list:

   | Field | Compares against |
   |-|-|
   | Stream Name | The stream's display name |
   | Stream Group | The M3U group the stream belongs to |
   | Stream Group Is | Exact match on the M3U group (vs. Stream Group's substring-style operators) |
   | TVG-ID | The stream's `tvg-id` attribute |
   | M3U Account | Which M3U provider account the stream came from |
   | Logo | The stream's logo URL |
   | Quality | Parsed quality tag (e.g. HD, 4K) |
   | Codec | Parsed codec |
   | Audio Tracks | Parsed audio track info |
   | Channel | An existing channel (for rules that act on already-created channels) |
   | Channel Name | An existing channel's name |
   | Channel Group | An existing channel's group |
   | Normalized Match in Group | Whether the stream's normalized name matches an existing channel in a specific group |
   | Normalized Match (Any Group) | Same, but searching every group |
   | Channel Streams | The number of streams already attached to a channel |
   | Always | Unconditionally true: matches every stream |
   | Never | Unconditionally false: matches nothing (see the [`RULE_HAS_NO_HOPE_OF_MATCHING`](debugging-rules.md#rule_has_no_hope_of_matching) analyzer finding for the trap this creates) |

3. Pick an **operator**. For text fields (Stream Name, Stream Group, and
   similar) the choices are **Contains**, **Does Not Contain**, **Begins
   With**, **Ends With**, **Matches (Regex)**, **Does Not Match (Regex)**.
   If you reach for regex, read
   [Debugging rules](debugging-rules.md#the-eight-finding-codes) first.
   Two of the eight analyzer finding codes exist specifically because
   **Contains** and **Matches (Regex)** are easy to confuse.
4. Enter the **value** to compare against, and toggle **Case sensitive** if
   the comparison should not ignore case (off by default).
5. Click **Add Condition** again for a second condition. Multiple
   conditions in one row are ANDed together; use **Add Condition** to start
   a new OR branch (the same AND-binds-tighter-than-OR structure documented
   in
   [Debugging rules: `ANDOR_DROPS_GUARD`](debugging-rules.md#andor_drops_guard)
   applies here, so repeat any guard condition in every branch).

**Result:** the **What this rule will do** panel updates to describe the
condition in plain English, e.g. *"When a stream matches 1 condition..."*
This confirms the rule engine parsed what you meant before you add an action.

### Match an assigned channel's group

Choose **Channel Group** / **Is**, then search for and select the group by
name. The choices show channel counts and include groups with existing channels.
ECM saves the selected group's integer ID, so you do not need to look it up or
type it manually. API rules use, for example,
`{"type": "channel_in_group", "value": 42}` (not `"42"` or a group name).

This condition checks the group of the channel the stream is already assigned
to. An unassigned stream does not match, even if its provider group has the same
name. Use **Stream Group Is** to match the provider's M3U group instead, or
**Normalized Match in Group** to compare names against channels in a group.

### Add an action to do something with a match

1. Click **Add Action**, then pick an **Action type** from the dropdown.
   The catalogue, in the order the picker groups them:

   | Action | What it does |
   |-|-|
   | Create Channel | Create a new channel for the stream |
   | Create Group | Create a new channel group |
   | Merge Streams | Merge the stream into an existing channel |
   | Assign Logo | Assign a logo to the channel. **Rollback** of a run with no pre-run snapshot puts the old logo back, even over a later change; the confirmation lists any later change it would replace (see [Undo a pipeline run](../troubleshooting/recovery-patterns.md#rollback-puts-channel-fields-back-even-over-later-edits)). The same holds for Assign TVG-ID, Assign EPG and Assign Profile |
   | Assign TVG-ID | Set the TVG-ID for the channel |
   | Assign EPG | Assign an EPG source: you pick the source, and ECM picks that source's best-matching entry for each channel (a saved rule stores the source's own id, not an id from an EPG match result). In a direct run, when the source is an ECM dummy EPG feed and it has no entry yet for a channel this run created, the assignment is deferred and retried once after the run regenerates and refreshes the feed; a retry that still finds no entry is recorded as a failed action for the rule. A planned run (prepare/commit) cannot regenerate the feed before committing, so there the assignment fails with a reason that says so instead of being deferred. A successful retry assigns the guide data and changes the channel's TVG-ID only when *set TVG-ID* is enabled on the action. The source picker (here and in Assign Logo *From EPG source*) says *No EPG sources configured* only when Dispatcharr has none. A source with no guide data yet is listed with the reason (*downloading*, *not downloaded yet*, *last download failed* or *disabled*), because nothing matches it until its guide arrives. If the list cannot be loaded, the editor says so, with the reason and a **Retry** button |
   | Assign Profile | Assign a stream profile |
   | Set Channel Profile | Enable the selected channel profile(s) and remove the channel from all others (exclusive membership) |
   | Set Channel Number | Set the channel number. Only **Rollback** of a run with no pre-run snapshot can put the old number back; **Undo this run** (the snapshot restore most runs use) never changes channel numbers. Rollback puts the old number back like the other channel fields, even if somebody changed it after the run; the confirmation lists any later number it would replace and any channel that already uses the number it restores (see [Undo a pipeline run](../troubleshooting/recovery-patterns.md#rollback-puts-channel-fields-back-even-over-later-edits)) |
   | Set Radio Flag | Mark the channel as radio (audio only), or as not radio. Needs Dispatcharr 0.32 or later; on an older one the action fails and says why. On a channel you created, **Rollback** and **Undo this run** put the old flag back. On a channel Dispatcharr auto-created from an M3U group, ECM writes the flag to the channel *override* so the next M3U refresh keeps it, and neither Rollback nor Undo puts that back: the run says so in its warnings, and you change it back in **Edit Channel**. See [Radio Channels and Streams](../channels-streams/radio.md) |
   | Set Variable | Define a reusable variable from stream data |
   | Remove From Channel | Remove this stream from its current channel |
   | Set Stream Priority | Move the stream to lowest or highest priority within its channel |
   | Probe Streams | Queue streams for probing after the pipeline run completes |
   | Sort Group | Alphabetically sort and renumber a group's channels, once per group after processing; see [Channel Sort vs. Channel Numbering](sort-vs-numbering.md#sort-group-the-action-built-for-this) |
   | Skip | Skip this stream: do not process it further |
   | Stop Processing | Stop processing further rules for this stream |
   | Log Match | Log when a stream matches, without changing anything |

2. Fill in the fields that appear for the action you picked. **Create
   Channel**, the most common first action, needs:

   ![Create Channel action fields: Name Template with a template-variable helper icon, and the start of Target Group](../../images/user_guide/channel-pipeline/2-create-channel-action-fields.png)

   - **Name Template**: required. Use `{stream_name}` to keep the
     stream's own name, or build a template with the `<>` variable-picker
     button next to the field.
   - **Target Group**: required (or add a **Create Group** action earlier
     in the same rule to create one on the fly). Saving without one shows
     *"Create Channel requires a target group (or a prior Create Group
     action)"* inline.
   - **If already exists**: what to do when a channel with that name
     already exists, choose **Skip**, **Merge**, or **Merge only**.
   - **TVG-ID for new channels**: **Inherit from stream** by default, which
     copies the matched stream's TVG-ID onto the new channel. Choose **Leave
     empty** when the rule pairs its channels with a dummy EPG or an
     **Assign EPG** action. This action then creates channels without
     copying the stream's TVG-ID and skips its own TVG-ID back-fill when
     **If already exists** is **Update**. Existing IDs and EPG assignments
     are unchanged, and other actions (an inheriting Create Channel, or
     **Assign EPG** with *set TVG-ID*) can still assign an ID. This prevents
     exact matching through the inherited provider ID; Dispatcharr may still
     match the channel to a guide entry by name. Outside the web UI (the API and MCP
     tools), inheriting is what happens when the setting is left out or
     empty; only an explicit "none" suppresses it.
   - **Skip events outside the date window**: on by default. Event
     listings often carry the event's date in the stream name, for example
     *"Cycling: Example Tour @ Aug 26 14:45 PM"* or *"... | Sun Jun 6 2027
     12:56AM ET"*. When a name carries a date, no channel is created if that
     date is more than one day before today (an event dated yesterday still
     counts, because an overnight event may still be live), or further ahead
     than **Event look-ahead (days)**, 90 by default. Names without a date
     are unaffected. Details:
     - "Today" is the calendar date in the timezone set under **Settings**,
       the same clock the rule's active date window uses.
     - A date without a year ("Aug 26") takes the year that puts it nearest
       to today. A month with a year ("June 2027") covers the whole month. A
       year on its own ("2027 Example Classic") is not treated as a date.
     - A numeric date such as `12/08 14:00` can mean 12 August or
       8 December. The stream is skipped only when both readings are outside
       the window. A numeric date counts only when a year or a time follows
       it, so "24/7" is never read as a date.
     - The dry run lists each skipped stream, still under this rule, with
       the reason, for example *"Skipped: event date 2026-08-26 (read from
       "Aug 26") is in the past (today is 2026-12-14); no channel created"*.
       A real run skips exactly the same streams.
     - A channel this rule created earlier for an event that is now outside
       the window is no longer matched by the rule, so the rule's orphan
       setting applies to it (by default the channel is deleted).
     - Untick the box to create channels whatever date a name carries. Over
       the API and MCP tools the settings are `event_date_window` (true or
       false) and `event_lookahead_minutes` (the look-ahead in minutes,
       default 129600, which is 90 days).
   - **Event schedule** (under the date window): three optional settings
     that place the channel around the event itself rather than around its
     day. Leave **Show before** and **Remove after** empty and the rule works
     exactly as the date window above describes.
     - **Show before the start (minutes)**: the channel appears this long
       before the event starts. Before that there is no channel at all, and
       the dry run says when it will appear, for example *"Not yet: event
       starts 2027-01-01 20:00 CST (read from "Jan 1 2027"); its channel
       appears at 2027-01-01 17:00 CST (3 hour(s) before the start)"*. When
       set, it replaces **Event look-ahead (days)**, which is greyed out.
     - **Assumed event length (minutes)**: 180 by default, as for the dummy
       EPG. Listings give a start time but never an end, so the end is the
       start plus this length. It does not apply to a name with a date but
       no time (see below).
     - **Remove after the end (minutes)**: this long after the assumed end,
       the next run removes the channel. Removal follows the rule's **Orphan
       Cleanup** setting (delete, delete and clean up groups, or move to
       Uncategorized), and the run log and dry run say why, for example
       *"Deleted orphaned channel 'Cycling: Example Stage': event ended
       (assumed end 2027-01-01 11:00 CST, removal time 2027-01-01 11:30
       CST)"*. With Orphan Cleanup set to **None** nothing is removed: the
       editor and the dry run warn about that, and the run log says which
       channels were kept.
     - The start time is the time written right after the date in the
       stream name, in 12- or 24-hour form (`20:00`, `8:15 PM`, `8pm`).
       ET, CT, MT and PT (with their standard and daylight forms) and
       UTC/GMT after the time are honoured; any other time is read in the
       Settings timezone.
     - A name with a date but no time is treated as an all-day event. Its
       channel appears at midnight (in the Settings timezone) minus **Show
       before**, and its end is the end of that day, the next midnight,
       whatever the assumed length. So *"Cycling | Jan 1 2027"* with
       **Remove after** 30 keeps its channel all of 1 January and is
       removed by the first run after 00:30 on 2 January; the run log says
       *"event ended (end of day 2027-01-02 00:00 CST, ...)"*. On a
       daylight-saving change day the end is still the real next midnight.
     - If an event moves later (the date or time in the name changes to
       outside the show-before window), its channel is removed, with the
       reason "event moved later", and created again when the new window
       opens.
     - Creates and removals that the schedule causes are recorded in the
       journal (category Auto-Creation, with the reason and the event times).
     - ECM does not run the rule at each event's time. A channel appears or
       leaves only when the rule runs, so give the rule its own schedule
       (**Settings > Scheduled Tasks > Auto-Create Channels**, with this rule
       selected) that runs at least as often as the smallest offset you set.
       The editor and the dry run remind you.
     - Event Sync rules (and the channels they promote) do not use the
       schedule.
     - Over the API and MCP tools the settings are
       `event_show_before_minutes`, `event_duration_minutes` and
       `event_remove_after_minutes` (minutes; omitted or `null` means unset).
   - **Channel Numbering**: **Auto (sequential from 1)** by default, or a
     fixed starting number. This is the setting behind the "Auto gotcha" in
     [Channel Sort vs. Channel Numbering](sort-vs-numbering.md#the-auto-gotcha).
     Read that page before relying on Channel Sort to renumber channels.

**Result:** with a condition and an action both filled in, the summary
panel names the concrete effect (e.g. *"When a stream matches 1 condition,
create a channel."*), and the dialog's **Save** button stops showing "Add a
condition and an action to save it."

## Worked example

![A Stream Group "Contains ESPN" condition paired with a Create Channel action, with the live summary panel confirming "When a stream matches 1 condition, create a channel."](../../images/user_guide/channel-pipeline/1-condition-and-action-configured.png)

Condition: **Stream Group** → **Contains** → `ESPN`. Action: **Create
Channel** → Name Template `{stream_name}` → a target group. This is the
minimum viable rule: any stream whose M3U group name contains "ESPN"
becomes its own channel, named after the stream.

## Going deeper

- [Rules overview](rules-overview.md): where Logic fits in the rule
  dialog, and the Targeting / Output & Run tabs.
- [Debugging rules](debugging-rules.md): the rule analyzer's eight finding
  codes, most of which are condition/regex mistakes.
- [Fuzzy matching for Local/OTA channels](fuzzy-locals-matching.md): a
  scored-matching mode for Merge Streams, layered on top of the operators
  above.
- [Channel Sort vs. Channel Numbering](sort-vs-numbering.md): the
  Sort Group action and the Create Channel numbering interaction, in full.
- [`docs/api.md`](https://github.com/MotWakorb/enhancedchannelmanager/blob/main/docs/api.md): the `/channel-pipeline` router, including
  the JSON shape a condition/action serializes to.
