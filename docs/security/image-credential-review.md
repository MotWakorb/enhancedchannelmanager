# Image credential review

Bead: `enhancedchannelmanager-wfz8z` (split out of the `enhancedchannelmanager-h9av3`
secrets sweep).

Byte-pattern secret scanners (detect-secrets, gitleaks, GitHub secret scanning)
cannot read text rendered as pixels. A screenshot of a settings card or an
account editor can carry a credential that no scanner sees. This record is the
evidence that every image committed to the repository, at the tip and in
history, was looked at by eye for credentials, and it is the allow-list for the
guard test `backend/tests/security/test_image_credential_review.py`.

The record never quotes a found value. Findings give the location, the kind of
data and whether it is still in the current tree.

## Method (2026-12-12)

- **Inventory.** Tip: `git ls-files` filtered to image extensions (`png`, `jpg`,
  `jpeg`, `gif`, `webp`, `svg`, `ico`, `bmp`, `avif`, `tif`, `tiff`). History:
  `git log --all --raw` over the same extensions, keeping every added, modified
  or renamed blob, so images since deleted or replaced are covered. Each
  distinct blob was extracted with `git cat-file -p` into a scratch directory.
- **Counts.** 153 tip paths, 149 distinct tip blobs; 211 distinct blobs across
  all history (62 history-only), 231 blob/path pairs. All are PNG except one
  16x16 JPEG fixture. No SVG has ever been committed.
- **Visual review.** Every one of the 211 blobs was opened and read in full.
  Dense or dimmed regions (masked fields, modal backdrops, truncated URL
  columns) were cropped and upscaled 2x to 5x and read again. The 8 images
  reviewed during the h9av3 sweep were re-checked, not skipped.
- **OCR.** Not run: `tesseract` is not installed on the review host and no
  native tooling was added. Visual review is the method of record.
- **Metadata.** PNG `tEXt`, `iTXt`, `zTXt` and `eXIf` chunks were dumped for
  all blobs. Only three logo/favicon PNGs carry an `eXIf` chunk, and it holds
  colour-space and pixel-dimension tags only. The JPEG comment is an encoder
  version string.
- **What counts as a finding.** API, MCP or bot keys; tokens; passwords;
  provider URLs with embedded credentials (`user:pass@`, Xtream Codes
  `username=`/`password=` query strings, per-subscriber playlist paths);
  cookie or session values; private addresses or hostnames that identify a
  real deployment; real personal data.

## Result

No password, API key, MCP key, bot token, webhook secret, cookie or session
value is rendered in any committed image, at the tip or in history. Every
password field seen is masked or empty, and the Telegram and Discord cards
show only placeholder text.

Three findings identify the maintainer's real deployment. None is a usable
credential on its own.

| ID | Kind | Severity | Blobs |
|-|-|-|-|
| F1 | Dispatcharr connection card or modal showing the real Dispatcharr server URL (an RFC 1918 address and port) and the real Dispatcharr login username, which is also a personal handle. Password masked. | Low | 3 at the tip until redacted, 4 history |
| F2 | M3U Manager table showing real provider playlist URLs: a LAN HDHomeRun address, the domain of a real Xtream Codes provider, and a real provider's M3U URL whose path begins with a numeric per-subscriber segment (first 7 digits visible, rest truncated by the UI). | Low | 1 at the tip until redacted, 1 history |
| F3 | EPG Manager table showing two RFC 1918 address:port pairs for self-hosted services (Teamarr and an ECM instance). | Low | 1 at the tip until redacted, 1 history |

Severity reasoning: RFC 1918 addresses are not reachable from the internet, a
username without its password does not authenticate, and the visible prefix of
the subscriber path segment is not the full identifier. Together they give a
targeted attacker reconnaissance detail (internal topology, a login name to
pair with a guessed password, the provider used), not access. History is not
rewritten (the h9av3 ruling stands), so the history-only copies remain public.

The five tip blobs carrying F1 to F3 (six paths, all Playwright baselines under
`e2e/snapshots/`) were redacted in place: the URL and username values were
painted over with the surrounding background colour, and nothing else in the
image changed. The originals are now history-only rows, and each redacted
replacement is a `clean` tip row that names the blob it replaced. These
baselines are not run in CI and were already stale against the current UI, so
the redaction does not change which visual comparisons pass.

Informational notes, recorded as clean:

- **N1.** One history-only screenshot shows a stream URL cut off after the
  scheme and the first two digits of an address, and is otherwise blurred.
  Not identifying.
- **N2.** One history-only screenshot shows private-address stream URLs under
  a modal backdrop blur. Not legible even when upscaled.
- Many e2e baselines and older user-guide screenshots show real provider
  group, channel and event names (public channel lineups), and one tip image
  shows a deployment time zone. These are not credentials.
- The tip user-guide screenshots under `docs/images/` use example data
  (`*.example.invalid`, `dispatcharr.example.local`, `localhost:8199/demo.m3u`)
  or are blurred where live data appeared.

## Adding or changing an image

The guard test hashes every tracked image as a git blob and fails if that
blob SHA is not a row of the table below. To add or replace an image:

1. Look at the whole image at full size, including masked fields, dimmed
   backgrounds and truncated text, against the finding list in Method.
2. Replace real deployment data with example data before committing
   (`example.invalid` hosts, empty password fields).
3. Add a row: `git hash-object <path>` gives the blob SHA. Status is `clean`,
   or `finding` with an ID described above.

## Review table

`tip` means the blob is in the current tree; `history` means it is reachable
only from history.

| Blob SHA | Where | Path(s) | Status | Note |
|-|-|-|-|-|
| `a5b816f3f9e3651b5606d506a81f0d231f685496` | tip | `docs/images/event_sync/1-kind-chooser.png` | clean |  |
| `44d8a22e2e03401344490f02cdd64790708e531f` | tip | `docs/images/event_sync/2-editor-master-guidance.png` | clean |  |
| `f0e8a47e379c52fcd5db6cd9b120d1ea64be5e22` | tip | `docs/images/event_sync/3-test-patterns.png` | clean |  |
| `da380545f62ce96115d62ecd2a32bf9d04c628e3` | tip | `docs/images/event_sync/4-preview-summary.png` | clean |  |
| `bb01f61dce9d1d4fa4431ace7f1e4d9c23bca076` | tip | `docs/images/event_sync/5-unmatched-parse-failures.png` | clean |  |
| `c9e98934b0a8913564c5b0a076c77901031ea516` | tip | `docs/images/event_sync/6-parse-failure-panel.png` | clean |  |
| `8d73682a8e1fbcbd2f39baa403456fdd90c655e2` | tip | `docs/images/event_sync/7-rule-list-badge.png` | clean |  |
| `bfe664947d033b56371a68744bcbe070742fe256` | tip | `docs/images/normalization/apply-to-channels-dry-run.png` | clean |  |
| `af6428e8375c833bb9716297f5267f3e588e0280` | tip | `docs/images/normalization/normalization-test-rules.png` | clean |  |
| `2f73f7d155af2b5e9358d2fc3ddee280e4aa03c8` | tip | `docs/images/user_guide/backup-restore/1-sync-target-row.png` | clean |  |
| `0b01676cb5e0b64d865584f3e54bd154cd4f1dda` | tip | `docs/images/user_guide/backup-restore/2-sync-scheduled-task-card.png` | clean |  |
| `8ca4ef547a3067846dd18e2589a06929bcae3caf` | tip | `docs/images/user_guide/channel-pipeline/1-condition-and-action-configured.png` | clean |  |
| `98c1e585e61de006eea71c8e3c29e8463270f48a` | tip | `docs/images/user_guide/channel-pipeline/1-duplicate-result.png` | clean |  |
| `dc82171dc277c8b60ef9aadb545d42cb96a7e43f` | tip | `docs/images/user_guide/channel-pipeline/1-event-sync-kind-chooser.png`<br>`docs/images/user_guide/channel-pipeline/2-create-rule-chooser.png` | clean |  |
| `23c16ef5a1040f00f501b94fb0e7347c8dbecfb1` | tip | `docs/images/user_guide/channel-pipeline/1-pipeline-page.png` | clean |  |
| `4ed6b5390a954d7a54baa00d783c703a967fa592` | tip | `docs/images/user_guide/channel-pipeline/1-rule-row-action-icons.png` | clean |  |
| `98c04396d37175750966214aa1ca6e90a4c64fec` | tip | `docs/images/user_guide/channel-pipeline/1-select-rules-checkboxes.png` | clean |  |
| `1672ac4f6661afd77a2e9a079bdd804a6f1f754c` | tip | `docs/images/user_guide/channel-pipeline/2-bulk-edit-dialog.png` | clean |  |
| `2ea20b65ad30155e081004444fd79daa2b0e78af` | tip | `docs/images/user_guide/channel-pipeline/2-create-channel-action-fields.png` | clean |  |
| `b39c43a2b9edcb6e27476d0cc4f94d96425b20a4` | tip | `docs/images/user_guide/channel-pipeline/2-event-sync-scope-step.png` | clean |  |
| `2b292a6581002bebc783461f0de1c13b1595a07b` | tip | `docs/images/user_guide/channel-pipeline/2-execution-history-dry-run.png` | clean |  |
| `aec236bf8c0f3bbe9f9d8730e19be0d96ef1ab3e` | tip | `docs/images/user_guide/channel-pipeline/3-logic-step-live-summary.png` | clean |  |
| `d8c018c11ae3c0e9d443de52f6c2bca200f85797` | tip | `docs/images/user_guide/channels-streams/1-bulk-selection-toolbar.png` | clean |  |
| `a466c182b2a783ae24aed97d0f9508cda98f13c9` | tip | `docs/images/user_guide/channels-streams/1-channel-list-filters.png` | clean |  |
| `865306cdab76dceec248f165f16b10896c7f8eb0` | tip | `docs/images/user_guide/channels-streams/1-create-in-menu.png` | clean |  |
| `1fa80cde8303e2544fe494ca20646f6f3793939b` | tip | `docs/images/user_guide/channels-streams/1-edit-mode-toolbar.png` | clean |  |
| `8d93162395db7f6164743025fdc34c0c9fb5b79e` | tip | `docs/images/user_guide/channels-streams/1-journal-channel-entries.png` | clean |  |
| `7bfe41b4d73193ac1b2d16cbade18b50840202fd` | tip | `docs/images/user_guide/channels-streams/1-set-logo-menu.png` | clean |  |
| `852689b3a0704af862228dae1627044712d1f5bf` | tip | `docs/images/user_guide/channels-streams/1-streams-pane-overview.png` | clean |  |
| `bc06c327e7e85d5c1fe922401e1b4c655473e999` | tip | `docs/images/user_guide/channels-streams/2-channel-streams-expanded.png` | clean |  |
| `2611a1b38de1d6df003bc906bc252b3841a5303b` | tip | `docs/images/user_guide/channels-streams/2-find-duplicates.png` | clean |  |
| `01d424ace61f2fa070e2c553d7409343a7011b77` | tip | `docs/images/user_guide/channels-streams/2-move-to-group.png` | clean |  |
| `b5d3b3caadd80efa96f2a8c6ba1f657dc24af22b` | tip | `docs/images/user_guide/channels-streams/2-staged-new-channel.png` | clean |  |
| `0c07dfe3d7f6e9c7521bc0d2034082241bbb01e3` | tip | `docs/images/user_guide/channels-streams/2-stream-group-expanded.png` | clean |  |
| `e7fdb114bab3b2ace23950281d6e2f8a6fdd2385` | tip | `docs/images/user_guide/channels-streams/3-exit-edit-mode-summary.png` | clean |  |
| `7d2e519e0f345cd504c70df3f673059dc3ab68d2` | tip | `docs/images/user_guide/channels-streams/3-merge-channels.png` | clean |  |
| `f2c8cf483112ed49588f33f7626231c16044699c` | tip | `docs/images/user_guide/channels-streams/3-tag-groups.png` | clean |  |
| `969ddd330aca95beb73edaeeefee71c3b3cffdda` | tip | `docs/images/user_guide/channels-streams/4-create-checkpoint.png` | clean |  |
| `81fcee2203b3096cf31d02cdbc6de6d92629ca1b` | tip | `docs/images/user_guide/channels-streams/4-epg-conflict-summary.png` | clean |  |
| `3c2db1f3a287f5f84d88582f91b44edffd60bce0` | tip | `docs/images/user_guide/channels-streams/5-epg-review-candidate.png`<br>`docs/images/user_guide/epg/3-bulk-epg-conflict-review.png` | clean |  |
| `56830d7f6745217873179c3523a8fed87cd034ec` | tip | `docs/images/user_guide/channels-streams/6-gracenote-id-gate.png` | clean |  |
| `ae4b83d225c3e6344a853442be4cee370dacdc34` | tip | `docs/images/user_guide/channels-streams/7-csv-import-preview.png` | clean |  |
| `7fe56771e166eecdfb1de2056e7bb88103f57a1e` | tip | `docs/images/user_guide/epg/1-add-epg-source.png` | clean |  |
| `9354754c0f92b98babdb32c9e125cdcfa5636eae` | tip | `docs/images/user_guide/epg/1-assign-epg-selection-bar.png` | clean |  |
| `33061c467a8a2ff272f36ad374bf4bd778e4ff4b` | tip | `docs/images/user_guide/epg/1-pattern-builder.png` | clean |  |
| `7e990afae7a4b3fb2af2c1423531594a1b9e28c5` | tip | `docs/images/user_guide/epg/1-sd-source-type.png` | clean |  |
| `35aaaeb83e9b5db4871e38f7f13850b2916109aa` | tip | `docs/images/user_guide/epg/2-bulk-epg-configure.png` | clean |  |
| `2130375b5162f47ad7ca7db29694e4da0fc473a3` | tip | `docs/images/user_guide/epg/2-healthy-sources-table.png` | clean |  |
| `a3338103381660e2ef150bf77e4959e72f3e97b2` | tip | `docs/images/user_guide/epg/2-output-templates.png` | clean |  |
| `2111d642bbab72fd9a838192d9fb899de9182f54` | tip | `docs/images/user_guide/epg/2-sd-lineups-panel.png` | clean |  |
| `01b8b59c0e884abf4a11ef21b272933b66444c62` | tip | `docs/images/user_guide/epg/4-unmatched-manual-search.png` | clean |  |
| `32d64b105a100bc3960875902d0dde43e3b7300b` | tip | `docs/images/user_guide/getting-started/1-add-m3u-account.png` | clean |  |
| `f815f954a86fb8f0e4fc6cbcb2bcd690931cd99f` | tip | `docs/images/user_guide/getting-started/1-general-settings-connection-card.png` | clean |  |
| `bc89c722c4911756d25c66e6118cee002863a7b1` | tip | `docs/images/user_guide/getting-started/1-login-screen.png` | clean |  |
| `cc7b2980385cb66078427c9919c99ec438672856` | tip | `docs/images/user_guide/getting-started/10-channel-groups-created.png` | clean |  |
| `1547e376e8dfe27798133a2ce1bdad052ab04f88` | tip | `docs/images/user_guide/getting-started/11-add-streams-to-channels.png` | clean |  |
| `752f946582e7c515d659932278192c2532163e23` | tip | `docs/images/user_guide/getting-started/12-exit-edit-mode-apply.png` | clean |  |
| `6d74e1736bd014598632278013aa3eedbda04532` | tip | `docs/images/user_guide/getting-started/2-dispatcharr-connection-modal.png` | clean |  |
| `4f9b2798fcb53c3b05461ffe04631d53ffc9799a` | tip | `docs/images/user_guide/getting-started/2-m3u-account-created.png` | clean |  |
| `5d013d8a99778c60beb05e7fdc62ba7cfed846c2` | tip | `docs/images/user_guide/getting-started/3-add-epg-source.png` | clean |  |
| `ef8d22a591b12e22fa06016b38a9f29caa5de4ca` | tip | `docs/images/user_guide/getting-started/3-outbound-policy-card.png` | clean |  |
| `4b7e0fa79c5a834239d80485fd963097cc187e50` | tip | `docs/images/user_guide/getting-started/3-outbound-policy-card.png`<br>`docs/images/user_guide/troubleshooting/1-where-backups-can-be-sent.png` | clean |  |
| `56ec9ed1f046f74f870ebc1adc7907f102761449` | tip | `docs/images/user_guide/getting-started/4-epg-source-created.png` | clean |  |
| `ff5234204993d1e8c2c9db907a272d7106f2403b` | tip | `docs/images/user_guide/getting-started/5-select-groups.png` | clean |  |
| `e444abdfebc1018738da7d184317867903c76094` | tip | `docs/images/user_guide/getting-started/6-refresh-m3u.png` | clean |  |
| `2156af283ea8e53af2995342beff0f14a1fda7e3` | tip | `docs/images/user_guide/getting-started/7-edit-mode-on.png` | clean |  |
| `5dade743ee78d8f2bc310d0776c9ea18d6857c08` | tip | `docs/images/user_guide/getting-started/8-create-channel.png` | clean |  |
| `3cf91c01e9ad30516f92e8bdaf07a3b98c06a619` | tip | `docs/images/user_guide/getting-started/9-create-channel-group-modal.png` | clean |  |
| `8457ed2a59bd854835c67feb606375998891e145` | tip | `docs/images/user_guide/guide/1-programming-grid.png` | clean |  |
| `3dc5f9830ad87385a8d2684f316a7731195306f1` | tip | `docs/images/user_guide/guide/2-group-filter.png` | clean |  |
| `06e5b2fedc89157784aec414aac86d1b863082c7` | tip | `docs/images/user_guide/guide/3-edit-channel-modal.png` | clean |  |
| `0bb122b53f2629886c85a06b4b18a75b5785b2f3` | tip | `docs/images/user_guide/guide/4-print-channel-guide.png` | clean |  |
| `7212a8bbd87fe61f4daa413dabc08f8a9d8dc166` | tip | `docs/images/user_guide/journal/1-journal-overview.png` | clean |  |
| `54e9ec03c43501b0d935489debd3b585a6e70309` | tip | `docs/images/user_guide/journal/2-journal-expanded-entry.png` | clean |  |
| `3d61815b058db60f3e4ec616ecaf559469313fcb` | tip | `docs/images/user_guide/logo-manager/1-logo-library.png` | clean |  |
| `7e22d6d595657d7c0e9322981511036b57e805a4` | tip | `docs/images/user_guide/logo-manager/2-add-logo-modal.png` | clean |  |
| `19b652f42c6e1e8692ffbddecc4844d79140a05a` | tip | `docs/images/user_guide/logo-manager/3-unused-only-filter.png` | clean |  |
| `85dbf3ef7c3703405edf945586e8978a28a7a96f` | tip | `docs/images/user_guide/logo-manager/4-edit-channel-logo-picker.png` | clean |  |
| `dbf1bd7cbc7a49666a08bde2e68728c085ffc46a` | tip | `docs/images/user_guide/m3u-changes/1-m3u-changes-overview.png` | clean |  |
| `87ddcf599f774cc57da7c3467274a598484b264f` | tip | `docs/images/user_guide/m3u-changes/2-m3u-changes-expanded-detail.png` | clean |  |
| `5c94bf02d99921264a9bd01f60faa94f78cde9db` | tip | `docs/images/user_guide/m3u-manager/1-manage-groups-list.png` | clean |  |
| `989be221e2aa507f2578c5992276060d52bf4ef8` | tip | `docs/images/user_guide/m3u-manager/2-auto-sync-settings.png` | clean |  |
| `ff77a9e9c3bb6453020dfbbb9109065d6c7790e8` | tip | `docs/images/user_guide/normalization/1-test-rules-results.png` | clean |  |
| `1a1c01bfeabd3cfaeaa40a81e5cfb0fe1bc5d68c` | tip | `docs/images/user_guide/normalization/2-rule-editor-live-preview.png` | clean |  |
| `034f1300dcf1aa0aedccc93f80a9d16a5ceda9b8` | tip | `docs/images/user_guide/normalization/3-apply-to-channels-preview.png` | clean |  |
| `11ca95704658bba7812295bbf7881e2d3efb2ec1` | tip | `docs/images/user_guide/normalization/4-confirm-bulk-rename.png` | clean |  |
| `229d58a16ffee3f68309c5be2e4511e0f8d96a7b` | tip | `docs/images/user_guide/notifications/1-email-alert-recipients-unconfigured.png` | clean |  |
| `b386aa7e194b0851bbe299477c3e1a8f08282a75` | tip | `docs/images/user_guide/notifications/2-discord-webhook-unconfigured.png` | clean |  |
| `7be4548805fa6745a3efd1f7e8ea419e6e98a203` | tip | `docs/images/user_guide/notifications/3-telegram-bot-unconfigured.png` | clean |  |
| `e774ddf8c1096c3a849df2db6119348f3d612ffb` | tip | `docs/images/user_guide/notifications/4-alert-methods-empty.png` | clean |  |
| `9c02ecbad68b83421107e294178df39ff8d118fd` | tip | `docs/images/user_guide/notifications/5-task-external-alerts.png` | clean |  |
| `c5fc053743de67f9104650d0b026a672c3a6ce9a` | tip | `docs/images/user_guide/operator-workspace/1-channel-manager-1280-collapsed.png` | clean |  |
| `bed8a8e1499a7e2422d883f40f4ed6057f671309` | tip | `docs/images/user_guide/operator-workspace/2-channel-manager-1920-health-expanded.png` | clean |  |
| `45eb61fcaa61540a7d7fe7e1f40cc22fd88e7ec5` | tip | `docs/images/user_guide/operator-workspace/3-channel-manager-1280-edit-actions.png` | clean |  |
| `357b46fa03154d4c624bea38cf5cd167b4592536` | tip | `docs/images/user_guide/operator-workspace/4-channel-manager-1920-edit-collapsed.png` | clean |  |
| `9e71c1d5bbb36de676545ff5b662072173175dab` | tip | `docs/images/user_guide/settings/1-settings-navigation-groups.png` | clean |  |
| `19bc1ba9345db67a220991cf35ed597084fd5b55` | tip | `docs/images/user_guide/settings/2-drilled-in-page-example.png` | clean |  |
| `c384a1c42662eb5b4f17066920e080e46a089037` | tip | `docs/images/user_guide/settings/3-scheduled-tasks-task-card.png` | clean |  |
| `6062c684ff07e07820678668561eb3c14e19b1a7` | tip | `docs/images/user_guide/settings/4-maintenance-stream-probing.png` | clean |  |
| `aed246ec8c662b64b5a5521cf143fc86a3340306` | tip | `docs/images/user_guide/settings/5-appearance-theme-picker.png` | clean |  |
| `fb029b7553523243bc7497e59daf6b9a7306d612` | tip | `docs/images/user_guide/stats/1-bandwidth-usage-summary.png` | clean |  |
| `352924d7275440d2120d1da10b67d0254e1c54d3` | tip | `docs/images/user_guide/stats/1-enhanced-statistics-viewers.png` | clean |  |
| `6df4a6f57d983c92744c62f5a44cf0de862fa1b5` | tip | `docs/images/user_guide/stats/1-live-counts-header.png` | clean |  |
| `962b4a17068b8c1dde20c69484e0c5c5f9a25178` | tip | `docs/images/user_guide/stats/1-popularity-rankings-empty.png` | clean |  |
| `c16c274dc0eba4d83d979ef15676f8397783dfb8` | tip | `docs/images/user_guide/stats/1-providers-panel-empty.png` | clean |  |
| `75c2b9d976e384f18d80ee09a1961c1920739335` | tip | `docs/images/user_guide/stats/1-watch-history-empty.png` | clean |  |
| `f5911fc1e1d4f82f9a32a1a7b529ab49190bc5cd` | tip | `docs/images/user_guide/stats/2-bandwidth-in-out-panel.png` | clean |  |
| `6882bcb0f97bd70742cb8821ddcccb9e93926755` | tip | `docs/images/user_guide/stats/2-no-active-streams.png` | clean |  |
| `6154874c9ac11230fd7c52c62981c99517651b56` | tip | `docs/images/user_guide/stats/2-provider-stream-usage.png` | clean |  |
| `19715f83bc82bb572584341a4c8347f02d30d343` | tip | `docs/images/user_guide/stats/2-user-watch-totals-empty.png` | clean |  |
| `212da6a166c66e6e8099f9dbe4abb54c043f8d0e` | tip | `docs/images/user_guide/stats/4-date-range-selector.png` | clean |  |
| `029ce8705dc53a49b00f022c7654e619910e43c5` | tip | `docs/images/user_guide/troubleshooting/2-logging-settings.png` | clean |  |
| `4f0c2beee67ff2ba42edf780cc30e5253dada345` | tip | `docs/images/user_guide/troubleshooting/3-execution-history.png` | clean |  |
| `5603b24ee75c2f20c9b71838fbbea6f9f072b0b8` | tip | `docs/images/user_guide/troubleshooting/4-journal-before-after.png` | clean |  |
| `c932497c37596bfa94704a1eabca21da695a5a6d` | tip | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-channels-dark.png`<br>`e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-channels.png` | clean |  |
| `d5b537e1aacab6304fec37f4068e0ff6f2702a5c` | tip | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-channels-dark.png`<br>`e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-channels.png`<br>`e2e/snapshots/visual-regression.spec.ts-snapshots/channels-tab-dark.png` | clean |  |
| `805eec24165c5e7d1b797f69b494eafafe0c6b88` | tip | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-epg-manager.png` | clean | redacted replacement for 1aa1c925d3 (F3) |
| `63c71954eebf8a80aeda6811d52e84659ed01452` | tip | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-epg-manager.png`<br>`e2e/snapshots/visual-regression.spec.ts-snapshots/epg-manager-tab.png` | clean |  |
| `e65706abc345f474ad6a6252241334eab357fdfb` | tip | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-m3u-manager.png` | clean | redacted replacement for a0e3ece8e0 (F2) |
| `a1252548325aa03c2e5289c1d4a1e689e2eac401` | tip | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-settings.png` | clean |  |
| `e39b1fc887d401b988ae56ad9fc1f48450f10dda` | tip | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-settings.png`<br>`e2e/snapshots/visual-regression.spec.ts-snapshots/settings-tab-dark.png` | clean | redacted replacement for 4ba5b73e4d (F1) |
| `19c3a8ca96a067e4edc910590b24532c692ef3bc` | tip | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-streams-pane.png` | clean |  |
| `76e44612b79cd168bf3d6229b9d40e810c4d6287` | tip | `e2e/snapshots/modals.spec.ts-snapshots/channelprofileslistmodal.png` | clean |  |
| `4dd17104aaedd5ef360064b9191e6cf423d8b240` | tip | `e2e/snapshots/modals.spec.ts-snapshots/logomodal-add.png` | clean |  |
| `f6113c5a11cc1fb743298de6807ed444241b4319` | tip | `e2e/snapshots/modals.spec.ts-snapshots/m3uaccountmodal-add.png` | clean |  |
| `c85bbde52adf0c301f7560704a6a2a76939650ff` | tip | `e2e/snapshots/modals.spec.ts-snapshots/m3ufiltersmodal.png` | clean |  |
| `63274a4bacd6e0ab75e8bf1b34381b1c0eddbfd3` | tip | `e2e/snapshots/modals.spec.ts-snapshots/m3ulinkedaccountsmodal.png` | clean |  |
| `8457e0238c7b57b7d6cec493f9e8be95b290652a` | tip | `e2e/snapshots/modals.spec.ts-snapshots/printguidemodal.png` | clean |  |
| `3121b251975d35348830c8e888f6820f5599a946` | tip | `e2e/snapshots/modals.spec.ts-snapshots/settingsmodal.png` | clean | redacted replacement for 0205998f24 (F1) |
| `3f2f426181c7446ed629e8f0f35238a6ea05ce41` | tip | `e2e/snapshots/visual-regression.spec.ts-snapshots/button-primary-hover.png` | clean |  |
| `12bc341cc9ed94f42545b226cb403cf0edac5b17` | tip | `e2e/snapshots/visual-regression.spec.ts-snapshots/channels-pane-header.png` | clean |  |
| `5712bf9bf8ba00175493615b8cd1bbe253e6a1be` | tip | `e2e/snapshots/visual-regression.spec.ts-snapshots/channels-tab-default.png` | clean |  |
| `47b58257d3da594dc3372da4080dd3d2d8513774` | tip | `e2e/snapshots/visual-regression.spec.ts-snapshots/guide-tab.png` | clean |  |
| `6cada75223566bebb29eaafbf7130348a611cb19` | tip | `e2e/snapshots/visual-regression.spec.ts-snapshots/header.png` | clean |  |
| `53087a78fa03440e5cd66e489b4b25b39e69d2c3` | tip | `e2e/snapshots/visual-regression.spec.ts-snapshots/input-focus.png` | clean |  |
| `78a0415821947df80305877e062a9cb2eec286df` | tip | `e2e/snapshots/visual-regression.spec.ts-snapshots/journal-empty-state.png` | clean |  |
| `a8c4042fc63946dddcaa7fddffe411ca047739e8` | tip | `e2e/snapshots/visual-regression.spec.ts-snapshots/journal-tab.png` | clean |  |
| `7771427e46a531f4b8c14ad86fda57c298b8f9a0` | tip | `e2e/snapshots/visual-regression.spec.ts-snapshots/logo-manager-tab.png` | clean |  |
| `0934512fa091363147cfa2f679082f737031f22a` | tip | `e2e/snapshots/visual-regression.spec.ts-snapshots/m3u-manager-tab.png` | clean |  |
| `737d158dd1386fc25d6634e41743250e932a53cf` | tip | `e2e/snapshots/visual-regression.spec.ts-snapshots/settings-content.png` | clean | redacted replacement for 890f87caac (F1) |
| `5e84d5f602bf612b94d56e70140e4f34a92745a6` | tip | `e2e/snapshots/visual-regression.spec.ts-snapshots/settings-tab.png` | clean |  |
| `0fb0dcf45e0e6d3a65ec035bdefbd6f30f4586b3` | tip | `e2e/snapshots/visual-regression.spec.ts-snapshots/stats-tab-loaded.png` | clean |  |
| `823f9827074e0bdf9ce925120aaafacdd6d0b07d` | tip | `e2e/snapshots/visual-regression.spec.ts-snapshots/stats-tab.png` | clean |  |
| `bffd332b0b316a74202540f2bcd0ac0fd009705d` | tip | `e2e/snapshots/visual-regression.spec.ts-snapshots/streams-pane-header.png` | clean |  |
| `1f7b352fd65b7d8d54655bf0deed180b4b725fe5` | tip | `e2e/snapshots/visual-regression.spec.ts-snapshots/tab-navigation.png` | clean |  |
| `7485b066ffe12c23426762bfff832bf8adc739da` | tip | `e2e/visual/__screenshots__/heatmap.spec.ts/heatmap-providers-panel.png` | clean |  |
| `37d6e9297c4180f9c0acb24b9e10ad4f5e2007c9` | tip | `frontend/public/favicon-16.png` | clean |  |
| `feba36b5bcc72767ee95406485151993ae1868e8` | tip | `frontend/public/favicon-32.png`<br>`frontend/public/favicon.png` | clean |  |
| `d46184de3b8cd2d6c87bfaceb69293f0bc3e69ad` | tip | `frontend/src/assets/ECMLogo.png` | clean |  |
| `d5b71cdd3bd40f8254770e8fb99251b4567ff990` | history | `ECMLogo.png` | clean |  |
| `b8699d4cd18791b24d21927f5e82fb0f0f0ca590` | history | `docker/alpine-native/jxl-transcode.jpg` | clean |  |
| `6b06febaf92237a493d636f9943cca30ffb1555a` | history | `docs/images/event_sync/1-kind-chooser.png` | clean |  |
| `bfaf3c71bad57ee14714400a835cd9c0cf79121b` | history | `docs/images/event_sync/2-editor-master-guidance.png` | clean |  |
| `041eb98c526b79f5b6b07662adc334fc03f1b269` | history | `docs/images/event_sync/3-test-patterns.png` | clean |  |
| `4a797c2367459f3c93208706e9c9d68fc1e75a6d` | history | `docs/images/event_sync/4-preview-summary.png` | clean |  |
| `0c6ebd8c3cb1bdeca78bfc00b552240c53f75129` | history | `docs/images/event_sync/5-unmatched-parse-failures.png` | clean |  |
| `f426cb6c2c7f7399a1ebdd3a9347740b6aea4cf8` | history | `docs/images/event_sync/6-parse-failure-panel.png` | clean |  |
| `281fd6a1729b5d555e0c4119eb5a2a23f0db756d` | history | `docs/images/event_sync/7-rule-list-badge.png` | clean |  |
| `dfb6d14229f5f48fd120f1da725b279e7f5581f9` | history | `docs/images/normalization/apply-to-channels-dry-run.png` | clean |  |
| `4bf511ab1ead19931e186dcbfe4f45d78d2392fe` | history | `docs/images/normalization/normalization-test-rules.png` | clean |  |
| `4e97f0cbd0981ea3e79296ef0bef9c83b8ed0436` | history | `docs/images/user_guide/backup-restore/1-sync-target-row.png` | clean |  |
| `9420f935ee365886c5fbd19bc4444126b3f7299f` | history | `docs/images/user_guide/backup-restore/2-sync-scheduled-task-card.png` | clean |  |
| `609928622e557fdc9250e8c894ed900ae75e86fb` | history | `docs/images/user_guide/getting-started/1-add-m3u-account.png` | clean |  |
| `6e7e02f9a27adb0b6c41ec0ef2c2fad65a98949c` | history | `docs/images/user_guide/getting-started/1-general-settings-connection-card.png` | clean |  |
| `c9b4003bbdff6c5f3bc9e5430bc5254b10531fc0` | history | `docs/images/user_guide/getting-started/10-channel-groups-created.png` | clean |  |
| `f71b373b2b1d0133a5cb6937d1a449314b87fd22` | history | `docs/images/user_guide/getting-started/11-add-streams-to-channels.png` | clean |  |
| `764593691bc9cb1e0aa56f030e608955ff163496` | history | `docs/images/user_guide/getting-started/12-exit-edit-mode-apply.png` | clean |  |
| `c00033a760808c49e124d95a61eee79afde8ce1d` | history | `docs/images/user_guide/getting-started/12-exit-edit-mode-apply.png` | clean | N1 |
| `7b4ed278ec04c07621571f276d2d16598da7004d` | history | `docs/images/user_guide/getting-started/2-dispatcharr-connection-modal.png` | clean |  |
| `8334fd8cd1b4180c9b775759f64ef65ce7b68457` | history | `docs/images/user_guide/getting-started/2-m3u-account-created.png` | clean |  |
| `643bd00d3ca5015880216b8557ccb91e1b4eb98d` | history | `docs/images/user_guide/getting-started/3-add-epg-source.png` | clean |  |
| `866e9e1146978b7e82930021d729cbb1194838f0` | history | `docs/images/user_guide/getting-started/4-epg-source-created.png` | clean |  |
| `3793ab9850da64daccc3cbcaecbd6a50b7ea3918` | history | `docs/images/user_guide/getting-started/5-select-groups.png` | clean |  |
| `890041efc26ecc3f8dff0a0318c296e5a146e2f5` | history | `docs/images/user_guide/getting-started/6-refresh-m3u.png` | clean |  |
| `c00eb523fa19302ec11ea7760123b9e5877996d1` | history | `docs/images/user_guide/getting-started/7-edit-mode-on.png` | clean |  |
| `4c8bf2c98596873bcda8ae1fc0cda1fd1a1e49d0` | history | `docs/images/user_guide/getting-started/8-create-channel.png` | clean |  |
| `11ed2628460599dd658622b76372c3ab27584545` | history | `docs/images/user_guide/getting-started/9-create-channel-group-modal.png` | clean | N2 |
| `d6754cc42d66d33a2160b8539ae8792fb447d16e` | history | `docs/images/user_guide/getting-started/9-create-channel-group-modal.png` | clean |  |
| `8e3bbe60829f1c09cb86a81a40317ce65f859057` | history | `docs/images/user_guide/operator-workspace/1-channel-manager-1280-collapsed.png` | clean |  |
| `ab5b1a41a77160443a3ff9179cc202af8a186d1e` | history | `docs/images/user_guide/operator-workspace/2-channel-manager-1920-health-expanded.png` | clean |  |
| `b7c6865f6071453f1cded280714746f9e015c49a` | history | `docs/images/user_guide/operator-workspace/2-channel-manager-1920-health-expanded.png` | clean |  |
| `9a4d70e1e73118645e08d56b7b6922176a3351ff` | history | `docs/images/user_guide/operator-workspace/3-channel-manager-1280-edit-actions.png` | clean |  |
| `a1a8a4b375c02136bc200279ac979a537e6684ac` | history | `docs/images/user_guide/operator-workspace/3-channel-manager-1280-edit-actions.png` | clean |  |
| `1590a293d2e244fcf14c2bee702561f12d14cacf` | history | `docs/images/user_guide/operator-workspace/4-channel-manager-1920-edit-collapsed.png` | clean |  |
| `c5bee9545b106b0ae4d602c8847ed957f8f81551` | history | `docs/images/user_guide/operator-workspace/4-channel-manager-1920-edit-collapsed.png` | clean |  |
| `b6e71a886bf030a1ed252319557286d0e8956f4c` | history | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-channels-dark.png` | clean |  |
| `d57c40690c2545359390cfb3569e243e0902ab5c` | history | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-channels-dark.png`<br>`e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-channels.png` | clean |  |
| `0cba0f00ff00bfa1e2936357c864b47988f3d0a5` | history | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-channels-dark.png`<br>`e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-channels.png`<br>`e2e/snapshots/visual-regression.spec.ts-snapshots/channels-tab-dark.png`<br>`e2e/snapshots/visual-regression.spec.ts-snapshots/channels-tab-default.png` | clean |  |
| `47229989b25b46cbedc62c87c7a49a8a0556b837` | history | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-channels.png` | clean |  |
| `1aa1c925d3e18b73d8f3d16f39fd3ebe61c40e3d` | history | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-epg-manager.png` | finding | F3 |
| `f101ae85f7215b887014c810556af352ab858a8a` | history | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-epg-manager.png` | finding | F3 |
| `3a2adb1485c7d91a1fee79868d7d77e8c2944f89` | history | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-epg-manager.png`<br>`e2e/snapshots/visual-regression.spec.ts-snapshots/epg-manager-tab.png` | clean |  |
| `a0e3ece8e000b07b1013e7e032cfe1ebac1ca0df` | history | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-m3u-manager.png` | finding | F2 |
| `b2f08186ae41f65b14cccdb05b94b546099b3a57` | history | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-m3u-manager.png` | finding | F2 |
| `b56d767c1b2d1d8c90e4dd30ac1733c7f34e60c6` | history | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-m3u-manager.png`<br>`e2e/snapshots/visual-regression.spec.ts-snapshots/guide-tab.png`<br>`e2e/snapshots/visual-regression.spec.ts-snapshots/journal-tab.png`<br>`e2e/snapshots/visual-regression.spec.ts-snapshots/stats-tab.png` | clean |  |
| `6e1414e1e628c2406efeef14b0fb388adec9b8d2` | history | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-m3u-manager.png`<br>`e2e/snapshots/visual-regression.spec.ts-snapshots/m3u-manager-tab.png` | clean |  |
| `2047cca7b252f372287102aa45f039888ff7a0a9` | history | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-settings.png` | finding | F1 |
| `f41b5b650da468993a031f3448477521e9c4d81a` | history | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-settings.png` | finding | F1 |
| `4ba5b73e4dc6ae2d361f111e45850e6794d15eea` | history | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-settings.png`<br>`e2e/snapshots/visual-regression.spec.ts-snapshots/settings-tab-dark.png` | finding | F1 |
| `628b20230f8f8a8c3154bee331b83580130d751a` | history | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-settings.png`<br>`e2e/snapshots/visual-regression.spec.ts-snapshots/settings-tab-dark.png`<br>`e2e/snapshots/visual-regression.spec.ts-snapshots/settings-tab.png` | finding | F1 |
| `1d28ac00729658747d88ce3ee2055ba07a70c534` | history | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-streams-pane.png` | clean |  |
| `796bb23da2efd4a0fddbc57ab34d5bffbec19fb4` | history | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-streams-pane.png` | clean |  |
| `8e8c2d2c6aa31f03c95d6222d56d0342e9e3d9db` | history | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-streams-pane.png` | clean |  |
| `968a067593f2614bdb4f466231a35167e608d40b` | history | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-streams-pane.png` | clean |  |
| `d80c4370627ce542ed91afc4245dee7aea3a7ffc` | history | `e2e/snapshots/css-smoke.spec.ts-snapshots/smoke-streams-pane.png` | clean |  |
| `0205998f24b63dfe8cba7224c510ddedb0af52c5` | history | `e2e/snapshots/modals.spec.ts-snapshots/settingsmodal.png` | finding | F1 |
| `38c8e98b3858c867fb2ffe9ace8bed34aec1ddcb` | history | `e2e/snapshots/visual-regression.spec.ts-snapshots/button-primary-hover.png` | clean |  |
| `aa042bc2e2b05a207790dc27d4508c4f997273dd` | history | `e2e/snapshots/visual-regression.spec.ts-snapshots/button-primary-hover.png` | clean |  |
| `ba5370ed05c61853b4a34ace051859afed2b71f0` | history | `e2e/snapshots/visual-regression.spec.ts-snapshots/button-primary-hover.png` | clean |  |
| `fe5163fc02434f79d70d87efe10866a946bf657f` | history | `e2e/snapshots/visual-regression.spec.ts-snapshots/logo-manager-tab.png` | clean |  |
| `641e97d8ca6ab1e160b36b723adf9199ff515ea4` | history | `e2e/snapshots/visual-regression.spec.ts-snapshots/settings-content.png` | finding | F1 |
| `890f87caac9c8367d7ec193185d7bca6ca864ec2` | history | `e2e/snapshots/visual-regression.spec.ts-snapshots/settings-content.png` | finding | F1 |
| `742293ffe3b09c2e317fd2c3dae97ef0795d820e` | history | `e2e/snapshots/visual-regression.spec.ts-snapshots/stats-tab-loaded.png` | clean |  |
| `3557620737581a4ff014e00931dc6b4da1f97645` | history | `e2e/snapshots/visual-regression.spec.ts-snapshots/tab-navigation.png` | clean |  |
| `477913af90e0ab75e6f0b20d7043b2937e3a8c5e` | history | `e2e/snapshots/visual-regression.spec.ts-snapshots/tab-navigation.png` | clean |  |
| `ce3aac388dc4551bc5759215791cef450d3af7d4` | history | `e2e/snapshots/visual-regression.spec.ts-snapshots/tab-navigation.png` | clean |  |
