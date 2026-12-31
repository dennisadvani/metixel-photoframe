# Metixel Photoframe — Architecture & Implementation Plan

---

## Table of Contents

1. [Tech Stack Recommendation](#1-tech-stack-recommendation)
2. [System Architecture Diagram](#2-system-architecture-diagram)
3. [File & Directory Structure](#3-file--directory-structure)
4. [State Management & Hot Reload Strategy](#4-state-management--hot-reload-strategy)
5. [Phase-by-Phase Implementation Roadmap](#5-phase-by-phase-implementation-roadmap)
6. [Detailed Subsystem Design](#6-detailed-subsystem-design)

---

## 1. Tech Stack Recommendation

### 1.1 The Graphics Pipeline

All Pi models use the same `QmlBackend`. The underlying driver is determined by the OS:

| Concern | Trixie + KMS (Pi 2/3/Zero 2 W) | Pi 4/5 + KMS |
|---|---|---|
| **GPU** | VideoCore IV | VideoCore VI / VII |
| **Kernel Driver** | Mainline Mesa + vc4 KMS/DRM | Mainline Mesa + v3d/vc4 KMS/DRM |
| **Display API** | KMS/DRM via Wayland compositor (cage) | KMS/DRM via Wayland compositor (cage) |
| **Qt platform** | `QT_QPA_PLATFORM=wayland` (pinned in the unit) | `QT_QPA_PLATFORM=wayland` (pinned in the unit) |
| **RAM Overhead** | ~150MB (app + cage) | ~150MB (app + cage) |
| **OpenGL** | GLES 2.0 via Mesa | GLES 2.0/3.0 via Mesa |

**Critical constraint**: Raspberry Pi OS **Bullseye** (Debian 11) was the last release supporting ARMv6 (Pi 1, original Pi Zero). Metixel now targets **Trixie** (Debian 13) as the baseline — Pi Zero 2 W and Pi 2+ are the minimum.

**Why the platform is pinned, not auto-detected.** Qt selects a QPA platform plugin at startup, and with `QT_QPA_PLATFORM` unset it will silently fall back to `xcb` when it cannot find a native plugin. Under cage there is no X server, so `xcb` fails late and the symptom is a black screen with no obvious cause. Pinning `wayland` in `metixel-cage.service` turns a misconfiguration into a loud startup abort instead.

### 1.2 Application-Layer Abstraction

The application does NOT import PySide6 or Qt Multimedia in presentation or overlay code. It imports from a display backend interface:

```
src/metixel/
├── display/
│   ├── __init__.py          # Factory: auto-detect hardware, return correct backend
│   ├── backend.py           # Abstract base class: DisplayBackend
│   ├── hardware.py          # GpuInfo / WlrOutput / DisplayPower adapters
│   ├── qt_qml_backend.py    # Production: QmlBackend — Qt Quick under cage (Wayland-native)
│   ├── qml/Frame.qml        # The rendering surface: layer order (mats, video, overlay)
│   ├── geometry.py          # Surface geometry helpers (Qt-free, so CI can test them)
│   ├── ambient_blur.py      # Offline backdrop blur → pre-blurred JPEG
│   ├── screenshot.py        # grim capture via the compositor's wlr-screencopy
│   ├── overlay_element.py   # Typed compositing contract (rect / image / text)
│   ├── wayland_backend.py   # Phase 2: PyOpenGL + EGL on Wayland/DRM (future)
│   └── tk_backend.py        # Desktop dev: tkinter-based software renderer
```

### 1.3 Per-Model OS & Graphics Strategy

| Model | CPU | RAM | Image | Graphics Path | Display Surface |
|---|---|---|---|---|---|
| **Pi 5** | ARMv8 | 2–8GB | 64-bit `.img` | Mesa → KMS/DRM → cage → Qt Quick (wayland) | Wayland-native |
| **Pi 4** | ARMv8 | 1–8GB | 64-bit `.img` | Mesa → KMS/DRM → cage → Qt Quick (wayland) | Wayland-native |
| **Pi 3** | ARMv8 | 1GB | 64-bit `.img` | Mesa → KMS/DRM → cage → Qt Quick (wayland) | Wayland-native |
| **Pi 2** | ARMv7 | 1GB | 32-bit manual install | Mesa → KMS/DRM → cage → Qt Quick (wayland) | Wayland-native |
| **Pi Zero 2 W** | ARMv8 | 512MB | 32-bit manual install | Mesa → KMS/DRM → cage → Qt Quick (wayland) | Wayland-native |
| **Radxa Zero 3W** | ARMv8 | 1–4GB | Debian/Ubuntu | Mesa → KMS/DRM → cage → Qt Quick (wayland) | Wayland-native |

**Key insight:** the frontend is a Wayland client of `cage`, which owns the display via DRM/KMS. Nothing at runtime needs an X server. `xwayland` is still installed as a safety net, but the intended path is Wayland-native: Qt uses the `wayland` QPA plugin and video is a `VideoOutput` in the same scene rather than a window of its own. XWayland removal is deferred until Wayland-native rendering is proven on hardware, because a missing runtime package on a wall-mounted frame is unrecoverable.

**Launch commands:**

```bash
# All Trixie-based platforms (Pi Zero 2 W / Pi 2 / Pi 3 / Pi 4 / Pi 5):
cage -- python3 -m metixel --mode frontend   # --config defaults to /opt/metixel/data/config.json
# QT_QPA_PLATFORM=wayland is pinned in metixel-cage.service — do not rely on auto-detection
```

The application code and `QmlBackend` are identical across all platforms. Only the launch wrapper changes.
| **GPU Memory** | `dtoverlay=vc4-kms-v3d` + `gpu_mem=128` | `dtoverlay=vc4-kms-v3d` + `gpu_mem=128` |
| **Kernel** | 6.6 LTS (Trixie default) | 6.6 LTS (Trixie default) |
| **Init System** | systemd (stripped) | systemd or Busybox init (Buildroot) |

### 1.4 Core Dependencies (Python 3.11+)

| Package | Purpose | Phase 1 | Phase 2 |
|---|---|---|---|
| `PySide6` (apt) | OpenGL rendering, windowing and the event loop | Yes | No |
| `python3-pyside6.qtmultimedia` + `qml6-module-qtquick` (apt) | Video playback: `QMediaPlayer` + `VideoOutput` | Yes | No |
| `Pillow` | Image loading, EXIF parsing, resizing | Yes | Yes |
| `numpy` | Array operations for image processing | Yes | Yes |
| `Flask` | Lightweight HTTP server for web dashboard | Yes | Yes |
| `watchdog` | File system monitoring for media folders | Yes | Yes |
| `paho-mqtt` | MQTT client for Home Assistant | Yes | Yes |
| `requests` | HTTP client for Immich API sync | Yes | Yes |
| `python-cec` | HDMI-CEC control | Yes | Yes |
| `lirc` | IR remote control | Yes | Yes |

> PySide6 and the Qt stack are installed **from apt**, not pip — the pip PySide6 wheel omits the GBM eglfs plugin, and `ota_install.sh` uses `--ignore-installed`, so a pip copy would shadow the apt one under `~/.local` and break the platform plugin lookup. `requirements-pip.txt` is therefore deliberately Qt-free.

---

## 2. System Architecture Diagram

```mermaid
graph TB
    subgraph "External Systems"
        IMMICH[Immich Server<br/>REST API]
        HA[Home Assistant<br/>MQTT Broker]
    end

    subgraph "Metixel Photoframe — Core System"
        subgraph "Backend Daemon (Python)"
            SYNC[Sync Engine<br/>Immich + Folder Watcher]
            OPTQ[Optimisation Queue<br/>Image resize + Video transcode]
            STATE[State Manager<br/>JSON Config + mtime polling]
            HTTP[Web Server<br/>Flask on :8080]
            MQTT[MQTT Client<br/>paho-mqtt]
            CEC[CEC Handler<br/>python-cec]
            IR[IR Handler<br/>lirc]
        end

        subgraph "Frontend Renderer (Python, separate process)"
            ENGINE[Presenter<br/>Slideshow + Transitions]
            OVERLAY[Overlay Manager<br/>boot / messages]
            FRAMING[Framing Engine<br/>metixel.framing]
            DISPLAY[Display Backend<br/>Abstract Interface]
            QT[QmlBackend<br/>Qt Quick + Qt Multimedia — Phase 1]
            WL[WaylandBackend<br/>PyOpenGL — Phase 2]
        end

        subgraph "Web Dashboard"
            WEBUI[Responsive SPA<br/>Vanilla JS]
        end

        subgraph "Shared State"
            CONFIG[config.json<br/>in /opt/metixel/data/]
            CACHE[Media Cache<br/>/opt/metixel/cache/]
            SOCKET[Unix Domain Socket<br/>/run/metixel/control.sock]
        end
    end

    subgraph "OS Layer"
        SYSTEMD[systemd Services<br/>metixel-backend.service<br/>metixel-cage.service]
        NETWORK[wpa_supplicant<br/>Wi-Fi Portal fallback]
        OTA[OTA Updater<br/>git-based (GitHub Releases)]
    end

    IMMICH -->|HTTPS| SYNC
    HA <-->|MQTT| MQTT
    SYNC -->|Metadata stubs| OPTQ
    OPTQ -->|Optimised items| CACHE
    OPTQ -->|Ready-to-play| STATE
    STATE <--> CONFIG
    HTTP --> WEBUI
    STATE -->|mtime change| ENGINE
    STATE <-->|Control Socket| ENGINE
    ENGINE --> DISPLAY
    DISPLAY --> DBMX
    DISPLAY --> WL
    CEC -->|HDMI Events| STATE
    IR -->|IR Events| STATE
    MQTT -->|Commands| STATE
    SYSTEMD -->|Manages| HTTP
    SYSTEMD -->|Manages| ENGINE
```

### 2.1 Process Architecture

The system runs as **three systemd services**:

1. **`metixel-backend.service`** — The long-running backend daemon:
   - Sync engine (Immich polling, folder watching)
   - Media processor (background thread pool)
   - Web server (Flask on `0.0.0.0:8080`)
   - MQTT client
   - CEC/IR input handlers
   - Writes `config.json` on settings change

2. **`metixel-cage.service`** — The frontend display renderer, launched under the cage Wayland compositor:
   - Starts AFTER `metixel-backend.service`
   - Runs `cage` → `cage_launch.sh` → `python3 -m metixel --mode frontend`
   - Opens the display backend
   - Reads `config.json` at startup, polls the file's mtime for changes (hot reload)
   - Runs the main render loop
   - Connects to `/run/metixel/control.sock` for immediate commands
   - Note: the obsolete pre-cage `metixel-frontend.service` (legacy Bullseye direct launch) was removed — cage is the only frontend launcher.

3. **`metixel-cursor-hider.service`** — Hides the cage/Wayland cursor:
   - Runs as root (for `/dev/uinput` access)
   - Starts BEFORE `metixel-cage.service`
   - Creates a persistent virtual absolute mouse and parks it off-screen
   - Pure Python (evdev), no daemon/socket — see `display/cursor_hider.py`

**Why two processes?** The frontend renderer must own the GPU context (EGL context is bound to one process). The backend handles I/O-heavy operations that could cause frame drops if run in the same thread. The cursor hider is a separate root service because it needs `/dev/uinput` access that the hardened backend/cage units (running as `pi`) do not have.

---

## 3. File & Directory Structure

```
metixel-photoframe/                           # Repository root
├── src/                                # Source layout (packages installed from here)
│   └── metixel/                        # Python package
│       ├── __init__.py
│       ├── __main__.py                 # Entry point
│       │
│       ├── backend/                    # Backend daemon
│       │   ├── __init__.py
│       │   ├── daemon.py               # Main daemon orchestrator
│       │   ├── sync/
│       │   │   ├── __init__.py
│       │   │   ├── immich.py           # Immich API client
│       │   │   ├── folder_watcher.py   # mtime-polling folder sync
│       │   │   └── scheduler.py        # Cron-like sync scheduling
│       │   ├── processing/
│       │   │   ├── __init__.py
│       │   │   ├── image.py            # EXIF parse, resize, downsample, rotate
│       │   │   ├── video.py            # Facade: process(), needs_optimisation(), delegates to helpers
│       │   │   ├── probe.py            # ffprobe wrappers, RAM/Pi-model detection
│       │   │   ├── ffmpeg_cmds.py      # Pure ffmpeg/ffprobe command builders
│       │   │   ├── frames.py           # Thumbnail + first/last frame extraction, cache cleanup
│       │   │   ├── thumbnail.py        # Image thumbnail generation
│       │   │   ├── worker.py           # Subprocess worker for heavy PIL work
│       │   │   ├── utils.py            # nice_cmd + shared helpers
│       │   │   ├── optimisation_queue.py  # 4-phase pipeline orchestrator
│       │   │   └── matte.py            # Virtual matte board generation
│       │   ├── web/
│       │   │   ├── __init__.py
│       │   │   ├── server.py           # Flask application
│       │   │   ├── helpers.py          # Shared error/validation/daemon-access helpers
│       │   │   ├── routes/
│       │   │   │   ├── __init__.py
│       │   │   │   ├── config.py       # Config CRUD (core sections)
│       │   │   │   ├── system.py       # Restart/reboot/shutdown, quiet boot, system info
│       │   │   │   ├── time.py         # Server time, timezone, NTP
│       │   │   │   ├── input.py        # Keyboard mapping + learn
│       │   │   │   ├── control.py      # Realtime frontend control (IPC)
│       │   │   │   ├── health.py       # Status/diagnostics endpoints
│       │   │   │   ├── browse.py       # Filesystem folder browser
│       │   │   │   ├── media.py        # Upload, list, delete media
│       │   │   │   ├── logs.py         # System log viewer
│       │   │   │   ├── immich.py       # Immich sync status/config
│       │   │   │   ├── messages.py     # On-screen message endpoints
│       │   │   │   ├── network.py      # Wi-Fi/network configuration
│       │   │   │   └── updates.py      # OTA update endpoints│       │   │   ├── media_service.py    # Flask-free media filesystem logic (extracted from media.py)│       │   │   ├── static/
│       │   │   │   ├── css/
│       │   │   │   │   └── dashboard.css
│       │   │   │   └── js/
│       │   │   │       ├── main.js            # SPA entry (ES module orchestration)
│       │   │   │       ├── core.js            # shared infra (router, api, utils)
│       │   │   │       ├── dashboard-page.js
│       │   │   │       ├── settings-page.js
│       │   │   │       ├── network-page.js
│       │   │   │       ├── sync-page.js
│       │   │   │       ├── media-page.js
│       │   │   │       ├── logs-page.js
│       │   │   │       ├── advanced-page.js
│       │   │   │       └── updates-page.js
│       │   │   └── templates/
│       │   │       └── index.html
│       │   ├── input_handlers/
│       │   │   ├── __init__.py
│       │   │   ├── cec.py              # HDMI-CEC via libcec
│       │   │   └── ir.py               # LIRC-based IR remote
│       │   ├── mqtt_client.py          # Home Assistant MQTT integration
│       │   ├── system_metrics.py       # SystemMetrics — CPU/mem/swap/disk sizing service
│       │   └── state.py                # StateManager
│       │
│       ├── frontend/                   # Display renderer
│       │   ├── __init__.py
│       │   ├── renderer.py             # Main render loop, frame timing, heartbeat
│       │   ├── presentation/
│       │   │   ├── __init__.py
│       │   │   ├── presenter.py        # Presenter: slideshow, transitions, video state
│       │   │   ├── image_cache.py      # Bounded LRU + preload worker (bytes only)
│       │   │   └── transitions.py      # Fade, slide, zoom, Ken Burns math
│       │   └── overlay/
│       │       ├── __init__.py
│       │       ├── manager.py          # OverlayManager — composes layer elements
│       │       ├── layer.py            # OverlayLayer base
│       │       ├── boot_layer.py       # Animated Metixel boot screen
│       │       └── message_layer.py    # Transient toast/notice messages
│       │
│       ├── framing/                    # Vendored framing engine (pure geometry)
│       │   ├── __init__.py
│       │   ├── __main__.py             # CLI for visualisation
│       │   ├── framing_engine.py       # mm-in, rectangles-out geometry core
│       │   ├── framing_templates.py    # Named mat/moulding style presets
│       │   ├── resolve.py              # screen_for() / MediaSize / resolve()
│       │   ├── layout.py               # LayoutEngine + RenderPlan dataclass
│       │   └── visualize_framing.py    # Optional matplotlib preview (lazy import)
│       │
│       ├── display/                    # Display backend abstraction
│       │   ├── __init__.py             # detect_backend() → returns correct Backend
│       │   ├── backend.py              # DisplayBackend ABC
│       │   ├── qt_qml_backend.py       # QmlBackend — production Qt Quick renderer
│       │   ├── qml/Frame.qml           # The rendering surface (layer order lives here)
│       │   ├── geometry.py             # Surface geometry helpers (Qt-free)
│       │   ├── ambient_blur.py         # Offline backdrop blur → pre-blurred JPEG
│       │   ├── screenshot.py           # grim capture via wlr-screencopy
│       │   ├── overlay_element.py      # OverlayElement dataclass (compositing contract)
│       │   ├── hardware.py             # GpuInfo / WlrOutput / DisplayPower adapters
│       │   ├── cursor_hider.py         # Hides the cage cursor via virtual absolute mouse
│       │   ├── wayland_backend.py      # Phase 2: PyOpenGL + EGL (future)
│       │   └── tk_backend.py           # Desktop dev: tkinter software renderer
│       │
│       └── shared/                     # Shared types and utilities
│           ├── __init__.py
│           ├── config.py               # Config schema, validation, defaults
│           ├── models.py               # Data classes: MediaItem, Album, etc.
│           ├── ipc.py                  # Unix socket protocol (JSON messages)
│           ├── log_buffer.py           # In-memory log ring buffer
│           ├── ports.py                # Clean Architecture Protocol ports
│           ├── adapters.py             # Concrete adapters (requests, paho, libcec…)
│           ├── system_stats.py         # /proc system stats + GPU log formatting
│           ├── platform.py             # Pi detection + vcgencmd helpers
│           ├── io.py                   # Atomic write + safe JSON read helpers
│           ├── paths.py                # Install-root / run-dir path resolution
│           ├── subprocess.py           # run_cmd / run_sudo / schedule_sudo
│           ├── media.py                # Media extension sets + content hash + fingerprint
│           └── retry.py                # Retry with exponential backoff
│
├── etc/                               # Configuration files
│   └── config.json                    # Main runtime configuration
│
├── scripts/                           # Build & deployment scripts
│   ├── reconcile.sh                  # Idempotent host-config convergence (single owner)
│   ├── update.sh                     # Atomic Blue/Green updater — the ONLY install entry point
│   ├── bootstrap.sh                  # Thin downloadable installer → update.sh
│   ├── ota_install.sh                # System + pip install steps (strict)
│   ├── configure_boot.sh             # Boot config (KMS overlay, gpu_mem)
│   ├── cage_launch.sh                # Launch the frontend under cage
│   ├── quiet_boot.sh                 # Splash screen + silent boot config
│   ├── trigger_cursor_hider.py       # Cursor-hider helper
│   ├── precache_videos.py            # Pre-generate video frame caches
│   ├── uninstall_metixel.sh          # Removes Metixel, reports orphaned packages
│   ├── legacy_setup_trixie_metixel.sh # Retired monolithic installer
│   ├── release.sh / release.ps1      # Release PR workflow (see docs/RELEASING.md)
│   ├── bump_version.py               # Version bump helper
│   ├── run_functional_tests.sh       # Copy + run testing/functional/ on a Pi
│   ├── pre-commit                    # Git pre-commit hook
│   ├── fixups/                       # One-time device repairs (manifest.txt drives the list)
│   └── dev/                          # Developer helpers
│
├── systemd/                           # systemd unit files
│   ├── metixel-backend.service       # Backend daemon (all platforms)
│   ├── metixel-cage.service          # Frontend under cage (Wayland-native)
│   └── metixel-cursor-hider.service  # Hides the Wayland cursor
│
├── testing/                           # All test suites
│   ├── unit_tests/                    # Automated unit tests (mirrors src/metixel domains)
│   │   ├── backend/
│   │   ├── frontend/
│   │   ├── display/
│   │   └── shared/
│   ├── web-tests/                     # Playwright E2E suite (live frame)
│   └── functional/                    # On-Pi hardware tests (Wi-Fi/AP/sudo)
│
├── docs/                              # Documentation
│   ├── API.md                         # Web API reference
│   ├── CHANGELOG.md                   # Release notes
│   ├── FEATURES.md                    # Feature list
│   ├── INSTALLATION.md                # Install + set up your frame
│   ├── USER_GUIDE.md                  # Reference manual
│   ├── FAQ.md                         # Common questions
│   ├── RELEASING.md                   # Release workflow
│   ├── testing.md                     # Test suites + how to run them
│   ├── THIRD_PARTY_LICENSES.md        # Dependency licenses
│   ├── NOTICE                         # Attributions
│   └── framing/                       # Geometry model, usage + visualization
│
├── ARCHITECTURE.md                    # This file
├── AGENTS.md                          # AI assistant instructions
├── CONTRIBUTING.md                    # Contributor guide
├── README.md                          # Project overview
├── LICENSE                            # Apache 2.0
├── requirements-pip.txt               # Python deps
├── requirements-ci.txt                # CI-only Python deps
├── requirements-system.txt            # System packages for apt install
└── pyproject.toml                     # Modern Python project metadata
```

---

## 4. State Management & Hot Reload Strategy

### 4.1 Configuration Flow

```
Web UI (browser)
    │  PUT /api/config
    ▼
Backend Daemon (Flask)
    │  1. Validate against config schema
    │  2. Write atomically to config.json (write temp → os.replace)
    │  3. Touch /run/metixel/config.updated flag file
    ▼
config.json on disk  ──mtime poll────────▶  Frontend Renderer
                                              │
                                              │  Reload config struct
                                              │  Apply changes without restart
                                              ▼
                                         Render loop continues
```

### 4.2 Real-Time Control

For commands needing immediate action:

```
IR Remote / CEC / MQTT / Web UI
    │
    ▼
Backend Daemon receives command
    │
    ▼
Unix Domain Socket (/run/metixel/control.sock)
    │  JSON message: {"cmd": "next", "album_id": "abc123"}
    ▼
Frontend Renderer (non-blocking socket check in render loop)
    │  Process command immediately
    ▼
Next frame reflects change
```

### 4.3 Frame Integrity During Config Changes

- Config read into **immutable snapshot** at start of each slideshow cycle
- Inotify events are **coalesced** — only last change applied per cycle
- GPU texture cache uses **LRU eviction** — never during active crossfade
- Render loop at fixed tick rate (30 FPS), yielding CPU to backend process

---

## 5. Phase-by-Phase Implementation Roadmap

### Phase 0: Project Scaffolding & Development Environment (CURRENT)

**Duration:** 1–2 weeks  
**Goal:** Bootable dev environment, CI pipeline, placeholder files.

1. [x] Initialize monorepo with directory structure
2. [x] Create `pyproject.toml` with dependencies
3. Create `tk_backend.py` (tkinter-based) for local testing without Pi hardware
4. Write the `DisplayBackend` ABC with all methods documented
5. Set up GitHub Actions for linting (ruff), type checking (mypy), and unit tests

### Phase 1: Core on Raspberry Pi 2/3/4/5 (Trixie)

**Duration:** Complete (v1.0.1-beta.1)  
**Goal:** Working digital photo frame on Pi 2 (1GB), Pi 3 (1GB), and Pi 5 (2GB+). Pi 4 supported but untested. Pi Zero 2 W (512MB) is untested — images only, no video or optimisation.

#### Step 1.1: OS Image & Quiet Boot
- Trixie Lite base image (64-bit for Pi 3/4/5; 32-bit for Pi 2/Zero 2 W)
- Pre-built `.img` available for 64-bit models; manual install for 32-bit
- `config.txt`: `dtoverlay=vc4-kms-v3d`, `gpu_mem=128`, `disable_splash=1`
- `cmdline.txt`: `console=tty3 quiet loglevel=3 logo.nologo`
- Plymouth splash screen with metixel logo (optional)
- Debug mode: GPIO pin 17 HIGH or `/boot/debug` file → verbose boot

#### Step 1.2: Display Backend (Qt Quick under cage, Wayland-native)
- `qt_qml_backend.py` implementing `QmlBackend`; Qt selects the `wayland` QPA plugin
  (pinned via `QT_QPA_PLATFORM` in `metixel-cage.service` — never left to auto-detect)
- Hardware introspection (GPU memory, wlr-randr output, display power)
  lives in `display/hardware.py` (`GpuInfo` / `WlrOutput` / `DisplayPower`)
- The scene is a single `Frame.qml`: video is a `VideoOutput` inside it, hardware-decoded
  by Qt Multimedia (FFmpeg backend) — no subprocess, no second window, no video hole
- Verify the render loop holds vsync on Pi 3 and Pi 5
- Launch via `cage --` (the compositor owns the display via DRM/KMS)

#### Step 1.3: Presentation Layer
- Slideshow queue with configurable display duration
- Transitions composited in-scene (crossfade, fade-through-black, cut)
- Ken Burns effect via artwork source-rectangle animation
- Virtual mat / moulding geometry from `metixel.framing` (`RenderPlan`)
- Video playback via `QMediaPlayer` + a `VideoOutput` inside the scene (Qt Multimedia, FFmpeg backend)

#### Step 1.4: Backend Daemon
- StateManager with atomic JSON writes
- System metrics (CPU/memory/swap/disk/cache sizing) live in
  `backend/system_metrics.py` (`SystemMetrics`), injected into StateManager
- Immich API client (auth, albums, assets, download)
- Folder watcher (mtime polling, `sync.local.poll_interval_seconds`)
- MediaProcessor (resize, EXIF, transcode, cache)

#### Step 1.5: Web Dashboard
- Flask backend with responsive SPA
- Pages: Dashboard, Settings, Media, Widgets, Logs

#### Step 1.6: Input & Control
- CEC handler via python-cec
- IR handler via LIRC
- MQTT client for Home Assistant
- Wi-Fi captive portal fallback

#### Step 1.7: Power Management
- Screen off timer: `vcgencmd display_power 0`
- Configurable on/off schedule

### Phase 2: Non-Pi SBCs (Radxa Zero 3W, etc.)

**Duration:** Future
**Goal:** Adapt Phase 1 codebase to Wayland/KMS on non-Pi hardware.

#### Step 2.1: Wayland Display Backend
- Implement `wayland_backend.py` using PyOpenGL + EGL/GBM/DRM
- Reuse all presentation engine and widget code unchanged

#### Step 2.2: Buildroot Image
- Buildroot external tree for metixel-photoframe
- Python 3, Mesa, Wayland (cage), ffmpeg, Pillow, numpy
- Target sub-300MB rootfs, <5 second boot

#### Step 2.3: Balena Integration
- Containerized metixel with fleet management

#### Step 2.4: OTA Updates (Non-Balena)
- Git-based in-place self-update via `UpdateManager` + GitHub Releases — already
  live in Phase 1, no bootloader A/B scheme required
- Optional future: signed A/B partition updates for non-git prebuilt images

### Phase 3: Polish & Ecosystem

**Duration:** Ongoing
- Calendar widget (CalDAV)
- Weather widget (OpenWeatherMap)
- Multi-language localization
- Community widget marketplace

---

## 6. Detailed Subsystem Design

### 6.1 Media Processing Pipeline (4-Phase)

```
┌─────────────────────────────────────────────────────────────┐
│ Phase 1: WATCH (FolderWatcher)                              │
│                                                             │
│  Scan enabled watch paths → gather minimal metadata only:   │
│  • File type (image/video by extension)                     │
│  • Pixel dimensions (PIL header for images, ffprobe for     │
│    videos)                                                  │
│  • Video codec name (for threshold gating)                  │
│                                                             │
│  Does NOT resize, transcode, or add to playlist.            │
│  Pushes metadata stubs to the OptimisationQueue.            │
└──────────────────────┬──────────────────────────────────────┘
                       │ list of MediaItem stubs
                       ▼
┌─────────────────────────────────────────────────────────────┐
│ Phase 2: OPTIMISE (OptimisationQueue — background thread)   │
│                                                             │
│  ALL videos go through VideoProcessor.process() — frame     │
│  extraction (first + last frame) is always required for     │
│  slideshow preload/swap.  The transcode step is skipped     │
│  for H.264 videos within resolution limits.                 │
│                                                             │
│  Classifies each item against thresholds:                   │
│  ┌─────────────────────┐  ┌─────────────────────┐           │
│  │ Image threshold     │  │ Video threshold     │           │
│  │ Default: display    │  │ Default: display    │           │
│  │ resolution.         │  │ resolution + must   │           │
│  │ Skip if ≤ threshold │  │ be H.264 codec.     │           │
│  │ (UI overridable).   │  │ Skip transcode if   │           │
│  │                     │  │ both met (frames    │           │
│  │                     │  │ still extracted).   │           │
│  └────────┬────────────┘  └────────┬────────────┘           │
│           │                        │                        │
│  Priority: Images first → Videos second.                    │
│  Current job finishes before switching.                     │
│  Cleanup partial transcodes on startup.                     │
│  Frame extraction is idempotent (skips if cached).          │
└──────────────────────┬──────────────────────────────────────┘
                       │ Optimised MediaItems
                       ▼
┌─────────────────────────────────────────────────────────────┐
│ Phase 3: QUEUE (StateManager playlist → PresentationEngine) │
│                                                             │
│  Slideshow playlist contains ONLY ready-to-play items:      │
│  • Images ≤ threshold (no opt needed)                       │
│  • Optimised images (post-resize)                           │
│  • Videos with cached first/last frames                     │
│    (VideoProcessor extracts .1.frame / .2.frame)            │
│  • Transcode-skipped videos (H.264 + within limits)         │
│  • Optimised videos (post-transcode)                        │
│                                                             │
│  Playlist persisted to /run/metixel/playlist.json.          │
│  Frontend reads via mtime polling.                          │
└──────────────────────┬──────────────────────────────────────┘
                       │
                       ▼
┌─────────────────────────────────────────────────────────────┐
│ Phase 4: SYNC (Immich Syncer → feeds into Phase 1)         │
│                                                             │
│  Downloads to media/sync/immich/ (default).                 │
│  This directory is a watch path — picked up by Phase 1     │
│  on the next poll cycle.                                    │
│  Schedule-based or manually triggered.                      │
└─────────────────────────────────────────────────────────────┘
```

**Image optimisation** is handled by ``ImageProcessor``: EXIF orientation is
applied, oversized images are resized to the display threshold, and a thumbnail
is written to ``cache/thumbnails/``.  Heavy PIL work runs in a subprocess worker
(``processing/worker.py``) so RAM is reclaimed on exit and a crash never takes
down the backend daemon.  Videos land in ``cache/videos/`` with their first/last
frames (``.1.frame`` / ``.2.frame``) alongside.

### Processing Journal (Phase 1/2 state)

`processing/journal.py` is a **single-writer, persisted** per-file state store
at ``<cache_dir>/processing_state.json``.  It records each file's lifecycle and
outcome — ``pending`` / ``processing`` / ``ready`` / ``failed`` / ``skipped`` —
alongside its ``(mtime_ns, size)`` fingerprint and a ``failure_reason``.

* **Owner model** — the ``FolderWatcher`` owns appear/disappear/modify (it
  marks ``pending`` and removes deleted files); the ``OptimisationQueue`` owns
  the processing outcome (``processing`` → ``ready`` / ``failed``).  Every
  mutation goes through the journal's single lock + debounced atomic write
  (temp file + ``os.replace``), so the concurrent threads can never interleave
  writes.
* **Never-picked-up-twice** — the watcher skips any file whose fingerprint is
  unchanged and whose state is terminal (``ready`` / ``failed`` / ``skipped``).
  Ready files are re-gathered once on startup so the tmpfs playlist is rebuilt
  from cache; failed/skipped files are **not** re-attempted while unchanged.
* **A queued file that vanishes is not a failure** — media is removed from under
  the queue routinely (a strict Google Photos sync pruning an album it no longer
  mirrors, the Media page deleting a file, a delete over Samba), and
  ``remove_items()`` can only un-queue what has not been dispatched yet.  When the
  queue finds the file already gone it drops the item and clears its journal entry
  (``[OPTQ] IMG gone`` / ``VID gone``) instead of marking it ``failed``: a
  ``failed`` entry for a file that no longer exists offers the dashboard a Retry
  that can never do anything, and the traceback made a healthy frame look faulty in
  the log for the length of every album switch.
* **A prune never removes a file the queue is inside** — deleting media is not a private
  act on this device.  A strict album sync mirrors an album by unlinking files, and the
  media it unlinks is often what the queue is reading *in the same cycle*: the sync's own
  downloads are what the optimiser is busy with, and the prune runs at the end of that
  cycle.  The queue therefore exposes what it is holding (``active_paths()``) and what it
  can still forget (``forget_paths()``), and both strict syncs ask through the
  ``MediaPipeline`` port before unlinking anything (``backend/sync/prune.py``).  Anything
  in flight is left for the next cycle — seconds later, and with nothing reading it.
  Ignoring this is not a cosmetic problem: on a local filesystem the reader simply keeps a
  handle on a deleted file, but on the NFS-mounted data tree some frames use, unlinking an
  open file leaves it behind as ``.nfs<inode>`` *inside its own folder* until the last
  handle closes, so the folder the prune had just emptied refuses ``rmdir()`` and the
  leftover matches nothing either syncer wrote.
* **Busy is a queryable state** — ``GET /api/health/processing`` and
  ``/api/health/processing-status`` report ``pipeline`` (``busy`` / ``pending`` /
  ``processing``) from the live queue.  The progress file beside them is the boot progress
  bar: it describes the batch in hand and reads ``complete`` in the gap *between* batches,
  so it cannot answer "is anything open right now".  Anything that deletes media, or that
  waits for a frame to settle before it does, needs the queue's own answer — the functional
  harness polls this until it holds steady.
* **Failed videos never play** — ``TranscodeStatus.FAILED`` is excluded from
  ``MediaItem.is_ready_to_play`` and the queue refuses to add failed videos to
  the playlist (no native-resolution fallback).  A file change or the
  dashboard's Retry action (``POST /api/processing/retry``) re-attempts them.
* **Two-phase video pipeline** — videos are processed in two passes.  Phase A
  (*scanning*) runs ``VideoProcessor.scan()`` (probe + thumbnail + first/last
  frames) for **every** queued video, streaming non-transcode videos into the
  playlist immediately and recording scan errors in the journal.  Once all
  scanning is done, Phase B (*transcoding*) runs ``VideoProcessor.transcode()``
  on only the videos the full-profile check flagged, then adds them to the
  playlist.  The scan result (probe info + frame/thumbnail paths) is carried
  into the transcode so the encode never re-probes.
* **Progress phases** — the dashboard renders four bars: ``scanning``,
  ``optimising_images``, ``inspecting_videos`` (probe + thumbnail + frame
  extraction for all videos) and ``transcoding`` (actual ffmpeg encode of the
  flagged subset, which starts only after all scanning completes).

### Image Render Path (Frontend)

Images reach the screen through a double-buffered texture-slot swap, so the
next slide is already on the GPU when the crossfade begins:

1. **Preload** — ``ImageCache`` (single background thread, bounded LRU) decodes
   the next image from disk. The worker produces **raw bytes only**: Qt objects
   must not be constructed off the GUI thread.
2. **Upload** — on the GUI thread, ``load_image()`` uploads those bytes into the
   inactive texture slot. ``load_image`` accepts ``Path | np.ndarray | bytes``
   precisely so the worker can hand over a thread-safe payload.
3. **Crossfade** — at the slide boundary the presenter issues two ``present()``
   calls at complementary alpha from ``TransitionEngine.get_alpha()``, so the
   blend is a property of the render plan rather than a separate shader path.
4. **Swap** — the slots swap; the old active slot becomes the preload target
   for the next image.

At most three textures are GPU-resident at any time (current, next, blend).

**No texture is narrower than four pixels.** pi3d coerces every texture's width down to a
multiple of four before uploading it, so a 1-, 2- or 3-pixel-wide image coerces to a width of
zero and the texture load raises inside pi3d — the slide has no texture and the frame draws
black for its whole duration.  The preloader therefore grows anything too small to the
smallest size the GPU accepts (integer factor, so the item's measured aspect ratio still
matches the texture).  The constraint is pi3d's, not Metixel's: a Phase 2 backend is free to
drop the upscale, but it must not reintroduce the black screen.

**A slide whose file is gone is skipped, not shown.** The playlist is the backend's, so it
can hold an item whose file has already been deleted — the Media page, the Samba share, or
a strict album sync pruning an album the frame no longer mirrors — and the render loop only
learns by looking.  When the slide on screen has no texture and neither its cached copy nor
its original is on disk, the engine steps past it (``_skip_off_disk_slide``), logging once
per file.  Without that the frame holds an undrawable slide: a black screen retried at
render rate with a traceback per attempt, until the backend's next scan rebuilt the playlist
around the deletion.

### Video Playback Architecture (Frontend)

Video is rendered **into the same scene** as the slideshow: it is a `VideoOutput`
declared inside `Frame.qml`, between the artwork and the ring layers, driven by a
`QMediaPlayer` that `QmlBackend` owns. The declaration order is the spec —

    prevAmbient -> ambient -> prevArtwork -> artwork -> videoOut
                 -> whitespace -> matte -> moulding -> overlay

— so a video is a framed item, not a video-shaped hole. It carries the same
ambient fill, the same ring layers and the same overlay as a photo, because the
one scene graph paints those for both. Ring geometry has exactly ONE owner.

There is no second window, so there is nothing to "cover" and no
window-vs-underlay race. The last frame is pre-extracted during OPTIMISE and is
the fallback if the video cannot start.

Key invariants
    • **The video is declared below the rings — never shown through a hole.**
      The raster canvas this replaced had to leave `plan.artwork_dst` unpainted
      and reveal it only once the first video frame existed (`QRegion.subtracted`
      + `setClipRegion`, toggling `WA_OpaquePaintEvent`, explicit `raise_()`, and
      a reveal step that withheld the hole to avoid showing undefined framebuffer
      content). One scene graph removes the entire apparatus: there is no
      unpainted region, and therefore no reveal ordering to get wrong.

    • **Do not reorder the declarations in `Frame.qml`.** QML stacks by
      declaration order, so those declarations ARE the framing specification.

    • **`QT_MEDIA_BACKEND=ffmpeg` is pinned in `metixel-cage.service`.** Qt
      Multimedia resolves a backend at runtime and the default differs across
      builds; the FFmpeg backend is the one verified to hardware-decode on this
      board.

    • **Overlay elements paint in ascending `z` order** (largest first, smallest
      last, closest to the viewer).

Codec choice (per board — `VideoProcessor.PROFILES` in `backend/processing/video.py`)
    A Pi 5 has **no working H.264 hardware decoder at all**, so the OPTIMISE phase
    re-encodes to a codec that the board can actually decode in hardware (H.265 on
    a Pi 5). This is why the profile is chosen per board rather than left to the
    decoder's own `auto`: `auto` picks wrong, and the failure is silent — the
    video still plays, in software, and the frame drops.

GPU memory on Pi 2/3
    Pi 2/3 use a STATIC GPU memory partition (`gpu_mem` in config.txt).
    Set `gpu_mem=128` for all Pi models — Pi 2/3 need the static partition for
    the KMS framebuffer (~8 MB at 1080p) plus the decoder buffers.
    Pi 4/5 use CMA dynamic allocation and ignore `gpu_mem` entirely, so a
    single value keeps the base image portable.

**RAM budget for Phase 1 (512MB Pi Zero 2 W — untested):**
- Linux + systemd: ~80MB
- Backend daemon (Python): ~60MB
- Frontend renderer (Python + Qt Quick): ~110MB
- GPU memory (gpu_mem=128): 128MB (separate pool)
- Media processing (peak, one file): ~100MB
- **Total**: ~320MB of 512MB — tight but workable
- **Mitigation**: Process one file at a time; subprocess for heavy work; `gc.collect()` after large images

### 6.2 Immich API Sync Protocol

```
1. POST /api/auth/login → { "apiKey": "..." }
2. GET /api/albums → [ { "id", "albumName", "assetCount", "updatedAt" } ]
3. For each album:
   GET /api/albums/{id} → { "assets": [ { "id", "originalPath", ... } ] }
4. For each NEW or UPDATED asset:
   GET /api/assets/{id}/original → raw file download
5. MediaProcessor.ingest()
```

- Poll interval: configurable (default 60 min Immich, 30 sec local)
- Sync status/progress written to `/run/metixel/immich_sync_status.json` and
  `/run/metixel/immich_sync_progress.json`

### 6.3 Virtual Matte Board Algorithm

```python
def create_matte(image_w, image_h, screen_w, screen_h, matte_color):
    image_ratio = image_w / image_h
    screen_ratio = screen_w / screen_h
    if abs(image_ratio - screen_ratio) < 0.02:
        return (fit="fill", matte=None)
    if image_ratio > screen_ratio:
        # Image wider → letterbox top/bottom
        display_h = screen_w / image_ratio
        matte_top = (screen_h - display_h) / 2
        return (fit="contain", matte_rects=[...], color=matte_color)
    else:
        # Image taller → pillarbox left/right
        display_w = screen_h * image_ratio
        matte_left = (screen_w - display_w) / 2
        return (fit="contain", matte_rects=[...], color=matte_color)
```

### 6.4 Widget System Interface

```python
class Widget(ABC):
    position: tuple[int, int]
    size: tuple[int, int]
    refresh_interval: int       # seconds
    z_index: int                # draw order (0=behind, 10=on top)

    def update(self, config: dict, shared_state: dict) -> None: ...
    def draw(self, backend: DisplayBackend) -> None: ...
    def needs_refresh(self) -> bool: ...
```

Widgets render on a transparent overlay layer via a second orthographic camera at higher z_index. Photos render behind widgets without being affected.

### 6.5 Quiet Boot Configuration

**`/boot/config.txt`:**
```
disable_splash=1
avoid_warnings=2
gpu_mem=128
```

**`/boot/cmdline.txt`:**
```
console=tty3 quiet loglevel=3 logo.nologo plymouth.enable=0 vt.global_cursor_default=0 fsck.mode=auto
```

**systemd drop-ins:**
```ini
# /etc/systemd/system/getty@tty1.service.d/noclear.conf
[Service]
TTYVTDisallocate=no
```

Debug mode: `/boot/debug` file OR GPIO 17 pulled HIGH → verbose boot.

### 6.6 OTA Update Mechanism

Updates are applied by `UpdateManager` (`backend/update_manager.py`) via an
**atomic Blue/Green deployment** — no A/B root partition scheme, no signed
tarball download, no `/boot/autoboot.txt`, and no bootloader `tryboot` flag.

The install root at `/opt/metixel/` is strictly separated into persistent data
and disposable code:

```
/opt/metixel/data/            persistent — config, logs, media, cache (never overwritten)
/opt/metixel/releases/<ver>/  versioned application code (v1.0.0, v1.1.0, …)
/opt/metixel/live             symlink → the currently active release
```

The git checkout lives **inside each release folder**; the live release is
reached through the `live` symlink. Application code paths resolve through the
symlink, while all persistent data (config, logs, media, cache) resolves to
`/opt/metixel/data/`. See `src/metixel/shared/paths.py`.

#### Repository vs. device layout

The git repository is the **blueprint**; the device is the **built artifact**.
The repo is *not* organized as data-vs-code — it holds code and **templates**
together, and the separation is imposed at install time:

| | Git repository (source) | Device (runtime) |
|---|---|---|
| Code | `src/`, `scripts/`, `systemd/` | `releases/<ver>/` (reached via `live`) |
| Runtime data | *(never committed)* | `/opt/metixel/data/` (config, logs, media, cache) |

There are **no config templates**. `config.json` has no template: the
application owns the schema in Python (`shared/config.py` → `DEFAULT_CONFIG`)
and **creates the file itself** on first start. The installer writes its answers
to `data/init.json` — a partial overlay using the same schema — which the app
merges and consumes once, renaming it to `init.json.applied`. `scripts/reconcile.sh`
reads the same value for host state before the app has run, so neither depends on
the other's ordering. Logging is likewise configured in code, with one log file
per process under `data/logs/`.

There is no `etc/` directory in git: the defaults live in code
(`shared/config.py`) and the real `config.json` is created under
`/opt/metixel/data/` on first run. The former user-editable `logging.conf` has
been retired (`scripts/fixups/v1.3.0-retire-logging-conf.sh` removes it from
existing devices); logging is configured in code with the level coming from
`system.log_level`. All persistent config lives under `/data`.

#### Discovery

`UpdateManager` polls the GitHub API (default every 6 hours; results cached for
5 minutes) and categorises what is available into three channels:

| Channel | GitHub source | Target ref |
|---|---|---|
| **stable** | Latest non-prerelease release tag | `refs/tags/vX.Y.Z` |
| **beta** | Latest pre-release tag | `refs/tags/vX.Y.Z-beta.N` |
| **dev** | HEAD of `origin/dev` | commit SHA |

The repository is read from the `update.github_repo` config field; the channel
from `update.channel`. Auto-checking is governed by `update.auto_check` and
`update.check_interval_hours`.

#### Apply flow

The apply step cannot run inside the backend process — stopping the service
kills the process. `UpdateManager` therefore writes a **thin bootstrap** shell
script to `/opt/metixel/data/cache/metixel-update.sh` and launches it with
`systemd-run` as a **transient unit** (`metixel-update`, `--collect`), so it
runs in its own cgroup and survives the backend being stopped:

1. Stop `metixel-cage.service` (frontend renderer), then `metixel-backend.service`
2. **Hand off** to `scripts/update.sh <target ref>` (under the `live` symlink),
   which performs the atomic Blue/Green workflow in `scripts/update.sh`:
   - **Staging** — `git clone --branch <ref>` (a deliberately **full** clone —
     a shallow one breaks `git describe`, local debugging patches and
     dev-channel SHA naming) into a temp dir, then rename to
     `/opt/metixel/releases/<release>/`.  The release folder is the tag name
     **as-is** (`v1.2.6`), a branch name for branches (`main`), or — for the
     `dev` channel — the short commit SHA
   - **Install (strict)** — install missing system packages from
     `requirements-system.txt`, `pip install --break-system-packages -e`,
     and `requirements-pip.txt`. Any failure (e.g. no internet) **aborts**
     here: the staging folder is deleted and the live release is untouched —
     no half-installed state.
   - **Remove obsolete** — uninstall Metixel-managed packages no longer in the
     new manifests (tracked in `/opt/metixel/data/installed_packages.json`),
     never pre-existing packages.
   - **Config backup** — snapshot `config.json` into
     `/opt/metixel/data/backups/` before the swap so a config-structure change
     in the new release can't break a rollback.
   - **Atomic swap** — `ln -sfn releases/<version> /opt/metixel/live`
   - **Restart + health-check** — restart services and poll
     `/api/health?require=render`; on failure, flip the symlink back to the
     previous release, restore the config, and restart.  The `?require=render`
     form is essential: a bare `/api/health` returns `200` whenever the backend
     is listening, so it cannot see a crash-looping frontend — the release
     would be declared a success and left on a black screen with no rollback.
     The strict form answers `503` unless the frontend heartbeat shows the
     *same* process still beating (see §6.8), and the failure reason is printed
     into the update log.
3. A `trap` on EXIT guarantees `systemctl restart metixel-backend metixel-cage`
   runs whether the update succeeded or failed — the frame is never left black
4. The script deletes itself; the transient unit is collected on exit

The bootstrap is deliberately **thin**: it only stops services and delegates to
`scripts/update.sh`. Because that script lives *in the repo*, the running code
(which generates the bootstrap at click-time) is never relied on to know the
current install steps — so a device upgrading from an older release applies the
**new** version's install logic, including newly-required system and pip
dependencies.

#### Blue/Green layout is a precondition

`update.sh` establishes the layout itself: it creates `releases/<version>`, and on
a **fresh install** it points `/opt/metixel/live` at the staged release *before*
running the install steps. Installing and updating therefore execute one identical
path, and `ota_install.sh` always runs against the code that was just staged.

`ota_install.sh` **fails closed** if `/opt/metixel/live` is missing or dangling.
It previously bridged a pre-Blue/Green device by invoking
`scripts/migrate_to_atomic.sh`, but that bridge has been **retired** — the atomic
layout has been the only install path since 1.2.2, and the last monolithic release
(1.2.1) predates every script in the current flow. A device that old must be
re-imaged. The invariant is deliberate: `live` is not something to auto-detect, so
a missing symlink means the *caller* is wrong rather than the device.

#### Versioned device fixups

Some device-level issues can't be fixed by a package install or a config file
change (e.g. an incorrect `gpu_mem=` in `/boot/firmware/config.txt`). `ota_install.sh`
runs one-time repair scripts from `scripts/fixups/` (listed in
`scripts/fixups/manifest.txt`) after installing packages. Each fixup runs
**exactly once per device**, tracked in `/opt/metixel/data/installed_fixups.json`,
and is **warn-and-continue** — a failure is logged but never aborts the update.
A fixup may print `REBOOT_REQUIRED` to signal that a reboot is needed to apply
its change. See `scripts/fixups/README.md`.

#### Startup dependency self-heal (single-step OTA dep resolution)

An OTA that comes from *old* running code cannot install deps its bootstrap
didn't know about. To guarantee a device on an older release resolves newly
required runtime deps (e.g. `pillow-heif` for HEIC/HEIF media) in that **same
single upgrade**, the backend runs a dependency self-heal on startup
(`backend/dependencies.py`, wired into `BackendDaemon.run()`):

1. Read `requirements-pip.txt` and, using `importlib.metadata`, detect any
   missing runtime dependency (fast no-op on normal boots).
2. If any are missing, install them as **root** via
   `sudo -n systemd-run --wait --collect --unit=metixel-deps python3 -m pip
   install --break-system-packages -r requirements-pip.txt`.

The install is run through `systemd-run` (a fresh, non-hardened transient
unit) because the backend service is hardened (`InaccessiblePaths=/home /root`
plus `ProtectSystem=full` → `/usr` read-only), so it can neither
write to `~/.local` nor to the system dist-packages — and plain `sudo` would
inherit the hardened mount namespace. Running as root into the **system**
dist-packages also keeps deps in the same location the OTA installs to,
avoiding a split-brain of deps spread across `~/.local` and `/usr`.
Failures are logged and never raised; the backend always continues to start.

---

### 6.7 Dependency Inversion (Ports & Adapters)

The backend depends on external systems (Raspberry Pi hardware and third-party
APIs) through **ports** — `typing.Protocol` interfaces defined in
`src/metixel/shared/ports.py`. Concrete **adapters** in
`src/metixel/shared/adapters.py` wrap the real libraries; they are injected at
the composition root (`BackendDaemon(..., ports=Ports(...))`).

```
┌────────────────────────────────────────────────────────────────┐
│ Core business logic (backend/daemon.py, sync, input_handlers) │
│   depends only on Protocols in shared/ports.py                │
└──────────────────────────────┬─────────────────────────────────┘
                               │ dependency inversion
┌──────────────────────────────▼─────────────────────────────────┐
│ Adapters (shared/adapters.py)  — real implementations         │
│   RequestsHttpGateway · PahoMqttGateway · LibCecAdapter        │
│   LircSocketAdapter · (DisplayBackend already abstracted)     │
└────────────────────────────────────────────────────────────────┘
```

| Port (Protocol) | Real adapter | External dependency |
|---|---|---|
| `HttpGateway` | `RequestsHttpGateway` | Immich API, GitHub API (OTA) |
| `MqttGateway` | `PahoMqttGateway` | Home Assistant broker |
| `CecController` | `LibCecAdapter` | HDMI-CEC (TV remote) |
| `IrSocket` | `LircSocketAdapter` | LIRC IR remote |
| `DisplayDriver` | display factory (`detect_backend`) | PySide6 / PyOpenGL / tkinter |
| `DdcController` | `DdcutilAdapter` | DDC/CI monitor control (`ddcutil`) |

Every service constructor accepts its port with a **real default**, so existing
behaviour is unchanged when no ports are injected; tests inject lightweight
fakes. The display backend was already abstracted via the `DisplayBackend` ABC
— `DisplayDriver` documents that contract as a port.

The **composition root** is `src/metixel/__main__.py`: it parses CLI args,
configures logging, then delegates to `build_backend()` / `build_renderer()`.
Those factories (in `backend/daemon.py` and `frontend/renderer.py`) resolve the
default adapters and return the runnable object — keeping `__main__.py` free of
business logic and giving tests a single seam to inject fakes
(e.g. `build_backend(config, ports=Ports(http=fake))`).

**Rules of thumb (for AI-assisted development):**
- Core business logic must NEVER import third-party libraries directly — add a
  `typing.Protocol` port in `src/metixel/shared/ports.py` and a concrete adapter
  in `src/metixel/shared/adapters.py`, then inject it via constructor with a
  **real default** (behaviour unchanged when nothing is injected).
- New external dependencies (APIs, hardware, services) get a Protocol + adapter —
  never a direct import in core.
- `src/metixel/__main__.py` stays thin: CLI parsing + logging only, delegating to
  the `build_*` factories.
- Unit tests mirror the package (`testing/unit_tests/backend|frontend|display|shared/`) and use
  fakes implementing the ports (the Protocols are `@runtime_checkable`, so
  `isinstance(fake, HttpGateway)` works). Hardware-dependent tests use
  `pytest.importorskip`. Web tests use the shared fixtures in
  `testing/unit_tests/backend/web/conftest.py` (real `create_app()` + mocked outbound deps).

---

### 6.8 HTTPS / TLS (dashboard proxy + outbound trust)

Two independent TLS concerns, both configured entirely from the web UI
(System → Security → **HTTPS & Certificates**):

**Inbound — the dashboard itself.** Flask keeps listening on `:8080` exactly
as before. When `web.https_enabled` is set, a minimal **nginx reverse proxy**
(`nginx-light`) fronts it: ports **80 and 443 both listen**, both proxying to
`127.0.0.1:8080`, with an optional (off by default) 80→443 redirect
(`web.redirect_http_to_https`). A self-signed certificate is generated on
first enable (`web.ssl_cert_cn`, default `metixel.local`; SANs cover
localhost / loopback / hostname / current LAN IP) unless the user uploads
their own pair (`web.ssl_cert_path` / `web.ssl_key_path`, under the data dir).

**Untrusted config, validated at three layers.** `web.port`,
`web.ssl_cert_path` and `web.ssl_key_path` are consumed by a *root*-executed
path (`nginx_apply.sh` renders them into `/etc/nginx`, and the cert/key paths
feed file writes), and `config.json` can be hand-edited or written through
the open-by-default config API. So they are validated before ever reaching
those sinks: (1) `Config.update`/`Config.replace` sanitise the `web` section
(`_sanitise_web_section` — a port must be 1-65535, a cert/key path must be
relative and free of `..`, invalid values fall back to the previous/default
with a warning); (2) `SSLManager._safe_cert_key_path` re-checks the same rule
when resolving paths; (3) `nginx_apply.sh` re-validates `web.port` and both
paths and **exits 1** rather than interpolate a hostile value into the nginx
config. The three use one consistent rule (substring `..`/leading `/`) so the
API never accepts a path the converger would then reject.

```
                 ┌───────────── metixel-backend (Flask :8080) ─────────────┐
Browser ──:80──▶ │ nginx :80  ─┐                                           │
        ──:443─▶ │ nginx :443 ─┴─▶ proxy_pass 127.0.0.1:8080 (TLS off)     │
                 └──────────────────────────────────────────────────────────┘
   nginx terminates TLS; Flask never sees a certificate.  The OTA health
   gate keeps probing Flask on :8080 directly, so updates are unaffected.
```

**Ownership of the host state.** The nginx site config, the site symlinks,
the nginx service, and the 80→8080 iptables redirect are converged by
**`scripts/nginx_apply.sh` — the single definition** of that state (AGENTS.md
rule 16 sub-owner). Two callers, one implementation:

- `scripts/reconcile.sh` §11 invokes it on **every** fresh install and OTA,
  as root, so a device always matches its `config.json`;
- the backend invokes the **same script** at runtime — via
  `sudo -n systemd-run` (escaping the hardened `ProtectSystem=full` namespace,
  the mechanism the device-password and dependency self-heal paths use) — the
  moment a setting changes through `/api/ssl/*`.

The redirect's correct state depends on `web.https_enabled`: **present** when
HTTPS is off (Flask is reached directly on :80, the pre-HTTPS behaviour),
**removed** when it is on (nginx owns :80). It used to be asserted
unconditionally by `reconcile.sh` §4; that block moved into the script so the
two states cannot fight on every update. nginx is installed with Metixel but
**only runs while HTTPS is enabled**, so devices that never use it pay no
runtime memory.

**Why the runtime apply is asynchronous.** The HTTP request that toggles a
setting rides on the very connection the toggle is about to reconfigure — port
80 is either the DNAT redirect (HTTPS off) or the nginx listener (HTTPS on),
and the apply tears down exactly one of them. A synchronous apply would
black-hole its own response (verified on-device: an enable POST over :80 hung
until timeout while the server had already converged). So the `/api/ssl/*`
toggles schedule `apply_host_state_async()` — a serialised daemon thread with
a one-second grace period — and answer `{"applying": true}`; the dashboard
re-polls `/status` so the card converges visibly, and a failed apply surfaces
there ("nginx is not running") and is retried by the next update or toggle.

The redirect block answers **308**, not 301: browsers and `fetch` downgrade
POST→GET on 301/302, so a 301 would turn every dashboard POST made while the
redirect is on into a 405 — an effectively read-only dashboard.

**Outbound — trusting your servers.** `backend/ssl_manager.py` also owns a
user-uploaded **CA trust store** (`data/certs/ca/*.pem`). Each sync source
selects one by name (`sync.immich.ssl_ca_cert`,
`sync.google_photos.ssl_ca_cert`; empty = system trust), resolved to a path
at request time and passed as `verify=` through the `HttpGateway` port — so a
self-signed Immich instance (or any private-CA endpoint) verifies cleanly.
Uploads are validated once in one place and selected per source, matching the
"upload in one part of the UI, select in the relevant part" model.

**Certificate crypto** (`cryptography`) is imported **lazily** inside
`ssl_manager.py`: a missing install degrades the feature with a clear error
instead of crashing the backend at import time — which also keeps
`reconcile.sh`'s root entry point (`python3 -m metixel.backend.ssl_manager`)
importable before pip dependencies are guaranteed.

---

## Appendix A: Key Technical Constraints

| Constraint | Pi Zero 2 W — 512MB (untested) | Mitigation |
|---|---|---|
| RAM | 512MB (shared via split) | `gpu_mem=128`; one file at a time; subprocess for heavy work |
| CPU | Quad-core ARM Cortex-A53 @ 1GHz | HW video decode; image-only (no video on 512MB) |
| GPU | VideoCore IV @ 400MHz | Max 3 GPU textures; GL_RGB565; 30 FPS cap |
| Storage | SD card (8–32GB) | Aggressive caching; LRU eviction; warn if <500MB |
| Network | 2.4GHz Wi-Fi 4 | Background downloads; process locally at low priority |

## Appendix B: Comparison with Existing Projects

| Feature | Metixel Photoframe | pi3d PictureFrame | dakboard | MagicMirror² |
|---|---|---|---|---|
| No X11/Wayland (Phase 1) | Yes | Yes | No | No |
| Immich integration | Yes — native | No | No | No (3rd party) |
| Home Assistant MQTT | Yes — native | No | No | Yes |
| Pi Zero 2 W support | Untested | Yes | No | No |
| Video playback | Yes — HW accel | No | No | Yes |
| Hot reload config | Yes | No | No | No |
| OLED protection | Yes | No | No | No |
| OTA updates | Yes | No | No | No |
