# CLAUDE.md — Metixel Photoframe Project Instructions for AI Assistants

## Project Summary

**Metixel Photoframe** is a custom, open-source Digital Photo Frame operating system and application suite targeting:
- **Phase 1:** Raspberry Pi 2, 3, 4, 5, and Zero 2 W (Mesa/DRM on Trixie). Pi 5 (2GB+) is the recommended platform. Pi 4 is supported but untested. Pi 2 and Pi Zero 2 W are 32‑bit manual‑install only — no pre‑built image available. Pi Zero 2 W (512MB) is untested and image‑only (no video, optimisation, or transcoding).
- **Phase 2:** Non-Pi SBCs like the Radxa Zero 3W (Mesa/DRM/Wayland)

The application is written in **Python 3** with a display backend abstraction that isolates the rendering layer (Qt Quick + Qt Multimedia on Phase 1, PyOpenGL on Phase 2) from the presentation logic. The `QmlBackend` works on any Pi with PySide6 (Qt Quick + Qt Multimedia) installed — it runs under cage (minimal Wayland compositor) with `QT_QPA_PLATFORM=wayland`.

### Media Pipeline (4-Phase)

```
Phase 1: WATCH   → FolderWatcher gathers metadata only (type, dims, codec)
Phase 2: OPTIMISE → OptimisationQueue thresholds + processes (images first, then videos)
Phase 3: QUEUE   → Slideshow playlist (ready-to-play items only)
Phase 4: SYNC    → Immich downloads to media/sync/immich/ (picked up by Phase 1)
```

**Thumbnails and video frames** are generated ONLY by the backend processors (`image.py` / `video.py`). The frontend (`presenter.py`) does NOT generate thumbnails or extract video frames — it never runs ffmpeg/ffprobe.

## Core Rules (ALWAYS follow these)

1. **Consult the architecture first.** Before proposing ANY code change, read `ARCHITECTURE.md` in the repository root. If you've lost context, run:
   ```bash
   cat ARCHITECTURE.md
   ```
   This file contains the complete system design, component relationships, and implementation roadmap.

2. **Respect the display backend abstraction.** Never import `PySide6` or Qt Multimedia directly in presentation or overlay code. Always use `metixel.display.backend.DisplayBackend` — the factory in `metixel.display.__init__` auto-detects the hardware and returns the correct backend. The only file that may import PySide6 is `src/metixel/display/qt_qml_backend.py` (the scene itself is `display/qml/Frame.qml`).

3. **Respect the 4-phase media pipeline.** Media flows through four distinct phases:
   - **Phase 1 (Watch):** `FolderWatcher` gathers metadata only — file type, dimensions, video codec. Does NOT process, resize, or transcode. Pushes `MediaItem` stubs to the `OptimisationQueue`.
   - **Phase 2 (Optimise):** `OptimisationQueue` (background thread in `BackendDaemon`) routes ALL media through the appropriate processor. Images exceeding display resolution are resized. **All videos** go through `VideoProcessor.process()` — even H.264 videos within resolution limits — because first-frame (``.1.frame``) and last-frame (``.2.frame``) JPEG extraction is always required. The processor skips the expensive transcode step for videos already in optimal format. Image optimisation runs before video optimisation.
   - **Phase 3 (Queue):** `StateManager` maintains the slideshow playlist. `PresentationEngine` reads from it. Only ready-to-play items are in the playlist.
   - **Phase 4 (Sync):** `ImmichSyncer` downloads to `media/sync/immich/` (default). This directory is a watch path — Phase 1 picks up new files on the next poll.

4. **Thumbnails and video frames belong to the backend.** `ImageProcessor` and `VideoProcessor` generate thumbnails, first frames, and last frames during optimisation. The frontend (`presenter.py`) does NOT generate thumbnails, extract video frames, or run ffmpeg/ffprobe. All frame generation was removed from the presentation engine — it only loads pre-generated cache files referenced by `MediaItem.first_frame_path` and `MediaItem.last_frame_path`.

5. **Phase 1 hardware varies in capability.** The Pi Zero 2 W has 512MB RAM; Pi 2/3 have 1GB. Always:
   - Use `Texture(free_after_load=True)` to release CPU memory after GPU upload
   - Prefer `GL_RGB565` (2 bytes/pixel) over `GL_RGBA` (4 bytes/pixel) for GPU textures
   - Limit GPU-resident textures to 3 maximum at any time (current, next, blend)
   - Process media one file at a time in a subprocess that exits to release memory
   - Call `gc.collect()` after large image processing
   - Cap the render loop at 30 FPS (not 60)
   - Pi Zero 2 W (512MB) is untested — not a current deployment target

6. **Display protection is mandatory.** All screens can burn in. Implement:
   - Configurable pixel shifting (±2px cyclic offset every N minutes)
   - Screen dimming during "sleep" hours
   - A screensaver fallback if no media is queued
   - Use `vcgencmd display_power 0` for deep sleep (legacy) or DRM DPMS via sysfs on KMS

7. **Graceful degradation is required.** If:
   - The GPU memory is too low (<64MB) → log warning, fallback to static images only
   - Hardware video decode unavailable → skip video files, log warning
   - Immich server unreachable → continue slideshow with cached media, retry with exponential backoff
   - Network down → continue with local media only
   - Never crash. Never show a traceback on screen. Log errors and continue.

8. **Configuration is atomic.** Never write `config.json` directly. Always write to a temp file and use `os.replace()` to atomically swap. The frontend polls the file's mtime to detect changes.

9. **Minimise SD-card writes — flash wear is a real failure mode.** Every device runs from an SD card (or eMMC) with finite erase cycles, and `data/` is on that same flash. Anything that writes *continuously* or *on a timer* is a bug, not a convenience.
    - **The rules:** a write must be (a) triggered by an explicit user action, or (b) genuinely rare (packages, a release, a one-off migration). **Never** write from a polling loop, a watchdog tick, a heartbeat, a per-request metric, or a per-frame render path.
    - **Transient runtime values belong in tmpfs, not `config.json`.** Use `metixel.shared.runtime_state` (`/run/metixel/…`), which costs RAM and is discarded on reboot — correct, because a fresh boot re-derives them. `run_dir()` is tmpfs on the Pi.
    - **Do not put fleeting telemetry in `config.json`.** It also bumps the file's mtime, so every such write makes the frontend reload its whole config. A "last seen / last checked / last polled" timestamp in config is the classic version of this bug.
    - **Generalise before you persist.** Ask whether the value survives a reboot *legitimately*: `channel` must (a user preference), `last_auto_update` must (it gates the weekly schedule — losing it would re-fire the window), but "when did we last check?" must not.
    - **Guard any unavoidable repetition** with a cache TTL or a write throttle, and prefer updating in memory with a periodic flush over write-through on every change.
    - **Exceptions are narrow and must be justified:** user-initiated actions (saving settings, uploading media, starting a sync), and genuinely infrequent maintenance (OTA install, dependency self-heal). When a user explicitly asks for something chatty (e.g. verbose file logging), honour it — but that is a deliberate, user-controlled opt-in, never a default.
    - **Rotating logs are held to the same standard:** keep the level user-controlled, bound the size, and never let a loop emit an unbounded stream at `DEBUG`.

10. **Systemd is the process manager.** Three services: `metixel-backend.service`, `metixel-cage.service` (on Trixie, the frontend runs under cage), and `metixel-cursor-hider.service` (hides the cage cursor via a persistent virtual mouse). The frontend depends on the backend. Do not propose init.d scripts or cron-based startup.

11. **The web UI is served from the backend process** on port 8080. It's a lightweight, **modular vanilla-JS SPA built from native ES6 modules** — no bundler, no build step, no React/Angular, no frameworks. **Never reintroduce a single-file JS monolith** — see Web UI Style Guide → **JavaScript architecture** below.

12. **Test on desktop first.** The `tk_backend.py` (tkinter-based) allows running the entire stack on a development machine without Pi hardware. Always test there before targeting ARM.

13. **Phase 1 vs Phase 2 awareness.** When writing code:
    - Check `metixel.display.__init__.detect_backend()` to know which pipeline is active
    - Phase 1: Qt Quick + Qt Multimedia run under cage with `QT_QPA_PLATFORM=wayland` pinned (Wayland-native)
    - Phase 2: uses Mesa EGL, Wayland compositor, or DRM/KMS directly
    - `/opt/vc/` paths only exist on legacy Bullseye; never assume them on Trixie

14. **Respect the Clean Architecture (`src/` layout + dependency inversion).**
    - **`src/` layout:** All application packages live under `src/metixel/`. Never add new top-level packages at the repository root.
    - **Ports & Adapters (dependency inversion):** Core business logic must NEVER import third-party libraries directly (`requests`, `paho-mqtt`, `libcec`, ...). Define a `typing.Protocol` *port* in `src/metixel/shared/ports.py`, a concrete *adapter* in `src/metixel/shared/adapters.py`, and inject the port via constructor with a **real default** (behaviour stays identical when nothing is injected). Bundle injectable dependencies with the `Ports` dataclass (`BackendDaemon(..., ports=Ports(http=...))`).
    - **Composition root:** `src/metixel/__main__.py` is thin — CLI parsing + logging only; it delegates to `build_backend()` (`backend/daemon.py`) and `build_renderer()` (`frontend/renderer.py`). Never put business logic in `__main__.py`.
    - **New external systems:** when adding a new external dependency, add a Protocol + adapter — do not import the library into core. See `ARCHITECTURE.md` §6.7.

15. **Tests mirror the package and use Protocol fakes.** Unit tests live in `testing/unit_tests/backend|frontend|display|shared/`, mirroring `src/metixel/...`. Tests must NOT touch real hardware, the network, or systemd — inject fakes that implement the port Protocols (they are `@runtime_checkable`, so `isinstance(fake, HttpGateway)` works). Hardware-dependent tests use `pytest.importorskip(...)`. Web tests use the shared fixtures in `testing/unit_tests/backend/web/conftest.py` (real `create_app()` + mocked outbound deps).

16. **Host configuration has exactly ONE owner: `scripts/reconcile.sh`.** Anything describing *what a Metixel host should look like* — the data tree, systemd units, I²C/ddcutil, networking, Samba values, boot config — lives there and nowhere else. It is idempotent, runs on **every** update (from the NEW release's copy) **and** on fresh install, and supports `--dry-run`.
    - **Deliberate sub-owner — nginx/HTTPS host state:** `scripts/nginx_apply.sh` owns the nginx site config, site symlinks, the nginx service, AND the 80→8080 iptables redirect (whose correct state depends on `web.https_enabled`). `reconcile.sh` §11 invokes it on every install/update, and the backend invokes the same script at runtime (via `sudo -n systemd-run`) when the user toggles HTTPS in the web UI. Never duplicate that logic in `reconcile.sh`, the backend, or a unit file — extend the script. It unlinks nginx's stock `sites-enabled/default` on **every** run, enabled *or* disabled: a fresh install of `nginx-common` links it, and a placeholder `default_server` on :80 serves nginx's page instead of the dashboard and shadows the Metixel proxy block once HTTPS is enabled (nginx accepts that config and only warns `conflicting server name`). Disabling deliberately keeps dpkg's `deb-systemd-helper` stamps — removing them is what would let a later package transaction re-apply the distro preset.
    - **`systemctl disable` alone does not survive a fresh image's first boot, so every disable is declared in a unit preset.** systemd detects an empty `/etc/machine-id` (`Detected first boot`) and populates `/etc` from unit presets before it queues the boot transaction (`Populated /etc with preset unit settings`). A unit named in no distro preset file takes systemd's default preset — `enabled` — and that sweep re-creates the wants links the installer had just removed. Measured on a rig frame: the exported tree shipped nginx disabled with no dpkg stamp, and 4 s into its first boot `nginx.service` was `enabled` + `active`, with wants links for a batch of preset-default units created in the same 16 ms. A reboot does not reproduce it (machine-id is no longer empty), which is why it looked like a first-boot curiosity rather than what it is: every real frame runs this sweep exactly once. The same sweep re-armed `hostapd`/`dnsmasq`, so a frame that had never been asked for a hotspot booted with `wlan0: AP-ENABLED`. `/etc/systemd/system-preset/99-metixel.preset` is therefore written by **`scripts/systemd_preset.sh` and by nothing else** — it updates one unit's directive at a time, because the units have different owners: `nginx_apply.sh` declares `disable nginx.service` with HTTPS off and `enable nginx.service` with HTTPS on, `reconcile.sh` §6 declares `disable hostapd.service` + `disable dnsmasq.service`. A caller that rewrote the file wholesale would erase the other owner's declarations. Both declare it under `--offline` too, because the sweep runs on the device *after* the image is built.
    - **The backend does NOT converge host state at boot — deliberately.** `scripts/reconcile.sh` (§11 for nginx, §6 for the AP units, run on every install and every OTA) plus the preset declarations are the only owners. A startup self-heal would leave a frame running correctly while its image still shipped the wrong state, which is precisely what `testing/pi/test_new_image.py` exists to catch: that guard reads what the frame actually *booted with*, and a boot-time apply would launder the evidence. Fix host state at its owners rather than adding a root process to every boot.
    - **Never duplicate host config in an install script or in a systemd unit.** Duplication is what let a device run NEW code under OLD units, and a unit create a `data/config` directory that does not exist by design.
    - **Only append** to shared user-editable files (`smb.conf`, `/etc/default/hostapd`); never rewrite them wholesale. `hostapd.conf`/`dnsmasq.conf` are written only when absent, so a user's customisations survive.
    - **Dir/ownership rules live here, not in Python.** The app runs as `pi` and cannot `chown` a root-owned dir left by an installer, so `reconcile.sh` (root) owns creation + ownership. `paths.ensure_data_dirs()` was removed for exactly this reason; `__main__.py` keeps only a best-effort `mkdir` for desktop runs.
    - Convergent state belongs here, **not** in `scripts/fixups/`. Fixups run *once ever*, so a mistake in one can never be corrected — they are reserved for one-way data migrations and destructive/ambiguous edits that depend on device history. See `scripts/fixups/README.md`.
    - **Deliberate exception — the Wi-Fi radio is NOT reconciled.** `reconcile.sh` must never run `rfkill unblock` or `nmcli radio wifi on|off`. Converging a value the user can own at runtime *is* the bug: the old block re-asserted the radio on every OTA, silently undoing a user's `nmcli radio wifi off`. The radio is now owned by the application, which enables it exactly once per device on first boot (`BackendDaemon._ensure_first_run_wifi_radio`, latched by `network.wifi_radio_first_run_done` in `config.json`) and otherwise only through the web-UI toggle (`POST /api/network/radio`). After that one boot nothing but the user changes the radio. Guarded by `testing/unit_tests/backend/test_first_run_wifi_radio.py` (which asserts the script contains no radio commands) — do not reintroduce the block, and do not "converge" any other user-owned runtime value here either.

17. **OTA is a thin bootstrap + atomic Blue/Green hand-off + startup self-heal.** The runtime pip
    deps (`requirements-pip.txt`) and system deps (`requirements-system.txt`) must be applied on
    every upgrade:
    - **Thin bootstrap (`update_manager._build_update_script`):** the generated OTA script only
      stops services, then delegates to `scripts/update.sh <target ref>` under the `live` symlink.
      The Blue/Green workflow (staging → strict install → remove obsolete → config backup →
      symlink swap → health-check → rollback) lives in `scripts/update.sh` *in the repo*, so the
      running (old) code is never relied on to know the current steps — a device upgrading from
      an old release applies the NEW version's install logic. Never bake install steps inline
      into the generated script.
    - **Atomic swap + rollback:** `update.sh` stages the new release into
      `/opt/metixel/releases/<version>`, installs packages **strictly** (any failure, e.g. no
      internet, aborts before the swap and deletes the staging dir), backs up the config, then
      `ln -sfn` flips the `/opt/metixel/live` symlink. It health-checks `/api/health` and rolls
      back (symlink flip + config restore) if the new release doesn't come up.
    - **Package lifecycle:** Metixel-managed packages are tracked in
      `/opt/metixel/data/installed_packages.json`; an update removes obsolete managed packages
      (apt remove / pip uninstall) — never pre-existing ones.  The manifest is written by
      `scripts/record_packages.sh`, called by `update.sh` step [8/8] **and** by the image
      builder (`metixel-pi-gen` stage 01, which runs `ota_install.sh` but never `update.sh`) —
      an image without it gives a fresh frame a blind first OTA.  Record it only AFTER the
      removal step has read the previous manifest.
    - **Blue/Green layout is a precondition; the migration bridge is retired.** `update.sh`
      creates `releases/<version>` and flips `live` BEFORE invoking `ota_install.sh`, so a fresh
      install and an upgrade run one identical path. `ota_install.sh` now **fails closed** when
      `/opt/metixel/live` is missing or dangling, instead of guessing at the layout.
      `scripts/migrate_to_atomic.sh` (and its `MIGRATED_RELEASE_DIR=` hand-off) has been
      **deleted**: the atomic layout has been the only install path since 1.2.2, and the last
      monolithic release (1.2.1) predates every script in the current flow. A pre-1.2.2 device
      must be re-imaged rather than upgraded. Never reintroduce layout auto-detection — `live`
      is an invariant, so a missing symlink means the *caller* is wrong, not that the device
      needs migrating.
      `logging.conf` **no longer exists** — logging is configured in code with
      one file per process (`metixel-backend.log` / `metixel-frontend.log`) under
      `/opt/metixel/data/logs/`, and `system.log_level` is the only level
      control. Never reintroduce a user-editable logging config: a hardcoded
      shared log path made two processes rotate the same file and truncate each
      other's output. All persistent config (config.json) lives under `/data`.
    - **Versioned device fixups:** `ota_install.sh` runs one-time repair scripts from
      `scripts/fixups/` (listed in `scripts/fixups/manifest.txt`) to fix device-level issues
      that aren't packages or config files (e.g. `gpu_mem` in `/boot/firmware/config.txt`).
      Each runs exactly once per device, tracked in `/opt/metixel/data/installed_fixups.json`,
      and is warn-and-continue (a failure never aborts the update).
    - **Startup self-heal (`backend/dependencies.py`):** on boot, `BackendDaemon.run()` calls
      `ensure_runtime_dependencies()` which detects missing deps via `importlib.metadata` and
      installs them. This makes a **single** OTA resolve missing runtime deps (e.g. `pillow-heif`
      for HEIC) even for devices upgrading from code that predates the hand-off.
    - **Ownership/sudo:** the backend service is hardened (`InaccessiblePaths=/home /root`;
      `ProtectSystem=full` → `/usr` read-only), so it CANNOT install to `~/.local` or the system
      dist-packages, and plain `sudo` inherits the hardened mount namespace. The self-heal must
      run pip as **root** via `sudo -n systemd-run --wait --collect --unit=metixel-deps` into the
      **system** dist-packages — the same location the OTA installs to (never `--user`; never
      split deps across `~/.local` and `/usr`).
    - Runtime deps go in `requirements-pip.txt`, NOT only in pyproject optional extras (those are
      skipped by `pip install -e .` and were the root cause of the HEIC/HEIF OTA bug).
    - Guarded by `testing/unit_tests/backend/test_update_manager.py` and `testing/unit_tests/backend/test_dependencies.py`.
    - **Startup self-heal (`backend/dependencies.py`):** on boot, `BackendDaemon.run()` calls
      `ensure_runtime_dependencies()` which detects missing deps via `importlib.metadata` and
      installs them. This makes a **single** OTA resolve missing runtime deps (e.g. `pillow-heif`
      for HEIC) even for devices upgrading from code that predates the hand-off.
    - **Ownership/sudo:** the backend service is hardened (`InaccessiblePaths=/home /root`;
      `ProtectSystem=full` → `/usr` read-only), so it CANNOT install to `~/.local` or the system
      dist-packages, and plain `sudo` inherits the hardened mount namespace. The self-heal must
      run pip as **root** via `sudo -n systemd-run --wait --collect --unit=metixel-deps` into the
      **system** dist-packages — the same location the OTA installs to (never `--user`; never
      split deps across `~/.local` and `/usr`).
    - Runtime deps go in `requirements-pip.txt`, NOT only in pyproject optional extras (those are
      skipped by `pip install -e .` and were the root cause of the HEIC/HEIF OTA bug).
    - Guarded by `testing/unit_tests/backend/test_update_manager.py` and `testing/unit_tests/backend/test_dependencies.py`.

18. **Installation / OTA scripts require explicit approval before modification.** Do **not** edit
    `scripts/bootstrap.sh`, `scripts/update.sh`, `scripts/ota_install.sh`, `scripts/reconcile.sh`,
    `scripts/uninstall_metixel.sh`, `scripts/quiet_boot.sh`, `scripts/configure_boot.sh`,
    `scripts/legacy_setup_trixie_metixel.sh`, `scripts/fixups/*`, or anything else on the
    install/upgrade path without the user's approval first.
    - **Why:** these scripts are the only way a device gets fixed if they are wrong, and the
      failure modes are the worst in the project — a bad `update.sh` can brick every device on
      the next OTA, and a bad `reconcile.sh` can leave a host half-configured with no way back.
    - **They cannot be validated by the unit test suite.** Verifying a change requires real
      hardware work: a **fresh install** (flash → bootstrap → first boot), an **OTA upgrade**
      from the previous release, and a **pi-gen** image build. None of that runs in CI, so a
      green test run proves almost nothing here.
    - **Ask first, then change.** Propose the edit, explain what needs re-testing, and wait for
      approval. If a task seems to require touching one of these files, surface that instead of
      making the change.
    - This does not restrict *reading* them, or changing an unrelated file that merely mentions
      them.

## Web UI Style Guide

The dashboard (`metixel/backend/web/`) is a vanilla-JS SPA with a burgundy-on-white design system. **Keep styling consistent** — follow these rules for any UI change.

### JavaScript architecture — native ES6 modules (no bundler)

The dashboard JS lives in `src/metixel/backend/web/static/js/` and is organised as **native ES6 modules** — no bundler, no build step, no minification, no framework. **Do not reintroduce a single-file monolith.**

- **`main.js`** is the ONLY entry point (loaded by `index.html` as `<script type="module" src="/static/js/main.js?v=N">`). It imports `core.js` + every page module, binds the nav/burger shell, registers pages, and boots the SPA. No page logic lives here.
- **`core.js`** is the shared-infrastructure module and must stay page-agnostic: the API layer (`apiGet`/`apiPut`/`apiPost` + private connection tracking), the SPA router (`navigateTo`/`registerPage`), `showToast`, `openDrawer`/`closeDrawer`, and DOM/string utils (`escapeHtml`, `sanitizeInt`, `setChecked`, `setValue`, `setStat`, `updatePowerButton`, `timeAgo`).
- **One module per feature area**, each exporting its page loader and keeping its own state module-private: `dashboard-page.js`, `settings-page.js` (playback + optimisation routes), `network-page.js`, `sync-page.js` (sources route), `media-page.js`, `advanced-page.js` (system route). Embedded, non-top-level sections live in card-level modules (`updates-page.js`, `logs-page.js`, `ssl-page.js` for the HTTPS & Certificates card) and shared widget modules (`ddc-controls.js` for the DDC/CI Monitor Control card, `test-patterns.js` for the Test Patterns card).
- **Router pattern (no circular imports):** page modules call `registerPage("name", loader)`; `navigateTo(page)` dispatches through core's registry. `core.js` must never import page modules, and page modules must only import the cross-module symbols listed below.
  - Allowed cross-module edges (keep the import graph a DAG): `sync-page → media-page` (`loadMedia`), `sync-page → settings-page` (`renderWatchPaths`, `collectWatchPaths`, `addWatchPathRow`), `sync-page → ssl-page` (`loadCaOptions`), `google-photos-page → ssl-page` (`loadCaOptions`), `advanced-page → logs-page` (`refreshLogs`), `advanced-page → updates-page` (`loadUpdateStatus`, `bindUpdateControls`), `advanced-page → ssl-page` (`loadHttpsCard`), and `settings-page → ddc-controls` (`loadDdcControls`, `bindDdcControls`), and `settings-page → test-patterns` (`bindTestPatterns`). Everything else imports `core.js` only. `ssl-page` is a leaf module (imports `core.js` only) — keep it that way.
- **Scoping & state:** use strict `import`/`export`; modules are strict-mode by default (no `"use strict"`, no IIFE wrapper). Keep module-level state private inside its own module — never share mutable state across page modules; only `core.js` holds cross-cutting state (API connection tracking).
- **Line endings:** all web JS files are **LF** (`.gitattributes` normalises text files to LF; only `.bat`/`.ps1` are CRLF). When a script regenerates files, write `\n` line endings.
- **ES modules are deferred**, so `document` is fully parsed when module top-level code runs (e.g. `core.js` may cache `#nav-drawer`/`#nav-backdrop` at load).
- **Serving:** Flask serves `/static/` via `send_from_directory` with `Cache-Control: no-cache` and no CSP that would block modules — relative `import "./x.js"` works as-is. A backend restart is only needed when editing `templates/*.html` (Jinja template cache).
- **Keep it modular:** if a page module grows past ~500 lines, split it further (e.g. sub-helpers per concern) rather than consolidating. During refactors, move code verbatim — never change logic, API endpoints, or CSS classes.

### Icons — monochrome only

- Use **Google Material Symbols** (`material-symbols-outlined` font, already loaded in `index.html`) for ALL icons.
- **NEVER use coloured emoji as UI icons** (`✅`, `❌`, `⚠`, `⚠️`, `🔒`, `⏹`, `🖼`, …). Replace them with a Material Symbol or plain text.
- Standard pattern:
  ```html
  <span class="material-symbols-outlined" style="font-size:1em;vertical-align:middle">warning</span>
  ```
- Colour icons with `style="color:var(--text-muted)"` (or another token) — Material Symbols inherit `currentColor`.
- **Captive portal** (`captive.html`) does NOT load the Material Symbols font — use small inline SVG icons with `fill="currentColor"` there (see the lock / check-circle examples).

### Status colours — green is background-only

| State | Colour |
|---|---|
| Success **text** | `var(--text)` (white) — **never** `var(--success)` |
| Error text | `var(--danger)` (red) |
| Cancelled / neutral text | `var(--text-muted)` |
| Warning text | `#f0a030` (amber — no token exists) |
| Green `var(--success)` / `#059669` | backgrounds/accents ONLY: Connected button, toast background, progress-bar fill, connected-row border/tint |

### Use design tokens

Prefer CSS variables over raw hex: `var(--primary)` (brand burgundy `#8B1A2B`), `var(--text)`, `var(--text-secondary)`, `var(--text-muted)`, `var(--danger)`, `var(--success)`, `var(--border)`, `var(--bg)`, `var(--surface)`. The only raw colour allowed in text is the amber `#f0a030` (no token).

### Mobile (max-width 480px) button behaviour

The mobile block forces `button { width: 100% }`. Small inline buttons must keep their natural width — add `btn--sm` / `btn-browse` classes or scope the rule to `.watch-path-row button`. Never let an inline action (browse, fetch, set, add, remove) stretch full-width and crush a form row.

### Cache-busting

When editing `dashboard.css` or any file under `static/js/` (SPA entry point is `main.js`), **bump the `?v=` query** on both the stylesheet `<link>` and the `<script src>` in `index.html` (e.g. `main.js?v=15` → `v=16`). Otherwise browsers serve stale assets.

`dashboard.css` is **generated** from `input.css` + `custom.css` — never hand-edit it. Edits to `custom.css`/`input.css` do **not** reach the browser until `dashboard.css` is rebuilt and synced to the Pi, so rebuild **before** bumping `?v=` (see the Tailwind build section below).

### Tailwind CSS build (dev machine only)

The dashboard uses **Tailwind CSS v4** for styling, but the Pi **never runs Tailwind**. CSS is built on the dev machine and the compiled output is committed.

- **Source:** `src/metixel/backend/web/static/css/input.css` — the Tailwind entry point. It imports `tailwindcss`, defines the design tokens in `@theme`, and imports the hand-written styles.
- **Hand-written styles:** `src/metixel/backend/web/static/css/custom.css` — the legacy design system, preserved verbatim. It is imported **inside `@layer components`** so Tailwind utilities (in `@layer utilities`, a higher-priority layer) can override it. **Do not move it out of the layer** — the un-layered universal reset `*, ::before, ::after { margin:0; padding:0 }` would otherwise beat every Tailwind utility and they'd all compute to 0.
- **Build:** `npm run build:css` (one-shot) or `npm run watch:css` (watch) — also available as the **[Local] Build Dashboard CSS** and **[Local] Watch Dashboard CSS** VS Code tasks. Output goes to `dashboard.css` (minified), which is what the Pi serves.
- **Workflow:** edit `input.css` / `custom.css` → run `npm run build:css` (or the **[Local] Build Dashboard CSS** task) → bump `?v=` in `index.html` → sync via the **[Pi] Sync Code (scp)** task. **Never build on the Pi**, and never edit `dashboard.css` by hand — it is generated.
- **Config:** `tailwind.config.js` scans `templates/**/*.html` and `static/js/**/*.js` for class names.

### Premium design system (Slideshow Settings pattern)

The dashboard uses a premium, cinematic design language — Apple-like restraint, Sonos/consumer-electronics feel, art-gallery aesthetic. **Avoid** generic admin-dashboard styling, excessive cards, gradients everywhere, neon colours, glassmorphism, huge headings, or pill-shaped everything.

**Card anatomy** (every card follows this):
- Container: `bg-surface border border-border rounded-card p-6 mb-4 shadow transition-colors hover:border-border-light`
- Header: `flex items-center gap-2.5` with a `w-1 h-[1.1em] bg-primary rounded-sm` accent bar (vertically centered against the title via `items-center`, not `items-baseline`) + an uppercase `tracking-[0.14em]` eyebrow label on the right
- Section dividers: `border-t border-border/60` — used only at **semantic boundaries** (header→content, control-group→toggle-group, content→action), never between every row
- Action footer: `mt-5 pt-3 border-t border-border/60 flex justify-end`

**Setting rows** (label left, control right, hint below label):
```html
<div class="setting-row">
  <div class="setting-label">
    <span class="text-[0.85rem] font-medium text-text-secondary">Label</span>
    <span class="text-[0.72rem] text-text-muted leading-snug">Hint</span>
  </div>
  <div class="setting-control">
    <input ... class="input-premium">
  </div>
</div>
```

**Premium controls** (defined in `input.css` under `@layer components`):
- `.input-premium` — near-black fill `rgba(0,0,0,0.35)`, hairline `#2a2f45` border, soft burgundy focus ring
- `.range-premium` — thin 2px track, tactile 14px thumb with burgundy-tinted border
- `.checkbox-premium` — custom 18px square, burgundy fill + **SVG background-image checkmark** (NOT `::after` — pseudo-elements don't render on `<input>` elements)
- `.select-premium` — `appearance:none` with a custom SVG chevron

**Grouping rule:** group settings by **interaction type** (value controls vs on/off toggles) or by semantic concern, and separate groups with a single divider. Don't put a divider between every row.

### General

- No frameworks.
- Settings live in `.card` blocks with an `<h2>` title; fields use `.form-group` + `.form-label`; primary save buttons are `.btn--primary`.
- The sync task mirrors only `src/metixel/` — UI files under `src/metixel/backend/web/` ARE included, but `testing/` are not (copy separately).

## Build & Run Commands

```bash
# Install dependencies (Phase 1 — Trixie)
pip install -r requirements-pip.txt

# Run the backend daemon (development)
python -m metixel --mode backend    # --config defaults to /opt/metixel/data/config.json (./config.json on desktop)

# Run the frontend renderer (development, uses tk_backend on desktop)
python -m metixel --mode frontend

# Run the frontend under cage (Trixie/Pi hardware)
cage -- python3 -m metixel --mode frontend

# Quality gate — identical to CI (.github/workflows/ci.yml)
ruff check src/metixel/ testing/
ruff format --check src/metixel/ testing/
mypy src/metixel/ testing/
pytest testing/unit_tests/ -q --no-cov
```

## Key File Locations

| File | Purpose |
|---|---|
| `ARCHITECTURE.md` | **READ THIS FIRST** — complete system design |
| `src/metixel/display/backend.py` | DisplayBackend ABC — the interface everything renders through |
| `src/metixel/display/qt_qml_backend.py` | Phase 1 Qt Quick + Qt Multimedia implementation (`QmlBackend`) |
| `src/metixel/display/wayland_backend.py` | Phase 2 PyOpenGL implementation (future) |
| `src/metixel/display/tk_backend.py` | Desktop dev: tkinter-based software renderer |
| `src/metixel/display/cursor_hider.py` | Hides the cage/Wayland cursor via a persistent virtual absolute mouse (evdev) |
| `src/metixel/display/__init__.py` | Backend auto-detection factory |
| `src/metixel/backend/state.py` | Atomic config read/write + change notification + playlist management |
| `src/metixel/backend/daemon.py` | Main daemon — starts all background threads including OptimisationQueue + startup dependency self-heal |
| `src/metixel/backend/dependencies.py` | Startup dependency self-heal — detects/installs missing `requirements-pip.txt` deps as root via `sudo systemd-run` |
| `src/metixel/backend/update_manager.py` | OTA updates — thin bootstrap script delegating to `scripts/update.sh`, launched via `systemd-run` |
| `scripts/update.sh` | Atomic Blue/Green updater — staging → strict install → host reconcile → config backup → symlink swap → health-check → rollback. The ONLY entry point for install and upgrade. |
| `scripts/bootstrap.sh` | The thin, downloadable installer — obtains a checkout and delegates to `update.sh` |
| `scripts/reconcile.sh` | **Single owner of Metixel-managed host state** — data tree, systemd units, I²C/ddcutil, networking, Samba values, boot config. Idempotent; runs on every update AND on fresh install. Supports `--dry-run`. Never rewrite shared user files wholesale. |
| `scripts/ota_install.sh` | OTA/system install steps (system packages + `pip install -e .` + `requirements-pip.txt`, strict by default) — run from the NEW release by `update.sh` |
| `scripts/record_packages.sh` | Writes `data/installed_packages.json` (the Metixel-managed package manifest a later update uses to retire packages) — called by `update.sh` step [8/8] and by `metixel-pi-gen` stage 01 |
| `src/metixel/shared/paths.py` | Central path resolution: `install_root`/`data_dir`/`releases_dir`/`live_dir`/`resolve_install_path` |
| `src/metixel/backend/processing/optimisation_queue.py` | 4-phase pipeline orchestrator: classifies, thresholds, optimises, queues |
| `src/metixel/backend/processing/image.py` | Image resize + thumbnail generation + `needs_optimisation()` threshold check |
| `src/metixel/backend/processing/video.py` | `VideoProcessor` facade — `process()` + `needs_optimisation()`; delegates ffmpeg work to `probe`/`ffmpeg_cmds`/`frames` |
| `src/metixel/backend/processing/probe.py` | ffprobe wrappers, `available_ram_bytes()`, Pi-model detection |
| `src/metixel/backend/processing/ffmpeg_cmds.py` | Pure ffmpeg/ffprobe command builders (`transcode_cmd`, thumbnail/frame/probe cmds, throttle helpers) |
| `src/metixel/backend/processing/frames.py` | Thumbnail + first/last frame extraction and cache cleanup |
| `src/metixel/backend/sync/folder_watcher.py` | Phase 1 WATCH: metadata-only scanning, pushes to OptimisationQueue |
| `src/metixel/backend/sync/immich.py` | Phase 4 SYNC: Immich API client, downloads to `media/sync/immich/` |
| `src/metixel/frontend/presentation/presenter.py` | Slideshow logic (platform-agnostic) — does NOT generate thumbnails, extract frames, or run ffmpeg/ffprobe |
| `src/metixel/shared/config.py` | Config schema, validation, defaults (includes `image` and `video` thresholds) |
| `src/metixel/shared/ports.py` | Clean Architecture **ports** — `typing.Protocol` interfaces (HttpGateway, MqttGateway, CecController, IrSocket, DisplayDriver) + `Ports` bundle |
| `src/metixel/shared/adapters.py` | Concrete **adapters** wrapping the real libraries (RequestsHttpGateway, PahoMqttGateway, LibCecAdapter, LircSocketAdapter) |
| `src/metixel/shared/system_stats.py` | `/proc` system stats + GPU log formatting — single home for meminfo/stat/loadavg parsers |
| `src/metixel/shared/logging_setup.py` | **Single owner of log levels** — the `system.log_level` name→level map, and `apply_level()` (loggers + file handlers + live view) used by the CLI bootstrap, `POST /api/logs/level` and the frontend's hot-reload. Read its docstring before changing logging: `logging` filters at the *logger* before any handler, so setting handler levels alone can only ever remove records |
| `src/metixel/shared/platform.py` | Raspberry Pi detection (`is_raspberry_pi`, `detect_pi_model`) + `vcgencmd get_mem` helpers |
| `src/metixel/backend/daemon.py` | Main daemon + `build_backend()` composition-root factory |
| `src/metixel/frontend/renderer.py` | Frontend renderer + `build_renderer()` composition-root factory |
| `src/metixel/__main__.py` | Thin composition root — CLI parsing + logging, delegates to the factories |
| `/opt/metixel/data/config.json` | Runtime configuration file (`--config` default) |
| `scripts/quiet_boot.sh` | Silent boot configuration |
| `src/metixel/backend/web/static/js/main.js` | Web SPA entry point — wires core + page modules to the router |
| `src/metixel/backend/web/static/js/core.js` | Web SPA shared infra — API layer, router (`navigateTo`/`registerPage`), toast, DOM utils |
| `src/metixel/backend/web/static/js/*-page.js` | Web SPA — one ES module per page (dashboard/settings/network/sync/media/logs/advanced/updates) |
| `src/metixel/backend/web/static/js/ddc-controls.js` | Web SPA — shared DDC/CI Monitor Control card module (imported by the Playback page's settings module) |
| `src/metixel/backend/web/static/js/test-patterns.js` | Web SPA — shared Test Patterns card module (previews + `POST /api/control` show/clear; imported by the Playback page's settings module) |
| `src/metixel/backend/ssl_manager.py` | SSL/TLS management — server cert generation/validation, CA trust store, nginx host-state application (delegates to `scripts/nginx_apply.sh`) |
| `src/metixel/backend/web/routes/ssl.py` | Web API — `/api/ssl/*` (HTTPS enable/disable, cert upload/generate, CA certificates) |
| `src/metixel/backend/web/static/js/ssl-page.js` | Web SPA — HTTPS & Certificates card module (leaf; `loadCaOptions` feeds the Immich/Google Photos CA dropdowns) |
| `scripts/nginx_apply.sh` | **Single owner of nginx/HTTPS host state** — site config, symlinks, service, and the 80→8080 iptables redirect. Invoked by `reconcile.sh` (§11) on every install/update and by the backend at runtime via `systemd-run`. Declares `nginx.service`'s unit preset through `scripts/systemd_preset.sh`. Never duplicate its logic elsewhere |
| `scripts/systemd_preset.sh` | **Only writer of `/etc/systemd/system-preset/99-metixel.preset`** — updates one unit's `enable`/`disable` directive at a time, so `nginx_apply.sh` (nginx) and `reconcile.sh` §6 (hostapd/dnsmasq) can share the file. This is what makes a `systemctl disable` survive a fresh image's first-boot preset sweep |

## If You're Unsure

- Re-read `ARCHITECTURE.md` sections relevant to the task
- Check if the change affects both Phase 1 and Phase 2
- Verify memory constraints for Pi Zero 2 W (512MB)
- Ensure the display backend abstraction isn't leaked
- **Video frame extraction is a backend responsibility.** The frontend must never import ffmpeg/ffprobe or extract frames. Frames are generated by `VideoProcessor` during Phase 2 (OPTIMISE) and referenced via `MediaItem.first_frame_path` / `MediaItem.last_frame_path`.- **Never import third-party libraries in core** — add a Protocol port + adapter and inject it (see rule 14)
- Verify your change with the full test suite on the Pi (`python3 -m pytest testing/unit_tests/`) after desktop tests
- Run `cat ARCHITECTURE.md` to re-establish project context
- **Keep the web JS modular** — native ES6 modules, no bundler; see Web UI Style Guide → JavaScript architecture before touching `static/js/`
