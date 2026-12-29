# ADR-017: Standardize application images on stable Alpine

- **Status:** Stable-Alpine build integration implemented; paired 0065 acceptance validated at `84473c96`; 0066 verification, independent review and publication pending
- **Date:** 2026-11-07
- **Bead:** `enhancedchannelmanager-2ixgf`
- **Tier:** ECM/MCP home-lab; image publication small-team. Effective scope: small-team.
- **Supersedes:** The openSUSE Tumbleweed target in [ADR-015](ADR-015-wolfi-native-runtime.md), not its security, source-delivery or media-compatibility requirements.

## Decision

### Delivery priority update — 2026-11-10

The PO directed: **"lets get the alpine containers done, we can worry about
shoring up the security issues later."** Finish stable-Alpine container build
integration and functional compatibility first. Further advisory remediation is
deferred to the follow-ups recorded in the
[completed advisory assessment](../design/stable-alpine-advisory-feasibility.md);
do not expand the owned-package cohort merely to reduce advisory counts.

This changes implementation order, not historical evidence or existing
production security checks. Keep unsuppressed scans and HIGH/CRITICAL/reviewed-P1
promotion checks. A working development container is not publication approval,
and bounded source consumers must continue reporting their actual scope rather
than claiming full source or advisory acceptance. Compatibility, source
integrity, identity and isolation requirements remain in scope.

The PO explicitly directed: **"We shouldn't be using rolling repositories. We
should be making this standard on alpine."** ECM's runtime and native builders
will migrate to a supported **stable Alpine release**, aligned with the MCP
sidecar. The first availability survey targets **v3.24**; actual package/security
and musl compatibility evidence must validate that choice before final image use.

Use digest-pinned, release-qualified image references and explicitly selected
stable `main`/`community` repositories. Do not use `edge`, `testing`, unqualified
`latest` inputs, SUSE/Packman RPMs, mixed distribution libraries, or a glibc
compatibility layer to make a nominally Alpine image work.

This decision changes the platform target. It does **not** authorize silently
dropping codecs/input formats, ignoring advisories, relaxing source checks,
lowering coverage, changing application behavior, merging or deploying.

The PO additionally requires **100% compatibility: it must work identically**.
The [parity acceptance matrix](../design/stable-alpine-parity.md) makes that a
cutover requirement: compare equivalent scenarios on the same application source,
retain all existing contracts, and leave every unverified difference blocked.
Package availability or a green dependency scan alone cannot clear the migration.

### Owned-library maintenance decision

After the authenticated stable-package survey, the PO explicitly selected
**"Own builds"** for Codec2, TwoLAME, Shine, libxml2, librsvg and Speex. Maintain
pinned, reviewed Alpine-native source builds/backports where stable packages
cannot retain the existing media/security contracts. This accepts the additional
patch, advisory, source and notice maintenance; it does not approve a particular
unverified build, library downgrade or cutover. Track implementation in
`enhancedchannelmanager-g3vd3` and the source/scanner follow-ups linked from
`enhancedchannelmanager-2ixgf`.

**Amendment 2026-12-09:** libxml2 is no longer an owned build. Under PO decision
#18 (2026-11-26, no owned native providers) and the 2026-12-09 decision on
`enhancedchannelmanager-m8m42`, ECM uses Alpine's stable `libxml2` package
(`2.13.9-r5` or later), which carries every backport the owned build had.

Authenticated historical vendor source payloads may establish the exact baseline
upstream/patch identities. They do not authorize installing foreign RPM binaries
or enabling a rolling repository in an Alpine build. The first codec build uses
upstream archives whose hashes independently match those signed source payloads.

```mermaid
flowchart LR
    A[Digest-pinned stable Alpine inputs] --> B[Alpine-native Python and media builders]
    B --> C[Minimal ECM runtime]
    A --> D[MCP runtime on the same stable branch]
    C --> E[Native AMD64 and ARM64 verification]
    D --> E
    E --> F[Complete source, security and real isolation gates]
    F --> G[Protected review and verified publication]
```

### Amendment 2026-12-09: FFmpeg is Alpine's package

Bead `enhancedchannelmanager-fvbx4`, epic `enhancedchannelmanager-zazmk`. The
text above stays as the record of the earlier decisions. Where it conflicts
with this amendment, this amendment wins.

The PO decided that ECM installs Alpine v3.24's signed `ffmpeg` package
(community, `8.1.4-r0` or later) instead of its own FFmpeg 8.1.3 build. There
is no interim own-build bump. The vendor release closes 139 CVE IDs that the
owned build carried. Two earlier requirements are superseded for FFmpeg:

- **"Own builds"** no longer applies to FFmpeg, nor to the Codec2, TwoLAME,
  Shine and JPEG XL builds that existed only to feed it. They are removed.
  Speex is removed for the same reason: Alpine's ffmpeg does not link libspeex,
  no Alpine `speex` package is installed, and nothing else in the image needs
  it. CVE-2026-116741 therefore no longer applies to the image. librsvg was
  tracked separately in `enhancedchannelmanager-zazmk.3` and is removed by the
  amendment below. resdet and gosu stay owned (gosu was later replaced by
  Alpine's su-exec; see the 2026-12-10 amendment).
- **"100% compatibility: it must work identically"** is replaced, for FFmpeg,
  by the recorded corpus in `docker/alpine-native/ffmpeg-baseline.json`. Every
  capability the owned build registered is still required, except these
  accepted losses: Codec2, TwoLAME, Shine, GSM (libgsm), OpenJPEG, gme, Snappy
  (the HAP encoder), SVG input (librsvg), Speex (libspeex), lzma, GNU iconv, and
  byte-identical JPEG XL output from libjxl 0.12 (Alpine links libjxl 0.11).
  FFmpeg's native GSM, Speex, JPEG 2000 and HAP decoders remain. Decoded frames
  are still compared exactly; only the `#software:` line, which names the
  libavformat build, is ignored. The JPEG XL frame is the one exception:
  libjxl's output depends on the SIMD path it picks at run time, so that frame
  is compared within a recorded bound (exact header and size, each sample
  within one 8-bit step of the reference, in at most 38 of 768 samples).

FFmpeg now arrives like every other packaged APK: from the signed stable feed,
with its source, notice, SBOM and advisory records delivered through the
external-APK path. The gates require Alpine's package at or above `8.1.4-r0`,
require every split library package to be the same release, and refuse any
owned FFmpeg copy under `/usr/local`.

Alpine's build also enables surface the owned build did not have: capture
devices (ALSA, PulseAudio, V4L2, X11, framebuffer, KMS, OSS), network protocols
(SRT, RIST, SFTP, ZeroMQ, Blu-ray), a DVD-Video demuxer, and VA-API, VDPAU,
Vulkan and Intel QSV support. The `ffmpeg` package depends on every split
library, including `ffmpeg-libavdevice`, so these libraries cannot be left out
by choosing subpackages. ECM never admits them: every probe, preview and
playback subprocess passes explicit protocol and format whitelists, and
`backend/tests/unit/test_stream_probe_input_formats.py` fails if any of them
appears in a whitelist.

### Amendment 2026-12-09: librsvg is removed

Bead `enhancedchannelmanager-zazmk.3`, epic `enhancedchannelmanager-zazmk`. The
text above stays as the record of the earlier decisions. Where it conflicts
with this amendment, this amendment wins.

ECM built its own librsvg 2.63.4 (with 352 vendored Rust crates) only for its
own FFmpeg's SVG input. Alpine's `ffmpeg` package does not link librsvg, and no
other ECM component needs it: the Python dependencies have no SVG, Cairo or
image-rendering package, and no backend code loads it. Inside the image, the
only package that declared a dependency on `so:librsvg-2.so.2` was Alpine's
`glycin-svg` loader. It was installed only because the owned librsvg itself
pulled in `gdk-pixbuf`, which brings `libglycin` and its loaders. Under the
2026-12-09 decision to move owned providers to Alpine where it packages them,
an owned library that nothing needs is removed, not switched to Alpine's
`librsvg` 2.62.3-r0. CVE-2026-96889, which affects that package, therefore does
not apply to the image.

- The owned **security** component is gone: it last carried only librsvg. Its
  builder, recipe, smoke program, retained source-equivalence records and the
  vendored crate archive are deleted, with the `security-cache`,
  `security-builder` and `security-evidence` build stages. The signed
  `ecm-owned-native` package now binds only gosu and resdet (resdet alone
  since the 2026-12-10 su-exec amendment).
- With librsvg go 15 Alpine packages that only it pulled in: `cairo`,
  `cairo-gobject`, `pango`, `pixman`, `libxft`, `libxrender`, `gdk-pixbuf`,
  `shared-mime-info`, `libglycin`, `glycin-svg`, `glycin-image-rs`,
  `bubblewrap`, `libseccomp`, `libcap2` and `pkgconf`. Every package with a
  scan-gate floor stays, including `libxml2` and `libdav1d`, and so does
  `rav1e-libs`.
- The nested Rust source delivery now covers only `rav1e`, built with Rust
  1.95.0. The glycin origins, their Cargo.lock patch replay and Rust 1.96.0,
  which built only glycin, are retired. The three glycin ELFs were the only
  Rust ELFs without auditable dependency metadata, so the exception that
  reported them as gaps is gone: every selected Rust ELF must now carry it.

librsvg must not come back without review. The packager refuses any owned
librsvg or `rsvg-convert` file, the runtime gate fails if any installed APK,
owned provides entry, or library or tool file is librsvg, the scan gate fails
on a librsvg package name, provides entry or installed file, and the Rust
source verifier fails if a glycin source group returns. Admitting librsvg again
needs an amendment to this ADR and a change to those checks.

### Amendment 2026-12-09: BusyBox is Alpine's package

Bead `enhancedchannelmanager-zazmk.1`, epic `enhancedchannelmanager-zazmk`. The
text above stays as the record of the earlier decisions. Where it conflicts
with this amendment, this amendment wins.

On 2026-11-09 the PO approved an owned BusyBox 1.37.0 build because Alpine's
signed `busybox-1.37.0-r31` reproduced CVE-2025-60876 (wget accepts raw CR/LF
and other control bytes in the request target, so a caller-supplied URL can
inject request headers). That build applied Alpine's 44 patches plus two ECM
patches: the wget fix and a numeric-timezone fix for `date -d`. Under the
2026-12-09 decisions ("switch now, track the CVEs"; "move all now where they
package"), ECM now installs Alpine v3.24's signed `busybox`, `busybox-binsh` and
`ssl_client`, `1.37.0-r32` or later, from the stable main feed.

- **CVE-2025-60876 is vendor-unfixed and tracked, not waived** (bead
  `enhancedchannelmanager-yoq8i`). Alpine's 3.24 `1.37.0-r32` APKBUILD
  carries no wget fix, its secdb lists none, and Alpine's tracker marks every 3.24 and edge release `fixed: false`. ECM does
  not run BusyBox `wget` or `ssl_client`: no backend code, entrypoint,
  healthcheck or scheduled task calls them (the healthcheck and the backend
  use Python's `urllib`/HTTP clients), and neither GNU wget nor curl is
  installed. An operator who runs `wget` inside the container with an
  untrusted URL is exposed until Alpine ships a fix; then the floor is raised.
- **The numeric-timezone `date` patch is dropped.** ECM installs GNU
  `coreutils`, which takes over `/bin/date` from BusyBox (`apk info --who-owns
  /bin/date` reports `coreutils`), and nothing in ECM runs `date`.
- The `busybox-*` build stages, `docker/alpine-busybox/` (manifest, patches,
  static-source graph, signed witnesses, source-replay plan), the
  `alpine-busybox.yml` workflow and the owned BusyBox builder, installer,
  probe, cache and source-replay scripts are removed. The real signed r31
  index and APK witnesses that the generic APK/source verifier tests use are
  kept as test fixtures only. BusyBox was never part of `ecm-owned-native`,
  which still binds gosu and resdet; the owned-evidence copier and verifier now
  cover that package alone, and BusyBox's source comes through the external APK
  source delivery like every other packaged APK.

The owned build must not return unreviewed. The runtime gate requires all
three packages from origin `busybox` at one plain Alpine release at or above
`1.37.0-r32` (the owned `1.37.0_p20261109-r0`, which apk orders above r32, does
not match), each with the aports commit Alpine's builder stamps, requires
`/bin/busybox`, `/bin/sh` and `/usr/bin/ssl_client` to belong to those
packages, and fails on any owned BusyBox receipt, source tree, signing key or
`/usr/local` copy. The scan gate requires the same package set and floor, and
the source gates leave only `ecm-owned-native` as an owned subject. Admitting an
owned BusyBox again needs an amendment to this ADR and a change to those
checks.

### Amendment 2026-12-10: su-exec replaces gosu

Bead `enhancedchannelmanager-zazmk.2`, epic `enhancedchannelmanager-zazmk`. The
text above stays as the record of the earlier decisions. Where it conflicts
with this amendment, this amendment wins.

ECM built gosu 1.19 itself, with a pinned `golang` builder image, the Go source
tarball and gosu's vendored Go modules, because Alpine's `gosu-1.19-r6` embeds
go1.26.9 and old `golang.org/x/sys` and `moby/sys/user` modules (Trivy reports a
HIGH, CVE-2026-111943, which fails the image gate). Keeping the owned build
meant chasing every Go standard-library advisory (beads
`enhancedchannelmanager-udo2d`, `enhancedchannelmanager-zazmk.5`, and the
tracking beads `enhancedchannelmanager-antg0` and
`enhancedchannelmanager-pqo4j`). On 2026-12-10 the PO chose Alpine v3.24's
signed `su-exec` package instead: a 13.8 KiB C program from the stable `main`
feed with the same exec semantics, and no Go. Under PO decision #18 (no owned
native builds where Alpine packages them) ECM keeps building resdet only.

- The image installs `su-exec` `0.3-r0` or later (origin `su-exec`, MIT,
  `/sbin/su-exec`) from the stable feed. Every privilege drop in
  `backend/entrypoint.sh` uses it: the config write probe, the MCP projection
  write probe, the application import probe and the final
  `exec su-exec appuser "$ECM_UVICORN" ...`.
- Behavior was compared on the real images, gosu in 0.18.2-0200 against
  su-exec in the new build. Both exec in place (uvicorn is PID 1 and receives
  `docker stop`'s SIGTERM directly), set the target uid and gid, set `HOME`
  from the passwd entry (`/home/appuser`; `/` for an unlisted numeric uid),
  keep the rest of the environment, accept `user` and numeric `uid:gid`, add
  the supplementary groups `/etc/group` lists for the user, propagate the
  command's exit status, and exit 1 for an unknown user or a missing command.
  One difference: su-exec also lists the primary gid in the kernel's
  supplementary group list (`Groups: 1000` in `/proc/<pid>/status`, where gosu
  showed none). The process already has that gid, so it gains no access; `id`
  output is identical.
- Removed: the `gosu-builder` (golang base) and `gosu-evidence` stages, the
  packager's gosu input, `docker/alpine-native/Dockerfile.gosu`, `gosu.json`,
  `scripts/build_alpine_gosu.py`, its tests and the `alpine-native.yml` gosu
  step. `ecm-owned-native` binds resdet only, so the image no longer carries
  `/usr/local/bin/gosu`, its Go and module notices, its owned receipt, or the
  41 MiB of delivered gosu sources (the Go source tarball and the vendored
  modules). Nothing else in the build graph uses Go. The historical SUSE
  recipe under `docker/native/` and its regression tests keep their gosu
  records; they are not an Alpine build input.
- The Go standard-library findings Trivy reported on gosu leave the image with
  it (CVE-2026-97050 is the one 0.18.2-0200 still carried; bead `pqo4j`). The
  Alpine `gosu-1.19-r6` findings tracked in bead `antg0` never ship.

gosu must not return unreviewed. The build proves `su-exec 1571:1572` and
`su-exec appuser` give the expected ids and that no `gosu` is on `PATH`. The
runtime gate requires `su-exec` from origin `su-exec` at a plain Alpine release
at or above `0.3-r0` with the aports commit Alpine's builder stamps, requires
`/sbin/su-exec` to belong to it, and fails on any installed package or any path
anywhere in the image whose name contains `gosu`. The scan gate requires the
same package and floor, refuses a `gosu` package, and refuses any Go binary in
an Alpine image (Go inventory used to be required because gosu was the only Go
binary). The packager refuses an owned `gosu` component or artifact. Admitting
gosu or another Go binary again needs an amendment to this ADR and a change to
those checks.

### Amendment 2026-12-24: vendor fixes for GLib, BusyBox and the SQLite CLI

Beads `enhancedchannelmanager-4izbc.3`, `enhancedchannelmanager-yoq8i` and
`enhancedchannelmanager-4izbc`. The text above stays as the record of the
earlier decisions. Where it conflicts with this amendment, this amendment wins.

Alpine v3.24 shipped fixes for three advisories ECM was waiting on under the
vendor-only policy: GLib `2.88.4-r1` (CVE-2026-58016), BusyBox `1.37.0-r35`
(CVE-2025-60876) and SQLite `3.54.1-r1` (CVE-2026-119586, whose patch changes
only the CLI's `shell.c`). ECM adopts them without an owned build:

- **BusyBox.** The ECM `runtime-base` and the MCP image install
  `'busybox>=1.37.0-r35'`. The ECM runtime and scan gates require
  `busybox`, `busybox-binsh` and `ssl_client` at one plain Alpine release at
  or above `1.37.0-r35`. CVE-2025-60876 is no longer vendor-unfixed.
- **GLib.** GLib comes from the base image's dependency graph, not from an
  explicit `apk add`. The ECM scan gate requires `glib` `2.88.4-r1` or later,
  as it already did for `libuuid` and `musl`. The MCP image has no GLib.
- **SQLite.** The ECM scan gate requires `sqlite-libs` `3.54.1-r1` or later,
  and the MCP image installs `'sqlite-libs>=3.54.1-r1'`. Neither image ships
  the `sqlite` CLI package that CVE-2026-119586 affects; the floor follows the
  vendor's fixed release.

The published 0.18.2-0266 `dev` images (GIT_COMMIT `913695373`) already carry
the fixed releases on linux/amd64 and linux/arm64 in both images; the installed
APK databases, read from never-started containers, are recorded in
[`stable-alpine-advisory-feasibility.md`](../design/stable-alpine-advisory-feasibility.md).
`scripts/alpine_tracked_advisories.json` acknowledges the three records, so the
Alpine Advisory Watch reports them `ACKNOWLEDGED_FIXED`, and it warns if Alpine
ever withdraws one.

## Why change

The previous security remediation selected Tumbleweed to obtain a sufficiently
current native-library graph while preserving existing media support. Actual
cold CI subsequently exposed removed base manifests, exact binary/source RPMs
and repository metadata. Fixing each expired mirror/object is not an acceptable
long-term platform strategy for this deployment.

The existing CA repair already installs official fixed certificates on both
architectures; this is a platform/reproducibility decision, not a reason to
replace trust verification or suppress the old advisory.

**Stable is not immutable.** A versioned Alpine repository still receives package
updates and can replace old revisions. A pinned base digest does not freeze a
later `apk add`/`apk upgrade`. Keep intentional patch updates and retain the exact
selected APKs, indexes and corresponding source/packaging inputs where necessary
for repeatable cold builds. Do not recreate the same expired-input problem with
different package suffixes. No new artifact service is chosen by this ADR.

## Phase 1: Prove and implement the replacement

1. Survey real stable APK indexes and vendor security data separately for
   x86_64/aarch64. Survey all 74 Python pins against actual CPython 3.12 musllinux
   distributions; old manylinux wheel receipts do not transfer to musl.
2. Preserve the signed FFmpeg source and approved RTSP patch. Prefer stable
   distro library packages; source-build unchanged approved upstream components
   only where actual evidence requires it, with explicit provenance and review.
   Do not select a vulnerable stock FFmpeg just to avoid a native build.
3. Exercise the real backend imports, SQLite, TLS/ACME, FFmpeg probing/relay/
   previews, rare software inputs, resdet, signals/cancellation and identity
   remapping. GNU-versus-BusyBox behavior must be tested rather than assumed.
4. Replace RPM-specific inventory/source/scan bindings with APK-specific checks
   derived from actual images. Preserve exact config/platform/rootfs binding,
   inventory completeness, source/notices and unsuppressed advisory detection.
   An RPM package count is not a portable security floor; an empty APK report
   must never pass because an old RPM assertion was simply removed.
5. Run native AMD64 and ARM64 full-image checks, both bootstrap identities,
   complete scans, full application gates and real Compose MCP isolation on the
   actual candidate. Require independent review before protected integration.

The initial targeted feasibility spike was evidence only, not a published runtime
or a passing migration. Current delivery evidence and its limits are recorded below.

## Phase 2: Keep stable builds maintainable

Use deliberate stable-release/base-digest and security-package refreshes, bounded
input retention and ordinary dependency/source tooling. Document rebuild/update
commands. Re-run both architectures on changes. Avoid introducing a new registry,
snapshot service or generalized packaging framework unless the actual retained
input set demonstrates a need.

## Enforcement and current limits

- `scripts/alpine_repository_policy.py` now checks actual Alpine release and
  repository files, rejecting `edge`, `testing`, cross-release/mixed/tagged feeds,
  missing/duplicate feeds and alternate endpoints. Its 26 regressions passed
  after the initial RED run, and it ran successfully read-only/offline against
  an existing immutable MCP image's actual `3.24.4` files. The fixture records
  that image identity rather than inventing a repository response.
- The root `Dockerfile` now composes the self-contained stable-Alpine build graph,
  including repository-policy checks, and MCP uses the aligned stable base.
  Stable feeds remain mutable; this is not complete builder/source closure.
- Paired native 0065 ECM candidates passed complete scans, 28 runtime checks each
  and both bootstrap identities in the acceptance validated at `84473c96`.
  Their embedded image source marker is `89ad115a`, not the validation head.
  See the [acceptance record](../design/stable-alpine-parity.md#current-delivery-status)
  for exact identities, CI runs and scope. Earlier SUSE successes and incremental
  Alpine failures remain historical evidence, not substitutes for these results.
- Preparation of `0.18.2-0066` does not inherit an exact-SHA native pass or
  publication result. Fresh CI, independent review, protected PR #1064 integration
  and verification of both ECM/MCP `:dev` publications remain required under
  `enhancedchannelmanager-2ixgf.3`. Advisory follow-ups above remain deferred;
  source checks remain bounded and production promotion checks are unchanged.
- Preserve draft #1063, all earlier owning branches and unrelated work. The
  migration starts in a separate checkout at committed `06cc4bf5`.

## Exit and unresolved decisions

Alpine is the accepted target, not one option awaiting another distribution vote.
If a stable package or musl/native source gap prevents a safe feature-complete
image, report the exact gap and the smallest Alpine-compatible correction.
Do not silently fall back to rolling/edge repositories or narrow supported media.
Deployment rollback remains an explicit operator action to a previously verified
immutable image; it is not permission to republish an affected historical image.
