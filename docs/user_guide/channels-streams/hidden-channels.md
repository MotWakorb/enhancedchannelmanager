# Channels Hidden in Dispatcharr

Dispatcharr 0.25 and later can **hide** a channel from its output. A hidden channel is left out of Dispatcharr's M3U playlist, EPG, HDHomeRun and Xtream Codes output, so your players stop seeing it, but the channel still exists in Dispatcharr with its streams, settings and channel number.

ECM lists hidden channels and manages them like any other channel. You hide or show a channel in Dispatcharr itself; ECM does not have a hide or show control yet.

## What you see

In the Channel Manager a hidden channel carries a **Hidden in Dispatcharr** badge (a crossed-out eye icon and the words) next to its name. Hover over the badge for what it means. This is not the same as ECM's hidden *channel groups*, which only hide a group from ECM's own channel list.

The **Guide** tab leaves hidden channels out, as Dispatcharr's own TV Guide and your players do.

On a Dispatcharr older than 0.25 channels cannot be hidden, and no channel carries the badge.

## What ECM does with a hidden channel

A hidden channel counts everywhere ECM works with your channels:

- **Channel Pipeline rules** see it. A `create_channel` action with *if the channel exists: skip* skips it instead of creating a duplicate, and automatic numbering treats its number as taken, so a new channel never lands on it.
- **Stream probing**, auto-reorder and struck-out stream cleanup include its streams.
- **Find Duplicates**, stream dedup, EPG matching, normalization, backups and restores include it.
- A channel group that holds only hidden channels is not empty, so ECM never offers to delete it as an orphan.

## Going deeper

- [Channel Manager](channels-overview.md): Edit Mode, staging and Apply.
- [`docs/dispatcharr_api.md`](https://github.com/MotWakorb/enhancedchannelmanager/blob/main/docs/dispatcharr_api.md): how Dispatcharr's channel list filters hidden channels, and the parameter ECM sends.
