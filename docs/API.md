# Metixel Photoframe Internal API Documentation
#
# This document describes the internal IPC protocol and REST API for Metixel Photoframe.
# See ARCHITECTURE.md for the full system design.

## REST API (Backend → Web Dashboard)

Base URL: `http://<frame-ip>/api` (port 8080 also works — Flask listens directly)

### Authentication (optional web password)

When a web password is set (`web.password` in config), all `/api/*` routes
except the exempt set require a valid session cookie.  Auth uses a Flask
signed session cookie (`HttpOnly`, `SameSite=Lax`).  There is no TLS on the
LAN by default — the password is the access boundary.

- `POST /api/auth/login` — Authenticate.  Body: `{"password": "..."}`.
  Sets the session cookie on success.  Returns `{"authenticated": true}`.
  Rate-limited (5 attempts, then a 5-minute cooldown).
- `POST /api/auth/logout` — Clear the session cookie.
- `GET /api/auth/me` — Auth status: `{enabled, authenticated,
  session_timeout_minutes, version}`.  Used by the SPA boot gate.
- `POST /api/auth/password` — Set/change/clear the web password (requires an
  authenticated session).  Body: `{"password": "..."}` (empty clears it).
- `POST /api/auth/screen-pin` — Set/change/clear the optional on-screen UI
  PIN (requires an authenticated session).  Body: `{"pin": "...",
  "confirm": "..."}` or `{"clear": true}`.  PINs are 4-6 digits.
- `GET /api/auth/screen-pin/status` — `{enabled, timeout_minutes}`.

**Exempt from auth** (reachable without a session):
- `GET /api/health` — OTA update.sh health-check + monitoring
- `POST /api/auth/login|logout`, `GET /api/auth/me` — the gate itself
- `POST /api/slideshow-started` — frontend renderer loopback signal
- `/api/network/status|scan|validate-pin|connect` — the captive-portal
  Wi-Fi setup calls, exempt **only while the setup hotspot / PIN gate is
  active**.  Every other `/api/network/*` route always requires a session.
- `POST /api/control` — exempt **only for loopback callers** (trusted local
  processes on the Pi); the dashboard reaches it through its normal session.

**Same-origin (CSRF) check:** every state-changing `/api/*` request (`POST`,
`PUT`, `PATCH`, `DELETE`) must carry an `Origin` (or, failing that, `Referer`)
header naming this host, otherwise it is rejected with `403`.  Requests with
neither header (curl, tests, the frontend's loopback signal) are allowed.

### Configuration
- `GET /api/config` — Full configuration
- `GET /api/config/<section>` — Section config
- `PUT /api/config/<section>` — Update section (triggers hot reload)
- `POST /api/config/reload` — Reload from disk
- `GET /api/config/video/profiles` — Transcoding profiles + detected model
- `GET /api/config/path` — Config file path + whether it exists (debugging)
- `POST /api/config/network/apply-wifi-country` — Push a Wi-Fi regulatory
  country code to the radio immediately (`iw reg set`).  Body:
  `{"country": "AU"}`.  The persisted setting is saved separately via
  `PUT /api/config/network`.

### System (power & admin)
- `POST /api/system/restart` — Restart Metixel services
- `POST /api/system/reboot` — Reboot the system
- `POST /api/system/shutdown` — Shut down the system
- `POST /api/system/quiet-boot` — Toggle quiet boot
- `POST /api/system/screenshot` — Capture what the panel is showing to a PNG in
  the configured screenshot directory (default `media/screenshots/`, inside the
  media Samba share).  Returns `{"status": "ok", "file", "path", "size_bytes"}`,
  or a 500 whose `message` names the cause (e.g. `grim is not installed on this
  device`).  Captured with `grim` via `wlr-screencopy`, so the file includes the
  video surface and the applied rotation — see `metixel.display.screenshot`.
- `POST /api/system/screenshot/clear` — Delete every screenshot in that
  directory.  Returns `{"status": "ok", "deleted_files", "freed_bytes",
  "freed_mb"}`.  Nothing prunes screenshots automatically; this is the explicit
  user action that bounds the folder.
- `GET /api/system/info` — System/version info (Pi model, GPU memory, DRM driver)
- `GET /api/system/mqtt-status` — MQTT broker connection state
  (`disabled` | `connected` | `auth_error` | `connecting` | `not_responding`), plus
  `broker`/`port` and the rejection `error` (e.g. `Not authorized`) when applicable.
- `POST /api/system/device-password` — Change the synced device password
  (SSH console + Samba share).  Body: `{"new_password": "...",
  "confirm_password": "..."}`.  Runs `sudo -n chpasswd` then
  `sudo -n smbpasswd -a -s pi`.  Requires an authenticated session (no
  "current password" field — sudo is NOPASSWD).  Returns `{"status": "ok"}`
  on success, or `{"status": "partial", "console": "ok", "samba": "failed"}`
  if the console password changed but Samba failed (stores out of sync).

### Time
- `GET /api/time` — Current server time
- `GET /api/time/timezones` — Timezone list
- `POST /api/time/timezone` — Set system timezone
- `POST /api/time/ntp` — Configure NTP via systemd-timesyncd
- `POST /api/time/sync` — Force an immediate NTP synchronisation: restarts
  `systemd-timesyncd` and waits up to ~8 s for `NTPSynchronized=yes`.
  Returns `{"status": "ok", "synchronized": bool, ...time fields}` —
  `synchronized: false` usually means no network or unreachable NTP servers.

### Input
- `GET /api/input/keyboard/map` — Keyboard key map
- `POST /api/input/keyboard/learn` — Keyboard learn mode

### Control
- `POST /api/control` — Realtime frontend control (IPC: next/prev/pause/resume/screen_off/…)

### Health & Diagnostics
- `GET /api/health` — System health
  - **Default (no query)** — always `200` while the backend can serve the
    request.  This is the dashboard/monitoring contract; the SPA treats a
    non-2xx as a hard failure, and a deliberately headless device must not
    look permanently broken.
  - **`?require=render`** (aliases: `any`, `all`) — the strict form used by
    the OTA updater's gate.  Returns `503` unless the frontend is
    demonstrably alive, so a release whose frontend crash-loops **fails** the
    gate instead of being declared a success.
  - The response always carries:
    - `liveness.frontend` — `{alive, state, reason, age_seconds, pid, boot_id}`
      where `state` is `alive` | `starting` | `churning` | `stale` | `missing`
      | `unknown`.  `alive` is `null` when tracking is unavailable.
    - `healthy` / `status` — the overall verdict for the *requested* checks.
    - `required` — the checks this request enforced (`[]` by default).
    - `restart_pending` — `null`, or `{units, reason, due_in_seconds}` when this
      backend has scheduled a restart that has not run yet.  Saving
      pipeline-affecting settings restarts the service ~2 s **after** the save's
      own response flushes, so a caller that only checks `healthy` will get a
      truthful answer from a process about to be replaced and then race the
      restart.  Poll until this is `null` and the endpoint keeps answering.  A
      restart that failed stops being advertised, so it can never stick.
    - `unhealthy_checks` — present only on a `503`.
  - Liveness comes from the frontend's heartbeat
    (`/run/metixel/frontend_heartbeat.json`, rewritten every ~10 s).  Because
    `metixel-cage.service` is `Restart=always`, a **fresh file is not
    enough**: liveness means *the same `pid`/`boot_id` has been beating*, so a
    crash loop is reported as `churning` rather than healthy.
  - `POST /api/slideshow-started` remains a separate, one-shot signal and is
    **not** a liveness source — a device with no media never sends it.
- `GET /api/health/display/info` — Detected display resolution
- `GET /api/health/display/modes` — Display modes the monitor and Pi mutually
  support (populates the resolution dropdown when auto-detect is off)
- `GET /api/health/processing` — Background processing status
- `GET /api/health/processing-status` — Per-phase processing progress
  (`scanning` / `optimising_images` / `inspecting_videos` / `transcoding`),
  plus `issues` (failed/skipped media from the processing journal, with
  `path`, `name`, `state`, `reason`, `updated_at`), `journal_stats`
  (per-state counts), and `pipeline`.
  - `pipeline` is the live queue: `{"busy": bool, "pending": int,
    "processing": [file names a worker is inside right now]}`, or `null` when
    this backend has no optimiser to ask (**not** the same as idle).  The phase
    bars above describe the batch in hand and read `complete` in the gap
    *between* batches, so `pipeline` is the only answer to "is anything open
    right now" — the state to be in before deleting media out from under the
    pipeline.

### Network
- `GET /api/network/status` — Connection status + `wifi_radio_enabled` /
  `has_saved_wifi` / `ap_mode_active`.
- `GET /api/network/scan` — Visible Wi-Fi networks (cached while the AP is up).
- `POST /api/network/connect` — Connect to a Wi-Fi network.  Body:
  `{"ssid": "...", "password": "..."}` (empty password for open networks).
- `POST /api/network/forget` — Forget a saved network.  Body: `{"ssid": "..."}`.
- `POST /api/network/radio` — Enable or disable the Wi-Fi radio at the OS
  level.  Body: `{"enabled": true|false}`.
  - Toggling **off** returns `409` with `reason: "ap_active"` while the setup
    hotspot is running (turning the radio off would strand a user mid-setup).
    Otherwise the response is flushed before the radio drops, since disabling
    can kill the caller's own connection.
  - Toggling **on** is synchronous; `500` on failure.
  - This is the only supported way to change the radio.  The radio is
    user-owned state: the backend enables it once on a device's first boot
    (latched by `network.wifi_radio_first_run_done`) and never re-asserts it on
    boot or on an OTA.  `scripts/reconcile.sh` intentionally does not manage it.
- `GET /api/network/ap-status` — `{active, pin_active, interface_ap_mode, ssid}`:
  `active` is the setup hotspot (`Metixel-Setup-<MAC suffix>`) being the way in right
  now; `pin_active` says the portal can actually be used; `interface_ap_mode` says a
  client can actually SEE it.  They each fail for a different reason: hostapd can be up
  while the controller holds no PIN (such a hotspot rejects every code, so PIN
  validation must check `pin_active`), and hostapd can report AP-ENABLED while the
  driver left wlan0 in managed mode (`interface_ap_mode: false` — the frame is showing a
  PIN for a network nobody can join).  `null` means the interface could not be read, or
  there is no AP up.
- `POST /api/network/validate-pin` — Validate the AP PIN shown on the frame.
  Body: `{"pin": "1234"}`.  After 3 wrong attempts the PIN locks for 10 minutes.
- `POST /api/network/ap-start` / `POST /api/network/ap-stop` — Manually
  start/stop the access point (debugging only — the NetworkController
  manages the AP lifecycle automatically).  Both act **through** the
  controller: `ap-start` is the only path that also mints the portal PIN, and
  `ap-stop` moves `AP_ACTIVE → AP_EXHAUSTED` itself rather than leaving the
  monitor to notice hostapd vanished.  Stopping is terminal by design —
  `AP_EXHAUSTED` is re-armed only by a live upstream connection or a new
  `ap-start`.

### Updates
- `GET /api/updates/status` — Version, channel, available releases, schedule
  and progress.  Includes **`auto_update_hurdle`**:
  ```json
  {"applies": true, "hardware_ok": false, "model": "pi3",
   "min_safe_version": "2.0.0", "candidate": "2.0.0", "reason": "…"}
  ```
  `applies` is `true` when a pending release is being withheld from the
  **automatic** path because this board is below the 2.0.0 hardware floor
  (a Pi 2/3/Zero 2 W, or an undetectable model).  It is informational only —
  `POST /api/updates/apply` is deliberately **not** gated, so the manual
  Install button keeps working.
- `POST /api/updates/check` — Trigger a check.  `?force=true` bypasses the cache.
- `POST /api/updates/apply` — Install a release (latest on channel, or
  `{"version": "..."}`; `keep_existing` reuses a local copy).  Not affected by
  `auto_update_hurdle`.
- `POST /api/updates/rollback` — Flip the `live` symlink to a locally
  installed release.
- `GET /api/updates/releases` — Cached list of GitHub releases installable
  manually (atomic-era, >= 1.2.3); triggers a background check if not cached.
- `PUT /api/updates/auto-update` — Configure the weekly auto-update schedule.
  Body (any subset): `{"enabled": bool, "day": 0-6, "time": "HH:MM"}`.
- `PUT /api/updates/channel` — Switch the update channel.  Body:
  `{"channel": "stable|beta|dev"}`; triggers a check on the new channel.

### Processing
- `POST /api/processing/retry` — Forget a failed/skipped journal entry so
  the next folder scan re-processes it.  Body: `{"path": "<resolved path>"}`
  (the `issues[].path` from `/api/health/processing-status`).
- `POST /api/processing/delete` — Delete a failed/skipped media file and
  drop its journal entry (and any matching playlist item).  Body:
  `{"path": "<resolved path>"}`.  Only files inside a configured watch
  folder can be deleted; returns `{"status": "ok", "deleted": bool}`.

### Filesystem
- `GET /api/browse?path=...` — Browse folders for path selection.  Returns
  `{current_path, parent_path, entries, base_path, can_create}` where
  `entries` are subdirectory objects `{name, path}` and `can_create` is true
  only inside the media tree.
- `POST /api/browse/create` — Create a new folder inside the currently
  browsed directory.  Body: `{"path": "<parent dir>", "name": "<folder name>"}`.
  Names must be plain (no path separators, `..`, or hidden-dot prefix).
  Restricted to the media tree (`<data dir>/media`).
- `POST /api/browse/check` — Report whether each given folder path exists and
  could be created.  Body: `{"paths": ["media/my_media/", ...]}` (values
  exactly as typed in the watch-path boxes; relative paths resolve against
  the data dir).  Returns `{"results": [{path, resolved, exists, is_dir,
  creatable}, ...]}` in the same order — the UI uses `creatable` to offer
  "Create this folder?" on save.
- `POST /api/browse/mkdir` — Create a (possibly nested) folder inside the
  persistent data tree.  Body: `{"path": "media/holiday/2026/"}` — missing
  parents are created too; every created directory gets mode `700`, owner
  `pi:pi`.  Refused outside `<data dir>` (403).  An existing directory is
  reported as `created: false`, so the call is idempotent.  Returns
  `{status, path, created}`.
- `POST /api/browse/delete` — Recursively delete a folder tree.  Body:
  `{"path": "<abs or data-dir-relative path>", "force": bool}`.  Restricted
  to `<data dir>/media` (stricter than creation); `force` is required when
  the folder holds media, so a non-empty delete is always explicit.  A
  folder that is a configured watch path has its `sync.local.watch_paths`
  entry removed; the Immich sync folder (or anything inside it) is refused.
  Returns `{status, deleted, path, removed_watch_path, media_removed}`.

### Media
- `GET /api/media/list` — List media items
- `POST /api/media/upload` — Upload media files (see below)
- `GET /api/media/thumbnail/<filename>` — Serve a cached thumbnail or video
  frame image (downscaled to 320 px max)
- `POST /api/media/cache/clear` — Delete all processed caches (images,
  thumbnails, videos), clear the playlist and reset the frontend queue.
  Returns `{status, deleted_files, freed_bytes}`.

The per-item routes below address a file by `folder` + `path`, exactly as
`GET /api/media/list` publishes them; lookups are confined to the enabled
watch folders (404 otherwise).

- `POST /api/media/delete` — `{folder, path}`. Delete one library file.
  Refused (403) for files owned by a sync source.
- `POST /api/media/show` — `{folder, path}`. Jump the slideshow to this item
  now (IPC `show_item`); the slideshow carries on from it and a pause is
  lifted. 409 if the item is not in the playlist yet (still processing, or a
  video while playback is off); 503 if the display is not connected.
- `POST /api/media/rotate` — `{folder, path, direction: "cw" | "ccw"}`.
  Rotate an image 90° on disk: JPEGs losslessly via the EXIF orientation tag,
  PNG/BMP/single-frame GIF/WebP by rotating pixels (415 for other formats or
  animations). Allowed on synced files. The rotated image is
  prepared and swapped into the playlist before the call returns. Returns
  `{status, ready, name, thumbnail_url, preview_url, width, height}`; `ready`
  is false if preparing it failed, in which case the old entry stays until the
  folder watcher's next scan.
- `GET /api/media/preview?folder=&path=` — An upright JPEG of one image, at
  most 1600 px (the optimiser's screen-sized cache when present). Images only.
  List items carry a ready-made `preview_url` (with a `v` cache-buster).

Failed/skipped files can also be removed via `POST /api/processing/delete`
(see Processing).

#### Uploading media (`POST /api/media/upload`)

Accepts `multipart/form-data` with one or more files under the **`files`**
field name.  Files are streamed to the configured upload destination —
`system.upload_dir` (relative paths resolve under the persistent data dir),
falling back to `media/my_media/` (an enabled watch path) when unset — so
the folder watcher picks them up and they flow into the slideshow.

Behaviour:
- **Extension whitelist** — only image/video formats are accepted
  (`.jpg`, `.jpeg`, `.png`, `.bmp`, `.gif`, `.webp`, `.mp4`, `.mov`, `.avi`,
  `.mkv`, `.webm`, `.m4v`, `.mpg`, `.mpeg`).  Anything else is rejected.
- **HEIC/HEIF** — iPhone photos are converted to JPEG (quality 90, EXIF
  orientation preserved) on arrival, because the media pipeline only handles
  the classic formats.
- **Auto-rename** — on a filename collision the file is saved as
  `name-1.ext`, `name-2.ext`, … (never overwrites).
- **Free-space guard** — an upload is refused if it would leave less than 5%
  of the filesystem free.
- **Filename sanitisation** — path components and unsafe characters are
  stripped.

Response: `{saved: [{name, saved_as, size}], errors: [{name, error}],
saved_count, error_count}` with HTTP 201 when anything was saved, else 400.

### Logs
- `GET /api/logs/recent` — Recent log entries
- `POST /api/logs/level` — Change the file-handler log level at runtime
  (persisted to config).  Body: `{"level": "DEBUG|INFO|WARNING|ERROR|NONE"}`.

### DDC/CI monitor control
- `GET /api/ddc/status` — DDC enablement, availability and detected monitors
- `GET /api/ddc/capabilities` — User-facing VCP features for the
  configured/selected display (`?display=N`)
- `GET /api/ddc/vcp/<code>` — Read a single VCP feature
- `PUT /api/ddc/vcp/<code>` — Write a single VCP feature.  Body: `{"value": N}`
- `POST /api/ddc/refresh` — Invalidate caches and re-probe the monitor
- `POST /api/ddc/reset` — Restore the monitor to factory defaults (VCP 0x04)

### HTTPS & Certificates
Inbound TLS for the dashboard (nginx reverse proxy) plus the outbound CA
trust store.  Host state is converged by `scripts/nginx_apply.sh` — on every
install/update via `reconcile.sh`, and immediately when any of these
endpoints changes a setting.  All routes sit behind the normal web-password
auth gate.

- `GET /api/ssl/status` — `{https_enabled, redirect_http_to_https, cert_cn,
  nginx: {installed, active, site_enabled}, cert: <info>|null}`.  Cert info:
  `subject`, `common_name`, `issuer`, `not_before`, `not_after`, `days_left`,
  `expired`, `self_signed`, `san`, `warnings`, `key_matches`.
- `POST /api/ssl/enable` — Enable HTTPS.  Body (optional):
  `{"redirect_http_to_https": bool}`.  Generates a self-signed certificate
  first when none exists (a failed generation leaves the config untouched —
  `500`).  The nginx/iptables convergence is **asynchronous**: the reply is
  `{"status": "ok", "applying": true, ...}` and the host state lands a
  second or two later (answering over the connection the toggle reconfigures
  would black-hole the response).  Poll `GET /api/ssl/status` — the dashboard
  re-polls it itself while the card converges.  A failed apply is logged
  server-side and surfaces as "nginx is not running" on the status card; the
  next update or toggle retries it.
- `POST /api/ssl/disable` — Stop nginx, restore the plain 80→8080 redirect.
  Async convergence, same shape as enable.
- `POST /api/ssl/redirect` — Toggle the HTTP→HTTPS redirect (requires HTTPS
  enabled).  Body: `{"enabled": bool}`.  The redirect answers **308** (not
  301): browsers downgrade POST→GET on 301/302, which would break every
  dashboard POST while the redirect is on.  Note: with a self-signed
  certificate, browsers must accept it once over HTTPS or their dashboard
  session's redirected requests fail (documented in USER_GUIDE).
- `POST /api/ssl/generate` — (Re)generate the self-signed certificate.
  Body (optional): `{"cn": "metixel.local"}` — persisted to
  `web.ssl_cert_cn`.  Reloads nginx when HTTPS is enabled.
- `POST /api/ssl/upload-cert` — Install a server certificate + key.
  Multipart (`cert` + `key` file parts) or JSON (`cert_pem` + `key_pem`).
  The pair is validated (must match; encrypted keys rejected); expiry and
  self-signed status come back as non-fatal `warnings`.  `400` on rejection.
- `GET /api/ssl/ca-list` — `{"ca_certs": [{name, subject, issuer, not_after,
  days_left, expired, self_signed, san, warnings, file}]}`.
- `POST /api/ssl/ca-upload` — Upload a CA certificate for outbound trust.
  Multipart (`file` part, optional `name` form field — the file stem is the
  default name) or JSON (`{"name": "...", "pem": "..."}`).  Re-uploading a
  name replaces the certificate.
- `DELETE /api/ssl/ca/<name>` — Remove a CA certificate.  Sources still
  selecting it fall back to system verification; the reset sources are
  reported in `{"status": "ok", "cleared_references": ["immich", ...]}`.

The per-source selections live in `sync.immich.ssl_ca_cert` and
`sync.google_photos.ssl_ca_cert` (a CA name, empty = system default) and are
saved through the normal `PUT /api/config/sync`.

### Immich
- `GET /api/immich/albums` — List albums from the configured server
  (`{id, name, assetCount}`)
- `POST /api/immich/albums/add` — Add an album to the sync group.  Body:
  `{"id": "...", "name": "..."}`
- `POST /api/immich/albums/remove` — Remove an album from the sync group and
  delete its local folder
- `POST /api/immich/sync` — Trigger a manual sync cycle (runs in the
  background; poll `GET /api/immich/status`)
- `GET /api/immich/status` — Most recent sync result plus live progress
  (`null` if a sync has never run)
- `POST /api/immich/cancel` — Cancel the running sync (finishes the current
  download, then aborts)
- `POST /api/immich/test-connection` — Probe a server URL + API key.  Body:
  `{"server_url": "...", "api_key": "...", "ssl_ca_cert": "..."}`
  (`ssl_ca_cert` optional — name of an uploaded CA certificate for
  self-signed / private-CA servers; see *HTTPS & Certificates*).  Always
  returns HTTP `200` once the body is valid — the outcome is in the body:
  `{"ok": true, ...}` or `{"ok": false, "status": <upstream HTTP code |
  "connection_error" | "timeout" | "error">, "error": "..."}`.

### Google Photos
The frame mirrors every configured shared album, set by
`sync.google_photos.albums` — a list of
`{"url", "album_key", "title"}` rows, each a
`photos.app.goo.gl/…` or `photos.google.com/share/…` link.  `album_key` and
`title` are resolved from the share page when a row is saved (and written back
after the first sync of a row that lacked them); `album_key` names the
album's `album_<album_key>/` subfolder.  The legacy single
`shared_album_url` key is migrated into a one-row list on load.  There is no
Google account access: Google's Library API can no longer read user albums
(March 2025), so the album's public share page is read instead.  That page is
**undocumented** and can change without notice; a format change shows up as a
clear sync error.

- `POST /api/google-photos/sync` — Re-read every album and download
  what is new (runs in the background; poll `GET /api/google-photos/status`).
  `400` when no album row is set.  `{"status": "already_running"}` when a cycle
  is mid-album — the backend's own poll cycle, the dashboard button and an API
  caller can all want the same album at the same moment, and the syncer drops
  the duplicate; saying so is what lets a caller wait instead of time out
  waiting for a result that was never going to be written.
- `GET /api/google-photos/status` — `{"status", "configured", "syncing",
  "last_sync", "progress"}`.  `last_sync` is `null` if a sync has never run, and otherwise
  carries an `albums` array (one entry per album: `album_key`, `title`,
  `album_pages`, `total_remote`, `downloaded`, `skipped`, `deleted`, `deferred`,
  `errors`, `success`) plus aggregate `total_remote`, `downloaded`, `skipped`,
  `deleted`, `deferred` and `errors`
- `POST /api/google-photos/cancel` — Cancel the running sync (finishes the
  current download, then aborts)
- `POST /api/google-photos/test-connection` — Read an album's first page.
  Body (optional, the first configured row's link is used when omitted):
  `{"shared_album_url": "https://photos.app.goo.gl/...", "ssl_ca_cert":
  "..."}` (`ssl_ca_cert` optional — defaults to the source's saved
  selection).  Answers `{"ok": true, "message": "...", "count": N,
  "title": "...", "album_key": "...", "has_more_pages": bool}` or
  `{"ok": false, "error": "..."}` — always HTTP `200` once the body is valid

Each album mirrors into `album_<album_key>/` under the sync directory — the
Immich convention — keyed on Google's immutable album id, so renaming the
album never renames the folder.  With `sync.google_photos.strict_sync` on (the
default), files no longer in an album are deleted from its folder so the frame
shows exactly the configured albums — but never after a sync that could only
read part of an album, and album folders that no row references (an edited
link, a removed row) are removed too.  A file the optimiser is still reading is
**deferred** rather than deleted (counted in `deferred`, logged at INFO as
`Deferring N file(s) …`): the next cycle, seconds later, removes it with nothing
reading it.  Counting it as an error, or unlinking it anyway, is what used to
leave an `album_*` folder stranded and unreadable in the log.  Upgrades from the
older flat layout move existing `gphoto_*` files into the album folder instead of
re-downloading them.

- `POST /api/google-photos/remove-album` — Remove one album: the body names it
  (`{"album_key": "..."}` or `{"url": "..."}`), and the backend drops that row
  from `sync.google_photos.albums` and deletes its `album_<album_key>/`
  subfolder.  Every other album's folder, the sync directory itself, and
  anything the syncer did not write are untouched.  Cancels an in-flight sync
  first.  Answers `{"status": "ok", "deleted_files": N}`

### Messages
- `GET /api/messages/persistent` — Current list of persistent on-screen messages
- `POST /api/messages/dismiss` — Dismiss one (`{"id": "..."}`) or all
  (`{"all": true}`) persistent messages; removed from config and cleared
  from the screen via IPC

## IPC Protocol (Backend → Frontend)

Transport: Unix Domain Socket (`/run/metixel/control.sock`)
Format: JSON (one message per datagram)

### Commands
```json
{"cmd": "next"}
{"cmd": "prev"}
{"cmd": "pause"}
{"cmd": "resume"}
{"cmd": "toggle_pause"}
{"cmd": "screen_off"}
{"cmd": "screen_on"}
{"cmd": "switch_album", "args": {"album_id": "abc123"}}
{"cmd": "show_item", "args": {"id": "<media id>", "path": "<original path>"}}
{"cmd": "show_message", "args": {"title": "...", "body": "...", "severity": "info", "duration": 5.0}}
{"cmd": "dismiss_message", "args": {"message_id": "..."}}
{"cmd": "dismiss_all_messages"}
```

Notes:
- `show_item` jumps the slideshow to a library item now (used by
  `POST /api/media/show`); it is **not** accepted by `/api/control`.
- `screen_on` / `screen_off` sent via `POST /api/control` go through the
  daemon's display-power choke-point (so the config flag, frontend, and MQTT
  state stay in sync) rather than straight to this socket.
- `show_message` / `dismiss_message` / `dismiss_all_messages` drive the
  on-screen message overlay; `severity` is `info` by default and `duration`
  is in seconds (default 5.0).

## MQTT Topics (Home Assistant)

The MQTT client publishes state under `<prefix>` (default `metixel/<device_id>`,
scoped by the frame's unique id) and, when `mqtt.discovery_enabled` is true
(default), exposes a **Home Assistant MQTT Discovery** device (`Metixel Photo
Frame`) with buttons, a screen-power switch, and sensors.

**Multiple frames:** every frame's topics and HA device identity are scoped
by `mqtt.device_id` — device identifiers, entity `unique_id`s, and discovery
object IDs are all `metixel_<device_id>_…`, and the raw topics are
`metixel/<device_id>/…`. Leave `device_id` empty (default) to auto-derive it
from the hardware (Pi serial → MAC → machine-id → hostname), which is unique
per physical board — so multiple frames on one broker are fully isolated with
**no configuration required**.

Publish (`<prefix>` = `metixel/<device_id>`):
- `<prefix>/status` — "online" / "offline" (retained; used as HA availability)
- `<prefix>/health` — JSON health metrics
- `<prefix>/current_media` — JSON with `title`, `media_type`, `paused`, `state`
- `<prefix>/state` — "playing" / "paused" / "off"
- `<prefix>/screen` — "ON" / "OFF" (screen power)

Subscribe:
- `<prefix>/cmd` — Control commands: `next`, `prev`, `pause`, `resume`,
  `toggle_pause`, `power_on`, `power_off`
- `<prefix>/album/set` — Switch album (album id payload)
- `<prefix>/screen/set` — "ON" / "OFF" to toggle screen power

### Home Assistant MQTT Discovery

Discovery configs publish to `homeassistant/<component>/metixel_<entity>/config`
(retained) on connect and re-publish every 30 minutes. Entities:

| Component | Entity | Purpose |
|---|---|---|
| `button` | next / prev / pause_toggle | Publish the matching command to `<prefix>/cmd` |
| `switch` | screen_power | ON/OFF screen power (state on `<prefix>/screen`) |
| `sensor` | current_media | Current media title (diagnostic; disabled by default) |
| `sensor` | playback_state | playing/paused/off (diagnostic) |
| `sensor` | uptime | Human-readable uptime, e.g. `2d 3h 45m` (diagnostic) |
| `sensor` | cpu_temperature | CPU temperature (°C) (diagnostic) |
| `sensor` | cpu_usage | CPU utilisation (%) (diagnostic) |
| `sensor` | memory_used | Used memory (%) (diagnostic) |
| `sensor` | swap_used | Used swap (%) (diagnostic) |
| `sensor` | disk_used | Root filesystem used (%) (diagnostic) |

All sensors are registered as HA **diagnostic** entities. `current_media`
(the raw file name) is additionally `enabled_by_default: false` — enable it
in HA if you want to see what is currently playing.
Availability for every entity is `<prefix>/status` (`online`/`offline`).
