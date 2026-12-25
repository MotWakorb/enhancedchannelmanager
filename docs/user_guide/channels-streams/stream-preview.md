# Preview Streams and Channels in the Browser

Before you assign a stream to a channel, or after you've built one, you can
play it back right in ECM without opening an external player. This article
covers the preview modal itself: what it plays, the three playback modes, and
the alternative actions inside it. For the row-level buttons that open it, see
[Streams](streams-overview.md#inspect-a-single-stream).

## Common tasks

### Preview a single stream before you assign it

1. On an assigned stream row, or a row in the Streams panel, click **Preview
   stream in browser** (the `visibility` icon).
2. The preview modal opens with an embedded video player and the stream's
   metadata: name, TVG-ID, group, and M3U provider.

**Result:** You can confirm a stream is actually alive, at the quality you
expect, before spending time building a channel around it. The adjacent
**Open in VLC** button (the play-in-a-circle icon) launches VLC instead of playing in the
browser; it does not open this modal.

Raw stream previews and stream probes connect to the provider directly from
the ECM container. They do not inherit Dispatcharr's network namespace or VPN
route. If a provider works in Dispatcharr but its raw preview or probe times
out in ECM, attach ECM to the same VPN/routed Docker network (or add an
equivalent route from ECM). Do not copy provider URLs into support reports;
they commonly contain credentials. Dispatcharr does not expose a supported
raw-stream-by-ID proxy for ECM to use without changing channel state.

A preview or probe refuses a redirect from a provider on the internet to an
address on your local network, whichever **Where backups can be sent** choice
is set. A preview then fails with `The stream redirected to a local network
address from a public one, which ECM refuses, so no connection was made.`, and
a probe reports `Refusing redirect from a public address to a local network
address`. A stream on your own network (xTeVe, tvheadend, an HDHomeRun) is not
affected, nor is one that redirects within your network or out to the
internet. If a provider really does send you to a server on your own network,
use that server's address as the stream URL.

The same goes for an HLS playlist served from the internet that lists
segments, variants or keys on your local network: ECM does not fetch them,
and a probe reports `Refusing a local network address listed by a playlist
served from a public address`. A playlist served from your own network may
list addresses on it.

A stream URL itself may not be an address on your local network either when
its M3U account's server is on the internet, whichever **Where backups can be
sent** choice is set. A provider writes its own playlist, so without this it
could list an address on your network as a "stream" and have ECM fetch it.
ECM looks up the account's server address when a stream is on your local
network; if that server is on the internet, a preview fails with `The stream
is on a local network address, but its M3U account's server is on the
internet, which ECM refuses, so no connection was made. A local cache of an
internet provider (split DNS) is refused by design.`, and a probe reports
`Refusing a local network address for a stream whose M3U account's server is
public; local caches of an internet provider (split DNS) are refused by
design`. The probe does not count it against the stream.

What is not affected:

- An M3U account whose server is on your own network (xTeVe, tvheadend, an
  HDHomeRun): its streams on your network work.
- An M3U account made from an uploaded file (no server address), and a custom
  stream with no M3U account: you supplied those, so their local streams work.
- Streams on the internet, whatever the account.

If ECM cannot look up the account's server address, or cannot read the
account from Dispatcharr, the account counts as being on the internet: its
streams on your local network are refused and its internet streams still work.
The messages then say so: a preview fails with `The stream is on a local
network address, and ECM could not check where its M3U account's server is,
so it counts as on the internet, which ECM refuses, and no connection was
made. Check that ECM can resolve the account's server address.`, and a probe
reports `Refusing a local network address for a stream whose M3U account's
server ECM could not check; it counts as public until ECM can look it up`.
This happens when the account's server address is a Docker service name only
Dispatcharr's network knows (for example `http://threadfin:34400`): use an
address ECM can resolve too, such as the server's LAN IP.

An account's server counts as on the internet if any of the addresses its
name resolves to is on the internet.

**Split DNS is refused by design.** If you run a local cache that answers an
internet provider's names with a local address, a stream, redirect or playlist
entry that reaches the cache through the provider's name is refused, because
ECM cannot tell it from a provider pointing at your network. To use the cache
with an internet provider, preview and probe through Dispatcharr instead, or
make the account's server address one your network answers locally too, so
the account counts as local.

### Preview a channel's actual output

1. Open the channel's **Channel actions** menu and select **Preview**.

**Result:** Unlike a raw stream preview, this tests the real Dispatcharr proxy
output for that channel, end to end, the same URL a media client would
connect to. Use this once a channel has streams assigned, when you want to
confirm the whole path works, not just the source stream.

### Choose which playback mode the preview uses

The preview modal shows a mode indicator naming the current playback mode.
That mode comes from **Settings → Appearance → Browser Playback Mode** (see
[Appearance](../settings/appearance.md#choose-how-open-in-vlc-and-browser-stream-preview-behave)):

| Mode | Behavior |
|-|-|
| **Passthrough** | Direct proxy, fastest, but can fail on AC-3/E-AC-3/DTS audio the browser can't decode. |
| **Transcode** | FFmpeg transcodes audio to AAC for browser compatibility. Recommended default; costs backend CPU. |
| **Video Only** | Strips audio entirely, for a quick silent check that the video itself is alive. |

**Result:** Changing the setting takes effect on the next preview you open;
it does not affect a preview already playing.

### Use the modal's other actions

From the preview modal you can also:

- **Open in VLC**: launch the same stream in VLC media player instead of the
  in-browser player.
- **Download M3U**: download a one-line M3U playlist file pointing at the
  stream, useful for handing off to another player.
- **Copy URL**: copy the direct stream URL to your clipboard.

> Stream URLs usually carry your provider's credentials as query parameters.
> Treat anything you copy here as a secret.

## Going deeper

- [Streams](streams-overview.md): reading and filtering the Streams panel
  where a stream-level preview starts.
- [Channel Manager](channels-overview.md): the Channel actions menu a
  channel-level preview starts from.
- [Appearance](../settings/appearance.md#choose-how-open-in-vlc-and-browser-stream-preview-behave): the Browser Playback Mode and Open in VLC Behavior settings, plus the platform setup scripts for the `vlc://` protocol handler.
