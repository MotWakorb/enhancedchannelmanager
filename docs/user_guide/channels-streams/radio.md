# Radio Channels and Streams

Dispatcharr 0.32 and later can mark a channel or a stream as **radio** (audio only). Dispatcharr then writes `radio="true"` for the channel in its M3U output, and lists it as a radio stream in its Xtream Codes API, so players that understand the hint treat it as audio. ECM shows the flag and lets you change it. On an older Dispatcharr the controls are disabled, and they say why.

## What you see

A radio channel or stream carries a **Radio** badge (a radio icon and the word "Radio") in the channel list and in a channel's stream list. A channel shows the flag Dispatcharr actually uses, which for a channel Dispatcharr auto-created is its override when one is set.

## Common tasks

### Mark a channel as radio

1. Open the channel's **Edit Channel** dialog.
2. Tick **Radio channel (audio only)**.
3. Save, then click **Done → Apply All** if you are in Edit Mode.

**Result:** the channel carries the **Radio** badge, and Dispatcharr's M3U output marks it `radio="true"`.

For a channel **you** created, ECM sets the channel's own radio flag. For a channel **Dispatcharr auto-created** from an M3U group, ECM sets the flag on the channel's *override* instead. Dispatcharr resets an auto-created channel's own flag from its stream on every M3U refresh, and the override is what survives that. The hint under the checkbox says which one you are changing.

Renaming, renumbering, moving, merging or bulk-editing a channel does not clear its radio flag. Merging channels keeps the flag on the merged channel when any of the source channels was radio.

### Mark a stream as radio

Only a **custom** stream's flag can be changed. Click the radio button on the stream's row in the channel's stream list. The change is saved at once (it is not staged), so the button is disabled in Edit Mode. Changing it needs an administrator.

A stream that comes from an **M3U provider** shows the button disabled. Dispatcharr sets a provider stream's flag from the provider on every M3U refresh, so any change would be undone at the next refresh. Mark the channel as radio instead, or use a custom stream.

### Mark channels as radio from a pipeline rule

Add a **Set Radio Flag** action after the action that creates or finds the channel. See [Build Conditions and Actions](../channel-pipeline/conditions-and-actions.md). On a channel Dispatcharr auto-created, the action writes the channel override, and **Rollback** and **Undo this run** do not put that back; the run's warnings name the channels.

## Backups

An ECM backup (DBAS) keeps each channel's radio flag. Restoring onto an empty Dispatcharr recreates the channels as ordinary channels, so an auto-created channel's override becomes the restored channel's own flag, and Dispatcharr's M3U output marks them `radio="true"` as before.

A **custom stream** does not come back from a backup with its radio flag. The backup never stores a stream's URL (it can carry credentials), so the restore cannot recreate a custom stream: it attaches the closest-named stream it finds on the new Dispatcharr instead, or none. After a restore, check the streams on any channel that used a custom stream, recreate the stream, and mark it as radio again.

## MCP

The `update_channel` tool takes `is_radio`, which works the same way as the checkbox. The `set_stream_radio` tool marks a custom stream, and refuses a provider stream with the reason.
