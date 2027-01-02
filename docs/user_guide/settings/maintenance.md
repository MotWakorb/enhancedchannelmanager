# Maintenance

Maintenance, under **Upkeep** in the Settings navigation, is the largest
single settings page: nine sections covering stream probing configuration
and a set of scan-and-clean diagnostic tools. Scheduled probing itself is
controlled from [Scheduled Tasks](scheduled-tasks.md); this page configures
*how* a probe behaves and hosts the cleanup tools that act on probe
results.

![The top of the Stream Probing section: probe timeout, bitrate measurement duration, and stream fetch page limit, with parallel probing enabled below.](../../images/user_guide/settings/4-maintenance-stream-probing.png)

The screenshot predates the optional resdet and capacity-wait controls described below.

## Common tasks

### Tune stream probing before running one

1. Go to **Settings → Maintenance**.
2. Under **Stream Probing**, adjust the fields you need: **Probe timeout**,
   **Max concurrent probes** (a global ceiling; ECM adjusts down to available
   profile capacity. A Stream Probe run, a bulk probe and a Black Screen Scan
   also keep at most 10 streams in progress at once, including streams still
   waiting for a free provider connection, so a setting above 10 plays at most
   10 streams in those runs; with several M3U accounts one account gets at most
   5 of those places, and in a Stream Probe or bulk probe the last account
   with streams left gets its full setting back),
   **Capacity wait timeout (seconds)** (default five
   minutes), **Profile distribution strategy**, and whether to **Refresh M3Us before probing** or run
   **Black screen detection**. Enable **Use resdet for resolution detection**
   if you want ECM to estimate the source resolution before upscaling instead
   of using the displayed dimensions reported by ffprobe.
3. Save.
4. Trigger the actual probe from [Scheduled Tasks → Stream
   Probe](scheduled-tasks.md) (Run Now) or from wherever else your workflow
   starts one.

**Result:** The next probe run uses the updated settings. **Reflect stream
stats to Dispatcharr**, if enabled, also pushes resolution/codec/fps/bitrate
back to Dispatcharr after each successful probe, together with the stream's
health for tools that read it (Dispatcharr stream-ordering rules, Teamarr):

- `alive: true` after every successful probe.
- `alive: false` once a stream's failed probes in a row reach the **Strike
  threshold**. One failure alone writes nothing. With the strike rule off (0),
  ECM never marks a stream dead. Lowering the threshold or setting it to 0 does
  not undo an `alive: false` already written; only a successful probe does.
  Failures caused by ECM or Dispatcharr rather than the stream (ECM's URL
  policy, a temporary DNS failure, a failed Dispatcharr settings read,
  resolution detection) never mark it dead. A permanent DNS failure (the
  provider's host name does not exist, has no address, or is not a valid
  name) does count.
- `blank_detected: true` or `false` when black screen detection (during a probe
  or from the **Black Screen Scan** task) gives a clear answer. An unclear
  result leaves the previous value.

Skipped, deferred and cancelled probes write nothing. Failure and Black Screen
Scan writes happen only when a value changes; a successful probe still updates
its stats every time, as before. Keys Dispatcharr set itself are kept. Field details are in
the [Dispatcharr API notes](https://github.com/MotWakorb/enhancedchannelmanager/blob/main/docs/dispatcharr_api.md), under *Stream stats push*.

ECM checks current provider connections plus its own active probes, and can use
an eligible secondary profile with independent login capacity when the default
is full. Dispatcharr's account Max Streams mirrors its default profile; it is not
an aggregate cap across independent profile logins. Identical-route aliases do
not provide extra capacity. Shared server-group capacity that cannot be verified
still defers.

When full, a stream waits up to **Capacity wait timeout**, then is **skipped/deferred**,
not failed. Other providers can continue. Set the wait to 0 for an immediate
admission attempt. This wait is separate from **Probe timeout**, which applies
to media measurement. If live status fails, ECM can use the last verified counts
for at most **30 seconds**; after that it waits or defers. A skipped result does
not change previous stream health or add a failure strike. Click the skipped
count in probe history to inspect the specific reason.

A probe of one stream through the API or the `probe_single_stream` MCP tool
answers inside ECM's request time limit (30 seconds unless
`ECM_REQUEST_TIMEOUT_SECONDS` changes it). It waits at most 5 seconds for a
probe slot instead of the **Capacity wait timeout**. A probe that cannot finish
in time (27 seconds with the default settings) is stopped and reported as
**timeout** with that reason. That result is not saved: the stream keeps its
earlier result and gets no strike. For a stream that is slow to start, such as
one behind several redirects, run a bulk probe, which has no such limit.

If Dispatcharr's live status page (`/proxy/ts/status`) turns ECM away in a way
waiting cannot fix (it redirects to a login page, or answers 401, 403 or 404),
the probe run stops at the first refusal instead of waiting out each stream. It
is reported as **failed**, every stream it did not probe is skipped with one
reason naming the cause, and the counts cover every stream in the run. The
usual cause is an authentication proxy in front of Dispatcharr: allow
`/proxy/ts/status` for ECM, or point ECM at Dispatcharr's internal address.
The same cause also pauses live stats, raises one notification until the page
is readable again, and shows up in **Test Connection** on the Dispatcharr
connection settings.

These checks are **best effort**, not a viewer reservation: a viewer starting
after the check can compete with a probe for the last connection. See the
[capacity contract](../../probe-capacity.md) for profile rules and limitations.

When resdet is enabled, ECM still uses ffprobe for codec, frame rate, audio,
and format metadata. resdet analyzes one video frame and replaces only the
resolution. If that analysis fails or times out, ECM records the probe as
`error` (an ECM-side error, which never counts as a strike; see
[the strike rule](#strike-rule)) and keeps the stream's previous measurements;
it does not silently fall back to ffprobe's displayed dimensions. Leave the
option disabled to retain the default ffprobe-only behavior. resdet analysis
accepts frames through DCI 4K (at most 4096x2160 and 8,847,360 pixels); larger
frames are rejected before native analysis. ECM runs one resdet analysis at a
time across all stream probers and ECM processes in the container, using
`/run/ecm/resdet.pipeline.lock`, even when normal stream-probe concurrency is
higher, to bound native memory use.

### What the probed frame rate means

The **FPS** a probe stores is the stream's measured average frame rate:
ffprobe's `avg_frame_rate`, the mean rate of the frames it read. ECM
does not use the nominal `r_frame_rate` when a measured average exists.
On live IPTV, the nominal rate is often a multiple of the real rate (100
or 240 for 60 or 29.97 fps content), or the field rate of interlaced
video (50 for 1080i25), and it can change between probes of the same
stream.

- ECM falls back to `r_frame_rate` only when ffprobe reports no usable
  average: the field is missing, `0/0`, zero, malformed, or above 300 fps
  (no broadcast rate is that high, so such a value is a misread). If
  neither value is usable, the probe stores no FPS.
- The rate is kept to three decimal places, so 24000/1001 is stored as
  `23.976` and 30000/1001 as `29.97`.
- Interlaced streams report their frame rate, not their field rate. A
  1080i25 stream stores `25.0`, and a 1080i29.97 stream stores `29.97`.
- The **Low FPS** flag and the Smart Sort **Framerate** criterion both
  use this stored value.

### Refresh frame rates stored by an older ECM

Values that an older ECM stored are not changed automatically. A stored
`240.0` or `100.0` stays until that stream is probed again, and until then
it still feeds the Framerate sort and the Low FPS flag. To refresh:

1. Go to **Settings → Scheduled Tasks → Stream Probe** and click **Run Now**,
   or probe the affected streams from wherever your workflow starts a probe.
2. After the probe finishes, check the stream's FPS badge. It now shows the measured rate.
3. Run **Smart Sort** again on channels whose order depended on the old
   values. If **Automatically reorder streams in channels after probe
   completes** is on, the probe does this for you.

A scheduled Stream Probe also refreshes each stream it probes. Streams it
does not reach keep their old values.

**Skip recently probed streams (hours)** delays the refresh. When it is
above 0, a Stream Probe run, including **Run Now**, skips every stream
that was probed successfully within that many hours, so those streams
keep their old values until the window has passed. To refresh
everything at once, set it to 0 for one run, or probe the affected
streams directly. Probing specific streams does not apply the window.

### What the probed bitrate means

ECM measures bitrate in media time: the bytes of a sample divided by
the playback time they carry, read from the stream's own MPEG-TS
timestamps (video DTS). How fast the provider sends those bytes does not
change the result. Many IPTV providers send several seconds of buffered
video at full link speed when a client connects, and ECM used to divide
bytes by wall-clock time, so that burst read as extra bitrate. One
report measured the inflation at +6% to +90% at the default 10-second
sample, with the largest errors on the providers that burst most.

HLS streams are measured the same way, from their segments: see [How an
HLS stream is sampled](#how-an-hls-stream-is-sampled).

A probe stores these fields:

| Field | Shown as | Meaning |
| --- | --- | --- |
| `video_bitrate` | The stream's bitrate badge; Smart Sort **Bitrate**; the Low Bitrate check | Video elementary-stream bytes divided by the video timestamp span, in bits per second. Audio and container overhead are excluded. |
| `bitrate` | Smart Sort **Bitrate** when there is no video bitrate | Every transport-stream byte (video, audio, headers, padding) divided by the same span, in bits per second. This is what a client must download per second of playback. |
| `bitrate_media_seconds` | API only | The media span, in seconds, that the two bitrates were measured over. It is set only when ECM measured them in media time. When it is empty, the bitrates are ffprobe metadata, absent, or from an ECM older than this change. |
| `download_throughput_bps` | API only | Bytes received divided by wall-clock seconds from the first byte to the end of the sample. It includes any connect burst, so it describes delivery, not the stream. Nothing sorts or classifies on it. |
| `is_stalled` | An hourglass badge in the stream list; Smart Sort **Stalled** | The bitrate sample stalled: nothing arrived for at least 3 seconds while a player would already have run out of video. See [Stalled streams](#stalled-streams). |

How Smart Sort ranks bitrate. ffprobe's bitrate metadata, which is all
ECM has for a stream it cannot measure (for example an encrypted or
fMP4 HLS stream, MP4 or FLV), is often the
stream's declared peak rather than its average. The two are not
comparable, so the **Bitrate** criterion, and the bitrate step of the
Channel Pipeline **Smart Sort** stream order, rank every stream with a
measured bitrate (`bitrate_media_seconds` set) above every stream
without one:

- Measured streams compare on their measured video bitrate.
- Streams without a measurement compare among themselves on their stored
  value: video bitrate, else overall bitrate. A value stored by an older
  ECM counts as not measured until the stream is probed again.
- Points rules are unchanged. A Bitrate rule compares each stream's
  stored value against your threshold, whether it was measured or came
  from metadata.
- A transport stream whose sample carried timestamps but less than 5
  seconds of media, and that also burst, stalled or arrived slowly, stores
  no bitrate at all: not ffprobe's metadata and not an earlier measurement. ffprobe
  reads the same short burst, so its figure can be far too high (one
  report: about 72 Mbps for a stream that sent a 14.5 MB burst and then
  nothing). Such a stream sorts with the other unmeasured streams, at the
  bottom of them, and matches no Bitrate points rule. A burst means that
  at some point the video received was at least twice the time passed
  since the first video arrived (once at least 1 second had arrived).
  Arriving slowly means that by the end of the sample the video received
  covered less than half the time passed since the first video arrived,
  and was at least 3 seconds behind. A slow stream is not marked
  stalled, but it stays unmeasured rather than ranking on a figure the
  sample could not check.
- A short sample with no burst, stall or slow arrival, typically a healthy
  stream whose first byte came late, keeps the stream's previous
  media-time measurement. Without one, ffprobe's metadata is stored as
  before.
- The Low Bitrate check is unchanged too. When there is no measurement it
  uses ffprobe metadata, as before. A declared peak is at least the real
  rate, so this can miss a low-bitrate stream but does not flag a healthy
  one.

How the sample is taken:

- The bitrate sample uses one connection, as before. The ffprobe metadata
  read before it uses its own. **Bitrate measurement duration**
  sets both the media target and a wall-clock limit. ECM stops reading
  when it has that many seconds of media in whole keyframe intervals, or
  when that many seconds have passed since the request started, whichever
  comes first. A provider that bursts is released early. A slow provider
  is cut off on time, and so is one that stops sending altogether: ECM no
  longer waits for the connection's read timeout.
- The measured span runs from keyframe to keyframe when possible, so one
  large keyframe at either edge does not skew a short sample. A live
  stream starts a new connection partway between two keyframes, so ECM
  reads a little past the duration (at most 5 more seconds of media) to
  measure the full duration in whole keyframe intervals. Before this,
  the measured span was shorter than the setting. When a long
  keyframe interval would cut the span below the 5-second floor (for
  example, 8.5 seconds of media with a keyframe every 4.5 seconds), ECM
  measures the whole span instead.
- Timestamp jumps (a backward step, or a forward step of more than one
  second) are discontinuities. The bytes and time across a jump are left
  out, and measurement continues after it. The 33-bit timestamp rollover
  is handled.
- With less than 5 seconds of media (or less than the configured duration,
  if that is shorter), ECM stores no measured bitrate.

#### Stalled streams

Some providers send a burst of buffered video when a client connects and
then nothing more. ffprobe reads the burst and succeeds, so the probe
used to report such a stream as healthy, and Smart Sort could put it
first in its channel. Anyone tuning in got a few seconds of video and
then a stall.

During the bitrate sample ECM times the gaps between the video it receives
against the video it has received so far. The stream is marked
**stalled** when, at some point in the sample, no video arrived for at
least 3 seconds while a player that started with the first video would
already have shown everything it had. In other words, a player would
have been frozen for 3 seconds or more. A player that buffers a second
or two before it starts would still have frozen. Only video counts:
padding (null packets), repeated stream tables or audio on its own keep a
connection busy but give a player no picture, so a restreamer whose source
died, or an encoder whose picture froze while its sound plays on, is
still marked stalled.

The check looks for silence, not for slow delivery, so these are not
marked stalled:

- a stream that arrives steadily but slower than real time (for example
  at 40%), however far behind it falls: when ECM's own connection is the
  bottleneck (many probes at once, 4K over a slow line or VPN), data still
  keeps arriving,
- a stream that starts slowly and then keeps up,
- a provider that bursts and then sends large chunks several seconds
  apart: the burst keeps playback ahead of the gaps,
- a gap shorter than 3 seconds,
- time when ECM itself was too busy to read: ECM measures how long it was
  held up and does not count that time as silence,
- video at under 1 frame per second (for example a radio stream with a
  still picture): each frame counts as shown until the next one is due,
- a stream that sends one video frame and then nothing: one frame says
  nothing about how long it is meant to be shown, so ECM does not judge
  it for a stall. Its sample still counts as slow arrival, so no
  bitrate is stored for it and it stays unmeasured, and
- a stream that moves its video to a new packet ID (PID) partway through
  the sample, for example after a provider remux: video still counts as
  arriving.

These exceptions all lean toward not marking a stream stalled.

A stalled stream still probes as successful; its other details are kept.
The flag and badge are always recorded. Smart Sort moves the stream down
only when you turn on **Deprioritize Stalled Streams**, which is off by
default (see [Channel Defaults](channel-defaults.md#stalled-streams)): a
dropout on ECM's own connection during the sample (for example a VPN
reconnecting) looks the same as a provider going silent. The flag is set
again by each probe. When the bitrate request itself fails (for example, a
provider refuses the second connection), the previous flag is kept, like
a previous measurement.

Limits: the check only sees what happens during the sample. When the
burst carries more video than **Bitrate measurement duration**, the
sample ends early with enough media and a stall that comes later is not
seen; a longer duration (20 or 30 seconds) catches longer bursts. HLS
streams and streams without MPEG-TS timestamps are never marked stalled.

#### How an HLS stream is sampled

An HLS stream URL returns a playlist, a text file, so the bytes of the
sample carry no timestamps. ECM reads the playlist and measures a short
run of its MPEG-TS segments instead, with the same media-time method as
a transport stream. Before this, an HLS stream only had ffprobe's
metadata (often the playlist's declared peak `BANDWIDTH`), so it ranked
below every measured stream.

- **Variant.** When the stream URL is a master playlist, ECM follows its
  first listed variant, once. That is the variant ffprobe's first video
  stream describes, so the stored resolution and the measured bitrate
  belong to the same rendition. A variant that is itself a master
  playlist is not followed.
- **Segments.** For a live playlist, ECM takes the newest segments whose
  listed durations cover **Bitrate measurement duration**, plus one. For
  a playlist that has ended (`#EXT-X-ENDLIST`), it takes them from the
  start. It fetches them one at a time, oldest first, and stops as soon
  as it has enough media. Segment URLs are resolved against the address
  the playlist was actually served from, after redirects.
- **Bounds.** At most 16 segments and 64 MB of segment data. The
  wall-clock limit is the same as for a transport stream and covers the
  playlist and the segments together. A server that stops sending
  mid-segment is cut off 5 seconds after that limit. Cancelling a probe
  stops the segment download in progress, and no further segment is
  requested.
- **One connection at a time.** Playlists and segments are fetched one
  after another, never in parallel, so the probe still holds one
  provider connection.
- **The same checks as the stream URL.** Every playlist and segment
  request goes through the same address checks, redirect limit and
  scheme rules as the stream URL itself. A playlist that names anything
  other than an `http` or `https` address is not sampled at all. A
  playlist larger than 2 MB is not read.
- **The timestamps decide the bitrate.** The `#EXTINF` durations in the
  playlist only choose how many segments to fetch. They are declared and
  often rounded, so the bitrate is always bytes over the video timestamp
  span inside the segments.

ECM does not measure, and keeps ffprobe's metadata (usually the declared
peak), when:

- the playlist is encrypted (`#EXT-X-KEY` with a method other than
  `NONE`). Keys are never requested.
- the segments are fMP4/CMAF (`#EXT-X-MAP`) or byte ranges
  (`#EXT-X-BYTERANGE`), or the segment bytes carry no MPEG-TS timestamps.
- the response is not an HLS playlist. A media playlist must contain
  `#EXT-X-TARGETDURATION`, which also keeps an M3U channel list from being
  read as one.
- fewer than 5 seconds of media arrived in time.

Audio in a separate rendition (`#EXT-X-MEDIA`) is not fetched, so for
those streams `bitrate` covers the video variant's own segments only.

Limitations:

- **MPEG-TS and HLS with MPEG-TS segments only.** MP4, FLV, fMP4 HLS and
  other containers carry no transport-stream timestamps that ECM reads.
  For these, ECM stores ffprobe's bitrate metadata when there is any, and
  otherwise none. ECM never stores the download rate of a playlist file
  as the stream's bitrate.
- **One sample is one window.** A variable-bitrate stream legitimately
  varies from one 10-second window to the next. A probe reports the
  window it saw, not a long-run average, so a near tie between two
  streams can still swap places between probes: two streams a few
  percent apart may rank either way from one probe to the next. A sample
  of unusually simple or busy content reads below or above the stream's
  long-run average. A longer **Bitrate measurement duration** narrows
  this.
- **A late start shortens the window.** The wall-clock limit counts from
  the request, so a provider that takes several seconds to send its first
  byte, and then sends only in real time, leaves less than the duration
  in media. Under 5 seconds stores no measured bitrate (see below).
- **Bursts are not used to judge the stream.** Download throughput is
  stored separately and never sorts or flags a stream. Measuring a longer
  wall-clock window would only dilute a burst, not remove it, so that is
  not how ECM measures.
- **Packets lost in transit** cost at most their own bytes. A stream
  whose timestamps are missing or unusable gets no measured bitrate.

### Refresh bitrates stored by an older ECM

Bitrates that an older ECM stored are the burst-inflated wall-clock
figure. They are not recalculated automatically. Each stream keeps its
old value until it is probed again, and until then the old value is
still shown on the stream. Smart Sort ranks it below every measured
stream, but compares it with other unmeasured streams. The steps are the same as
in [Refresh frame rates stored by an older
ECM](#refresh-frame-rates-stored-by-an-older-ecm). Run the Stream Probe
task, or probe the affected streams. Then run Smart Sort again, unless
automatic reordering after a probe is on. **Skip recently probed streams
(hours)** delays this refresh in the same way. After a re-probe,
the stream's stored stats show `download_throughput_bps` next
to the media bitrates (an API-only field; see the field table above). A throughput far above `bitrate` means that
provider bursts on connect.

What a successful probe does to the stored bitrates:

- **The bitrate sample measured media time:** both bitrates are
  replaced with the new measurement.
- **Bytes arrived but carried no usable timestamps** (MP4, an encrypted
  or fMP4 HLS stream): both bitrates are replaced with ffprobe's
  metadata, or left empty if there is none. A previous measurement is
  not kept.
- **Timestamps, but under 5 seconds of media:** with a burst, a stall or
  slow arrival, both bitrates are left empty (not ffprobe's figure, not a
  previous measurement). With none of them, a previous media-time measurement is kept;
  without one, ffprobe's metadata is stored. The new
  `download_throughput_bps` is recorded either way.
- **The bitrate request itself failed** (for example, a provider that
  allows one connection refuses the second request with 403 or 509, or
  the request timed out). For an HLS stream this includes a refused
  variant playlist or segment request, unless enough media had already
  arrived to measure. A previous media-time measurement is kept,
  together with its `bitrate_media_seconds` and
  `download_throughput_bps`. A refused request says nothing new about the
  stream. A wall-clock value stored by an older ECM is not kept. It is
  replaced with ffprobe's metadata, or left empty.

The **Low Bitrate** flag is reclassified on every successful probe, from
that probe's own inputs. When the bitrate request fails, those inputs
are ffprobe metadata, even if a previous measurement is kept.

### Recover from a stuck probe

1. Go to **Settings → Maintenance**.
2. Under **Reset Probe State**, click **Reset Stuck Probe** if a probe
   appears hung (for example, the browser was closed mid-probe).

**Result:** The stuck probe state clears and you can start a new probe.
**Clear All Probe Stats** on the same card wipes historical probe
statistics entirely. That's a separate, more destructive action.

### Find and remove channel groups with nothing in them

1. Go to **Settings → Maintenance**.
2. Under **Orphaned Channel Groups**, click **Scan for Orphaned Groups**.
3. Review the results (these are groups with no M3U account and no
   content, typically leftovers from a deleted M3U account) and remove
   the ones you don't need.

   An empty group you created yourself, in ECM or in Dispatcharr, also
   appears here. Dispatcharr 0.33 and later attach such groups to its
   built-in `custom` account, but that account is not a provider, so ECM
   does not count it as an M3U account for this scan.

**Result:** The orphaned groups you remove no longer appear in the Channel
Manager's group list.

### Set the strike threshold for repeatedly failing streams {#strike-rule}

1. Go to **Settings → Maintenance**.
2. Under **Strike Rule**, set **Strike threshold**: the number of
   consecutive probe failures before a stream is flagged as struck out. Set
   to 0 to disable striking entirely.
3. Save.
4. Click **Scan for Struck Out Streams** to see which streams currently
   meet the threshold, then bulk-remove them from channels if appropriate.

**Result:** Streams crossing the threshold in future probe runs are
flagged. The threshold is not retroactive to past probe history until you
re-scan.

Only failures that are evidence about the stream count as strikes: ffprobe
failing, a timeout, the provider connection failing, or a permanent DNS failure
(the DNS answer says the provider's host name does not exist or has no
address, for example an expired or rotated domain, or the name in the URL is
not a valid host name). A probe that ECM could
not complete for its own reasons is recorded with the status **error** and the
reason (shown as **Probe error** on the stream), and leaves the stream's strike
count, previous measurements and health flags exactly as they were. These are:
ECM's own URL policy refusing the stream URL, any other DNS failure (the
resolver did not answer, refused the query or failed, or ECM could not run the
lookup), a failed or slow Dispatcharr
settings or user-agent read, and resdet resolution detection failing after
ffprobe succeeded. They never make a stream struck out, never remove it through
**Struck Stream Cleanup**, never put it in Smart Sort's failed group and never
mark it dead in Dispatcharr. A later successful probe clears the status as usual,
and **Re-probe Failed Streams** retries them. Probe run reports still list them
among the failed probes, with the reason.

### Flag streams that haven't been checked recently

1. Go to **Settings → Maintenance**.
2. Under **Stale Streams**, set **Not probed in (days)**.
3. Click **Scan for Stale Streams**.

**Result:** Streams last probed longer ago than the threshold, or never
probed, are flagged, along with any the provider itself now reports as no
longer listed. Unlike struck-out streams, a stale stream may still play
fine; it just hasn't been confirmed lately.

### Make auto-created channels visible everywhere

1. Go to **Settings → Maintenance**.
2. Under **Auto-Created Channels**, click **Scan for Auto-Created
   Channels**.
3. Convert the ones you want to keep from auto-created to manual.

**Result:** Converted channels are no longer hidden from the Channel
Manager when their group doesn't have Auto Channel Sync enabled.

### Run a read-only diagnostic on your channel groups

1. Go to **Settings → Maintenance**.
2. Under **Channel Groups Diagnostic**, click **Run Diagnostic**.

**Result:** A report of duplicate group names, stale hidden-group records,
and channels whose group reference doesn't resolve. This is the same data
the debug bundle generator writes, without generating a full bundle.

### Hide channels whose streams all fail

**Hide Channels Whose Streams All Fail**, below Stream Probing, hides a
channel from every client when all its streams fail a complete probe run,
and shows it again when one recovers. It is off by default and needs
Dispatcharr 0.25 or later. It has its own **Outage guard** (default 25%): a
run that would hide more than that share of the channels it checked hides
none and warns you. Each change saves immediately. See [Hide Channels Whose
Streams All Fail](../channels-streams/auto-hide-broken-channels.md).

## Going deeper

- [Scheduled Tasks](scheduled-tasks.md): where probing, struck-stream cleanup, and other maintenance tasks are actually scheduled and run.
- [General Settings](general-settings.md): the App Debug Bundle, which includes the Channel Groups Diagnostic output.
- [`docs/api.md`](https://github.com/MotWakorb/enhancedchannelmanager/blob/main/docs/api.md): API reference for the maintenance and probing endpoints.
