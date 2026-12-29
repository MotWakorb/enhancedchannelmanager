# Stable-Alpine advisory remediation feasibility

Assessment date: **2026-11-10**. Tracks `enhancedchannelmanager-4izbc` and
`enhancedchannelmanager-da8kc`. This is an investigation, **not implemented fixes,
vulnerability clearance, release approval or a change to any gate**.

## Result

All **19** original package findings were investigated. **13 have concrete
upstream code/release remediation paths**: two coreutils findings, GLib and ten
SQLite library findings. They still need maintained Alpine builds/backports and
tests; a source patch is not a verified runtime fix.

The other six need a different disposition:

- One SQLite CLI finding concerns an executable absent from both candidate
  inventories. That is a bounded component-applicability result, not a global
  exemption for SQLite or for operators using external recovery tools.
- `chroot` and three GNU tar findings require usage/security-boundary review;
  they are not resolved by the available stable packages. GNU tar has upstream
  hardening work, but a complete compatible correction series was not established.
- The Cairo reference does **not** establish a fix for the reported assertion.

The four owned package subjects were also investigated. Three are products of
one BusyBox source build; the fourth is an aggregate of six native component
groups. Expanding those groups exposed additional **tracker records**, not a new
claim of additional exploitable vulnerabilities: 11 FFmpeg records already have
corrected code in the pinned source, eight libxml2 records have existing reviewed
backports, and two further libxml2 recursion issues have upstream correction
candidates requiring adaptation. The separate xmlcatalog shell correction also
exists, but its complete upstream patch does not apply to the retained old test
layout. None of the four owned subjects is silently removed from the pending set.

> **Update 2026-12-09 (bead `enhancedchannelmanager-fvbx4`).** FFmpeg is no
> longer an owned component. ECM installs Alpine v3.24's signed `ffmpeg` package,
> `8.1.4-r0` or later, so its advisories are the vendor package's, tracked like
> every other packaged APK. See [FFmpeg after the switch to Alpine's
> package](#ffmpeg-after-the-switch-to-alpines-package). The `ecm-owned-native`
> aggregate now binds three component groups: security libraries, gosu and
> resdet. The FFmpeg section below is kept as the record of the owned 8.1.3
> build.

> **Watching for vendor fixes (bead `enhancedchannelmanager-da8kc`).** The
> advisories still waiting on an Alpine fix are listed, with their tracking
> beads, in `scripts/alpine_tracked_advisories.json`. The daily **Alpine
> Advisory Watch** workflow runs `scripts/report_alpine_advisory_fixes.py`,
> which compares that list with Alpine v3.24's secdb and current package
> versions and raises a warning when Alpine marks one fixed (or lists it as not
> affected, which is not a fix). It only reports; it never fails and gates
> nothing. When Alpine fixes a tracked record, adopt and verify the fix under
> its bead, then remove the record or set its `acknowledged_fixed_version`.

> **Update 2026-12-24 (beads `enhancedchannelmanager-4izbc.3`,
> `enhancedchannelmanager-yoq8i` and `enhancedchannelmanager-4izbc`).** Alpine
> v3.24 shipped vendor fixes for three tracked records: GLib `2.88.4-r1`
> (CVE-2026-58016), BusyBox `1.37.0-r35` (CVE-2025-60876) and SQLite
> `3.54.1-r1` (CVE-2026-119586). The 3.24-stable APKBUILDs list each under
> `secfixes`, and so does the v3.24 main secdb. The three records now carry
> `acknowledged_fixed_version` in `scripts/alpine_tracked_advisories.json`, and
> the watch reports them `ACKNOWLEDGED_FIXED` with no warnings. Both images now
> require the fixed releases: `busybox>=1.37.0-r35` in the ECM and MCP
> Dockerfiles and in the ECM scan and runtime gates; `glib` `2.88.4-r1` and
> `sqlite-libs` `3.54.1-r1` in the ECM scan gate
> (`scripts/check_native_image_scan.py`); and `sqlite-libs>=3.54.1-r1` in the
> MCP Dockerfile, enforced by `scripts/check_mcp_supply_chain.py`.
>
> The published `dev` images for build 0.18.2-0266 (GIT_COMMIT `913695373`)
> already carry the fixed releases on both architectures. The four images were
> pulled by digest, and `/lib/apk/db/installed` was copied out of a created,
> never-started container (`docker create`, `docker cp`). The arm64 images were
> not executed.
>
> | Image | Platform | Manifest digest | `glib` | `busybox`, `busybox-binsh`, `ssl_client` | `sqlite-libs` |
> | --- | --- | --- | --- | --- | --- |
> | ECM | linux/amd64 | `sha256:8c86d859e380c82c3985f497a5ae155769eadf42e37dfa9e284ee3a77c7fed00` | `2.88.4-r1` | `1.37.0-r35` | `3.54.1-r1` |
> | ECM | linux/arm64 | `sha256:e83ab4592974f5edddf5d9104f0c400bd2bd18b05718939d4f5735f9f678b356` | `2.88.4-r1` | `1.37.0-r35` | `3.54.1-r1` |
> | MCP | linux/amd64 | `sha256:07841dcc42636d59874126f414367e5fc475c61fff19ac6cc029648252797185` | not installed | `1.37.0-r35` | `3.54.1-r1` |
> | MCP | linux/arm64 | `sha256:a381078ced7d7f47192d59b827fc44d9b70a72c6c867597b44f2c11d8aacb00a` | not installed | `1.37.0-r35` | `3.54.1-r1` |
>
> Every installed record carries Alpine's aports commit: `glib` `5f610f5e`,
> `busybox` `6886ccb0` and `sqlite-libs` `89bcb58d`, the same on both
> architectures and in both images. No image has the `sqlite` CLI package. This
> is package-identity evidence; no per-CVE regression or exploit test was run.
> The 0.18.2-0266 images were built under the old `busybox>=1.37.0-r32` floor,
> so the raised floors first apply to the next build.

## Evidence and limitations

- Native CI run [42753734801](https://github.com/MotWakorb/enhancedchannelmanager/actions/runs/42753734801)
  built both full candidates from merge checkout `c0f042545a721aa75f5bb267cda4ef83d9ca6ceb`.
  The GitHub commit object confirms PR head `e3457bf6` as a parent. Both original
  artifact ZIPs were independently SHA256-checked before reading regular members.
- Both actual 122-row query/database captures still match all 19 original records
  in the retained `2026-11-10T04:02:23Z` advisory snapshot. This is a historical
  snapshot comparison, not a fresh time-valid release gate.
- All four newly fetched stable main/community APK indexes passed native `apk
  verify` with architecture-specific, hash-reviewed official keys. Cross-arch
  signature verification is **not ARM execution**. No runtime trust was changed.
- Both architectures' current stable feeds still offer cairo `1.18.4-r1`,
  coreutils `9.11-r0`, GLib `2.88.1-r1`, sqlite-libs `3.53.4-r0` and tar
  `1.35-r5`. Merely rebuilding with `apk upgrade` does not resolve these findings.
- Local native AMD64 Python loaded `/usr/lib/libsqlite3.so.3.53.4`. Its complete
  library SHA256 matches the newly signature-verified APK, whose compressed
  control checksum and source commit match the current PR candidate's installed
  record and signed index. FTS3/4/5, FTS3 parentheses, R-Tree and session features
  are enabled. This is exact-byte supplementary runtime evidence, **not execution
  inside the final CI image or an ARM feature probe**.
- Only trusted inspection/patch tools and ordinary in-memory SQLite introspection
  were run. No exploit payload, provider binary, downloaded build recipe or
  upstream regression suite was executed for this assessment. Source dry runs
  and source-context checks must not be reported as runtime regression passes.

Exact hashes, observations and retention paths are recorded in
[`evidence/stable-alpine-advisory-feasibility-20261110.json`](evidence/stable-alpine-advisory-feasibility-20261110.json).
The companion `.receipts.json.gz` retains original UTF-8 proof records, including
both actual query/database captures, so the bounded assessment does not depend
solely on transient local logs. Raw upstream bodies/source archives and complete
native artifact ZIPs remain separately hash-bound at the recorded retention root.

## Original 19 findings

### Cairo, coreutils and GLib

| Advisory | Observed code / applicability | Can it be fixed? |
|---|---|---|
| **CVE-2025-50422**, Cairo | Report concerns `_cairo_ft_unscaled_font_fini`. Referenced [MR 621](https://gitlab.freedesktop.org/cairo/cairo/-/merge_requests/621) is open/unmerged and changes rectangular tessellation for Poppler issue **1579**, not the reported font assertion/issue **1591**. Poppler is absent from the candidate, but Cairo itself is present and used transitively. | **Unresolved.** Do not apply this unrelated patch or declare Cairo safe because Poppler is absent. Need the actual assertion's lifetime/root-cause analysis or a matching maintainer correction and regression. |
| **CVE-2016-2781**, coreutils | Requires `chroot --userspec` with a shared controlling terminal/session. ECM's Python/shell callsite survey found no `chroot` invocation; identity switching uses su-exec (gosu before bead `enhancedchannelmanager-zazmk.2`). This is not whole-image non-reachability proof. | **Operational mitigation; no verified universal package fix.** Keep untrusted child execution away from a privileged shared terminal, and review session/TTY isolation. Do not assume the container host disables TIOCSTI, or silently change CLI semantics under the compatibility contract. |
| **CVE-2026-56391**, coreutils | `uniq.c` in the exact 9.11 archive retains the incorrect fixed-pointer scan. | **Yes:** upstream [`d64e35a8`](https://git.savannah.gnu.org/cgit/coreutils.git/commit/?id=d64e35a8a4c0e4608321433e0d84d917e4e36371). Code hunk applies with fuzz zero. Port and run the original tests with real musl multibyte locales; no test skipping as a substitute. |
| **CVE-2026-56392**, coreutils | `unexpand.c` retains overflow-prone allocation. Subsequent upstream corrections also address wide blanks and negative-width whitespace, explicitly including musl. | **Yes:** use the reviewed sequence [`b60a159f`](https://git.savannah.gnu.org/cgit/coreutils.git/commit/?id=b60a159fdc5bfcf9988d3a4cb6f53abe8ad5d35d), [`4ade9cf7`](https://git.savannah.gnu.org/cgit/coreutils.git/commit/?id=4ade9cf77f6c7b39e3fdc5ce97a778f8e294694c), [`52e5694f`](https://git.savannah.gnu.org/cgit/coreutils.git/commit/?id=52e5694f4136b34e12e5e7997949bbc63430cbba), not just the first allocation change. All three code hunks apply sequentially with fuzz zero. Full tests/NEWS integration and native regression proof remain. |
| **CVE-2026-58016**, GLib | Exact 2.88.1 source has the incorrect `<node>` parent condition. No direct D-Bus parser call was found in ECM application code; native/transitive users remain a separate question. | **Yes:** upstream [`c9da977c`](https://gitlab.gnome.org/GNOME/glib/-/commit/c9da977c178fbfc0e4caf99f9fdf5dc433d6fcc2), with companion [`656ad458`](https://gitlab.gnome.org/GNOME/glib/-/commit/656ad4582cb1d7a7fa8bafe3ce8aec6aa3c17da0). Assertions alone are not the fix. Parser code applies, but the complete test patch has a registration-context conflict in this source release. Port the registration rather than dropping the upstream regression. **Update 2026-12-24: vendor-fixed.** Alpine v3.24 `glib-2.88.4-r1` carries `CVE-2026-58016.patch` (3.24-stable APKBUILD and secdb `secfixes`). The published 0.18.2-0266 ECM image runs it on both architectures, and the scan gate requires `2.88.4-r1` or later (bead `enhancedchannelmanager-4izbc.3`). The MCP image ships no GLib. |

The coreutils probes above intentionally applied **code hunks only** to
disposable source files. They do not assert that whole upstream patches/tests
were ported. The GLib probe selected the two exact regular archive targets:
the maintained full-tree extractor rejected unrelated parent-relative test
symlinks and was **not weakened**. No provider source was executed.

### SQLite: one library remediation can address ten findings

The retained 3.53.4 source lacks the corrections below. The official
[3.54.1 source release](https://sqlite.org/releaselog/3_54_1.html) contains the
corrected code examined here; archive `VERSION` and `manifest.uuid` match that
primary release's source ID. Eight corrections pass reverse code-context
checks; CTE depth and joined-column authorization were additionally inspected
where later upstream edits change patch context. The authorization remedy must
include the follow-up correcting the initial incomplete fix.

| Advisory | Issue | Verified upstream correction / disposition |
|---|---|---|
| **CVE-2026-119371** | CTE recursion depth | [`e6ff280c`](https://github.com/sqlite/sqlite/commit/e6ff280c839fdfc7418fd5add12e8f32702a17fb); 3.54.1 has nesting checks plus subsequent cursor-depth hardening. |
| **CVE-2026-119372** | FTS3/4 snippet use-after-free | [`a87bd247`](https://github.com/sqlite/sqlite/commit/a87bd2471a9c0606e78d3c3678bcd9cecaa0e731). |
| **CVE-2026-119373** | FTS5 row-list merge overflow | [`e1c9934f`](https://github.com/sqlite/sqlite/commit/e1c9934f9f11a499029abb020ea715a08970da80). |
| **CVE-2026-119374** | FTS5 secure-delete overflow | [`d9de6eed`](https://github.com/sqlite/sqlite/commit/d9de6eedbe918c074c7556400fa21df5960704d9). |
| **CVE-2026-119375** | WAL page-size memory disclosure | [`e5bf1198`](https://github.com/sqlite/sqlite/commit/e5bf119821f25be1d7f10ef0a2edbe175289166e). |
| **CVE-2026-119376** | COLLATE expression depth | [`d54522a5`](https://github.com/sqlite/sqlite/commit/d54522a5b832422ab893a1e9fa7a99ab314ea4e2). |
| **CVE-2026-119377** | Joined-column authorizer bypass | Both [`7ff247c5`](https://github.com/sqlite/sqlite/commit/7ff247c5b9ead3ad8a69c26d3fd264878e127237) and correcting follow-up [`5694c3bb`](https://github.com/sqlite/sqlite/commit/5694c3bb2a6a40770ecd2f65910eea756734dfd8). Old 3.53.4 context needs adaptation for a backport; prefer validating the complete corrected release rather than copying one hunk. |
| **CVE-2026-119378** | R-Tree use-after-free | [`d21bd37c`](https://github.com/sqlite/sqlite/commit/d21bd37c7cfc1b85b17a6703555f0926b6236e04). |
| **CVE-2026-119379** | Session changeset overflow | [`64459c87`](https://github.com/sqlite/sqlite/commit/64459c87cc702d600704fb77ee40ca1782398a52). |
| **CVE-2026-119591** | Count-of-view optimization depth | [`eff50a06`](https://github.com/sqlite/sqlite/commit/eff50a067c55f972909e7780e506e91382d08de2). |
| **CVE-2026-119586** | C CLI `.recover` command injection | **Not fixed by claiming 3.54.1:** the advisory covers the CLI through that release. Both candidate captures contain `sqlite-libs`, not the `sqlite` CLI package, and owned payload inventories contain no replacement CLI. ECM does contain operator recovery advice in `backend/database.py`; absence in the image is not clearance for an externally installed tool or an unsafe recovery pipeline. **Update 2026-12-24: vendor-fixed in the CLI.** Alpine v3.24 `sqlite-3.54.1-r1` adds `CVE-2026-119586.patch`, which changes only `shell.c`, the CLI's source. `sqlite-libs-3.54.1-r1` is the same library code rebuilt. Neither image ships the `sqlite` package, and both now require `sqlite-libs` `3.54.1-r1` or later. The record is acknowledged (bead `enhancedchannelmanager-4izbc`). The recovery advice still applies: an external `sqlite3` CLI older than the fix remains affected. |

**Recommended library approach:** a reviewed same-ABI, feature-preserving
Alpine-native SQLite build from the complete corrected release, or an Alpine
maintainer backport delivering equivalent corrections. Stable 3.24 currently has
no such package in the inspected feeds. This would be an **additional owned
provider requiring explicit maintenance approval**, not an authorized change in
this investigation. Do not mix edge repositories or change the 74 Python pins.

Keep the existing FTS3/4/5, session, R-Tree and other compile options. Bind the
library actually loaded by Python, not only an executable's version string.
Native verification must cover database/WAL compatibility, migrations, concurrency,
and both current and legacy backup/restore paths. In particular,
`backend/routers/backup.py:_validate_legacy_journal_db` opens an imported database
and runs `PRAGMA quick_check`; that check is **not** a memory-safety boundary for
the SQLite parser itself. Restore authentication reduces exposure but does not
make an untrusted database harmless. No attacker-controlled SQL endpoint was
demonstrated by this investigation.

### GNU tar

| Advisory | What the primary evidence establishes | Feasible response |
|---|---|---|
| **CVE-2025-45582** | GNU maintainer [states the reported repeated-extraction pattern is documented misuse](https://lists.gnu.org/archive/html/bug-tar/2025-08/msg00012.html). | Enforce independent fresh directories and safe extraction policy for untrusted inputs. Upstream openat2 hardening exists, but no complete compatible backport was validated here. A disputed classification is not an automatic waiver. |
| **CVE-2026-18477** | [Red Hat](https://access.redhat.com/security/cve/CVE-2026-18477) identifies incremental restore's rename race and explicitly says a fresh directory alone is insufficient. | Avoid untrusted incremental restores and attacker-writable restore trees. Source-level repair needs reviewed descriptor-relative rename/confinement handling and the complete relevant upstream chain, not just a path-prefix check. |
| **CVE-2026-18508** | [Red Hat](https://access.redhat.com/security/cve/CVE-2026-18508) limits the reported boundary failure to `--one-top-level`; it is not a sandbox. | Do not rely on that option as confinement. Upstream history contains openat2 work, a later draft and a reverted incremental/top-level change. Do not cherry-pick an unverified draft as a finished fix. |

The application callsite survey found Python `tarfile` use, not a GNU tar
extraction invocation. That distinguishes affected components; it is not proof
that the installed GNU tool is safe for every operator or indirect workflow.
Fetching two identified upstream patch bodies failed due to network errors;
their log titles/IDs alone do not establish a complete correction. Those failures
are retained rather than reported as “no fix exists.” GNU semantics cannot be
silently removed or replaced with BusyBox behavior to make the finding disappear.

## Four owned package subjects

**Update 2026-12-09 (bead `enhancedchannelmanager-zazmk.1`):** `busybox`,
`busybox-binsh` and `ssl_client` are no longer owned subjects. ECM installs
Alpine's signed `1.37.0-r32` or later (`1.37.0-r35` or later since bead
`enhancedchannelmanager-yoq8i`, 2026-12-24), and their advisories are scanned
against the real Alpine version. The table below is the record of the owned
build; the BusyBox disposition is in the next section.

| Subject | Investigation result | Remaining work |
|---|---|---|
| `busybox` | Existing reviewed owned source corrects **CVE-2025-60876**. Paired native receipts bind the source recipe, signed package and existing runtime checks. | Advisory consumer must resolve the real upstream source and correction witnesses instead of comparing the synthetic package version to an official version string. Existing source/compiler/complete-advisory obligations remain. |
| `busybox-binsh` | `/bin/sh` is the signed link into that same BusyBox build, not an independent unknown shell source. | Join its exact signed link/provider and shared source disposition; do not create a blanket name exemption. |
| `ssl_client` | Companion output from the same original BusyBox recipe, separately signed and installed. | Bind the separate payload and its actual crypto dependency versions; a wget correction alone is not complete TLS/advisory clearance. |
| `ecm-owned-native` | Both candidate artifacts bind six component groups and exact raw receipts: codecs, security libraries, JPEG XL, FFmpeg, gosu and resdet. Since bead `enhancedchannelmanager-fvbx4` it binds three: security libraries, gosu and resdet. Since beads `enhancedchannelmanager-zazmk.3` and `enhancedchannelmanager-zazmk.2` it binds resdet alone; gosu is replaced by Alpine's `su-exec`, so no Go binary or Go standard-library advisory remains in the image. | Evaluate actual component versions/patches and bundled/static dependencies. One aggregate package's synthetic version cannot stand in for all component advisory coverage. |

### BusyBox after the switch to Alpine's package

Bead `enhancedchannelmanager-zazmk.1`, PO decision 2026-12-09 ("switch now,
track the CVEs"). The owned 1.37.0 build is removed; the image runs Alpine's
`busybox`, `busybox-binsh` and `ssl_client`, `1.37.0-r32` at the switch and
`1.37.0-r35` or later since bead `enhancedchannelmanager-yoq8i` (2026-12-24).

| Record | Disposition |
| --- | --- |
| CVE-2026-140044 | Vendor-fixed in `1.37.0-r32` (APKBUILD and secdb `secfixes`); ECM requires `1.37.0-r32` or later. |
| CVE-2025-60876 | **Vendor-fixed in `1.37.0-r35`** (3.24-stable APKBUILD and secdb `secfixes`, checked 2026-12-24); ECM requires `1.37.0-r35` or later in both images, and the record is acknowledged. Until then it was vendor-unfixed: the 3.24 `1.37.0-r32` APKBUILD had no wget patch, the 3.24 secdb listed no fix, and Alpine's tracker marked every 3.24 and edge release `fixed: false` (checked 2026-12-09). |

Exposure of CVE-2025-60876 in ECM while it was unfixed: the flaw needs a caller to pass an
untrusted URL to BusyBox `wget`. A search of the backend, `entrypoint.sh`, the
Dockerfile healthcheck, the compose files and the scheduled tasks finds no call
to `wget` or `ssl_client`; the healthcheck and the backend use Python HTTP
clients. Neither GNU wget nor curl is installed, so `wget` on `PATH` is
BusyBox's, reachable only by an operator running it by hand inside the
container. Trivy's Alpine data lists fixed versions only, so the image scan
will not report this record; this table is the
record (tracking bead `enhancedchannelmanager-yoq8i`). Alpine shipped the fix
in `1.37.0-r35`, and the floor was raised to it on 2026-12-24.

The owned build's numeric-timezone `date` patch is not carried over. GNU
`coreutils` is installed and owns `/bin/date` in the image, so `date` is GNU's,
and nothing in ECM runs `date`.

### FFmpeg after the switch to Alpine's package

Bead `enhancedchannelmanager-fvbx4`, PO decision 2026-12-09. Alpine's
`community/ffmpeg` APKBUILD for `8.1.4-r0` lists **139 CVE IDs** under
`secfixes` for that release. They are credited to the vendor package: ECM's
owned 8.1.3 build carried them, and Alpine's package fixes them. The owned
build's own patch for CVE-2026-107696 (`docker/native/patches/`) is among them.

```text
CVE-2026-107676 CVE-2026-107677 CVE-2026-107696 CVE-2026-120243 CVE-2026-120244
CVE-2026-120245 CVE-2026-120246 CVE-2026-120247 CVE-2026-125064 CVE-2026-125065
CVE-2026-125066 CVE-2026-125067 CVE-2026-125068 CVE-2026-125069 CVE-2026-125070
CVE-2026-125071 CVE-2026-125072 CVE-2026-125073 CVE-2026-125095 CVE-2026-125096
CVE-2026-125097 CVE-2026-125098 CVE-2026-125099 CVE-2026-125100 CVE-2026-125101
CVE-2026-125102 CVE-2026-125103 CVE-2026-125104 CVE-2026-125170 CVE-2026-125171
CVE-2026-125175 CVE-2026-125176 CVE-2026-125177 CVE-2026-125178 CVE-2026-125179
CVE-2026-125180 CVE-2026-125182 CVE-2026-125183 CVE-2026-125184 CVE-2026-125185
CVE-2026-125186 CVE-2026-125187 CVE-2026-125189 CVE-2026-125190 CVE-2026-125191
CVE-2026-125192 CVE-2026-125193 CVE-2026-125194 CVE-2026-125197 CVE-2026-125199
CVE-2026-125200 CVE-2026-125202 CVE-2026-125204 CVE-2026-125205 CVE-2026-125207
CVE-2026-125213 CVE-2026-125215 CVE-2026-125216 CVE-2026-125217 CVE-2026-125218
CVE-2026-125219 CVE-2026-125220 CVE-2026-125221 CVE-2026-125222 CVE-2026-125223
CVE-2026-125225 CVE-2026-125226 CVE-2026-125227 CVE-2026-125229 CVE-2026-125230
CVE-2026-125231 CVE-2026-125232 CVE-2026-125233 CVE-2026-125234 CVE-2026-125235
CVE-2026-125236 CVE-2026-125237 CVE-2026-125241 CVE-2026-125242 CVE-2026-125245
CVE-2026-125246 CVE-2026-125247 CVE-2026-125249 CVE-2026-125250 CVE-2026-125251
CVE-2026-125252 CVE-2026-125253 CVE-2026-125254 CVE-2026-125255 CVE-2026-125257
CVE-2026-125258 CVE-2026-125259 CVE-2026-125260 CVE-2026-125261 CVE-2026-125264
CVE-2026-125266 CVE-2026-125268 CVE-2026-125269 CVE-2026-135703 CVE-2026-135704
CVE-2026-135705 CVE-2026-135707 CVE-2026-135708 CVE-2026-135710 CVE-2026-135711
CVE-2026-135712 CVE-2026-135713 CVE-2026-135714 CVE-2026-135715 CVE-2026-135716
CVE-2026-135718 CVE-2026-135721 CVE-2026-135722 CVE-2026-135723 CVE-2026-135724
CVE-2026-135725 CVE-2026-135726 CVE-2026-135727 CVE-2026-135728 CVE-2026-135729
CVE-2026-135730 CVE-2026-135731 CVE-2026-135732 CVE-2026-135734 CVE-2026-135735
CVE-2026-135736 CVE-2026-135737 CVE-2026-135738 CVE-2026-135739 CVE-2026-135740
CVE-2026-135741 CVE-2026-135742 CVE-2026-135743 CVE-2026-135744 CVE-2026-135745
CVE-2026-137908 CVE-2026-137909 CVE-2026-137910 CVE-2026-137911
```

Speex: Alpine's `ffmpeg` does not link libspeex, so the owned Speex build,
which existed only for ECM's own FFmpeg, is removed with it. No Alpine `speex`
package is installed (only `speexdsp`, a separate library), so
**CVE-2026-116741 no longer applies** to the image. If a future dependency pulls
in Alpine's `speex`, the scan will report the CVE against that package and it
must be tracked as vendor-unfixed.

librsvg (bead `enhancedchannelmanager-zazmk.3`): only ECM's own FFmpeg used the
owned librsvg 2.63.4, and nothing in the image needs librsvg now, so the owned
build is removed rather than switched to Alpine's `librsvg` 2.62.3-r0.
**CVE-2026-96889 does not apply** to the image. Cairo, Pango, gdk-pixbuf and the
glycin packages that only librsvg pulled in leave the image too, so the `cairo`
rows among the unfixed records above no longer match the current runtime set.
Unlike Speex, librsvg is not left to the scan: the scan and runtime gates fail
if any librsvg package, provides entry or file returns.

How this is enforced and tracked:

- `scripts/check_native_image_scan.py` refuses an image unless `ffmpeg` and all
  seven `ffmpeg-lib*` packages are installed at one release, `8.1.4-r0` or
  later. The runtime gate checks the same thing inside the image, plus file
  ownership and the absence of any owned FFmpeg copy.
- FFmpeg's source and notices are delivered by the external APK source path, and
  its advisories are scanned against the package's real Alpine version. There is
  no owned pseudo-version and no suppression.
- **Vendor-unfixed FFmpeg CVEs:** none were found in the audit evidence used for
  this change (the APKBUILD `secfixes` and the stable APKINDEX). The unsuppressed
  Trivy scan of each final image is the authority. Any finding it reports for
  the `ffmpeg` packages is tracked as vendor-unfixed, not waived.

Alpine's package also links libraries the owned build did not, among them
libbluray, libdvdread/libdvdnav, librist, libsrt, libssh, libzmq, PulseAudio,
ALSA, libv4l, libX11/libxcb, libva, libvdpau, Vulkan (libplacebo, shaderc) and,
on x86_64, libvpl. Their advisories are scanned as ordinary packaged APKs. ECM
never admits the matching protocols, devices or demuxers to a probe, preview or
playback subprocess.

### FFmpeg records inside the aggregate (historical, owned 8.1.3 build)

All 11 additional stable-tracker records were investigated against the exact
`ffmpeg-8.1.3.tar.xz` used by both native builds (SHA256
`7138d28c96d9d3e3af4ee3d8cad72741f8ffb40da90c1112235dea3ecd3178a3`).

| Records | Source result |
|---|---|
| CVE-2022-3964 | RPZA bounds correction is present, with subsequent width/stride hardening. Whole original reverse patch fails on those later changes; the relevant bounded row/column loops were inspected explicitly. Not mislabeled as a passing whole-patch replay. |
| CVE-2025-25468, CVE-2025-25469 | Referenced [`d5873be5`](https://github.com/FFmpeg/FFmpeg/commit/d5873be583ada9e1fb887e2fe8dcfd4b12e0efcd) is actually an IAMF parse cleanup in `libavformat/iamf_parse.c`; both CVE descriptions misidentify files. The correction is present. |
| CVE-2026-52295, CVE-2026-52297 | [`8439e020`](https://github.com/FFmpeg/FFmpeg/commit/8439e0203744a30d280668fcd086f74ed5001da1) IAMF/MOV padding corrections are present. |
| CVE-2026-52296 | [`23227a44`](https://github.com/FFmpeg/FFmpeg/commit/23227a444de4a8f7696f46660cdd044b460f7e47) WMA padding correction is present. |
| CVE-2026-70628 | DVB subtitle capacity correction is present. |
| CVE-2026-70629 | RSCC short-output validation is present. |
| CVE-2026-70630 | Screenpresso short-output validation is present. |
| CVE-2026-70631 | TIFF short-strip validation is present. |
| CVE-2026-70632 | CFHD output-width validation is present. |

For the last five, original reference lists mix introducing and fixing commits;
the introducing commit was not mistaken for remediation. Ten records have
successful reverse **code-context** checks; RPZA has the explicit later-code
review above. This is evidence for component-aware reconciliation, not permission
to remove a format, replace the source with FFmpeg 9, or install global CVE
suppressions. No new malicious-input regression or complete compiler/linkage
proof is claimed by these source checks.

### libxml2 records inside the aggregate

**Update 2026-12-09 (bead `enhancedchannelmanager-m8m42`):** libxml2 is no
longer an owned subject. ECM now installs Alpine's stable package, and the
records below are credited as follows:

| Record | Disposition |
| --- | --- |
| CVE-2026-6732, CVE-2026-86137 through CVE-2026-86144 | Vendor-fixed in Alpine `libxml2-2.13.9-r2`/`-r3`/`-r4` (APKBUILD secfixes); ECM requires `2.13.9-r5` or later. |
| CVE-2026-0989 | Vendor-fixed in `2.13.9-r5` (`CVE-2026-0989.patch`). |
| CVE-2026-11979 | Vendor-fixed in `2.13.9-r5` (`CVE-2026-11979.patch`). `xmlcatalog` ships in `libxml2-utils`, which is not in the runtime. |
| CVE-2026-1757 | Vendor-fixed in `2.13.9-r5` (`CVE-2026-1757.patch`). |
| CVE-2025-8732 | **Vendor-unfixed.** Alpine marks it `fixed: false` on 3.24 and edge for every version. It stays tracked until Alpine ships a fix; it is not waived. |

The analysis that follows is the 2026-11-10 assessment of the owned build. It is
kept for its record, but its owned-backport plan no longer applies.

- **CVE-2026-86137 through CVE-2026-86144:** all eight have existing reviewed
  patches. This investigation replayed them, plus the existing CVE-2026-6732
  patch, against the original 2.13.9 archive and verified every recorded full-file
  pre/post hash. Actual paired candidate receipts reference the same recipe.
  These are not eight reasons to blindly replace the old ABI.
- **CVE-2025-8732:** upstream candidate
  [`ee9fdfcc`](https://gitlab.gnome.org/GNOME/libxml2/-/commit/ee9fdfcc244a5d06b5b087437f5cb3decd05d689)
  deduplicates SGML expansion for a related self-reference issue. It does not
  apply unchanged: the old source lacks the newer depth-parameter infrastructure.
  A faithful backport needs bounded recursion **and** deduplication review; do not
  assume one related 11-line patch settles the whole older advisory.
- **CVE-2026-0989:** upstream
  [`19549c61`](https://gitlab.gnome.org/GNOME/libxml2/-/commit/19549c61590c1873468c53e0026a2fbffae428ef)
  adds an include-depth limit and error propagation. The old source has no such
  limit. Full patch dry run has code/header/test conflicts. **Fixable with an
  adapted backport**, including cleanup/error cases and safe depth limits on
  both native musl platforms, not only the nominal added counter.
- **CVE-2026-11979:** upstream
  [`c2e233fc`](https://gitlab.gnome.org/GNOME/libxml2/-/commit/c2e233fc1b341685fc99621b2768b503f777a72e)
  contains the three shell bounds checks. They fit the old `xmlcatalog.c` with
  offsets, but the complete patch fails because `test/catalogs/test.sh` is absent
  in 2.13.9. Port equivalent tests into the actual old test harness; do not omit
  the test hunk silently. Both candidate owned inventories ship the shared
  library, **not xmlcatalog**. This supports narrow runtime component distinction;
  source delivery/build-tool obligations and explicit gate reconciliation remain.

No matching unfixed stable-tracker rows for the inspected owned source names
were found for the other owned libraries/tools. **That is limited feed coverage,
not proof of no vulnerabilities**, especially for bundled crates, Go modules,
KISS FFT, skcms and compiler/static support. Existing Speex capacity corrections
(owned Speex was later removed in bead `enhancedchannelmanager-fvbx4`; see below),
Rust/GNU source obligations and all four pending package subjects are retained.

## Risk, priority and recommended sequence

The original Alpine snapshot labels 18 findings with zero score/no vector:
**unknown**, not low. Additional primary metadata supplies GLib CVSS 7.5 and the
two 2026 tar findings CVSS 4.4; the 2016 chroot record has a historical **draft**
8.6 vector for different vendor releases, which is not transferred to ECM.
Effective ECM exploitability was not numerically scored without runtime path
proof. No false numeric precision or “not used” downgrade closes an item here.
Unresolved security/source acceptance remains **P1, pre-promotion blocking**.

1. **SQLite library:** maintain all existing features and ABI; approve the source
   maintenance route, then test the complete corrected library and DBAS paths on
   AMD64/ARM64. This addresses ten findings without changing application pins.
2. **Coreutils and GLib:** approve same-version backports or obtain stable vendor
   updates; preserve the full upstream regression tests, including musl cases.
3. **libxml2:** superseded 2026-12-09. ECM uses Alpine's `2.13.9-r5`, which
   carries 0989, 11979 and 1757; CVE-2025-8732 waits on an Alpine fix.
4. **Cairo and GNU tar/chroot:** resolve the unmatched Cairo diagnosis and review
   the complete confinement/session contracts. Any compatibility-affecting remedy
   or contextual acceptance needs an explicit decision, not a scanner waiver.
5. **Advisory enforcement:** bind the above source/feature/patch dispositions to
   both actual immutable final images. Preserve known findings across incomplete
   publisher data. Fixed-only secdb/Trivy omission and owned pseudo-versions must
   never stand in for this reconciliation.

The investigation changes documentation/evidence only. No new owned provider,
source version, recipe, production Dockerfile, application lock, test selection,
trust store, repository feed, `OWNED_PENDING` entry or aggregate gate was changed.

Follow-up tracking under the original assessment issue:

- `enhancedchannelmanager-evy2p`: decide maintained SQLite/coreutils/GLib remedies.
- `enhancedchannelmanager-eeh2i`: resolve Cairo's unmatched diagnosis/correction.
- `enhancedchannelmanager-4yxbm`: establish complete GNU tar confinement remedies.
- `enhancedchannelmanager-m8m42`: libxml2 moved to Alpine's packaged build
  (2026-12-09); CVE-2025-8732 remains vendor-unfixed.
- `enhancedchannelmanager-zazmk.1`: BusyBox moved to Alpine's packaged build
  (2026-12-09).
- `enhancedchannelmanager-yoq8i`: Alpine fixed BusyBox CVE-2025-60876 in
  `1.37.0-r35`; the BusyBox floor was raised to it on 2026-12-24.
- `enhancedchannelmanager-4izbc.3`: Alpine fixed GLib CVE-2026-58016 in
  `2.88.4-r1`; the ECM scan gate requires it since 2026-12-24.
- `enhancedchannelmanager-4izbc`: Alpine fixed the SQLite CLI CVE-2026-119586
  in `3.54.1-r1`; neither image ships the CLI, and both require
  `sqlite-libs` `3.54.1-r1` or later since 2026-12-24.
