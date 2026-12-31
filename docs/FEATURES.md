# Metixel Photoframe — Features

A comprehensive list of every feature in Metixel Photoframe, organized by subsystem.

---

## Display & Rendering

- **Hardware-accelerated OpenGL ES rendering** via PySide6 (Qt Quick/OpenGL widgets) under cage, with Mesa EGL
- **Automatic native resolution detection** — set `width: 0` in config and the renderer takes the display's native mode
- **Two-texture ping-pong GPU pipeline** — active slot displayed while inactive slot preloads the next image
- **Smooth transitions** — crossfade, fade-through-black, or instant cut; configurable duration (default 2500ms)
- **Configurable fit modes** — contain, cover, fill, with smart-cover for opposite-orientation images
- **Screen rotation** — 0° / 90° / 180° / 270° for portrait or landscape mounting; videos are filtered out in portrait mode
- **Boot screen** — animated Metixel logo with rotating spinner and an optimisation progress bar (fed from the queue's processing status); smooth 0.8s ease-out fade to first slide
- **Display sleep scheduler** — configurable on/off times (e.g. off at 22:00, on at 07:00)
- **Display power control** — DRM DPMS via sysfs on KMS, or `vcgencmd display_power` on legacy
- **DDC/CI monitor control** — optional brightness / contrast / input / other VCP controls via `ddcutil`; the web UI probes capabilities and shows only what the attached monitor supports

---

## Media Pipeline (4-Phase)

```
Phase 1: WATCH   → FolderWatcher gathers metadata only (type, dims, codec)
Phase 2: OPTIMISE → OptimisationQueue thresholds + processes (images first, then videos)
Phase 3: QUEUE   → Slideshow playlist (ready-to-play items only)
Phase 4: SYNC    → Immich downloads to media/sync/immich/, Google Photos to
                   media/sync/google_photos/ (both picked up by Phase 1)
```

- **Background processing** — optimisation runs in a daemon thread, decoupled from rendering
- **Content-hash deduplication** — identical files (by hash) are never processed twice
- **Adaptive CPU throttling** — sleep duration scales with `/proc/loadavg` to keep the Pi responsive during batch processing
- **Atomic playlist writes** — temp file + `os.replace()` prevents corruption on power loss
- **Playlist hot-reload** — backend adds items → frontend picks them up incrementally without restarting the slideshow

---

## Image Support

| Feature | Detail |
|---|---|
| **Formats** | JPEG, PNG, BMP, GIF, WebP |
| **Auto-resize** | Images exceeding display resolution are resized down during OPTIMISE |
| **Thumbnails** | 320px thumbnails generated during the watch phase (Phase 1), regardless of whether the file needs optimisation; shown in the web UI media browser |
| **EXIF auto-rotation** | Orientation tag respected, image rotated before display |
| **OOM guard** | Uncached originals > 8 MB are skipped — backend provides a cached (resized) version |
| **GPU-friendly** | Textures use `GL_RGB565` (2 bytes/pixel) when possible to save VRAM |

---

## Video Support

| Feature | Detail |
|---|---|
| **Playback** | Qt Multimedia (`QMediaPlayer` + `VideoOutput`), rendered inside the Qt Quick scene — no subprocess, no separate window |
| **Hardware decode** | Decoded on the GPU by Qt Multimedia (FFmpeg backend); the OPTIMISE phase re-encodes to a per-board codec profile because a Pi 5 has no H.264 hardware decoder |
| **Transcoding** | ffmpeg converts non-H.265 or oversized videos during OPTIMISE; CRF-based quality control |
| **Pre-extracted frames** | First frame (`.1.frame`) and last frame (`.2.frame`) JPEGs cached during OPTIMISE — frontend never runs ffmpeg |
| **In-scene compositing** | Video is one layer of the same scene as the slideshow, so overlays and transitions render above it — there is no window to cover |
| **Guardrails** | Max duration filter, transcoding enabled/disabled toggle, playback enabled/disabled master switch |

---

## Media Sources

| Source | How it works |
|---|---|
| **Web upload** | Media Library → **Upload Media** (or drag & drop) — any browser on the network; opens the phone gallery on iOS/Android; HEIC/HEIF photos auto-converted to JPEG |
| **Local folder** | Watch paths configured in the Web UI — new files auto-detected by polling |
| **Immich** | Configure server URL + API key — selected albums auto-sync on a configurable interval (default 60 min); optional strict sync (off by default) makes the local folder mirror the remote album, including deletions |
| **Google Photos** | Add one or more shared albums — the frame mirrors each whole album into its own subfolder of `media/sync/google_photos/`, re-reading on the poll interval (default 6 h). Strict sync is on by default: photos taken out of an album are removed locally (deletes are skipped after a partial read). No Google account access — it reads the album's public share page, which is undocumented and can break |

---

## Web Dashboard (port 8080)

- **Vanilla JS SPA** — no React/Angular dependency
- **HTTPS & certificates** — optional TLS via a minimal nginx reverse proxy
  (System → Security → HTTPS & Certificates): ports 80 and 443 both listen,
  optional HTTP→HTTPS redirect (off by default), auto-generated self-signed
  certificate or your own uploaded pair (file or pasted PEM, validated
  server-side). nginx only runs while HTTPS is enabled. Uploaded **CA
  certificates** can be trusted per sync source (Immich / Google Photos) to
  reach servers with self-signed or private-CA certificates
- **Configuration** — all settings exposed with per-section save buttons
- **Media library** — thumbnail grid browser with video duration badges and transcode status; rotate images (lossless EXIF rotation for JPEG, pixel rotation for other formats — swapped into the slideshow immediately), retry failed media, delete media
- **Media upload** — upload photos/videos from any browser (phone gallery picker on iOS/Android, drag & drop on desktop); files land in `media/my_media/` and reach the slideshow within ~30s
- **Immich management** — album selection, sync status, manual sync trigger
- **Google Photos management** — shared-album connection test, sync status, manual sync trigger
- **System logs** — live log viewer with configurable log level (DEBUG / INFO / WARNING / ERROR / NONE)
- **Network** — Wi-Fi scanning, connection management, AP mode status
- **Display settings** — resolution info, sleep schedule
- **Updates** — OTA update check and apply from GitHub releases (stable, beta, dev channels)
- **Security** — optional dashboard password (salted hash, login lockout after failed attempts, configurable session timeout), device password for Samba sign-in (System → Security and Passwords), on-screen PIN with configurable unlock timeout
- **Timezone & NTP** — timezone setting and NTP time sync for the frame's clock
- **Captive portal** — PIN-gated Wi-Fi setup page served when AP fallback is active
- **Auto-reconnect** — page reloads automatically when the backend restarts

---

## System & Reliability

| Feature | Detail |
|---|---|
| **Process manager** | Three systemd services: `metixel-backend` (Flask + processing), `metixel-cage` (display renderer under cage + XWayland) and `metixel-cursor-hider` (hides the Wayland cursor) |
| **Atomic config** | Config never written directly — temp file + `os.replace()` prevents corruption on power loss |
| **Config hot-reload** | mtime polling detects file changes; both backend and frontend reload without restart |
| **Graceful degradation** | Never crash, never show a traceback — log errors and continue with available media |
| **Quiet boot** | No kernel messages, no login prompt — display goes straight to the boot screen |
| **Dashboard screenshots** | Capture what the panel is showing to a PNG via `grim` + `wlr-screencopy` (includes video and the applied rotation). Configurable folder (default `media/screenshots/`, inside the media share); manual clearing, never pruned on a timer |
| **Log rotation** | 5 log files per process, size-bounded; the level set in the web UI applies to the file, and the live log view follows it down to Debug |
| **Samba share** | Production: media folder only (`metixel-media`) |

---

## IPC & Control

- **Unix domain socket** (SOCK_DGRAM) for backend → frontend real-time commands
- **Commands**: next, prev, pause, resume, toggle_pause, switch_album, screen_on/off, show/dismiss message
- **Frontend → backend** HTTP signal for slideshow-started (defers network checks until slideshow is running)
- **MQTT client** — Home Assistant integration: publishes state and diagnostic sensors (CPU, memory, disk, temperature), receives next/prev/pause commands, optional Home Assistant MQTT Discovery (auto-adopted device with control buttons and a screen-power switch)
- **HDMI-CEC** — respond to TV remote play/pause/stop events
- **IR remote** — configurable via LIRC
- **Keyboard** — enabled by default; keys assignable to commands via the web UI, with a learn mode that captures the next keypress
- **Message overlay** — on-screen messages from the web UI or IPC, with persistent messages and a max-visible cap

---

## Networking

- **Wi-Fi scanning + connection** via nmcli (NetworkManager)
- **AP fallback mode** — when no Wi-Fi is configured, starts a captive portal hotspot with PIN-gated security
- **Auto-deactivation** — AP mode stops automatically when a real network connection is established
- **Network monitor deferral** — AP fallback countdown waits until the slideshow has started to avoid CPU contention during initial media processing
- **Connectivity check** — verifies non-AP IP address before serving the dashboard

---

## Memory & Performance

| Constraint | Strategy |
|---|---|
| **Pi Zero 2 W (512MB)** | Untested — image-only; no video, optimisation, or transcoding |
| **GPU textures** | `GL_RGB565` (2 bytes/pixel) preferred over `GL_RGBA`; max 3 GPU-resident textures at any time |
| **CPU memory** | `Texture(free_after_load=True)` releases CPU-side array after GPU upload |
| **Batch processing** | Process media one file at a time in a subprocess that exits to release memory |
| **Garbage collection** | `gc.collect()` called after large image processing |
| **Adaptive yield** | Sleep between image optimisations scales with 1-minute load average (0.05s → 1.0s) |

---

## Display Protection

- **Pixel shifting** *(planned, not yet implemented)* — cyclic pixel offset to prevent burn-in
- **Sleep hours** — screen automatically dims or turns off during configured sleep window
- **Screensaver fallback** *(planned, not yet implemented)* — black screen with dimmed logo when no media is queued
- **Deep sleep** — `vcgencmd display_power 0` (legacy) or DRM DPMS (KMS) for complete display shutdown

---

## Dev & Testing

| Tool | Purpose |
|---|---|
| **TkBackend** | tkinter-based software renderer for desktop development (no Pi hardware needed) |
| **QmlBackend** | Production backend for Raspberry Pi (Qt Quick + Qt Multimedia under cage, Wayland-native) |
| **WaylandBackend** | Future backend for Phase 2 (PyOpenGL + EGL on Wayland/DRM) |
| **Backend auto-detection** | Factory in `metixel.display` selects the correct backend at runtime |
| **pytest** | Test suite with coverage reporting |
| **ruff** | Fast Python linter |
| **mypy** | Static type checking |
| **VS Code sync tasks** | `.vscode/sync-to-pi.ps1` + `.vscode/tasks.json` mirror `src/metixel/` to the Pi over SSH and restart services — the dev workflow |
