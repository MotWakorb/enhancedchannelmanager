# Hide Channels Whose Streams All Fail

ECM can hide a channel from your players when none of its streams work, and show it again when one recovers. Viewers stop seeing channels that will not play. It is **off** until you turn it on, and it needs Dispatcharr 0.25 or later.

## Turn it on

1. Go to **Settings → Maintenance**.
2. Under **Hide Channels Whose Streams All Fail**, tick **Hide channels whose streams all fail probes**. The change saves straight away.
3. Choose which probe flags also count a stream as broken: **Black screen** and **Low FPS** are ticked by default, **Low bitrate** is not. A probe that failed or timed out always counts.
4. Set the **Outage guard** (default 25%, see below).
5. Click **Preview** to see what a probe run would do now. The preview changes nothing.

On a Dispatcharr older than 0.25, or when ECM cannot read the Dispatcharr version, the switch is disabled and the reason is shown under it.

## What a probe run does

ECM acts after a **complete** probe run: a scheduled or manual Stream Probe over its channel groups. Re-probing chosen streams, a bulk probe and a cancelled run change nothing. For each channel in the run's groups:

- **Every stream broken** (each one was probed in this run and failed, timed out, or showed a flag you chose): ECM hides the channel in Dispatcharr. Dispatcharr's hide applies to every client: the channel leaves the M3U playlist, EPG, HDHomeRun and Xtream Codes output. It keeps its channel number, its streams and its settings, and later probe runs keep probing it.
- **At least one stream healthy**: if ECM hid the channel, ECM shows it again.
- **Anything else**: nothing changes. A stream that was not probed in this run, or whose probe hit an error on ECM's side, is unknown, and so is a channel with no streams.

ECM **never shows a channel someone hid by hand**. It only shows channels it hid itself.

In the Channel Manager, a channel ECM hid carries **Hidden in Dispatcharr · auto-hidden by ECM**. Hover over the badge for the reason. A channel that only says **Hidden in Dispatcharr** was hidden by hand.

## Showing a channel ECM hid

To show a channel that ECM hid while it is still broken, click **Show now** next to it in the **Channels ECM hid** list, or show it in Dispatcharr. This is an **override**: ECM leaves the channel shown while it stays broken. As soon as one of its streams probes healthy, the override clears and normal auto-hide applies to it again, so if it breaks again later ECM hides it again.

If you hide a channel again by hand after an override, ECM forgets it hid the channel and will never show it automatically.

## The outage guard

If one probe run would hide more than the outage guard's share of the channels it checked (channels in the run's groups that have streams), ECM hides **none** of them. That many channels breaking at once usually means a provider or network outage, not broken channels. You get a warning notification and a Journal entry listing the channels. Channels that recovered are still shown again.

The share is 1 to 100%, default 25%. On a small install this bites sooner: with 8 channels checked, 3 broken ones (37.5%) are held back at 25%.

## The Journal

Every hide, show, override, override clear and release is in the Journal under **Channel**, with each stream's result and the channel number the channel had, so a channel group that numbers its channels without gaps can be put back. The outage guard's warning is there too.

## Backups

The settings are in `settings.json`, and the list of channels ECM hid is in the backup's `journal.db`, so a restore keeps both. Restored onto a different Dispatcharr, an entry whose channel id now names a different channel (ECM compares the channel's uuid) is released, never acted on.

## MCP

The MCP tools `get_auto_hide_settings`, `update_auto_hide_settings`, `preview_auto_hide`, `list_auto_hidden_channels` and `show_auto_hidden_channel` do the same as this page.

## Going deeper

- [Channels Hidden in Dispatcharr](hidden-channels.md): how ECM treats any hidden channel.
- [Maintenance](../settings/maintenance.md): the other probe settings.
- [`docs/api.md`](https://github.com/MotWakorb/enhancedchannelmanager/blob/main/docs/api.md): the `/api/channel-health-visibility` routes.
