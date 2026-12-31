# M3U Manager

M3U Manager is where you add, refresh, and configure every provider playlist
ECM pulls streams from. It also owns the account-level settings that shape
what those streams look like before they ever reach Channel Manager or
Channel Pipeline: filters, priority, linked accounts, and stream profiles.

## Common tasks

### Add an M3U account

1. Under **Operations**, open **M3U Manager**.
2. Click **Add M3U Account**.
3. Enter an **Account Name** and choose an **Account Type**:

   | Type | Fields |
   |-|-|
   | **Standard M3U** | **M3U URL** (or **Upload M3U File**, or a **Server File Path** on the ECM host) |
   | **XtreamCodes** | **Server URL**, **Username**, **Password** |
   | **HD Homerun** | **HD Homerun IP Address** (ECM builds the `http://<ip>/lineup.m3u` URL for you) |

4. Optionally set:
   - **Server Group**: a label for organizing *this account* in the M3U
     Manager list. This is not the same thing as a stream group (see the
     callout below).
   - **Max Streams**: concurrent connection limit (`0` = unlimited).
   - **Refresh (hours)**: how often ECM automatically re-pulls this
     account's playlist (`0` = manual refresh only). See [Refresh an
     account's playlist](#refresh-an-accounts-playlist).
   - **Stale Days** (default 7): how many days an unseen stream can go
     missing from the provider's playlist before ECM treats it as stale.
   - **Enable VOD** and the three **Auto-enable new groups** toggles
     (Live/VOD/Series): Live is on by default; VOD, Series, and VOD import
     itself are off by default. See [Choose which stream groups
     sync](manage-stream-groups.md#prune-a-newly-added-account-before-you-rely-on-it)
     before relying on the defaults for a provider with hundreds of groups.
5. Click **Create Account**.

**Result:** The account appears in the M3U Accounts list and starts
downloading and parsing its playlist immediately. You don't need a
separate first refresh. Watch the **Status** column.

> **Server Group vs. stream group:** these are two unrelated concepts that
> happen to share the word "group." A **Server Group** (the field above)
> tags the *account itself*, purely to organize a long M3U Manager list.
> Create one from the account list's **M3U setup actions** menu → **Server
> Groups**. A **stream group** (Sports, News, …) is a category *inside* a
> provider's playlist, managed per-account in **Manage Groups**. See
> [Choose which stream groups sync](manage-stream-groups.md).

### Understand account status

| Status | Meaning |
|-|-|
| **Ready** | Playlist loaded successfully |
| **Error** | Connection or parsing failed: check the account's URL/credentials |
| **Downloading** | Fetching the playlist |
| **Processing** | Parsing M3U content |
| **Disabled** | Account turned off (the row's toggle) |

Dispatcharr's own internal **custom** account is hidden from this list on purpose, so you may see one fewer account here than Dispatcharr itself reports. ECM hides it from every other account list and picker too: the Streams pane provider filter, the Channel Pipeline **Provider** condition, the M3U Changes **Filter by Account** menu, the M3U Digest account filter, and the probe capacity guidance in Settings. Two consequences follow. Any real account you name "Custom" (in any capitalisation) is hidden the same way, and manually added streams in that bucket cannot be targeted by provider from those pickers.

### Refresh an account's playlist

1. To refresh one account now, click **Refresh account** on its row.
2. To refresh every account at once, click **Refresh All** in the toolbar.

**Result:** ECM re-downloads and re-parses the playlist and reports how many
streams were created, updated, marked stale, or removed.

After **Refresh All**, the button reads **Refreshing...** until every
account has finished. Then one notification says how it went, for example
"Refreshed all 3 M3U accounts." or "Refreshed 2 of 3 M3U accounts. Failed:
Provider B." If an account is still refreshing after 5 minutes, the
notification names it as still refreshing instead. The notification only
appears if M3U Manager is still open when the refresh finishes.

For a recurring refresh you don't have to remember to trigger yourself,
either raise the account's own **Refresh (hours)** field (above, this
account only), or add a schedule for the instance-wide **M3U Refresh** task
under [Settings → Scheduled Tasks](../settings/scheduled-tasks.md), which
refreshes independently of each account's own **Refresh (hours)** setting.

### Set a provider's priority for Smart Sort

1. In the **Priority** column on the account's row, enter a value from
   1–100 (higher = preferred).
2. Click **Save Priorities** (enabled once you've changed at least one
   value).

**Result:** ECM stores the priority, but it has **no effect on stream
ordering by itself**. It only feeds the **M3U Priority** criterion in
Smart Sort, which is off by default. Under [Settings → Channel Defaults →
Choose how Smart Sort ranks streams](../settings/channel-defaults.md#choose-how-smart-sort-ranks-streams),
either enable **M3U Priority** in Priority mode or add an M3U Priority rule in
Points mode for this value to change how ECM orders streams within a channel.

### Filter out streams before they're imported

1. Click **Manage Filters** on the account's row.
2. Click **Add Filter**.
3. Choose a **Filter Type** (Group, Name, or URL) and an **Action**
   (Include matches or Exclude matches).
4. Enter a **Regex Pattern**. For example, `Adult.*` matches anything
   starting with "Adult" and `^PPV` matches strings starting with "PPV".
5. Click **Create Filter**. Drag filters to reorder. They run top to
   bottom.

**Result:** Only streams that pass every filter are imported into ECM at
all. This happens at M3U import time, before any group or Auto-Sync
setting ever sees the stream. Compare this with [Auto-Sync's Channel Name
Filter](manage-stream-groups.md#understand-two-regex-fields-that-look-alike),
which narrows an already-imported group further, at sync time.

### Link accounts from the same provider

Use this when one provider gives you multiple accounts (for example, a
primary and a backup) whose group selections should always match.

1. From the toolbar, click **M3U setup actions** → **Manage Links**.
2. Click **Create Link Group**.
3. Select 2 or more accounts to link, then click **Create Group**.

**Result:** Changing group settings on any one linked account applies the
same change to every account in its link group. You configure groups once
instead of separately per account.

### Assign a stream failover profile to an account

Use this for a provider whose XtreamCodes account has multiple backend
profiles (separate logins or endpoints Dispatcharr load-balances across).
Don't confuse this with the top-level **Stream Profiles** catalog (ffmpeg,
Proxy, Redirect, streamlink, VLC), which is about *playback/transcoding*,
not *provider failover*.

1. Click **Manage Account Profiles** on the account's row.
2. Review the configured profiles: each shows its stream count, whether it
   has a URL-matching pattern configured, and whether it's Active.
3. Click **Add Profile**, or edit/delete an existing one.

**Result:** ECM distributes probe connections and stream lookups across the
account's active profiles, rewriting stream URLs per profile's pattern so
probes go through the correct endpoint.

### Choose which fields identify a stream (advanced)

Dispatcharr decides whether a playlist entry is the same stream as one it already
has by comparing a few fields. By default every account uses Dispatcharr's global
setting; an account can choose its own (Dispatcharr 0.33 or later).

1. Open the account with **Edit**, and scroll to **Advanced**.
2. Under **Fields that identify a stream**, keep **Use Dispatcharr's global
   default** (the dialog shows its current value), or pick **Choose fields for
   this account** and tick one or more of Name, URL, TVG ID, M3U account and
   Group.
3. Click **Save Changes**. If the fields changed, the dialog says what Dispatcharr
   will do. Click **Rehash streams and save** to go ahead, or **Back**.

**Result:** Dispatcharr recomputes the identity of every stream of this account at
once; other accounts are not touched. Streams keep their IDs and their channels,
unless two of them become identical under the new fields. Dispatcharr then merges
them: it deletes one and moves its channels to the one it keeps, so a channel that
had both keeps one. Changing back later does not undo a merge: the deleted entry
comes back on the next refresh as a new stream that is in no channel.

This does not clean up duplicates you already have, and it does not merge streams
across accounts. Tick **M3U account** to keep this account's streams apart from
identical entries in other accounts. The change is recorded in the Journal with
the old and new fields. While Dispatcharr refreshes the account, the change is
refused and nothing is changed. On an older Dispatcharr the control is shown
disabled with the reason. A backup restore puts each account's fields back before
the account first refreshes.

### Delete an account

1. Click **Delete account** on the account's row.
2. Read the confirmation before you click **Delete M3U account**. It says:
   - how many channels Dispatcharr auto-created from this account, with a few
     of their names. Deleting the account deletes those channels too. The
     number counts only auto-created channels: channels you created yourself
     are kept, though they lose this account's streams;
   - that ECM also deletes the account's channel groups that no other M3U
     account uses.

If ECM cannot get the count, the dialog says how many is **unknown** and why,
never 0, and you can still delete. Counting needs Dispatcharr 0.35 or later;
on an older Dispatcharr the dialog says so.

**Result:** the account, its streams, the channels Dispatcharr auto-created
from it and its unshared channel groups are gone. Over MCP, `delete_m3u_account`
gives the same preview but cannot delete; delete the account here.

## Going deeper

- [Choose which stream groups sync](manage-stream-groups.md): the full
  Manage Groups and Auto-Sync Settings reference, including why a Channel
  Pipeline rule can "match nothing" on an unpruned account.
- [Set Up Your First Channels](../getting-started/your-first-channels.md):
  the fastest path from a new account to a working channel.
- [M3U Changes](../m3u-changes/index.md): a read-only log of what a
  provider added or removed since ECM's last refresh.
- [Settings → Scheduled Tasks](../settings/scheduled-tasks.md): the
  instance-wide M3U Refresh task, plus every other recurring job.
- [Settings → Channel Defaults](../settings/channel-defaults.md): Smart
  Sort criteria, including M3U Priority.
- [Settings → M3U Change Digest](../settings/m3u-digest.md): email/Discord
  notifications for M3U changes, instead of checking M3U Changes manually.
- [`docs/api.md`](https://github.com/MotWakorb/enhancedchannelmanager/blob/main/docs/api.md): HTTP endpoints behind every action on
  this page.
