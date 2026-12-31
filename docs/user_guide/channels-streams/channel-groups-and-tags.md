# Channel Groups and Tags

These two names sound related and are not, so start here:

- A **channel group** is a folder for channels. It lives in Dispatcharr, and it is what the Channels panel groups its rows under.
- A **tag** is a word in a vocabulary that [normalization](../normalization/index.md) rules and [Channel Pipeline](../channel-pipeline/index.md) conditions match against, for example `HD`, `4K`, `NFL`, `Ontario`. Tags are a matching vocabulary, not labels. They are never attached to a channel, and they never leave ECM.

Most of this article is about channel groups. The last section says what tags are and where to find them.

## Channel groups

### Read the group structure in the Channels panel

Each group header carries, left to right: the group name, an **Auto-Sync** badge if it applies, a **Kept on M3U refresh** badge if it applies (see below), the channel count, a green count of channels with working streams, a red count of channels with failed streams, and the group's channel number range (for example `#9900–9901`).

**Result:** The Channels panel lists groups in the order saved in Dispatcharr (see **Reorder groups** below), which is also the order IPTV apps list their categories in. Groups with no saved position follow, ordered by the *lowest channel number* in each group, not alphabetically: a group whose channels start at 1 sits above one whose channels start at 9900, regardless of names. Until you move a group, no group has a saved position, so the panel orders them all by lowest channel number. The group filter dropdown at the top of the panel is the exception: it lists every group in alphabetical order, including empty ones.

### Choose which groups you see

Two independent controls decide what the Channels panel shows.

1. The **N groups selected** dropdown picks specific groups by name. It has **Select All**, **Clear All**, and a **Search groups...** box for finding one in a long list.
2. The **Channel List Filters** button (the sliders icon beside it) filters by group *kind* and by channel condition.

![The Channel List Filters panel showing the group-kind toggles, the Missing Data section, the Stream Status section, and the Clean up empty groups link](../../images/user_guide/channels-streams/1-channel-list-filters.png)

The three group-kind toggles are the ones worth understanding, because ECM classifies every group automatically and you cannot change the classification by hand:

| Filter | What it matches |
|-|-|
| **Show Provider Groups** | Groups that appear in an M3U account's group settings, in other words groups your provider's playlist supplies. |
| **Show Auto Channel Groups** | Groups with auto channel sync switched on in M3U Manager, plus any group they are configured to redirect channels into. These are the groups that carry the **Auto-Sync** badge. |
| **Show Manual Groups** | Everything else: groups you created yourself. |

The classifications are exclusive, so a group counted as Auto Channel is not also counted as Provider. The remaining toggles (**Show Empty Groups**, **Show Newly Created Groups**) and the **Missing Data** and **Stream Status** sections filter on channel condition rather than group kind, which is how you answer questions like "which of my channels still have no logo."

**Result:** Turning a filter off hides matching groups from the panel. It changes nothing about the groups themselves, and nothing is sent to Dispatcharr.

> A group you have explicitly ticked in the group dropdown stays visible even with **Show Empty Groups** off. That is deliberate: an explicit pick is a request to see the group so you can drop channels into it.

### Create, rename or delete a group

**Create**, **Rename** and **Delete** are all staged.

1. With Edit Mode on, either click **Create new channel group** (the folder icon in the toolbar above the Channels panel) and enter a name, or open an existing group's **Group actions** menu (the ⋮ at the right of the group header) and choose **Rename Group** or **Delete Group**.
2. **Delete Group** offers **Also delete the N channels**. Leave that unticked and the channels survive: the dialog says they move to *"Default Group"*, and that is where they land.

**Result:** All three show up in the pending-change count and the Exit Edit Mode ledger, and are only sent to Dispatcharr on **Apply All**. Each is undoable and discardable like any other staged change, **Create** included: **Cancel** and **Discard** now take a newly created group back with them. A batch containing nothing but staged group creations still commits and exits Edit Mode correctly, rather than reading as a no-op and leaving the session open. **Delete Group** only appears on manual groups, so you cannot accidentally delete a group your provider is still populating.

The **Group actions** menu also holds **Probe Group**, **Sort Streams** and **Sort & Renumber** for the group's channels.

### Keep a group on M3U refresh

Dispatcharr 0.33 and later can keep a group on every M3U refresh, even when the group is empty or your provider stops sending it. ECM shows that with a **Kept on M3U refresh** badge on the group header. Dispatcharr calls such a group *custom*, and marks one for you whenever a channel is saved into it, so most of your groups carry the badge. It is not the same thing as the **Show Manual Groups** filter above, which is about whether an M3U provider supplies the group.

1. With Edit Mode on, open the group's **Group actions** menu (the ⋮).
2. Choose **Keep on M3U refresh** to add the mark, or **Release (stop keeping on M3U refresh)** to remove it.

**Result:** The change is written to Dispatcharr when you choose it; it is not staged, and **Discard** does not undo it. Both are recorded in the Journal. Only an **empty** group can be released. On a group that still has channels, **Release** is disabled and the menu says why, naming its channels (the first ten, then how many more). If Dispatcharr refuses a release anyway, for example because of channels ECM cannot see, the error names the channels ECM found. On a Dispatcharr older than 0.33 both items are disabled and say which version is needed.

A released group that no provider sends any more can be removed by the next M3U refresh.

### Move channels into a different group

1. With Edit Mode on, tick the channels you want, then open **More → Move to group** in the selection toolbar at the bottom of the panel.
2. Pick a target from the filterable list, or **Uncategorized**, or **New group…**.

![The selection toolbar's More menu with the Move to group submenu open, filtered to "ZZ Demo", listing Uncategorized, two matching groups, and New group](../../images/user_guide/channels-streams/2-move-to-group.png)

3. A **Move N Channels to Group** dialog opens. Choose what happens to the channel numbers: **Keep current numbers**, **Assign sequential numbers** (which suggests the next free number after the target group's highest), or **Custom starting number**.
4. If the numbers you are moving in would collide with numbers already in the target group, the dialog warns *"Channel numbers will shift"* before you commit and names the existing channels that move to make room. If the move leaves gaps behind, it offers **Close gaps in source group**.
5. Click **Move N Channels**.

**Result:** The move, any shifting of existing channels, and any source-group renumbering are all staged as separate batches, so you can undo them and they only reach Dispatcharr on **Apply All**. Moving into a group flagged **Auto-Sync** raises a warning first, because the next provider sync may undo hand-placed channels there.

**Move a single channel by drag.** With Edit Mode on, dragging one channel row onto a different group's header opens the same dialog, titled **Move Channel to Group**, seeded with just that one channel; steps 3-5 above apply unchanged. The dialog picks its default numbering choice from what the destination group already holds: if the destination has no numbered channels yet, only **Keep current numbers** and **Custom starting number** are offered, since there is nothing to suggest a sequential number from.

### Reorder groups

Dispatcharr 0.35 and later saves an order for channel groups. It is the order IPTV apps (anything using the Xtream Codes API) list their live categories in, and the order the Channels panel lists groups in.

1. With Edit Mode on, drag a group by its header's drag handle to a new position. Without a mouse, open the group's **Group actions** menu (the ⋮) and choose **Move Group Up** or **Move Group Down**.
2. A drag then opens a **Reorder Group** dialog for that group's channel numbers: **Keep current numbers**, **Renumber sequentially** or **Custom starting number**. It is optional; **Skip Renumbering** closes it.

**Result:** The new position is saved to Dispatcharr when you drop the group or choose the menu item. It is not staged: **Discard**, **Cancel** and **Skip Renumbering** do not move it back, and a reload keeps it. Every other group, including hidden and empty ones, keeps its place. If the save fails, the panel puts the previous order back and says why. A renumber chosen in the dialog is a staged change like any other. When **Auto-rename channel when number changes** is on (**Settings → Channel Defaults**), renumbering here also rewrites a number carried in a channel's name, exactly as every other renumber does, and the Apply dialog lists those renames. Each save is recorded in the Journal.

To clear the saved order, choose **Reset Group Order…** in any group's menu, then **Reset Order of All Groups**. Every group loses its saved position and they follow their lowest channel number again, in ECM and in IPTV apps.

A backup carries the group order, and restoring it puts that order back, after any groups the destination has that the backup does not. A backup with no saved order leaves the destination's order as it is.

On a Dispatcharr older than 0.35 the order cannot be saved: the menu items are disabled and say why, and a drag moves the group on screen only, for this page; the **Reorder Group** dialog says so, and a reload puts the order back. There, renumbering is what makes an ordering last.

## Tags

Tags are at **Settings → Tags**, described in the UI as *"Manage tag vocabularies used by normalization rules for pattern matching."* They ship as nine built-in groups: Abbreviation, Country, League, Network, Provider, Quality, Small Word, State/Province and Timezone Tags.

![Settings → Tags listing the nine built-in tag groups with a Built-in badge and a tag count on each](../../images/user_guide/channels-streams/3-tag-groups.png)

Expand a group to see its description, an *"N of M tags enabled"* count, and the tags themselves as chips. Click a chip to enable or disable that tag, and type into **Add new tag...** to extend the vocabulary. Built-in tags have no delete button, only the enable/disable click; tags you added yourself can be deleted. **Export** downloads the whole vocabulary as `tags.yaml` and **Import** takes that YAML back, which is how you move a tuned vocabulary between instances.

**Result:** Changing a tag changes what your normalization rules and Channel Pipeline conditions match. Nothing about your channels or groups changes until a rule that uses the vocabulary actually runs. Nothing here is ever visible to Dispatcharr or your media server.

## Going deeper

- [Normalization](../normalization/index.md): the rules that consume tag vocabularies, and how to author one.
- [Channel Pipeline](../channel-pipeline/index.md): rule conditions that match against a tag group.
- [M3U Manager](../m3u-manager/manage-stream-groups.md): where auto channel sync is turned on, which is what makes a group an Auto Channel Group.
- [Bulk Channel Operations](bulk-edit.md): the rest of the selection toolbar, and which of its actions are staged.
