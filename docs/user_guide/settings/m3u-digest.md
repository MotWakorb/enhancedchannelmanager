# M3U Change Digest

M3U Change Digest, under **Notifications & Reports** in the Settings
navigation, is a scheduled report layered on top of the transport
(SMTP, Discord or a generic webhook) configured on the **Notification
Settings** page. This article covers the digest's own settings: frequency,
filters, and recipients. For setting up the SMTP server or the Discord or
webhook destination the digest sends through, see [Notifications & Alert
Methods](../notifications/index.md). Both are configured there and shared
with scheduled-task alerts.

## Common tasks

### Turn on the digest

1. Configure SMTP and/or an enabled Discord destination first, under
   **Settings → Notification Settings** ([full
   walkthrough](../notifications/index.md)). This page warns you inline if
   either is missing.
2. Go to **Settings → M3U Digest**.
3. Under **Digest Notifications**, check **Enable M3U digest emails**.
4. Under **Frequency**, choose how often to send (Immediate sends right
   after each M3U refresh) and, optionally, a minimum-changes threshold so
   a quiet week doesn't produce an empty email.
5. Under **Email Recipients**, add at least one address. This list is
   separate from the Email Alert Recipients used by scheduled-task alerts,
   because a digest audience is often different from an alerting audience.
6. Save.

**Result:** The digest is delivered on the configured schedule once
qualifying changes occur. Click **Send Test Digest** to verify delivery
immediately without waiting for the schedule.

### Report only the groups or streams you care about

Use this when you want the digest to cover only a handful of groups or
streams, rather than listing everything you don't want.

1. Go to **Settings → M3U Digest**.
2. Under **Include Patterns**, add regex patterns (case-insensitive):
   - **Group Include Patterns** for the groups to report, for example
     `^Sports` for every group whose name starts with Sports, or
     `^(News|Weather)$` for exactly those two groups.
   - **Stream Include Patterns** for stream names to report in any group,
     for example `ESPN` or `Premier League`.
3. Or, to pick groups from a list instead of typing patterns, select
   **Browse groups** next to **Group Include Patterns** (see
   [Pick groups from a list](#pick-groups-from-a-list)).
4. Save.

**Result:** Future digests report only changes that match an include
pattern:

- A change in a group that matches a **group** include pattern is reported
  in full: group added or removed, and every stream added to or removed
  from that group.
- A streams added or removed change in any other group is reported only if
  some of its stream names match a **stream** include pattern, and then
  only those streams are listed and counted.
- Everything else is left out, including group added and removed changes
  for groups that match no group include pattern.

**Exclude Patterns** still apply afterwards and always win, so you can
include `^Sports` and still exclude `PPV`. With both include lists empty,
every group and stream is in scope, as before. The minimum-changes
threshold counts the changes left after these patterns. The email, Discord
and webhook copies all report the same changes. The **M3U Changes** page
and the change history are not affected.

Patterns are checked when you save, with the same rules as exclude
patterns: at most 500 characters, the pattern must be valid, and each list
holds at most 100 patterns. Blank entries and exact duplicates are dropped
when you save. Each match has a short time limit; a pattern that runs out
of time counts as not matching, so it can only leave things out of the
digest, never add them. After its first timeout the pattern is skipped for
the rest of that run, ECM logs one warning, and the run's result says how
many patterns timed out.

Two limits apply to what the patterns see:

- ECM records at most 500 stream names per group for each change. A stream
  include or exclude pattern sees only those names, so on a very large
  change, streams past the first 500 are never matched. When only some of
  the recorded names match, the change is reported with the count of the
  names that matched, not the change's full count.
- One run loads at most the newest 5,000 changes, and the patterns are
  applied after that limit. If more changes than that happened since the
  last digest, older changes are left out even when they would match, and
  ECM logs a warning.

### Keep noisy groups or streams out of the digest

1. Go to **Settings → M3U Digest**.
2. Under **Exclude Patterns**, add regex patterns under **Group Exclude
   Patterns** or **Stream Exclude Patterns** (case-insensitive). For
   example, `ESPN\+` to exclude a noisy PPV-style group, or `PPV.*` to
   exclude individual pay-per-view stream names.
3. Save.

**Result:** Changes in matching groups or streams are omitted from future
digests. Change history is still logged for every account regardless of
this setting. Exclude patterns only scope what gets emailed or posted to
Discord or a webhook. They are applied after any include patterns, and an
exclusion always wins.

### Pick groups from a list

**Browse groups** sits next to the **Group Include Patterns** and **Group
Exclude Patterns** inputs.

1. Select **Browse groups**. A dialog lists the M3U groups ECM has recorded,
   with the account each belongs to.
2. Type in **Search groups** to narrow the list (ECM searches all recorded
   groups, not just the ones on screen). With more than one account, use
   **Account** to show one account's groups. Select **Load more** for the next
   page.
3. Tick a group to add it to the list you opened the dialog from. ECM adds an
   exact-match pattern, such as `^US: News \(HD\) \[\+1\]$` for the group
   `US: News (HD) [+1]`: the name is anchored to the whole group name and any
   special characters are escaped. Untick a group to remove its pattern.
4. Select **Done**. Save to keep the changes.

The pattern matches that group name in every account, ignoring case. It is
not tied to the account you picked it from, so ticking a group also ticks any
group with the same name in other accounts, and unticking a group also unticks
the same name under every other account, because they share one pattern. To
limit the digest to certain accounts, use **Account Filter** (see below).

Groups already matched by an exact pattern in that list show ticked, however
the pattern was escaped (`^SPORTS$` matches the group `Sports`). Unticking one
removes the pattern that covers it. If a page of groups cannot be loaded, the
dialog says so and offers **Retry**; the groups already loaded stay. A group
whose name would need a pattern longer than 500 characters cannot be added
from the picker; type a shorter pattern instead. Remove a pattern with its
**x** button, as for any other pattern. The list shows groups recorded when M3U
changes were detected; if it says "No recorded groups yet", run an M3U refresh
and try again once changes have been detected. You can still type any regex
pattern by hand.

### Scope the digest to specific M3U accounts

1. Go to **Settings → M3U Digest**.
2. Under **Account Filter**, choose which M3U accounts to include (default
   is all accounts).
3. Save.

**Result:** Only changes from the selected accounts appear in future
digests.

### Post the digest to Discord

1. Add a Discord destination first, under **Settings → Notification
   Settings → Alert Methods** ([how](../notifications/index.md#add-a-discord-destination)),
   and make sure it is enabled. M3U Digest has no webhook of its own. It is
   routed like an **Info** alert in the **M3U refreshes** category, so in
   the destination's **Edit** dialog tick **Info** under **Severities** and
   leave **M3U refreshes** on under **Alert categories**. A new destination
   starts with Info off. Until a Discord destination is enabled,
   **Send digest to Discord** is disabled and the page shows *"No Discord
   destination is enabled. Add one under Alert Methods in Notification
   Settings before enabling Discord notifications."*
2. Go to **Settings → M3U Digest**.
3. Under **Discord Notification**, check **Send digest to Discord**.
4. Save.

**Result:** The digest posts, on the same schedule as the email version (or
instead of it, if you haven't configured email recipients), to **every**
enabled Discord destination whose filters accept it:

- **Info** is ticked under its **Severities**, and
- its **M3U refreshes** category is on, and, if that category is limited to
  chosen accounts (**Only** or **All except**), the digest includes at least
  one account the filter lets through.

A **Send test** from this page names no account, so a destination whose M3U
refreshes category is limited to **Only** chosen accounts does not receive
the test. If no destination accepts the digest, nothing is posted and the
run reports that Discord delivery failed; the backend log line names the
Info severity and M3U refreshes category it looked for. When there are
several destinations, the run counts as delivered to Discord only when every
one that accepted it received all of it.

A destination moved over from the old shared webhook receives every
severity and every category, so after an upgrade the digest keeps arriving
where it did.

The digest is a scheduled report, not an alert, so that destination's
severity and category filters do not apply to it. Destinations on
`canary.discord.com` and `ptb.discord.com` work as well as `discord.com`.
Telegram is not supported by the digest.

**How a long digest is posted.** Discord limits a message to 2,000
characters, so a large digest is split across several messages, each
after the first headed **M3U Changes (continued)**. Group and stream
names from your provider are shown as plain text, never as formatting,
links or mentions. One digest posts at most **10** messages. If there is
more, the 10 are followed by one final message:

```text
**M3U Changes (truncated)**
_...digest truncated: 4 more messages not sent. See M3U Changes in ECM for the full digest._
```

The full change list is always on the **M3U Changes** page. The limit is
fixed in code, not a setting: it stops a provider with thousands of long
names from flooding the channel.

If Discord answers a post with "rate limited", ECM waits the time Discord
asks for (at least 1 second) and tries the same message again. Retrying
has three limits per digest: 3 retries of any one message, 3 posts in
total for each message in the digest, and 30 seconds of waiting. When one
is reached, ECM stops posting that digest, logs a warning naming the limit
(`Discord retry cap`, `Discord attempt cap` or `Discord rate-limit wait
budget`) with how many messages were sent, and reports the Discord
delivery as failed.

### Send the digest to a webhook

1. Add a **Generic webhook (JSON)** destination under **Settings →
   Notification Settings → Alert Methods**
   ([how](../notifications/generic-webhook.md#add-a-webhook-destination)).
   As for Discord, tick **Info** under its **Severities** and leave
   **M3U refreshes** on under **Alert categories**. Until a webhook
   destination is enabled, **Send digest to webhooks** is disabled and the
   page shows *"No webhook destination is enabled."*
2. Go to **Settings → M3U Digest**.
3. Under **Webhook Notification**, check **Send digest to webhooks**. It is
   off by default, including for digest settings saved before the option
   existed.
4. Save.

**Result:** each enabled webhook destination whose filters accept the
digest (the same rules as for Discord, above) receives one JSON document per
digest, with `"category": "m3u_digest"`. It carries a summary title and
message plus the change counts and the newest changes as structured data;
the fields are described in
[The M3U change digest](../notifications/generic-webhook.md#the-m3u-change-digest).
A failed delivery is not retried, and the run reports webhook delivery as
failed. As with Discord, the run counts as delivered to webhooks only when
every destination that accepted the digest received it. Destinations are
sent to at the same time, so a run waits at most about the longest
destination's timeout.

Things to know, for Discord and webhook destinations alike:

- A destination whose **M3U refreshes** category is limited to chosen
  accounts receives the **whole** digest when it accepts any one account in
  it, including the changes of accounts it does not accept.
- The next digest covers changes since the last one that reached at least
  one channel. If email succeeds and a webhook or Discord delivery fails,
  those changes are not sent to that destination again.
- **Send test** builds the digest from the changes recorded since the last
  digest. When there are real changes, the test sends a real digest of
  them, not a sample.

## Going deeper

- [Notifications & Alert Methods](../notifications/index.md): configuring SMTP, Discord, and Telegram; how scheduled-task alerts differ from this digest.
- [`docs/api.md`](https://github.com/MotWakorb/enhancedchannelmanager/blob/main/docs/api.md): API reference for the M3U digest settings endpoints.
