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
   profile capacity), **Capacity wait timeout (seconds)** (default five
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
back to Dispatcharr after each successful probe.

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

These checks are **best effort**, not a viewer reservation: a viewer starting
after the check can compete with a probe for the last connection. See the
[capacity contract](../../probe-capacity.md) for profile rules and limitations.

When resdet is enabled, ECM still uses ffprobe for codec, frame rate, audio,
and format metadata. resdet analyzes one video frame and replaces only the
resolution. If that analysis fails or times out, ECM marks the probe failed;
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
  average: the field is missing, `0/0`, zero, or malformed. If neither
  value is usable, the probe stores no FPS.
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
2. After the probe finishes, check the stream's FPS badge or
   `GET /api/stream-stats/{stream_id}`. It now shows the measured rate.
3. Run **Smart Sort** again on channels whose order depended on the old
   values. If **Automatically reorder streams in channels after probe
   completes** is on, the probe does this for you.

A scheduled Stream Probe also refreshes each stream it probes. Streams it
does not reach keep their old values.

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

## Going deeper

- [Scheduled Tasks](scheduled-tasks.md): where probing, struck-stream cleanup, and other maintenance tasks are actually scheduled and run.
- [General Settings](general-settings.md): the App Debug Bundle, which includes the Channel Groups Diagnostic output.
- [`docs/api.md`](https://github.com/MotWakorb/enhancedchannelmanager/blob/main/docs/api.md): API reference for the maintenance and probing endpoints.
