<p align="center">
  <b>English</b> | <a href="README.zh-CN.md">简体中文</a>
</p>

# icloudpd-x — Reliable iCloud Photos Backup

> [!WARNING]
> **icloudpd-x is in beta and may contain bugs.** A backup may miss files or report incorrect progress. Keep an independent copy of your photos and videos, and verify your backup before deleting any originals.
>
> Beta releases use tags such as `v0.0.8-beta.1` and `v0.0.8-beta.2`. Docker image tags omit the leading `v`. During beta, `latest` may also point to a beta build.

A derivative work based on [icloudpd](https://github.com/icloud-photos-downloader/icloud_photos_downloader)
(icloud-photos-downloader): the same proven download engine, wrapped in a fully
managed experience.

- **Everything from the WebUI or a Telegram Bot** — login, 2FA, scope, scheduling, verification; no terminal required
- **Built-in Tailscale** — one-click login from your browser with an automatic HTTPS certificate; no public ports, no reverse proxy to configure
- **Multi-language UI** — English, 简体中文, 繁體中文, 日本語, 한국어
- **A real inventory of your photo library** — live backup progress, four-level file verification and honest completion verdicts, never a blind "done"

Core principle: **prevent download processes from exiting early while reporting success** —
trustworthy scans, resumable tasks, honest verification.

## ⚠️ Data Safety & Disclaimer

- **Back up your important data yourself.** Photos and videos are irreplaceable: disk failure, filesystem corruption, software defects, or misoperation can all destroy data on the backup target. Always keep **multiple independent copies** of your important data (e.g. cloud originals plus another physical medium, beyond this service). **Never treat any single copy as your only backup.**
- **Do not expose the service port directly to the public internet.** The WebUI is not hardened for public-internet exposure (plaintext HTTP, no network-layer protection). Direct exposure risks scanning, intrusion, and data leakage. For remote access use the **built-in Tailscale** (recommended, zero public exposure) or a **reverse proxy with HTTPS**.
- This project is provided **"AS IS", without warranty of any kind** (express or implied, including merchantability and fitness for a particular purpose). By using it you understand and agree that **the authors and contributors are not liable for any data loss, damage, or consequential loss**.
- Enable periodic scrub and Telegram completion notifications to catch backup anomalies early; run a full verification before replacing or migrating disks.

## Screenshots

![Dashboard — real progress with conditional backup verdicts](docs/screenshots/dashboard-en.jpg)

| iCloud Auth (full WebUI flow, incl. 2FA) | Scans & Tasks |
|---|---|
| ![iCloud Auth](docs/screenshots/auth-en.jpg) | ![Scans](docs/screenshots/scans-en.jpg) |

| Verification Report | Telegram Remote Control |
|---|---|
| ![Verify](docs/screenshots/verify-en.jpg) | ![Telegram](docs/screenshots/telegram-en.jpg) |

## Features

- Full cloud scan with a persistent, immutable inventory (offset pagination + cloud count cross-check)
- Cloud-vs-local diff by asset identity and version (never trusts database state; verifies the disk)
- Independent download tasks: lease claiming, exponential backoff retries, 429 rate-limit pause, container-restart recovery
- Four-level verification model (UNVERIFIED → TRANSFER_VERIFIED: the bytes equal what was downloaded and hashed) + periodic scrub
- WebUI shows real progress and **conditional** backup verdicts (never an unconditional "everything is forever complete")
- Read-only migration from existing icloudpd directories (dry-run first; never moves or deletes)
- Telegram Bot remote control (full whitelisted command set + client menu button) with WebUI-based setup and automatic chat_id discovery; status/event pushes share the same event source as the WebUI SSE
- Webhooks: send GET/POST to your own services at stages such as backup completion (with `{{template variables}}`), with a built-in MT Photos gallery-scan preset; secrets are stored encrypted and can be tested by hand
- One-way backups never delete files automatically. Manual cleanup moves backed-up iCloud items to Recently Deleted and preserves local copies.

See [ARCHITECTURE.md](ARCHITECTURE.md) for architecture, [docs/upstream-audit.md](docs/upstream-audit.md)
for the upstream audit, and [docs/adr.md](docs/adr.md) for key decisions.

## Requirements (Apple account prerequisites)

This tool relies on Apple's "Access iCloud Data on the Web" interface (the same
requirement as upstream [icloudpd's iCloud Prerequisites](https://github.com/icloud-photos-downloader/icloud_photos_downloader#icloud-prerequisites)).
Before using it, your account must meet the following conditions:

- **Enable "Access iCloud Data on the Web"**: iPhone / iPad → Settings → [your name] → iCloud → Access iCloud Data on the Web
- **Disable Advanced Data Protection (ADP)**: Settings → [your name] → iCloud → Advanced Data Protection → off (upstream requirement; with ADP on, Apple servers return ACCESS_DENIED)
- **Sign in with the primary Apple ID password, with two-factor authentication (2FA) enabled**: app-specific passwords do not work for iCloud Photos (upstream limitation, see [issue #948](https://github.com/icloud-photos-downloader/icloud_photos_downloader/issues/948))

If these are not met, Apple servers refuse access (ACCESS_DENIED) or login fails —
that's an Apple-side restriction neither this project nor upstream can bypass.

## Quick Start (Docker Compose)

**Option 1: Pull the official image (recommended)** — multi-arch (amd64/arm64), CI publishes
to both GHCR and Docker Hub on `v*` tags:

```bash
docker run -d --name icloud-backup --restart unless-stopped \
  -p 7788:7788 \
  -e TZ=Asia/Shanghai -e PUID=99 -e PGID=100 \
  -v /mnt/user/appdata/icloudpd-x/config:/config \
  -v /mnt/user/appdata/icloudpd-x/database:/database \
  -v /mnt/user/photos:/photos \
  ghcr.io/baofeidyz/icloudpd-x:latest
# Also mirrored on Docker Hub: docker.io/baofeidyz/icloudpd-x:latest
```

> Images become available after a GitHub tag is pushed (use Option 2 before that).
> Unraid users can install via a CA template, see [docs/deployment-unraid.md](docs/deployment-unraid.md).

**Option 2: Build locally**

```bash
git clone https://github.com/baofeidyz/icloudpd-x && cd icloudpd-x
npm install --prefix frontend --no-package-lock --registry=https://registry.npmjs.org/ && npm run build --prefix frontend   # build the frontend
docker compose up -d --build
```

Open `http://127.0.0.1:7788`. **For Unraid deployment see [docs/deployment-unraid.md](docs/deployment-unraid.md)**.

### Workflow (entirely in the WebUI, no terminal required)

1. First open → set the admin password
   - **Login hardening** (optional): TOTP two-factor (authenticator app) and passkeys
     (requires HTTPS or localhost) can be bound on the "Security" page. Once a passkey is
     registered, password login is disabled automatically (restored when all passkeys are removed)
   - **No admin password reset**: there is no "forgot password" path. If all credentials
     (password / TOTP / passkey) are lost at once, the only recovery is to stop the service,
     wipe the `config` directory, and re-initialize; backup progress lives in the `database`
     directory and is unaffected
2. "iCloud Auth" page → enter your Apple ID and **login password** → enter the verification
   code sent to your devices → status becomes AUTHENTICATED
   (the password is written only to the restricted file `/config/apple-id-password`, mode 0600, never logged)
   - The account must enable "Settings > Apple ID > iCloud > **Access iCloud Data on the Web**"
     and **disable Advanced Data Protection (ADP)**, or Apple returns ACCESS_DENIED (upstream requirement)
   - Login requires the **primary Apple ID password** with two-factor authentication (2FA) enabled;
     **app-specific passwords do not work for iCloud Photos** (upstream icloudpd doesn't support
     them either, see [issue #948](https://github.com/icloud-photos-downloader/icloud_photos_downloader/issues/948))
3. Dashboard → **Scan now**, then **Start backup**. Scanning only builds the inventory; downloading
   begins only when you press Start backup. Once the backup is complete the button is disabled until
   a new scan finds files that are not on disk yet.
   Scanning also indexes **files already on disk** in the backup directory: matches (by
   filename + size) count toward the completion rates and are hash-verified automatically
   in the background — pre-existing files are not re-downloaded; ones that fail verification
   are quarantined and downloaded again. The "Verified backup" status still requires
   verification to pass.
4. When all tasks finish, a confirmation scan is triggered automatically. Only after two
   consecutive identical scans and all verifications passing does the system show
   **"Verified backup (scope / point-in-time / verification level)"** — the only "done" wording this system ever uses

### Incremental scans, edits and local verification

Stop the service and back up the configuration, SQLite database and media before upgrading. Run a full scan to establish a baseline for each supported library. Then select incremental scanning manually. Repeat the full scan if the baseline expires. Empty deltas skip the local directory walk. A delta alone cannot establish backup completeness or authorize cleanup.

Auto mode defaults to full scans. Compare manual deltas against full scans before enabling automatic deltas. Set the service environment variable `ICLOUDPD_AUTO_DELTA` to a comma-separated list of `account_id:library` pairs from `library_checkpoints` in `GET /api/v1/status` and restart. Auto mode rebuilds after seven days or a scope change. Remove the variable and restart to disable automatic deltas.

Before enabling it, compare the delta result with an independent full enumeration using a read-only tool:

```sh
.venv/bin/python scripts/shadow_compare.py --config-from <config dir> --route library --rounds 2
.venv/bin/python scripts/shadow_compare.py --config-from <config dir> --route shared-lib:<library name> --rounds 2
```

It copies the existing session into a temporary directory (never the stored password), uses a temporary database, downloads no media and starts no backup. The report holds counts and irreversible record tags only. Enable automatic deltas for a library only when the verdict is `consistent`; `differences` means a change was not reflected by the delta and the library should stay off.

The scan page shows why a library last fell back to a full scan (expired change token, unreadable record shape, too many changes) and how many times. An empty delta, or one that only changed favourites or similar attributes, produces no new manifest and does not withdraw an existing confirmation.

Performance reference (synthetic libraries, offline): a full scan takes about 7 seconds for 10,000 assets and 65 seconds for 100,000. An empty delta costs one change request with no enumeration, no disk walk and no file hash at any size. A delta with changes keeps a manifest copy of about 1 MB per 10,000 assets (11 MB per 100,000) in under a second, reclaimed after the history retention period (365 days by default).

Tick “Edited JPEG (adjusted)” under backup photo versions on the iCloud account page and edited photos and videos are downloaded with the backup. Every edition is stored as its own file (an `-adjusted` suffix): the original is never overwritten and neither is any existing file. The box is ticked by default; scan again after saving. Unticking it rebuilds the change baseline on the next scan and keeps files already downloaded. “Alternative format (alternative, `-edited` suffix)” is a separate option that also keeps every copy. Edits reverted between scans may be unavailable.

Full verification rereads file contents. Fast checks can skip previously hashed files with unchanged size and modification time and may miss same-size corruption. CSV and JSON reports contain relative paths. Keep exports private.

### iCloud file cleanup

Select an account and sort files by size in the cleanup tab. The list comes from the latest complete scan and may differ from the current iCloud library.

- The grid opens by default. Switch to the list for a denser view. Your browser remembers your choice. Cards show file size, capture time in your local time zone, and the camera model when recorded. Loading thumbnails and device metadata from iCloud uses network data without downloading originals.
- Click a thumbnail or filename to view an image or play and seek through a video. Preview uses a verified local copy when available. If the local file is missing or fails to play, the viewer requests an iCloud preview of that file, edited or original as listed (medium, or large or small when no medium exists), then tries the original cloud resource if needed. This uses network data. Files are served without transcoding, so HEIC and HEVC support depends on your browser and device.
- Select multiple backed-up items or Shift-click to select a range on the current page. The range skips read-only items. Confirm the batch once to move selected items to Recently Deleted.
- **Each selection covers an entire photo or video.** Selecting the MOV component of a Live Photo also affects its paired image. Changes to a shared library may affect other members.
- Review the affected files in the dialog. Type the exact phrase shown in your interface language (in English, `I have backed up and confirm deletion`), then confirm.
- The server rechecks the local backups and streams the associated files from iCloud to compare their contents. Large files can take time and consume download bandwidth. A matching filename and size alone are insufficient. If a backup is incomplete or cannot be verified, cleanup is blocked. Items without a completed backup are read-only here. To delete them, use Photos on iOS, iPadOS or macOS.
- Successful cleanup moves the item to Recently Deleted and keeps your local backup. If the outcome is unclear, check your Apple device and rescan before taking further action.

### Migrating an Existing icloudpd Directory

"Migration" page → enter the old icloudpd directory path (inside the container; an extra
read-only mount works) → dry-run preview of matched/ambiguous/missing counts → confirm
adoption. Candidates without strong verification are re-downloaded per policy into a
separate path; **the system never moves or deletes your old files**.

### Multi-Account

One deployment can back up multiple Apple IDs: enter another Apple ID on the "iCloud Auth"
page to add an account (re-entering the same Apple ID for an authenticated account triggers
re-login). Each account gets:

- Its own iCloud session and credentials (`/config/accounts/<id>/`, isolated; the first
  account keeps using the `/config` root for single-account compatibility)
- Its own library inventory and download plan; files are stored per account
  (`<PHOTOS_DIR>/account-<id>/`)
- Its own completion verdict; the dashboard shows per-account progress and the aggregate
  verdict is the honest AND across accounts (never the best case)

2FA supports both push codes and **SMS codes** (pick a trusted device when push fails);
daily scans and confirmation scans are scheduled per account.

## Shutdown and recovery

Use `docker stop -t 10 <container>` or `docker restart -t 10 <container>` with the defaults. The image includes Tini. Keep the existing Unraid template and mounts. Compose allows 15 seconds. The optional `SHUTDOWN_TIMEOUT_SECONDS` sets the internal ceiling (default 8 seconds, range 1–3600). Keep Docker's timeout longer. The supervisor allows up to 5 seconds for the managed group to exit and up to 1 second to reap it after escalation. Check logs for `forced`, `incomplete` and `elapsed_ms`.

Run one instance per data set. Preserve `/config`, `/database`, `/photos` and your original master key. Interrupted downloads restart at byte zero. When a file record was committed before task completion, recovery checks its size and SHA-256 first. Authenticated accounts repeat interrupted scans without starting a new backup. See the [shutdown test report (Chinese)](docs/shutdown.md).

## Development

```bash
uv sync                                   # backend (locked via uv.lock)
uv run pytest -m "not real_icloud"        # all mocked tests (105+)
uv run pytest -m real_icloud              # real-account smoke test (needs env vars, skipped by default)
uv run ruff check backend tests
npm install --prefix frontend --no-package-lock --registry=https://registry.npmjs.org/ && npm run build --prefix frontend
docker compose up -d --build
```

Configuration: env vars `ICLOUD_BACKUP_DB` (SQLite path, **must be on a local filesystem,
not SMB/NFS**), `PHOTOS_DIR`, `PUID`/`PGID`, `PORT`, `BIND_HOST`, `TZ`, `FRONTEND_DIST`.

### Telegram Bot (optional)

Setup is fully WebUI-driven (the "Telegram" page in the bottom dock), no terminal needed:

1. Create a bot with [@BotFather](https://t.me/BotFather) and get the token
2. Paste the token on the "Telegram" page and save (stored AES-GCM encrypted; the page only
   shows the last 4 characters)
3. Send any message to the bot from your Telegram account — the chat appears automatically
   in the "discovered" panel (real-time via SSE, no manual chat_id lookup)
4. Click "Allow" to whitelist it
5. Click "Send test message" to verify the link

**Config sources and compatibility**: priority is env vars (`TELEGRAM_BOT_TOKEN` /
`TELEGRAM_CHAT_IDS`) > WebUI encrypted storage > legacy files `/config/telegram.token` +
`/config/telegram.chat_ids` (read-only compatibility). Env users keep their behavior after
upgrade; when legacy files are detected the page offers one-click migration (into encrypted
storage, deleting the old files — deletion failure warns but doesn't block). Saved config
takes effect hot, no container restart; with nothing configured the feature is fully
disabled (zero network requests).

**Command menu** (registered via `setMyCommands` when the channel starts; visible as the
client's menu button; only whitelisted chats get responses — messages outside the whitelist
have zero side effects):

`/status /accounts /tasks /scan /pause /resume /retry_failed /verify /scrub /settings /help`

Login and 2FA are **WebUI-only**: the bot offers no command that accepts Apple IDs,
passwords, or verification codes; messages outside the whitelist or resembling credentials
are not processed, echoed, or logged — the bot only points you to the WebUI. Task finals,
scan completions, auth suspensions and similar events are pushed automatically to
whitelisted chats (same event source as the WebUI SSE, redacted; the Telegram page also
refreshes via SSE with polling as fallback).

### Webhooks (optional)

Send HTTP requests (GET / POST) to **your own services** at stages such as *backup completed*,
with template variables. A built-in **MT Photos gallery scan** preset makes newly backed-up photos
show up in MT Photos as soon as a backup finishes. Configure everything on the WebUI "Webhooks"
page (bottom dock) — no terminal needed:

- **Generic webhook**: URL, method, headers and body. `{{variables}}` work in the URL, headers and
  body (e.g. `{{verified}}`, `{{failed}}`, `{{time}}`, `{{event}}`). In a JSON value position the
  type is kept (numbers unquoted, booleans as true/false, objects expanded); inside quotes the value
  is inserted as text.
- **MT Photos scan**: enter the server URL and API key, click "Load galleries" and pick the gallery
  to scan. It calls MT Photos' `GET /gallery/scan/{galleryId}` with an `x-api-key` header.
  The API key must be created by an **admin** account in MT Photos (the endpoint is admin-only).
- **Debugging**: every endpoint has "Send test request", and you can test a form before saving it.
  The page shows the request as sent (secrets masked), the response body and the elapsed time, and
  distinguishes timeout / connection / TLS / redirect / HTTP error status.
  Note: testing the MT Photos preset **really triggers a gallery scan**.

**Security**: endpoint configuration (API keys, auth headers) is stored with AES-256-GCM
encryption; only the last 4 characters of a secret are ever shown, in the page or in logs.
Leaving a secret blank or resubmitting its mask keeps the stored value. Only `http://` and
`https://` are allowed, credentials may not be embedded in the URL, and **redirects are not
followed** (so secrets are never sent to another host). Every endpoint requires an admin session and
mutations are CSRF-protected. Save / toggle / delete take effect immediately — no container restart.

**"Backup completed"** uses the same rule as the rest of this service: no task is pending,
downloading or waiting for a retry. If some files ultimately failed or are paused pending
re-authentication, the request carries the counts in `failed` / `auth_required` and
`has_failures` is `true` — whether that still triggers a scan is up to the receiving side.

### Remote Access (built-in Tailscale, optional)

The image ships with Tailscale so the WebUI can be exposed securely to your own tailnet —
one of the **recommended remote access paths** (the VPN option of "HTTPS reverse proxy or
trusted VPN" from spec §13). No public port exposure, no reverse proxy to configure.
Off by default (`TAILSCALE_ENABLED=false`): zero extra processes, behavior unchanged.

**Login methods (either, or both):**

1. **WebUI login (recommended, no auth key)**: after enabling, click "Log in to Tailscale"
   on the "Remote Access" page, then open/copy the auth URL on any device logged into the
   same tailnet (valid for 10 minutes).
2. **Auth key silent login**: happens automatically at startup, ideal for headless setups.

```yaml
# compose.yaml (fully commented example in compose.yaml's Tailscale block)
environment:
  TAILSCALE_ENABLED: 'true'
  # TAILSCALE_AUTH_KEY: 'tskey-auth-xxxxxxxx'   # optional; see "Getting an auth key"
```

| Env var | Default | Description |
|---|---|---|
| `TAILSCALE_ENABLED` | `false` | Enable Tailscale management (builtin mode requires running the container as root) |
| `TAILSCALE_MODE` | `auto` | `auto`: use an externally mounted `tailscaled.sock` (e.g. the Unraid plugin "Use Tailscale") if detected, otherwise start the in-container `tailscaled`; `builtin`: force in-container daemon; `external`: force external socket (no in-container daemon) |
| `TS_SOCKET` | `/var/run/tailscale/tailscaled.sock` | tailscaled socket path (override when the Unraid plugin mounts it elsewhere) |
| `TAILSCALE_AUTH_KEY` | — | One-time auth key; passed only as a CLI argument, **never printed to logs**. If unset the service still starts and you can log in from the WebUI |
| `TAILSCALE_EXTRA_ARGS` | — | Extra flags passed to `tailscale up`, e.g. `--advertise-exit-node`, `--ssh` |
| `TAILSCALE_STATE_DIR` | `/config/.tailscale` | tailscaled state directory (inside the /config volume, survives restarts) |
| `TAILSCALE_USERSPACE` | `true` | Userspace-networking by default: **no `/dev/net/tun` or NET_ADMIN needed** (works on Unraid). Set `false` for kernel tun (requires `cap_add: NET_ADMIN` + `/dev/net/tun` mapping, see compose.yaml comments) |
| `TAILSCALE_SERVE` | `true` | After login, automatically `tailscale serve` so the WebUI is exposed to the tailnet over HTTPS; failure warns but doesn't block. **builtin mode only** (in external mode, serve is managed by the host plugin; the container port is reachable via the node's Tailnet IP) |
| `TAILSCALE_SERVE_PORT` | same as `PORT` (7788) | Target port that serve proxies to |
| `HTTPS_PROXY` / `HTTP_PROXY` | empty (direct) | Outbound proxy (optional): set when Telegram (`api.telegram.org`) is unreachable from your network; the Telegram channel then connects through it. The address must be reachable from inside the container (not `127.0.0.1`) |
| `NO_PROXY` | empty = default bypass list | Hosts that bypass the proxy. When left empty the entrypoint applies a default list: loopback / built-in Tailscale and the tailnet / private ranges / Apple·iCloud — so the proxy only carries Telegram traffic and **does not interfere with Tailscale** or iCloud syncing. A value you set is used verbatim (see `docs/deployment-unraid.md`) |

**Unraid Tailscale plugin**: Unraid 7 / the official plugin's "Use Tailscale" toggle mounts
the host plugin's `tailscaled.sock` into the container (same path as this container);
`TAILSCALE_MODE=auto` detects this and switches to external mode — the WebUI "Remote Access"
page then operates that node directly (login/status/logout) without spawning an extra
in-container node. See `docs/deployment-unraid.md`.

**Getting an auth key**: log in to the [Tailscale admin console](https://login.tailscale.com/admin/settings/keys) →
Generate auth key; **Reusable** is recommended (survives restarts). Auth keys are sensitive
credentials — inject them via an env file rather than committing them in compose.yaml.

**How to access**: after login, the WebUI is reachable two ways —

1. **Direct tailnet IP**: `http://<node's 100.x.x.x>:7788` (shown on the "Remote Access" page)
2. **HTTPS (recommended)**: `https://<machine-name>.<tailnet-name>.ts.net` (requires MagicDNS
   and HTTPS certificates in the admin console; `tailscale serve` proxies automatically, no
   cert management; in builtin mode serve can be toggled from the WebUI)

Note: in userspace-networking mode **inbound access to the WebUI works fully**; outbound
access from the container to other tailnet devices requires extra SOCKS/HTTP proxy config
in userspace mode, or kernel tun mode (`TAILSCALE_USERSPACE=false`). The container health
check still hits `127.0.0.1:7788`; Tailscale login state does not affect health (not being
logged in never marks the container unhealthy). When the container stops, tailscaled exits
with it (tini/container runtime handles signals); state persists, so the next start
reconnects automatically without an explicit `tailscale down`.

## ⚠️ Limitations & Unverified Items (Honest Disclosure)

The following capabilities are **implemented per source-code audit** but have **not been
verified against a real iCloud account**:

1. **The real auth/2FA flow** (SRP protocol, push notification trigger) — programmatically
   confirmed from source, real-world behavior awaits user validation; **SMS codes / 2SA
   device selection WebUI orchestration is still pending** (currently push codes only)
2. **Content equality with iCloud** — Apple's `fileChecksum` is not a hash of the delivered
   bytes (checked against local files in 2026-12), so verification proves a file still equals
   what was downloaded and hashed, never that it equals the cloud. Only cleanup compares
   cloud bytes, right before a deletion
3. **Range-based resume** — implemented upstream, not enabled in v0.1 (ADR-0003); failures re-download whole files
4. **Library scope** — shared albums (subscription-type) unsupported upstream; shared
   library (iOS 16 multi-zone) / hidden / recently-deleted have implementation entry points
   but real coverage is unverified; the UI marks them as unknown
5. **Real-world shape of 429 / ACCESS_DENIED and Retry-After behavior**
6. **FIDO security key accounts** cannot complete auth via WebUI alone (physical key needed, upstream limitation)
7. Two identical scans **do not prove** Apple's servers have no systematic omission;
   "verified backup" only refers to what the API can see
8. **Filename decryption (filenameEnc) and `res*Fingerprint` semantics**, download URL
   lifetime, pagination sort direction (upstream source contradicts itself) — all pending
   real-account testing; v0.1 names files deterministically by resource key

Non-goals: photo browsing, AI classification, two-way sync, automatic or permanent cloud deletion,
cross-account dedup, high-concurrency downloads.

### Auto-Recovery and Auto Re-Login After Restart

On restart the service first restores the login state from the persisted session token;
Apple rejects tokens right after a fresh 2FA for about 5–7 minutes (more pronounced on the
cn domain). During that window, resume failures retry every 90 seconds, up to 5 times.
Once all retries fail (token confirmed dead), the adapter **re-logs-in automatically** with
the stored Apple ID password: your iPhone gets a 2FA push — **just approve it**, no need to
re-enter username or password in the WebUI. If push is unavailable, the WebUI guides you
through the code entry as usual (PENDING_MFA / SMS branches). If you don't want auto
re-login to trigger pushes, delete the `apple-id-password` file in the config directory
(recovery then requires manual login).

## Troubleshooting

| Symptom | Fix |
|---|---|
| Container keeps restarting | `docker logs icloud-backup`; most common cause: /database on a network mount |
| ACCESS_DENIED | Check "Access iCloud Data on the Web" is on and ADP is off |
| Dashboard shows "waiting for auth" | Session expired; re-submit 2FA on the "iCloud Auth" page, the queue recovers automatically |
| Tasks stuck in RETRY_WAIT | Exponential backoff (up to 1 hour by default); manual retry resets the counter |
| File verification failed | Manual scrub on the "Verification" page; corrupt files are quarantined with originals kept, repair tasks generated automatically |

## Star History

[![Star History Chart](https://api.star-history.com/svg?repos=baofeidyz/icloudpd-x&type=Timeline)](https://star-history.com/#baofeidyz/icloudpd-x&Timeline)

## Acknowledgements

- [icloud-photos-downloader/icloud_photos_downloader](https://github.com/icloud-photos-downloader/icloud_photos_downloader)
  — this project is a derivative of icloudpd; the vendored `pyicloud_ipd` in `backend/vendor/` comes from its source.
- [boredazfcuk/docker-icloudpd](https://github.com/boredazfcuk/docker-icloudpd)
  — the widely used icloudpd Docker container; its design (e.g. `PHOTO_SIZE` semantics) informed parts of this project.

## License

MIT (see [LICENSE](LICENSE)). `backend/vendor/` contains pyicloud_ipd / foundation from
icloud_photos_downloader v1.35.0 (MIT); see [backend/vendor/PROVENANCE.md](backend/vendor/PROVENANCE.md)
for provenance.
