# Channel Defaults

Channel Defaults, under **Channel Processing** in the Settings navigation,
configures the defaults applied every time you create channels in bulk from
streams. Nothing here is retroactive. Changes apply to channels created
*after* you save.

## Common tasks

### Keep channel names in sync when a channel number changes

1. Go to **Settings → Channel Defaults**.
2. Under **Channel Naming**, check **Auto-rename channel when number
   changes**.
3. Optionally check **Include channel number in name** to prefix new
   channel names with their number (e.g. "101 - Sports Channel").
4. Save.

**Result:** Renumbering a channel whose name embeds the old number now
updates the name automatically; new bulk-created channels are prefixed with
their number if you enabled that option.

### Choose how regional stream variants are handled

1. Go to **Settings → Channel Defaults**.
2. Under **Timezone Preference**, open **Default timezone for regional
   channel variants** and choose how East/West variant streams are
   resolved by default (for example, keep both as separate channels, or
   prefer one region).
3. Save.

**Result:** Future bulk channel creation from streams with East/West
variants follows the selected default. You can still override this per
operation.

### Add new channels to specific Channel Profiles automatically

1. Go to **Settings → Channel Defaults**.
2. Under **Channel Profiles**, check every profile that newly created
   channels should belong to.
3. Save.

**Result:** Channels created afterward are automatically added to the
checked profiles, without a separate assignment step.
With no profile checked, ECM leaves a new channel's profile visibility
to Dispatcharr, unless you pick profiles in the create dialog or a
Channel Pipeline rule with a **Set Channel Profile** action sets them.

### Stop counting event channels in the "channels without streams" warning

Some channels sit without streams on purpose, such as event channels between
events (made by Event Sync or by Teamarr). They inflate the Channels pane's
amber **channels without streams** count.

1. Go to **Settings → Channel Defaults**.
2. Under **Channels Without Streams Warning**, open **Groups the warning
   skips** and check each group whose channels may sit without streams.
   Each change saves at once; the page's **Save Settings** button is not
   needed.

**Result:** the Channels pane's count, and the groups its warning expands,
leave out channels in those groups. When nothing else is missing streams the
warning disappears. While any group is excluded the warning also says how many,
for example **1 group excluded**. A channel in an excluded group still shows
**0 streams**, in the neutral style and without the amber row edge. Channels
with no group always count. Stream probing and the other stream diagnostics
are not affected. Only an admin can change the list.

The list follows its groups by name and id. Renaming a group in ECM keeps it
excluded. After restoring a backup onto another Dispatcharr, where the same
group has a different id, ECM finds it by name. If a group is gone, or its
id now belongs to a differently named group (which is also what a rename made
directly in Dispatcharr looks like), ECM stops excluding it rather than guess,
and lists it here with the reason until you select **Dismiss**. Add it again
if it should still be excluded. The list is part of ECM's settings, so backups
include it.

### Tune EPG auto-match confidence

1. Go to **Settings → Channel Defaults**.
2. Under **EPG Matching**, set **Auto-match confidence threshold** (0–100%).
   Matches at or above this score are assigned automatically; lower scores
   are left for manual review. Set to 0 to require manual review for every
   match.
3. Save.

**Result:** Subsequent EPG matching runs use the new threshold. Lowering it
matches more channels automatically but increases the chance of a wrong
match; raising it means more channels wait for manual review.

### Tune stream dedup sensitivity

1. Go to **Settings → Channel Defaults**.
2. Under **Stream Deduplication**, set **Dedup confidence threshold**
   (60–100%, default 80). Streams scoring at or above this against an
   existing channel are offered as merge candidates. ECM will not surface
   candidates below 60%. That floor is fixed and isn't adjustable
   from this slider.
3. Optionally check **Suppress "pending merges queued" toast after M3U
   refresh** if you find the toast noisy. Pending merges are still queued
   and visible on the Pending Merges page either way; this only silences
   the toast.
4. Save.

**Result:** The next M3U refresh or stream-matching pass uses the new
threshold when deciding what counts as a likely duplicate.

### Choose how Smart Sort ranks streams

Smart Sort has two strategies:

- **Priority** compares enabled criteria from first to last. Use it when one
  criterion must win before the next criterion is considered, such as
  resolution first and bitrate only as a tie-breaker.
- **Points** adds every matching rule's signed points. Use it when several
  qualities should trade off against each other, such as rewarding resolution
  and bitrate while subtracting points for probe-health problems.

Both configurations are retained when you switch strategies. Switching to
Points does not erase the Priority order, and switching back to Priority does
not erase the point rules.

1. Go to **Settings → Channel Defaults**.
2. Under **Smart Sort**, choose **Priority** or **Points**.
3. Configure the selected strategy as described below.
4. Under **When streams tie**, choose how equal streams are ordered (see
   [When streams tie](#when-streams-tie)).
5. Save.

Smart Sort is used by manual **Smart Sort**, probe-completion reordering when
**Automatically reorder streams in channels after probe completes** is on,
scheduled probes, Channel Pipeline rules that select **Smart Sort**, and Event
Sync rules configured to use **Smart Sort**.

#### Configure Priority

Check the criteria to use, then click **Reorder** to place them from most to
least important. Resolution, Bitrate, and Framerate are enabled by default.
The first enabled criterion is compared first; the next enabled criterion is
consulted only when the preceding values tie. Higher values sort first for all
eight criteria.

The health controls are evaluated before the enabled criteria:

- **Deprioritize Failed Streams** puts failed, timed-out, pending, and
  not-yet-probed streams below working streams.
- **Deprioritize Black Screen Streams** and **Deprioritize Low FPS Streams**
  put those detected conditions into their own lower health categories. They
  apply only while **Deprioritize Failed Streams** is on.
- **Deprioritize Low Bitrate Streams** is off by default. Enable it to place
  resolution-relative low-bitrate detections in a lower Priority category,
  also subject to **Deprioritize Failed Streams**. It follows Low FPS in the
  default category order and when a stream has both flags. Existing custom
  orders are preserved, with Low Bitrate appended when missing.
- **Deprioritize Unstable Streams** is off by default. Enable it to place
  streams that Playback Probe marked unstable in a lower Priority category,
  also subject to **Deprioritize Failed Streams**. It follows Low Bitrate in
  the default category order and when a stream has several flags. Existing
  custom orders are preserved, with Unstable Playback appended when missing.
- **Deprioritize Stalled Streams** is off by default. Enable it to place
  streams whose delivery stalled during the probe's bitrate sample (see
  [Stalled streams](#stalled-streams)) in a lower Priority category, also
  subject to **Deprioritize Failed Streams**. It is last in the default
  category order, so a stalled stream sorts below failed and not-yet-probed
  streams too; drag it up if you would rather try a stalled stream before a
  failed one. A stream that is stalled and also has another flag goes into
  Stalled. Existing custom orders are preserved, with Stalled appended when
  missing.
- **Failed Stream Ordering** controls which lower health category sits closer
  to working streams. The enabled criteria still order streams within the same
  health category.

Turn a category off when you want its streams ranked by the enabled criteria
instead of being put into that health category.

#### Configure Points

Click **Add rule** for each condition. A matching rule adds its signed integer
to the stream's score: positive points raise the stream and negative points
lower it. Every matching rule is included, the highest total score sorts first,
and a stream with no matching rules scores 0.

Displayed rule order is organizational only. It does not create precedence or
change the result. The Priority health controls and health buckets do not apply
in Points mode; add explicit Failed Streams, Black Screen, Low FPS, Low Bitrate, Unstable
Playback, or Stalled rules if health should affect the score.

Numeric and Video Codec conditions support every operator shown below. Boolean
conditions support **Equals (=)** only.

| UI operator | Saved operator | Meaning |
| --- | --- | --- |
| Equals (=) | `eq` | actual value equals the rule value |
| Does not equal (!=) | `ne` | actual value does not equal the rule value |
| Greater than (>) | `gt` | actual value is greater than the rule value |
| At least (>=) | `gte` | actual value is greater than or equal to the rule value |
| Less than (<) | `lt` | actual value is less than the rule value |
| At most (<=) | `lte` | actual value is less than or equal to the rule value |

#### Criteria, values, and units

| Condition | Rule value and units | Implemented meaning |
| --- | --- | --- |
| Resolution | Vertical pixels, for example `1080` or `2160` | Probed video height. |
| Bitrate | Kilobits per second (kbps) | Probed video bitrate when available; otherwise overall bitrate. For MPEG-TS streams, and HLS streams with MPEG-TS segments, both are measured in media time, so a provider's connect burst does not raise them and an HLS stream is not ranked on its declared peak. In Priority mode a measured stream ranks above any stream with only ffprobe metadata (often a declared peak); see [What the probed bitrate means](maintenance.md#what-the-probed-bitrate-means). Download throughput is not used. The saved and displayed value remains in kbps. |
| Framerate | Frames per second (FPS) | Probed average frame rate (ffprobe `avg_frame_rate`, falling back to `r_frame_rate` only when no average is available); decimals such as `59.94` and `23.976` are supported. Values stored before this behavior are not updated until the stream is probed again; see [What the probed frame rate means](maintenance.md#what-the-probed-frame-rate-means). |
| Video Codec | Codec name | Compared by this quality rank: AV1, HEVC/H.265, VP9, H.264/AVC, VP8, MPEG-2 Video. Aliases at the same rank compare as equal. |
| M3U Priority | Unitless priority value | The configured priority for the stream's M3U account; an account without a configured value uses 0. |
| Audio Channels | Channel count | Probed audio-channel count, for example 2 or 6. |
| Custom Streams | `True` or `False` | Whether Dispatcharr marks the stream as custom. |
| Catch-up | `True` or `False` | Whether Dispatcharr marks the stream as catch-up enabled. |
| Failed Streams | `True` or `False` | `True` for probe status failed, timeout, or pending. |
| Black Screen | `True` or `False` | The saved black-screen detection result. |
| Low FPS | `True` or `False` | The saved low-FPS detection result, based on the configured FPS threshold. |
| Low Bitrate | `True` or `False` | The saved resolution-relative low-bitrate flag. No automatic penalty or default Points rule is added. |
| Unstable Playback | `True` or `False` | The saved playback-stability flag; unknown below minimum exposure matches neither. No automatic penalty or default Points rule is added. |
| Stalled | `True` or `False` | The saved stall flag from the last bitrate sample; see [Stalled streams](#stalled-streams). No automatic penalty or default Points rule is added. |

If a stream has no usable value for a Points condition, that rule does not
match. Unknown is not treated as zero or `False`: for example, a stream with no
Custom Streams metadata does not match either `Custom Streams = True` or
`Custom Streams = False`. Missing or malformed probe metrics and unknown video
codecs behave the same way. In Priority mode, missing criterion values compare
as 0, subject to the health-category behavior described above.

#### Low-bitrate detection

In **Settings > Maintenance > Stream Probing**, set **Low bitrate threshold
(bits/pixel/second)** to any positive finite value. The default is `1.0`.
A probe is flagged when its fresh bitrate in bits/second is strictly less than
`width * height * threshold`; equality is not low and FPS is not part of the
formula. At `1.0`, the floors are 307,200 bps for 640x480, 2,073,600 bps for
1920x1080, and 8,294,400 bps for 3840x2160. At `0.5`, those floors halve.

The probe prefers its measured media-time video bitrate (see [What the
probed bitrate means](maintenance.md#what-the-probed-bitrate-means)), then
video bitrate metadata, then overall bitrate metadata. Download throughput is
never used. Dimensions come from that
probe, including resdet's effective dimensions when opted in. Stale saved
measurements are not used for this flag. Missing or invalid measurements,
failure, and timeout clear the flag to `False`. Thus `Low Bitrate = False`
matches a cleared saved flag too: it is not proof that the stream is healthy.
Streams without any saved probe facts match neither boolean Points condition.

Classification runs even when deprioritization is off. A connected probe may
report Success and Low Bitrate together. Badges, probe progress/history, and
MCP probe results expose the flag. This is a resolution-based heuristic, not a
watchability guarantee or codec-specific quality model. Threshold changes apply
to future probes; toggles and order apply to future sorts. Existing rows are
not reclassified when settings change. Numeric Bitrate criteria and direct
single-field sorting keep their existing behavior.

#### Unstable playback

Playback Probe plays the lead stream of your most-watched channels for a few
minutes. It counts ffmpeg in-place reconnects (ffmpeg's
`Will reconnect at <offset>` with a non-zero offset), the signature of a
provider replaying its buffer after a connection reset, and failed starts.
Timestamp discontinuities are recorded for information only and never
count toward the rate. Reconnect counting applies to HTTP(S) streams only;
UDP, RTP and RTMP streams are not sampled and stay unclassified.

In **Settings > Maintenance > Stream Probing**, two thresholds decide the
**Unstable Playback** flag:

- A stream is unstable when consecutive failed starts reach **Playback
  start-failure threshold** (default 2), regardless of exposure. A sample
  that dies or ends early after it started counts as a failed start; one
  stopped for a viewer or by its deadline does not, and neither does an
  exit that coincides with a new viewer on the same account (checked with
  one more status read when ffmpeg exits).
- Otherwise, streams with under 10 minutes sampled stay unclassified, unless
  they failed to start repeatedly, and sort as healthy. Playback Probe's
  minimum Sample Length of 4 minutes makes sure three samples reach the
  10 minutes.
- Otherwise, a stream is unstable when in-place reconnects per played hour,
  over its last three complete samples, reach **Playback reconnect threshold**
  (default 4).

Saving a change to either threshold re-classifies every sampled stream as
part of the save. If that pass fails (for example, the database is busy),
the save still succeeds, the error is logged, and the streams are
re-classified the next time the stream prober starts (ECM startup or a
service restart, including after a settings restore). Until then the
stored flags reflect the previous thresholds.

An unstable stream that sinks off the lead is not forgotten: Playback Probe
retests a channel's other streams that have a sample or a failed start once
their last attempt is older than the task's **Retest After (days)** (default
7), so a source that recovers can rise again. A complete sample clears the
failed-start count.

- **Deprioritize Unstable Streams** (off by default): in Priority mode, move
  unstable streams below working streams when Deprioritize Failed Streams is
  on; drag **Unstable Playback** in the category order to choose where they
  land among the other deprioritized categories.
- In Points mode add an **Unstable Playback** rule instead, for example
  `Unstable Playback eq true: -50`.

#### Stalled streams

Some providers send a burst of buffered video when a client connects and then
nothing more. The probe notices when video stops arriving for 3 seconds or
more, after a player would have run out of video, during its bitrate sample
and sets the **Stalled** flag; the rule and its
limits are in [Stalled streams](maintenance.md#stalled-streams). Unlike
Unstable Playback, this needs no extra task: every Stream Probe checks it,
for every stream it probes.

- **Deprioritize Stalled Streams** (off by default): in Priority mode, move
  stalled streams below working streams when Deprioritize Failed Streams is
  on; drag **Stalled** in the category order to choose where they land.
  Slow delivery is not a stall, so many probes at once or a slow line or
  VPN on ECM's side do not set the flag. It is still off by default: a
  dropout on ECM's own connection during the sample looks the same as a
  provider going silent, and Stalled sorts below failed streams. The flag
  is recomputed by every probe and the flag and badge are always recorded,
  so you can watch them before turning this on.
- In Points mode add a **Stalled** rule instead, for example
  `Stalled eq true: -50`.
- A stalled stream's burst usually carries less than 5 seconds of video. ECM
  then stores no bitrate for it (not ffprobe's figure, which reads the
  burst), so even with the toggle off the **Bitrate** criterion ranks it
  below every measured stream, and no Bitrate points rule matches it.

#### When streams tie

After the selected strategy has finished, some streams can still be equal:
the same health category and the same value on every enabled criterion in
Priority mode, or the same total score in Points mode. **When streams tie**,
under **Settings → Channel Defaults → Smart Sort**, decides their order. It
applies in both strategies and everywhere Smart Sort runs: manual Smart Sort
and the single-criterion sorts, probe-completion and scheduled-probe
reordering, and Channel Pipeline and Event Sync rules that select **Smart
Sort**.

- **Keep my current order** (default): equal streams keep their current
  order in the channel. When you drag a preferred stream above another stream
  that the chosen criteria cannot tell apart, a later probe or Smart Sort
  leaves your order alone. It moves the stream only when a chosen criterion,
  or its health category, now ranks it differently.
- **Sort by stream ID**: equal streams go lowest stream ID first, the order
  Smart Sort used before GH #1065. A manual reorder of equal streams is undone
  at the next sort. Choose this if you want tied streams in the same fixed
  order every time, whatever order they are in now.

Either way the result is always the same for the same criteria, stream facts,
and current order, and displayed rule order does not break ties. If the
computed order is the order the channel already has, the channel is not
rewritten. Switching to **Sort by stream ID** reorders tied streams at the
next sort; switching back keeps whatever order they are in at that point.

#### Worked example: additive scoring

Rules:

| Rule | Points |
| --- | ---: |
| Resolution at least 1080 vertical pixels | +20 |
| Bitrate at least 6000 kbps | +25 |
| Failed Streams equals `True` | -40 |

- Stream 101 is healthy, 1080 pixels high, and 6500 kbps. It matches the first
  two rules: `20 + 25 = 45` points.
- Stream 202 is failed, 2160 pixels high, and 4500 kbps. It matches Resolution
  and Failed Streams: `20 - 40 = -20` points. Its bitrate is below 6000 kbps,
  so the positive bitrate rule does not match.

The resulting order is `[101, 202]` because 45 is greater than -20.

#### Worked example: a quality rule overrides health penalties

Rules:

| Rule | Points |
| --- | ---: |
| Resolution at least 2160 vertical pixels | +50 |
| Failed Streams equals `True` | -10 |
| Black Screen equals `True` | -10 |
| Low FPS equals `True` | -10 |

- Stream 101 is healthy at 720 pixels. It matches no rule and scores 0.
- Stream 202 is 2160 pixels high and is failed, black-screen, and low-FPS. It
  matches all four rules: `50 - 10 - 10 - 10 = 20` points.

The resulting order is `[202, 101]`. This is intentional Points behavior: the
quality reward outweighs the explicit health penalties, and there is no hidden
Priority health bucket to reverse the result.

## Going deeper

- [Stream deduplication](../channels-streams/stream-dedup.md): the merge workflow these thresholds feed into.
- [Channel Pipeline](../channel-pipeline/index.md): rule-based automation that runs ahead of these defaults.
- [`docs/api.md` Smart Sort settings](https://github.com/MotWakorb/enhancedchannelmanager/blob/main/docs/api.md#smart-sort-settings): API reference for reading or writing these settings programmatically.
- [v0.18.2 Smart Sort release evidence](https://github.com/MotWakorb/enhancedchannelmanager/blob/dev/docs/validation/smart-sort-v0.18.2-readiness.md): automated consumer and release-gate evidence for the tested candidate.
