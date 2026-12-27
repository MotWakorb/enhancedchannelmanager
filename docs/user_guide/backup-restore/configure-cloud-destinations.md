# Configure Cloud Destinations

> **Status:** Shipped in v0.18.0. **S3 (including S3-compatible), Google Drive, and WebDAV are fully shipped. Dropbox and OneDrive adapters exist in the codebase but are deferred. See the per-provider notes below.**

---

## Why configure a cloud destination

A local backup protects you from accidental ECM misconfiguration or data loss within your host. It does not protect you from host failure, disk failure, or container loss. Configuring a cloud destination sends each backup artifact to durable, off-host storage automatically after every successful backup run.

You can configure multiple cloud destinations. Each destination applies the retention policy independently: a failed upload to one destination does not prune backups at another destination, and a failed upload never prunes the local copy.

---

## All providers: common SSRF security behavior

Every cloud destination URL passes through ECM's SSRF (Server-Side Request Forgery) chokepoint before any connection is made. This is a non-bypassable security control:

- **Always-blocked addresses** (in both LAN-friendly and public-only mode): link-local (`169.254.x.x`, which includes the AWS/cloud metadata endpoint), the Alibaba Cloud, Azure and Oracle Cloud host-service addresses (`100.100.100.200`, `168.63.129.16`, `192.0.0.192`), the IPv6 cloud metadata addresses (such as AWS `fd00:ec2::254`), multicast, IPv6 link-local, unspecified addresses, and non-http(s) URL schemes.
- **LAN-friendly mode (default):** loopback, RFC 1918 private addresses (`192.168.x.x`, `10.x.x.x`, `172.16-31.x.x`), RFC 6598 shared addresses (`100.64.0.0/10`, which includes Tailscale peers), and IPv6 unique-local addresses (`fc00::/7`, such as `fd00::` addresses on a Docker network with IPv6 turned on) are allowed. Use this when your WebDAV server, S3-compatible endpoint, VPN peer, or second ECM instance is reachable through one of those ranges.
- **Public-only mode:** loopback, RFC 1918, RFC 6598, and IPv6 unique-local addresses are blocked. Switch to this mode if your threat model requires it: Settings → Backup & Restore → "Where backups can be sent".

DNS-rebinding is mitigated by resolving the endpoint hostname before connecting and then connecting by the resolved IP address, not by re-resolving at connection time.

---

## All providers: the Upload Path

Every target has an **Upload Path**: the folder its backups go to, inside the provider's own root. `/` (the default) means the root itself.

| Provider | The root the Upload Path sits inside |
|-|-|
| S3 | The bucket. |
| WebDAV | The Base URL. |
| Google Drive | The **Folder ID**. Missing subfolders are created on the first upload. |
| OneDrive | The **Folder Path**, or the drive root when that is blank. |

So a Google Drive target with Upload Path `ECM/daily` uploads to a `daily` folder inside an `ECM` folder inside the shared Folder ID. Retention lists and prunes only that folder.

Separate folders with `/`. ECM tidies harmless forms: repeated slashes become one (`a//b` is `a/b`), leading and trailing slashes are dropped, and a `.` folder is dropped. Saving the target stores the tidied path. A target saved before this release with such a path keeps backing up, to the tidied path, and the log notes it once per backup with the target's name.

ECM refuses an Upload Path with a `..` folder, a backslash, a drive letter such as `C:`, or a control character. Saving such a path is refused. A target saved before this release with such a path fails its upload, and the failure notification names the target and its Upload Path; edit the target to fix it.

Up to v0.18.2-0279, Google Drive and OneDrive ignored the Upload Path. A target with the default `/` keeps uploading where it always did. A target that had another Upload Path saved now uploads into that folder.

Backups that target made before this release stay where they were: in the Google Drive Folder ID, or in the OneDrive Folder Path or drive root. ECM does not move or delete them, and retention at that target no longer counts them or prunes them. Remove them yourself in Google Drive or OneDrive when you no longer need them.

---

## S3 and S3-compatible (MinIO, Backblaze B2)


The S3 adapter supports AWS S3, MinIO, and Backblaze B2. Any service that implements the S3 API is supported via a custom endpoint URL.

### Required credentials

| Field | Description |
|-|-|
| **Bucket name** | The S3 bucket to upload artifacts to. |
| **Access key ID** | AWS/MinIO/B2 access key. |
| **Secret access key** | AWS/MinIO/B2 secret key. |

### Optional credentials

| Field | Description |
|-|-|
| **Endpoint URL** | Custom endpoint for MinIO, B2, or any S3-compatible service. Omit for AWS (the standard AWS regional endpoints are used). |
| **Region** | AWS region (default: `us-east-1`). Ignored for custom endpoint services. |

### Security notes

- A custom `endpoint_url` is pre-resolved and validated through the SSRF denylist before the S3 client is built. An endpoint pointing at `169.254.169.254` (the cloud-metadata service) is refused before any socket opens.
- For AWS, the standard regional endpoints are public AWS infrastructure and are not operator-influenced, so they are not pre-resolved.

### Setup walkthrough

1. Go to **Settings → Backup & Restore → Cloud Storage Targets**.
2. Click **Add Cloud Target**.
3. In **Provider**, select **Amazon S3 / S3-Compatible**.
4. Fill in the required fields.
5. Click **Test Connection** to confirm ECM can reach the bucket.
6. Click **Create Target**.

On the next scheduled backup, ECM uploads the artifact to this bucket and verifies the upload before applying the retention policy.

---

## WebDAV


The WebDAV adapter works with any RFC 4918 WebDAV server: Nextcloud, ownCloud, Apache `mod_dav`, `rclone serve webdav`, a NAS's built-in WebDAV service, and others.

### Required credentials

| Field | Description |
|-|-|
| **Base URL** | The base URL of the WebDAV endpoint (e.g., `http://192.168.1.50/webdav/backups`). |
| **Username** | Basic auth username (leave blank if the server requires no auth). |
| **Password** | Basic auth password. |

### Optional

| Field | Description |
|-|-|
| **Allow insecure TLS** | Disable TLS certificate verification. Use only on isolated LANs where you control both endpoints. Every upload using this setting is logged. |

### Security notes

- The base URL is validated through the SSRF chokepoint before any connection is made.
- Uploads are streamed from disk. The artifact is never read whole into RAM.
- The `Authorization` header value is masked before logging.

### Setup walkthrough

1. Go to **Settings → Backup & Restore → Cloud Storage Targets**.
2. Click **Add Cloud Target**.
3. In **Provider**, select **WebDAV (Nextcloud, ownCloud, NAS)**.
4. Enter the base URL and optional credentials.
5. Click **Test Connection**.
6. Click **Create Target**.

---

## Google Drive


The Google Drive adapter uses service account (app-only) authentication. It needs no extra packages: ECM talks to Google's Drive API directly.

Before this release, a Google Drive target could not upload or test anything. The packages it relied on were not in the image, so every backup to it failed and **Test Connection** answered "Google Drive request failed". Targets you saved then work now without changes.

### Required credentials

| Field | Description |
|-|-|
| **Service account key** | The JSON service account key file contents from the Google Cloud Console. |
| **Folder ID** | The Google Drive folder ID where artifacts will be uploaded (from the folder's URL). It can also be a shared drive's ID. ECM refuses to save or test a Folder ID that is not a Drive ID (letters, digits, `-` and `_` only). A target saved before this check with such an ID still loads; its Test Connection and its backups fail with a message naming the Folder ID until you correct it. |

### Setup notes

- Create a service account in the Google Cloud Console, enable the Drive API, and download a JSON key file.
- Paste the full contents of the JSON key file into the **Service account key** field. ECM reads `client_email`, `private_key` and `private_key_id` from it. The key must be an RSA key, which is what the Console creates.
- **Use a shared drive.** Google gives a service account no storage of its own, so an upload into a folder in a person's My Drive can be refused for lack of storage, even after Test Connection succeeds. Put the backup folder in a shared drive (Google Workspace) and add the service account's email address to that shared drive as a **Content manager** or **Manager**. Retention deletes old backups permanently, not to the trash, and Google may allow that only for a **Manager**.
- **Security: share only the backup folder.** ECM asks Google for full Drive access for the service account, because the narrower access covers only files ECM created itself and cannot see a folder you share with it. A service account reaches only what is shared with it, so share only the backup folder or the backup shared drive with it, nothing else. Anything else you share with it, ECM's key can read and change.
- **Test Connection** checks that the key can sign in and that the Folder ID names a folder the service account can see. A Folder ID that names a file is refused.
- ECM reaches only `oauth2.googleapis.com` and `www.googleapis.com`, over HTTPS on port 443. If your network filters outbound traffic, allow those two hosts. The key's own `token_uri` is not used.
- Uploads are sent in 8 MiB pieces, so a large backup is never held in memory whole.

### Setup walkthrough

1. Go to **Settings → Backup & Restore → Cloud Storage Targets**.
2. Click **Add Cloud Target**.
3. In **Provider**, select **Google Drive**.
4. Paste the service account JSON and fill in the folder ID.
5. Click **Test Connection**.
6. Click **Create Target**.

---

## OneDrive / SharePoint

**Status: Code exists but DEFERRED in v0.18.0. Configuring an OneDrive target will produce a per-target failure on each backup run without uploading anything.**

OneDrive support using the Microsoft Graph API (client credentials OAuth2 flow) is planned but not wired for upload in v0.18.0. It will be connected in a follow-up release.

Do not configure an OneDrive cloud destination in v0.18.0. If you have one configured, remove it or switch to a different provider until this is resolved.

---

## Dropbox

**Status: Code exists but DEFERRED in v0.18.0. Configuring a Dropbox target will produce a per-target failure on each backup run without uploading anything.**

Dropbox support is planned but not wired for upload in v0.18.0. It will be connected in a follow-up release.

Do not configure a Dropbox cloud destination in v0.18.0. If you have one configured, remove it or switch to a different provider until this is resolved.

---

## Remove a cloud destination

1. Go to **Settings → Backup & Restore → Cloud Storage Targets**.
2. Click the delete icon on the destination's row.
3. The **Delete Cloud Target** dialog names the destination and states what
   happens. Click **Delete cloud target** to confirm, or **Cancel** (or
   Escape) to keep it.

**Result:** Backups stop uploading to that destination. A backup schedule
configured to upload there reports a failure until you change that schedule.
Backups already uploaded stay at the destination: ECM does not delete them.

---

## Retention at cloud destinations

When retention is turned on (**Settings → Scheduled Tasks → DBAS Backup → Backup Retention**, off by default; see [Retention model](backup-overview.md#retention-model)), ECM applies the same policy to each cloud destination after a verified-successful upload to it:

- Keep the newest N backups (default: 7).
- Additionally prune any backup beyond the newest N that is older than the maximum age (default: 30 days).

Retention is applied independently per cloud destination. A failed upload to one destination does not prune artifacts there (no pruning without a verified-successful new upload).

---

## Testing and troubleshooting

- **Test Connection button**: use this before saving a new destination. It confirms ECM can reach the endpoint and authenticate.
- **Task history**: after a backup run, check the DBAS Backup task card's own **History** expander under **Settings → Scheduled Tasks** for per-destination upload results. There is no separate "Task History" destination in Settings; run history lives per-task.
- **Notifications**: a failure notification is emitted when an upload fails. The notification includes the destination name (never the URL or credentials).

See [Troubleshoot a restore](troubleshoot-restore.md) for further diagnostic patterns.
