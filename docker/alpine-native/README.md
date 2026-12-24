# Stable Alpine container build

The root `Dockerfile` is the self-contained ECM build. No separately downloaded
CI artifact or named build context is required:

```sh
docker buildx build --platform linux/amd64 --load -t ecm:alpine .
docker buildx build --platform linux/amd64 --load -t ecm-mcp:alpine mcp-server
```

Use a native ARM64 builder and `--platform linux/arm64` for ARM64 verification;
cross-building is not evidence of native runtime compatibility. Building requires
network access to the pinned source archives, official stable APK repositories,
PyPI wheel URLs and npm. Native compilation itself retains the component
recipes' network-disabled steps.

Every pinned source fetcher (`build_native_runtime.fetch_input` and the
`prepare_alpine_*` and `prepare_musllinux_*` scripts) uses one shared retry
policy, `retry_transport` in `scripts/build_native_runtime.py`. It retries
transport interruptions only: HTTP 429/500/502/503/504, connection
reset/refused/aborted, timeouts, unreachable network or host, temporary DNS
failure, abrupt TLS EOF and incomplete reads. It makes three attempts with a
short jittered backoff, and each retry downloads again from an empty file.
Certificate and other TLS failures, every other HTTP status, and every
hash/size mismatch fail at once. The registry bearer token used for the Python
base is never forwarded to a redirect on another origin (such as a pre-signed
blob storage URL).

One exception (bead `enhancedchannelmanager-ljqo4`): the APKBUILD source routes
in `scripts/prepare_alpine_external_sources.py` (distfiles v3.24, a pin,
distfiles edge, and the recipe's own upstream URL) use a wider, still bounded
policy, `retry_source`. It also retries HTTP 408, 418 and 425 (GitLab's anti-bot
proxy answered a GitHub runner with 418) and every 5xx, makes up to five attempts
per URL with exponential backoff from 2s (capped at 30s) plus up to 1s of jitter,
honours `Retry-After` up to 60s, and gives one source 240s across all of its
routes, cutting each request's timeout to what is left. A 404 is never retried;
it moves on to the next route. The aports Git commands that fetch recipe objects
retry a network failure named in git's stderr up to four times within 300s per
command; a certificate, authentication, `not our ref` or other 4xx answer is not
retried. Neither policy changes a verdict: each retry starts from an empty file,
and the bytes must still match the signed recipe's sha512sums row. A final
failure prints one searchable `::error::` line in the build log that says
whether it was an upstream fetch failure or an integrity failure; BuildKit
prefixes every line of a `RUN` step, so GitHub does not show it as an
annotation. A route is never started with less than 5s of the source's budget
left (the source fails, naming every URL tried), and a partial file left by an
exhausted route is moved aside as `<file>.partial-<route>` before the next
route starts; it is never read or verified again.

`scripts/compose_alpine_dockerfile.py` generates the root recipe from
`Dockerfile.inputs`, the existing component builders, the signed-package builder
and `Dockerfile.candidate`. After intentionally editing a component recipe, run:

```sh
python3 scripts/compose_alpine_dockerfile.py
python3 scripts/compose_alpine_dockerfile.py --check
```

The production contract also freezes every normalized build instruction in
`scripts/generate_sbom.py`; updating the generated file alone cannot authorize a
different recipe. Keep tests and source-manifest SBOM fingerprints current.
`docker/native/Dockerfile.suse` is retained only for historical regression tests,
not a fallback build or runtime base.

## FFmpeg is Alpine's package

Since bead `enhancedchannelmanager-fvbx4` (PO decision 2026-12-09, recorded as
an [ADR-017 amendment](../../docs/adr/ADR-017-stable-alpine-runtime.md)), the
image installs Alpine v3.24's signed `ffmpeg` package, `8.1.4-r0` or later, from
the stable community feed. ECM no longer builds FFmpeg, Codec2, TwoLAME, Shine
or JPEG XL. Their recipes, patches, builders and CI steps are removed.

## librsvg is removed

Since bead `enhancedchannelmanager-zazmk.3` (recorded as an
[ADR-017 amendment](../../docs/adr/ADR-017-stable-alpine-runtime.md)), ECM no
longer builds librsvg. Only ECM's own FFmpeg used it for SVG input; Alpine's
`ffmpeg` does not link it and nothing else in the image needs it. The owned
`security` component, which last carried only librsvg, is gone with
`Dockerfile.security-libraries`, `security-libraries.json`, `security-smoke.c`,
the retained librsvg records and the 352-crate vendored archive. The owned
signed APK then held the gosu and resdet components only (resdet alone since
bead `enhancedchannelmanager-zazmk.2`). The Cairo, Pango,
gdk-pixbuf and glycin packages that only librsvg pulled in leave the image too,
so the nested Rust source delivery covers only `rav1e`.

librsvg must not return without review, owned or Alpine's. The packager, the
runtime gate (`tests/native_image/alpine_runtime_metadata.py`), the scan gate
(`scripts/check_native_image_scan.py`) and the Rust source verifier each fail
if it does.

- `runtime-base` and the build-only `installation-proof` stage both run
  `apk add --no-cache 'ffmpeg>=8.1.4-r0'` after the stable repository policy.
  Its source, notice, SBOM and advisory records come through the same
  external-APK delivery as every other packaged APK.
- `scripts/verify_alpine_ffmpeg.py` checks the installed package against
  `ffmpeg-baseline.json`. It requires `/usr/bin/ffmpeg` and `/usr/bin/ffprobe`
  from Alpine's package, all eight split packages at one release at or above
  the floor, and no owned FFmpeg copy under `/usr/local`. It requires every
  capability the original owned build registered except the documented accepted
  losses, and compares decoded frames exactly, ignoring only the `#software:`
  line. The MOD frame is unchanged from the owned build. The JPEG XL frame is
  re-baselined to Alpine's libjxl 0.11 output and is the one bounded
  exception: libjxl picks a SIMD path at run time, and the paths differ by one
  8-bit step in a few samples, so that frame keeps an exact framemd5 header and
  frame size, while its rgb24 pixels may differ from the recorded reference by
  at most 1 in at most 38 of 768 samples. The verifier records the installed
  libjxl and libopenmpt versions (`frame_libraries` in `ffmpeg-behavior.json`),
  the libraries that decode the compared frames, and on failure prints them
  with the observed frame hashes to the build log. Every capability Alpine adds
  beyond the owned build is pinned per category in
  `pinned_capability_additions`, from the recorded 8.1.4-r0 listings; anything
  else fails the gate as unreviewed.
- The runtime gate (`tests/native_image/runtime_checks.py` and its Alpine
  adapter) applies the same package checks inside the final image. Codec2 and
  SVG inputs are still probed for their recorded metadata; the libgme VGM input
  is reported as an accepted loss.
- `scripts/check_native_image_scan.py` refuses an image whose `ffmpeg` package
  set is missing, mixed or older than `8.1.4-r0`. OpenJPEG is no longer
  required (only the owned FFmpeg build linked it), but if anything installs it
  again it must be at least 2.5.4.

The accepted losses, each with its reason, are listed in `ffmpeg-baseline.json`.
Alpine's build adds capture devices, extra network protocols, a DVD-Video
demuxer and hardware acceleration. The `ffmpeg` package depends on every split
library, so these cannot be avoided by choosing subpackages; ECM's explicit
protocol and format whitelists keep them unreachable.
`backend/tests/unit/test_ffmpeg_call_site_whitelists.py` reads the application
source and fails if any ffmpeg/ffprobe spawn lacks `-protocol_whitelist` or
`-format_whitelist` before its input.

## BusyBox is Alpine's package

Since bead `enhancedchannelmanager-zazmk.1` (recorded as an
[ADR-017 amendment](../../docs/adr/ADR-017-stable-alpine-runtime.md)), ECM no
longer builds BusyBox. `runtime-base` installs Alpine's signed `busybox`,
`busybox-binsh` and `ssl_client`, `1.37.0-r35` or later, from the stable main
feed (`apk add --no-cache 'busybox>=1.37.0-r35' busybox-binsh ssl_client`). The
`busybox-*` build stages, `docker/alpine-busybox/`, the `alpine-busybox.yml`
workflow and the owned builder, installer, probe and cache scripts are gone.
BusyBox's source, notices and advisories now come through the external APK
source delivery, and the owned-evidence namespace carries `ecm-owned-native`
alone.

The owned build's two extra patches are not carried over. CVE-2025-60876
(BusyBox `wget` header injection) was vendor-unfixed until Alpine v3.24
`1.37.0-r35`; bead `enhancedchannelmanager-yoq8i` raised the floor from
`1.37.0-r32` to it on 2026-12-24, in this image and the MCP image. ECM never
runs BusyBox `wget` or `ssl_client`. The numeric-timezone `date` fix is moot:
GNU `coreutils` owns `/bin/date` in the image, so `date` is never BusyBox's
applet.

The runtime gate (`tests/native_image/alpine_runtime_metadata.py`) requires the
three packages from origin `busybox` at one plain Alpine release at or above
the floor, each with Alpine's aports commit, requires `/bin/busybox`, `/bin/sh`
and `/usr/bin/ssl_client` to belong to them, and fails on any owned BusyBox
receipt, source tree, signing key or `/usr/local` copy. The scan gate
(`scripts/check_native_image_scan.py`) requires the same package set and floor.

## su-exec replaces gosu

Since bead `enhancedchannelmanager-zazmk.2` (recorded as an
[ADR-017 amendment](../../docs/adr/ADR-017-stable-alpine-runtime.md)), ECM no
longer builds gosu. `runtime-base` installs Alpine's signed `su-exec`, `0.3-r0`
or later, from the stable main feed (`'su-exec>=0.3-r0'` in the same
`apk add --no-cache` as BusyBox), and `backend/entrypoint.sh` drops privileges
with `su-exec appuser`. The `gosu-builder` and `gosu-evidence` stages,
`Dockerfile.gosu`, `gosu.json`, `scripts/build_alpine_gosu.py` and the
`alpine-native.yml` gosu step are gone, and with them the pinned `golang`
builder image, the Go source tarball and gosu's vendored Go modules. Nothing
else in the build uses Go. The owned signed APK now holds the resdet component
only. su-exec's source, notices and advisories come through the external APK
source delivery.

su-exec execs in place like gosu, so uvicorn stays PID 1 and receives
`docker stop`'s SIGTERM directly. It sets the uid, gid, `HOME` and the
supplementary groups `/etc/group` lists for `appuser`; the one visible
difference is that it also lists the primary gid as a supplementary group.
The application-candidate stage proves `su-exec 1571:1572` and
`su-exec appuser` give the expected ids, and that no `gosu` is on `PATH`.

The runtime gate (`tests/native_image/alpine_runtime_metadata.py`) requires
`su-exec` from origin `su-exec` at a plain Alpine release at or above the floor
with Alpine's aports commit, requires `/sbin/su-exec` to belong to it, and fails
on any installed package or any path in the image whose name contains `gosu`.
The scan gate (`scripts/check_native_image_scan.py`) requires the same package
and floor, refuses a `gosu` package, and refuses any Go binary in an Alpine
image. The packager refuses an owned `gosu` component or artifact.

## Verification and remaining security work

Run `scripts/native_image_gate.py` with the full immutable image ID, not a tag.
Its Alpine source check composes the external APK, owned native package,
Python-base, installed wheel/GNU and retained Rust-input verifiers. These are
bounded integrity checks, not a claim of complete source reconstruction or
advisory clearance. The image deliberately retains its pending-closure label.

The production scanner joins every APK scan row to a query/database capture of
the same immutable image, including `.python-rundeps`; it does not replace the
old RPM count with a smaller guessed Alpine count. Complete unsuppressed
findings, HIGH/CRITICAL and reviewed-P1 checks remain required for promotion.
Alpine package detection baselines are not RPM version-equivalence claims.

The scan gate (`scripts/check_native_image_scan.py`) holds two base-image
packages to their vendor-fixed releases: `glib` `2.88.4-r1` or later
(CVE-2026-58016, bead `enhancedchannelmanager-4izbc.3`) and `sqlite-libs`
`3.54.1-r1` or later (the release for the CLI-only CVE-2026-119586, bead
`enhancedchannelmanager-4izbc`), alongside the BusyBox floor above. The
published 0.18.2-0266 images already carry all three fixed releases on both
architectures; see the
[advisory assessment](../../docs/design/stable-alpine-advisory-feasibility.md).

The component-compilation workflow `.github/workflows/alpine-native.yml`
("Alpine native compilation") runs only on manual `workflow_dispatch`; it no
longer runs on pull requests. Its comparison of each signed APK against the
pinned original CI image (`original-baselines.json`, `Dockerfile.baseline` and
the fetch/prepare/compare baseline scripts) was retired on 2026-11-28 by PO
decision because the pinned original artifacts expired. See the
[design record](../../docs/design/stable-alpine-owned-native.md#independent-original-image-comparison-and-native-arm-numerical-correction)
for what that comparison established historically.

The PO has deferred further advisory remediation while the containers are
finished. See [ADR-017](../../docs/adr/ADR-017-stable-alpine-runtime.md) and the
[advisory assessment](../../docs/design/stable-alpine-advisory-feasibility.md).
Building a local development image does not merge, publish or deploy it.

### Current delivery status

`0.18.2-0066` preparation follows the paired **0065** acceptance validated at
`84473c96`: both ECM platforms passed complete scans, 28 runtime checks each and
both bootstrap identities. The retained images carry source marker `89ad115a`;
see the [acceptance record](../../docs/design/stable-alpine-parity.md#current-delivery-status)
for exact image identities and successful CI runs. Fresh 0066 CI, independent
review, protected integration and verification of ECM/MCP `:dev` publication
remain required. Advisory deferrals and bounded source-closure limits above are
unchanged; neither this preparation nor the 0065 results authorize production.

## Historical incremental build and maintenance notes

The following records the earlier component-only phase. Statements about the
production path remaining unchanged describe that phase, not the integration
above; its bounded evidence and maintenance details remain applicable.

### Incremental owned Alpine library builds

> **Historical.** The Codec2/TwoLAME/Shine, JPEG XL and FFmpeg builders described
> below, with `Dockerfile.codecs`, `Dockerfile.libjxl`, `Dockerfile.ffmpeg`, their
> recipes, patches, smoke programs and the codec matrix, were removed in bead
> `enhancedchannelmanager-fvbx4`. See "FFmpeg is Alpine's package" above. The
> text is kept as the record of what was built and proven.

Tracks `enhancedchannelmanager-g3vd3`. The PO approved maintaining pinned,
reviewed Alpine-native sources/backports for seven library providers: Codec2,
TwoLAME, Shine, libxml2, librsvg, Speex and libjxl. libxml2 was later returned to
Alpine's signed package (2026-12-09, bead `enhancedchannelmanager-m8m42`; see
`docs/design/stable-alpine-owned-native.md`), leaving six; librsvg was later
removed (bead `enhancedchannelmanager-zazmk.3`). Separate builders also built
the existing signed FFmpeg and gosu contracts (gosu was replaced by Alpine's
su-exec in bead `enhancedchannelmanager-zazmk.2`). Native hosted AMD64/ARM64 CI is
in `.github/workflows/alpine-native.yml`. Production images remain unchanged;
component builds do not complete final-image packaging/source/security work.

### Inputs and maintenance

- `codecs.json` records exact upstream URLs, SHA256, sizes, configuration and
  ordered patches. Its full bytes are pinned in `scripts/build_alpine_codecs.py`;
  changes require updating/reviewing both. CLI inputs select locations and native
  target only, not versions, flags or alternative sources.
- All three upstream archives were downloaded and independently matched against
  the exact signed baseline source-RPM payloads. Live upstream latest-release
  responses on 2026-11-08 still reported these three versions. The recorded
  payload fixture was `backend/tests/fixtures/alpine/codec-sources.json`
  (removed with the builders).
- Codec2's install-binaries patch and Shine's GCC 15 prototype correction are
  retained byte-for-byte from those authenticated payloads. Each application
  requires exact whole-file before/after witnesses and zero fuzz. The Shine
  artifact contains mixed CRLF: its `.gitattributes` entry prevents byte-changing
  text normalization; the recipe verifies its original SHA256.
- No RPM binary, rolling feed, glibc compatibility library or alternative codec
  implementation is installed. Shared standard-library fetch/extract/ELF/hash
  utilities are reused from `build_native_runtime.py`; none of its SUSE package
  installation/build entrypoints is invoked.
- Keep ordinary stable APK updates intentional. This proof builder records its
  actual APK inventory/compiler, but **does not yet retain/authenticate the full
  builder APK/source closure** or make mutable APK feeds reproducible.

### Disposable native x86 proof

Use a new content-addressed cache directory with the three original archives
named by their `sha256` in `codecs.json`. Independently verify their bytes against
the reviewed pins before populating it. The builder rehashes cache objects again;
invalid existing cache bytes fail rather than falling back to a fetch.

```sh
docker buildx build --platform linux/amd64 --progress plain \
  --build-context owned-cache=/absolute/owned/cache \
  --file docker/alpine-native/Dockerfile.codecs \
  --output type=local,dest=/absolute/new/proof-output .
```

Use `linux/arm64` only on an actual native ARM runner. The helper rejects a
machine/target mismatch and wrong release; this does not independently detect
emulation. Native runner placement remains an operational requirement.

`Dockerfile.codecs` checks the repository policy before installing build tools.
Compilation runs with `--network=none` from the supplied original archives. The
helper also checks actual stable repository files, disjoint/new work paths,
metadata versions, architecture, SONAME, musl-only direct dependencies and absence
of RPATH/RUNPATH. The only direct dependency observed in all three x86 products is
`libc.musl-x86_64.so.1`. Additional providers require explicit review, not an
expanded permissive match.

| Output | Scope |
|---|---|
| `root/` | Selected shared-library families and original COPYING notices only; no compiler or unrelated system tree |
| `sdk/` | Builder-only installed headers, pkg-config files and optional tools; never copy this whole tree into the runtime |
| `sources/` | Original archives, retained patches and actual helper/config/smoke recipe |
| `smoke/` | Deterministic input's Codec2 encoded/decoded vectors, TwoLAME MP2 and Shine MP3 for paired comparison |
| `build-output.json` | `BUILT_API_SMOKE_ONLY`, actual inventory/compiler, patched-source/file hashes and output/source/vector identity maps; **not** a runtime PASS |

TwoLAME's optional libsndfile frontend is not built. The baseline runtime had
`libtwolame0`, not that CLI or libsndfile. Codec2/Shine standalone programs remain
builder-only. This retains the baseline library integrations; final FFmpeg
configuration and required media behaviors must still be demonstrated separately.

### Verification and historical differences

`test_build_alpine_codecs.py` covers recipe/patch/smoke tampering, source-cache
corruption, repository and platform mismatch, unsafe locations, patch witnesses,
glibc/wrong-architecture dependencies, runtime paths and meaningful smoke output.
The glibc-denial regression also failed against an isolated dangerous mutant that
allowed `libc.so.6`; it is not merely a source-text assertion.

Two real x86 offline builds passed bounded public-API operations. Their vectors
match one another. The same C fixture against the actual `06cc4bf5` baseline
image produced byte-identical Codec2 encoded bytes, TwoLAME MP2 and Shine MP3.
However, **Codec2 decoded PCM differs at two of 2,560 signed 16-bit samples, by
one unit each**. An independent repeated baseline run is byte-identical to its
first run. Actual baseline loaded library paths/hashes were checked through
`/proc/self/maps`, not assumed from filenames.

That historical discrepancy is now corrected by source-level numeric selection,
with unchanged goldens: seven modes × five corpora and baseline-stream decoding
match exactly on native AMD64. `scripts/run_alpine_codec_matrix.py` repeats 70
fresh native processes against the pinned recorded corpus. ARM equality to that
AMD64 corpus is not independent old-ARM-baseline proof. No normalization or
tolerance is permitted. Earlier failed receipts above remain preserved.

Libjxl retains authenticated baseline 0.12.0/skcms sources, its original vendor
patch, JPEG transcoding and boxes. It checks all 105+9+1 baseline public exports,
original RGB24 bytes, JPEG reconstruction and native thread creation. FFmpeg
requires all three evidence contexts (`codec-evidence`, `security-evidence`,
`jxl-evidence`) and rehashes runtime products, sources **and SDK compiler inputs**.
Old receipts without SDK inventories cannot satisfy the new composition gate.

Prepare all nine remote inputs with `scripts/prepare_alpine_native_cache.py`.
Build JXL via `Dockerfile.libjxl` with a `jxl-cache` context before FFmpeg. For
the complete reproduction sequence, selected security backports, approvals and
remaining gates see [owned native design](../../docs/design/stable-alpine-owned-native.md).

`Dockerfile.packages` adds a separate build-only signed APK and offline
installation proof using all five component contexts. It exports only the APK,
public key and receipts, never its private key. Runtime trusted keys/repositories
must remain unchanged; delivered files must retain exact bytes and APK ownership.
Its installed FFmpeg check compares all five complete rare-input outputs and
six capability listings without replacing the existing production tests.
This package proof does not cover external APK source/advisory closure or the
complete application, persistence, trust-consumer and MCP-isolation matrix.

Native CI run `42524783410` passed this complete component/package/media path on
both hosted architectures. Its [durable receipt](../../docs/design/evidence/stable-alpine-native-packages-ci-20261108.json.gz)
records verified artifact identities and all installation/behavior gates. This
does not mark the production migration or independent old-ARM-baseline matrix
complete; those remaining gates are listed in the design document.

Detailed raw commands, downloads/signatures, both build records and paired/repeat
receipts: `/tmp/opencode/ecm-alpine-owned-native-20261108/`. Complete scanner,
final corresponding-source closure and independent review remain outstanding.
