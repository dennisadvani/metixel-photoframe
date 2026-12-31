# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Frontend Renderer — main render loop orchestrator.

Runs the display backend, drives the presentation engine, renders widgets,
and watches for config changes.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

from metixel.display import detect_backend
from metixel.display.backend import DisplayBackend
from metixel.frontend.overlay import MessageLayer, OverlayManager
from metixel.frontend.presentation.presenter import Presenter
from metixel.shared import logging_setup
from metixel.shared.config import Config
from metixel.shared.io import atomic_write_json
from metixel.shared.ipc import ControlMessage, IPCServer
from metixel.shared.media_workers import reap_media_workers
from metixel.shared.models import MediaItem, MediaType, TranscodeStatus
from metixel.shared.paths import frontend_heartbeat_path, run_dir, run_path
from metixel.shared.platform import boot_identity
from metixel.shared.system_stats import read_system_stats

logger = logging.getLogger(__name__)

#: How often the render loop republishes its heartbeat, in seconds.
#:
#: This is a periodic write from the render loop, which the project's
#: "minimise SD-card writes" rule normally forbids.  It is justified because
#: the file lives in ``run_dir()`` (a tmpfs mount on the Pi), so the cost is
#: RAM rather than flash erase cycles — the same contract as
#: ``current_media.json``.  The write is also deliberately throttled and
#: bounded: one small file every HEARTBEAT_INTERVAL, never per frame.  See
#: ``metixel.backend.frontend_liveness`` for the consumer.
HEARTBEAT_INTERVAL = 10.0


def _show_feedback(overlay: OverlayManager | None, title: str, body: str, duration: float) -> None:
    """Show a brief feedback popup on the frame display."""
    if overlay is None:
        return
    msgs = overlay.get_layer("messages")
    if msgs is not None:
        msgs.show(title=title, body=body, severity="info", duration=duration)


class FrontendRenderer:
    """Main frontend process — owns the GPU context and render loop.

    Responsibilities:
    - Initialize the display backend (qt, wayland, or dev)
    - Run the render loop at a fixed tick rate
    - Drive the presentation engine (slideshow + transitions)
    - Render widget overlay layer
    - Poll for control messages via IPC socket
    - Watch for config file changes via inotify (or polling fallback)
    """

    def __init__(self, config_path: Path, backend: DisplayBackend | None = None) -> None:
        self._config_path = config_path.resolve()
        self._config: Config = Config.load(config_path)
        self._backend = backend  # injected DisplayDriver port (None → detect_backend() in run())
        self._presentation: Presenter | None = None
        self._overlay: OverlayManager | None = None
        self._ipc_server = IPCServer()
        self._running = False
        self._frame_count: int = 0
        self._last_config_check: float = 0.0
        self._config_mtime_ns: int = 0
        # Playlist hot-reload tracking
        self._playlist_path: Path = run_path("playlist.json")
        self._playlist_mtime: float = 0.0
        self._last_playlist_check: float = 0.0
        # FPS tracking
        self._fps_last_time: float = 0.0
        self._fps_frame_snapshot: int = 0
        # Liveness heartbeat (see _write_heartbeat).  The boot id is captured
        # once so a heartbeat is attributable to THIS boot; the render loop
        # only starts writing after the display backend has initialised.
        self._heartbeat_path: Path = frontend_heartbeat_path()
        self._last_heartbeat: float = 0.0
        self._heartbeat_start: float = time.monotonic()
        self._boot_id: str = boot_identity()
        # The heartbeat runs on its OWN thread — see _start_heartbeat for why.
        self._heartbeat_thread: threading.Thread | None = None
        self._heartbeat_stop = threading.Event()
        # Initial queue loading, populated by _render_loop and consumed by _tick.
        self._queue_ready: threading.Event | None = None
        self._loaded_items: list[MediaItem] = []

    # -- Main loop -----------------------------------------------------------

    # ══════════════════════════════════════════════════════════════════════
    #  Boot screen is handled by BootLayer (overlay system via pi3d).
    #  See metixel.frontend.overlay.boot_layer.  No pygame dependency.
    # ══════════════════════════════════════════════════════════════════════

    @staticmethod
    def _load_backend_playlist() -> list[MediaItem]:
        """Load media items from the backend's playlist.json.

        The backend writes this file incrementally during its initial
        scan/processing phase.  Loading from it ensures the frontend
        uses properly processed/cached files rather than raw source files.

        Returns an empty list if the playlist file doesn't exist yet
        (backend hasn't started) or is empty.
        """
        playlist_path = run_path("playlist.json")
        try:
            if not playlist_path.exists():
                logger.debug("Backend playlist not yet available: %s", playlist_path)
                return []
            with open(playlist_path, encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("Failed to read backend playlist: %s", e)
            return []

        items: list[MediaItem] = []
        for entry in data:
            try:
                mt_str = entry.get("media_type", "image")
                media_type = MediaType.VIDEO if mt_str == "video" else MediaType.IMAGE

                original = Path(entry["original_path"])
                cached = Path(entry["cached_path"])
                thumb = Path(entry["thumbnail_path"]) if entry.get("thumbnail_path") else None
                first_frame = (
                    Path(entry["first_frame_path"]) if entry.get("first_frame_path") else None
                )
                last_frame = (
                    Path(entry["last_frame_path"]) if entry.get("last_frame_path") else None
                )

                # Guard: skip items whose cached file doesn't exist yet
                # (e.g. transcoding still in progress from a previous run).
                # PLAY_ORIGINAL items (cached == original) always pass.
                if cached != original and (not cached.is_file() or cached.stat().st_size < 1024):
                    logger.debug(
                        "Skipping playlist entry — cached file not ready: %s",
                        cached.name,
                    )
                    continue

                items.append(
                    MediaItem(
                        id=entry["id"],
                        original_path=original,
                        cached_path=cached,
                        media_type=media_type,
                        width=entry.get("width", 0),
                        height=entry.get("height", 0),
                        duration_seconds=entry.get("duration_seconds", 0.0),
                        thumbnail_path=thumb,
                        first_frame_path=first_frame,
                        last_frame_path=last_frame,
                        source=entry.get("source", "local"),
                        transcode_status=(
                            TranscodeStatus(entry["transcode_status"])
                            if entry.get("transcode_status")
                            else None
                        ),
                    )
                )
            except (KeyError, TypeError) as e:
                logger.debug("Skipping malformed playlist entry: %s", e)
                continue

        if items:
            logger.info(
                "Loaded %d items from backend playlist (%d bytes)",
                len(items),
                playlist_path.stat().st_size,
            )
        return items

    def run(self) -> None:
        """Initialize and start the main render loop. Blocks until shutdown."""
        logger.info(
            "\n" + "=" * 70 + "\n  METIXEL FRONTEND STARTING  |  pid=%d  |  %s\n" + "=" * 70,
            os.getpid(),
            time.strftime("%Y-%m-%d %H:%M:%S"),
        )
        display_cfg = self._config.display

        # ── Initialize display backend immediately ───────────────────
        # The backend takes the display's native resolution when width=0.
        if self._backend is None:
            self._backend = detect_backend()
        self._backend.create(
            width=display_cfg["width"],
            height=display_cfg["height"],
            fullscreen=display_cfg.get("fullscreen", True),
            hide_cursor=display_cfg.get("hide_cursor", True),
            fps_limit=display_cfg.get("fps_limit", 30),
            refresh_rate=display_cfg.get("refresh_rate", 0),
            rotation=display_cfg.get("rotation", 0),
        )

        logger.info(
            "Display: config=%dx%d, backend=%dx%d, fullscreen=%s, fps_limit=%d, "
            "refresh_rate=%d, rotation=%d",
            display_cfg["width"],
            display_cfg["height"],
            self._backend.width,
            self._backend.height,
            display_cfg.get("fullscreen", True),
            display_cfg.get("fps_limit", 30),
            display_cfg.get("refresh_rate", 0),
            display_cfg.get("rotation", 0),
        )

        # Write detected resolution to a status file so the web UI
        # can display it in the Display Settings card.
        try:
            run_dir().mkdir(parents=True, exist_ok=True)
            info_path = run_path("display_info.json")
            info = {
                "width": int(self._backend.width),
                "height": int(self._backend.height),
                "backend": type(self._backend).__name__,
                # The connected Wayland output (e.g. "HDMI-A-2") so the
                # Web UI can show which HDMI port the monitor is on.
                "output": getattr(self._backend, "connected_output", lambda: None)(),
                # The requested refresh rate / rotation (0 = auto/native).
                "refresh_rate": display_cfg.get("refresh_rate", 0),
                "rotation": display_cfg.get("rotation", 0),
                # The monitor's supported modes (via wlr-randr).  The frontend
                # has Wayland access; the sandboxed backend does not, so it
                # reads these from this file to populate the resolution dropdown.
                "modes": getattr(self._backend, "list_modes", lambda: [])(),
            }
            atomic_write_json(info_path, info)
            logger.debug("Display info written to %s", info_path)
        except Exception:
            logger.warning("Could not write display info file", exc_info=True)

        # ── Re-park the compositor cursor ─────────────────────────────
        # The hider is triggered once by ``cage_launch.sh`` and fires for a few
        # seconds, which covers a normal start.  A ROTATION is the case it does
        # not cover: ``wlr-randr --transform`` reconfigures the output, and
        # wlroots re-maps its seat cursor as part of that, so the pointer
        # reappears with nothing left running to park it again — the burst
        # expired long ago.
        #
        # This runs on every frontend start, which is exactly when a rotation has
        # just been applied (the backend restarts the services for it, and the
        # rotation is applied by the QML backend during ``create``).  So the
        # cursor is re-parked immediately after the geometry changes, rather than
        # waiting for the next compositor start.
        #
        # Best-effort and deliberately unconditional: the trigger is a datagram
        # to a socket, it costs nothing when the hider is absent, and asking the
        # service to park an already-parked cursor is a no-op.
        with contextlib.suppress(Exception):
            from metixel.display.cursor_hider import CursorHiderClient

            if CursorHiderClient().trigger():
                logger.debug("Re-parked the compositor cursor after display setup")

        # Initialize subsystems
        self._presentation = Presenter(self._config, self._backend)

        # Initialize overlay layer system.
        # BootLayer (z=0.0, closest) covers the screen until the first
        # slideshow items are ready, then fades out to reveal them.
        from metixel.frontend.overlay.boot_layer import BootLayer
        from metixel.frontend.overlay.curtain_layer import CurtainLayer

        self._overlay = OverlayManager()
        self._boot_layer = BootLayer()
        self._overlay.add_layer(self._boot_layer)
        self._overlay.add_layer(MessageLayer())
        # Test patterns (Playback card): full-screen diagnostics, behind the
        # curtain so a restart can still black the panel.  Kept on self so the
        # IPC handler can show/clear it and pause the slideshow underneath.
        from metixel.frontend.overlay.test_pattern_layer import TestPatternLayer

        self._test_pattern_layer = TestPatternLayer()
        self._overlay.add_layer(self._test_pattern_layer)
        self._test_pattern_paused_slideshow = False
        # Registered LAST and at a z below the boot screen, so it sits in front of
        # every other layer.  It has to outrank the boot screen in particular:
        # that is what is most likely to be on screen when a restart lands during
        # startup, and a curtain underneath it would cover nothing.
        self._curtain = CurtainLayer(self._backend.width, self._backend.height)
        self._overlay.add_layer(self._curtain)
        self._boot_was_active = True  # Track for first-slide timer reset
        # Set by _request_curtain() when a control path asks for the screen to go
        # black before it acts; cleared once the caller has been released.
        self._curtain_callback: Any = None
        logger.info("Overlay system initialized: %d layers", len(self._overlay._layers))

        # ── Show persistent messages from config ─────────────────────
        # These are duration=0 messages that stay on screen until
        # dismissed via the web UI or API.  Used for first-boot
        # instructions (Wi-Fi setup, etc.).
        self._show_persistent_messages()

        # ── Queue loading moved to _render_loop() ────────────────────
        # The boot screen must appear immediately — scanning large
        # media folders can take minutes (1000+ files).  The render
        # loop now shows the boot layer first, then loads the queue.

        # Start IPC server (best-effort — may fail on dev machines without /run)
        try:
            self._ipc_server.start()
        except OSError:
            logger.debug("IPC server unavailable (expected on dev/Win) — controls disabled")

        # Track config file mtime for hot reload
        self._config_mtime_ns = self._get_config_mtime_ns()

        # Apply persisted log level to this process's file handlers.
        # (The backend API can also change it at runtime — the periodic
        # _check_config_changed() will pick up the new value.)
        self._apply_file_log_level()

        # Reset playlist mtime so _check_playlist_changed() loads items
        # immediately instead of waiting for the 3-second polling interval.
        self._playlist_mtime = 0.0

        self._running = True
        logger.info("Frontend render loop starting")

        try:
            self._render_loop()
        except KeyboardInterrupt:
            logger.info("Render loop interrupted")
        except Exception:
            logger.exception("Fatal error in render loop")
        finally:
            self._shutdown()

    def _render_loop(self) -> None:
        """Run the slideshow, driven by whichever loop model the backend owns.

        The backend decides how frames are pumped — Qt must run its own
        ``exec()`` or nothing is delivered, whereas tkinter takes a plain loop —
        so this method does NOT contain a loop.  It prepares what the tick needs
        and hands ``_tick`` to ``backend.schedule()``, which returns only once the
        loop has finished.
        """
        if self._backend is None or self._presentation is None:
            return
        self._fps_last_time = time.monotonic()

        # ── Show boot screen immediately ──────────────────────────────
        # Render the boot layer before anything else so the user sees
        # feedback right away.  Scanning 1000+ media files can take
        # over a minute — the scan runs in a background thread so the
        # boot spinner keeps animating during the wait.
        if self._overlay:
            self._overlay.update({"video_playing": False})
            self._overlay.draw(self._backend)
        self._backend.swap_buffers()

        # ── Start background queue loader ─────────────────────────────
        # The folder scan can take minutes on large libraries.  Run it
        # in a daemon thread so the render loop keeps spinning (boot
        # screen stays animated).  The tick checks a shared flag and
        # swaps in the queue once loading is done.
        #
        # Held in a local as well as on self: the loader closure cannot rely on
        # mypy narrowing an Optional attribute, and an Optional event would mean
        # a silently never-ready queue.
        ready = threading.Event()
        self._queue_ready = ready
        self._loaded_items = []

        def _load_initial_queue() -> None:
            items: list[MediaItem] = list(self._load_backend_playlist())
            if items:
                logger.info("Loaded %d items from backend playlist", len(items))
            else:
                logger.warning(
                    "Backend playlist is empty — slideshow will wait for "
                    "the optimisation queue to process media.  The boot "
                    "screen stays visible until items are ready."
                )
            self._loaded_items = items
            ready.set()

        loader_thread = threading.Thread(
            target=_load_initial_queue,
            daemon=True,
            name="queue-loader",
        )
        loader_thread.start()

        # ── Start the liveness heartbeat ──────────────────────────────
        # On its OWN thread, deliberately.  The tick runs wherever the backend's
        # loop lives — for Qt that is the GUI thread, which any stall (GL context
        # setup, an mpv load, a large decode) blocks.  A heartbeat written from
        # there would stop during exactly the stall it exists to report, and the
        # OTA gate would read a healthy frame as dead and roll the release back.
        # Writing a small file to tmpfs from a thread is safe and costs nothing.
        self._start_heartbeat()

        logger.info("Render loop starting (backend-driven scheduling)")
        try:
            self._backend.schedule(self._tick)
        except KeyboardInterrupt:
            logger.info("Render loop interrupted")
        except Exception:
            logger.exception("Fatal error in the render loop")

    def _tick(self) -> bool:
        """One frame of frontend work.  Returns ``False`` to stop the loop.

        Called by the backend from whichever thread owns its loop, so this must
        stay cheap and must never block: a stall here is a stall of the whole
        frontend, and — because Qt's loop also delivers input and paints — of the
        window itself.
        """
        if not self._running or self._backend is None or self._presentation is None:
            return False

        # ── Swap in the initial queue once loading finishes ───────────
        queue_ready = self._queue_ready
        if queue_ready is not None and queue_ready.is_set() and not self._presentation.queue_loaded:
            self._presentation.set_queue(self._loaded_items)
            # Signal the backend that the slideshow has started so the network
            # monitor can begin its AP-fallback countdown.  Only fire when there
            # are actually items to display — an empty initial load means the
            # backend has not processed any media yet, and the hot-reload path
            # will populate the queue later.
            if self._loaded_items:
                self._notify_slideshow_started()

        # 1. Check for config changes (hot reload)
        self._check_config_changed()

        # 2. Process IPC control messages
        self._process_ipc()

        # 2b. Drive a pending curtain to black, and fire its operation the moment
        #     the screen is fully covered.  Checked BEFORE the frame is rendered
        #     so a fade that completes on this tick paints its final opaque frame
        #     now — the operation must never start on a frame that has not yet
        #     shown black.
        self._service_curtain()

        # 3. Render the current frame
        self._render_frame()

        # 4. Present to screen
        self._backend.swap_buffers()

        self._frame_count += 1

        # Log FPS every 5 seconds
        self._log_fps()

        # Log system resources every 30 seconds (debug builds only)
        self._log_resources()

        return self._running

    def _start_heartbeat(self) -> None:
        """Start the liveness heartbeat on its own thread.

        Deliberately not driven from ``_tick``.  The tick runs wherever the
        backend's loop lives — on Qt that is the GUI thread, which any stall
        (GL context creation, an mpv load, a large decode) blocks.  A heartbeat
        written from there stops during exactly the stall it exists to report,
        and the OTA health gate would then read a *healthy* frame as dead and
        roll the release back.

        The write itself is tiny, throttled, and lands in ``run_dir()`` — tmpfs,
        so this costs RAM rather than SD-card erase cycles.
        """
        if self._heartbeat_thread is not None:
            return

        def _beat() -> None:
            while not self._heartbeat_stop.wait(HEARTBEAT_INTERVAL):
                self._write_heartbeat()

        self._heartbeat_stop.clear()
        self._heartbeat_thread = threading.Thread(
            target=_beat,
            name="frontend-heartbeat",
            daemon=True,
        )
        self._heartbeat_thread.start()
        # Publish one immediately so the gate does not have to wait an interval
        # to see a live frontend after a restart.
        self._write_heartbeat()

    def _stop_heartbeat(self) -> None:
        """Stop the heartbeat thread (called during shutdown)."""
        self._heartbeat_stop.set()

    def _write_heartbeat(self) -> None:
        """Publish frontend liveness to ``run_dir()`` for the health check.

        The file's existence and mtime are the liveness proof, so there is no
        cheaper mechanism.  ``pid`` + ``boot_id`` let the consumer detect a
        *restarting* frontend — a crash loop keeps the file fresh, but the
        identity flips, so it must not be read as healthy.

        Called from the heartbeat thread, not the render loop.
        """
        now = time.monotonic()
        self._last_heartbeat = now
        try:
            atomic_write_json(
                self._heartbeat_path,
                {
                    "pid": os.getpid(),
                    "boot_id": self._boot_id,
                    # Seconds this render loop has been running, for the log.
                    "uptime": round(now - self._heartbeat_start, 1),
                    "queue_len": len(self._presentation._queue) if self._presentation else 0,
                },
            )
        except OSError:
            # Best-effort telemetry: a read-only or full run dir must never
            # take down the slideshow.  A missing heartbeat is reported as
            # "missing" by the consumer, which is the honest answer.
            logger.debug("Could not write frontend heartbeat", exc_info=True)

    def _log_fps(self) -> None:
        """Log the actual frames-per-second every 5 seconds."""
        now = time.monotonic()
        elapsed = now - self._fps_last_time
        if elapsed >= 5.0:
            frames = self._frame_count - self._fps_frame_snapshot
            fps = frames / elapsed
            logger.debug(
                "FPS: %.1f (target=%d, frames=%d, elapsed=%.1fs)",
                fps,
                self._config.display.get("fps_limit", 30),
                frames,
                elapsed,
            )
            self._fps_last_time = now
            self._fps_frame_snapshot = self._frame_count

    # Track last resource log time (class-level to survive across frames)
    _last_resource_log: float = 0.0

    # Prevent duplicate slideshow-started notifications
    _slideshow_started_notified: bool = False

    def _notify_slideshow_started(self) -> None:
        """Notify the backend that the slideshow has begun playing.

        Sends a single HTTP POST to the backend's web server.  The
        backend network monitor defers its AP-fallback countdown until
        this signal arrives, avoiding CPU / I/O contention during the
        initial media processing phase.

        Only sends once — subsequent calls are silently ignored.
        Failures (e.g. backend not yet listening) are logged but not
        retried; the network monitor has a 5-minute hard timeout as a
        safety net.
        """
        if FrontendRenderer._slideshow_started_notified:
            return
        FrontendRenderer._slideshow_started_notified = True
        try:
            req = urllib.request.Request(
                "http://127.0.0.1:8080/api/slideshow-started",
                method="POST",
                data=b"",
            )
            urllib.request.urlopen(req, timeout=5)
            logger.info("Slideshow started notification sent to backend")
        except Exception:
            # Backend may not be ready yet — the network monitor's
            # 5-minute safety timeout will unblock it regardless.
            logger.debug("Failed to notify backend of slideshow start (backend may not be ready)")

    def _log_resources(self) -> None:
        """Log CPU, memory, swap, and GPU usage every 30 seconds (DEBUG only).

        Reads from ``/proc/stat``, ``/proc/meminfo``, and ``/proc/loadavg``.
        Non-Linux systems (dev/Win) are silently skipped.
        """
        now = time.monotonic()
        if now - FrontendRenderer._last_resource_log < 30.0:
            return
        FrontendRenderer._last_resource_log = now

        stats = read_system_stats()
        if stats is None:
            return  # Non-Linux or /proc not available
        load = stats["loadavg"]
        logger.debug(
            "RES: CPU=%.1f%%  MEM=%d/%dMB (%.1f%%)  SWAP=%d/%dMB  LOAD=%s %s %s",
            stats["cpu_percent"],
            stats["mem_used_mb"],
            stats["mem_total_mb"],
            stats["mem_percent"],
            stats["swap_used_mb"],
            stats["swap_total_mb"],
            load[0],
            load[1],
            load[2],
        )

        # ── GPU memory (Pi only) ─────────────────────────────────────
        # The pi3d-era per-texture GPU memory probe is gone with the backend that
        # exposed it.  The retained-mode canvas owns its own allocations, so there
        # is no application-level texture budget left to report.

    # -- Curtain -------------------------------------------------------------

    def request_curtain(self, reason: str, then: Any = None) -> None:
        """Fade the screen to black, then run *then* once it is fully covered.

        The ordering is the contract, not a nicety: a rotation reconfigures the
        DRM output and a settings save restarts the services, and both tear the
        picture.  Running either before the screen is black shows the tearing.

        *then* is called from the render loop on the frame AFTER the fully opaque
        curtain has been painted, so the operation begins on a screen that has
        demonstrably shown black.  It runs on the loop thread, so it must be
        cheap and must not block — the existing paths it fronts are already
        ``schedule_sudo``/``systemctl`` dispatches, which are.

        Best-effort by design: with no overlay (a headless dev run) there is
        nothing to fade, so the operation runs immediately rather than being
        dropped.
        """
        if self._overlay is None or self._backend is None:
            if then is not None:
                then()
            return

        # A curtain already up and black: act now rather than re-fading, so a
        # second request during the same black-out is not delayed by another
        # half-second.
        if self._curtain.is_held:
            logger.debug("Curtain already held — proceeding immediately: %s", reason)
            if then is not None:
                then()
            return

        logger.info("Curtain: fading to black before %s", reason or "a disruptive change")
        self._curtain_callback = then
        self._curtain.begin(reason)

    def _service_curtain(self) -> None:
        """Fire a curtained operation once the screen is completely black.

        Called every tick.  It does nothing at all unless a curtain is actually
        coming down, so the ordinary frame path pays one attribute check.
        """
        callback = self._curtain_callback
        if callback is None or not self._curtain.finished:
            return

        # Cleared BEFORE the call: the operation may itself request another
        # curtain (a restart followed by a rotation, say), and holding the old
        # callback would fire it twice.
        self._curtain_callback = None
        logger.info("Curtain: screen is black — proceeding with %s", self._curtain.reason)
        try:
            callback()
        except Exception:
            logger.exception("Curtained operation failed")
            # The screen is black and nothing further is coming; a stuck curtain
            # is a black panel with no way back, which is worse than the tearing
            # it was hiding.
            self._curtain.release()

    def _render_frame(self) -> None:
        """Render a single frame."""
        if not self._backend or not self._presentation:
            return

        # Render presentation (slideshow + transition + matte)
        self._presentation.render()

        # Overlay layers on top of the slideshow.  No depth clear: the retained
        # mode canvas composites in paint order, so there is no depth buffer for
        # the slideshow to write into and occlude the overlay with.
        if self._overlay:
            # Video state so overlay message timers can pause during playback.
            # The frontend no longer plays video (playback is being re-inserted
            # later), so this is always False; the overlay contract is kept so
            # nothing has to change when playback returns.
            video_playing = False
            # Tell the boot layer whether the frontend has actually
            # loaded its queue — not just whether the backend wrote
            # playlist.json to disk.  This prevents the boot screen
            # from fading to a black screen when queue loading is
            # deferred to a background thread.
            #
            # Readiness also requires a frame to have been PAINTED.  The boot
            # layer fades out on a timer, so signalling ready while the first item
            # was still decoding would run the fade over empty frames and end on a
            # black screen.  The presenter owns that judgement rather than the
            # renderer reaching into its internals.
            #
            # It also requires the first item's AMBIENT BACKDROP to be loaded when
            # the look is ``blur``: that backdrop is built in a throttled
            # subprocess, and fading out before it lands would show a flat band
            # that repaints a moment later — the flicker the boot screen exists to
            # hide.
            slideshow_ready = (
                self._presentation.queue_loaded
                and len(self._presentation.queue) > 0
                and self._presentation.has_visible_frame
                and self._presentation.ambient_ready
            )
            queue_size = len(self._presentation.queue) if self._presentation else 0
            self._overlay.update(
                {
                    "video_playing": video_playing,
                    "slideshow_ready": slideshow_ready,
                    "queue_size": queue_size,
                }
            )
            self._overlay.draw(self._backend)

        # ── Boot → slideshow transition ───────────────────────────────
        # When the boot layer finishes fading, reset the first slide's
        # display timer so it gets its full configured duration, and release the
        # presenter to prepare the FOLLOWING item's ambient backdrop.  Until the
        # boot screen has gone, only the item being shown may have its backdrop
        # built: the boot screen is waiting on that one, and a second throttled
        # job would only delay the fade it is blocking.
        if (
            getattr(self, "_boot_layer", None) is not None
            and self._boot_layer.is_done
            and getattr(self, "_boot_was_active", False)
        ):
            self._boot_was_active = False
            if self._presentation:
                self._presentation.reset_slide_timer()
                self._presentation.mark_presentation_started()
                logger.info("First slide timer reset — boot screen finished")
                # Hand the picture back over.  A curtain raised for a pipeline
                # rebuild is held until here — i.e. until the boot screen has
                # finished fading and the slideshow underneath it is ready — so
                # the release never uncovers a half-built frame.
                #
                # Reached only after ``is_done``, which the boot layer sets at the
                # END of its own fade.  Releasing at ``reactivate`` time instead
                # would drop the curtain over a frozen boot logo.
                if getattr(self, "_curtain", None) is not None and self._curtain.is_held:
                    # The panel geometry may have changed under us (a rotation
                    # swaps width and height), so the curtain is re-sized before
                    # it goes: a stale rectangle would leave an uncovered strip at
                    # exactly the moment the content reappears.
                    self._curtain.retarget(self._backend.width, self._backend.height)
                    self._curtain.release()
                    logger.info("Curtain released — pipeline rebuild complete")

    # -- Hot reload ----------------------------------------------------------

    def _check_config_changed(self) -> None:
        """Check if the config file or playlist has been modified on disk.

        Uses file mtime comparison (works cross-platform, no inotify dependency).
        On Linux with inotify, we could use a more efficient approach.
        """
        now = time.monotonic()
        # Only check every 500ms to avoid disk thrashing
        if now - self._last_config_check < 0.5:
            return
        self._last_config_check = now

        # -- Config hot reload --
        #
        # Compared with ``!=`` rather than ``>``, and in nanoseconds rather than
        # float seconds.  Both matter:
        #
        # * ``>`` against a baseline captured at startup silently drops any change
        #   whose mtime is not strictly greater than that baseline — a clock step,
        #   a restore from backup, or an atomic ``os.replace()`` that lands on the
        #   same timestamp.  A dropped change produced NO log line at all, so a
        #   save that appeared to do nothing was indistinguishable from a save
        #   that never happened.  That is what made "I can't change the fit mode"
        #   look like a wiring bug when every layer was in fact correct.
        # * ``float`` seconds lose precision: two saves inside the same
        #   sub-microsecond window compare equal.  ``st_mtime_ns`` is exact.
        new_mtime_ns = self._get_config_mtime_ns()
        if new_mtime_ns != self._config_mtime_ns:
            if new_mtime_ns == 0:
                logger.debug("Config file unreadable — keeping the loaded configuration")
            else:
                logger.info(
                    "Config file changed — hot reloading (mtime %d -> %d)",
                    self._config_mtime_ns,
                    new_mtime_ns,
                )
                self._reload_config()
            self._config_mtime_ns = new_mtime_ns

        # -- Playlist hot reload (backend may add items from Immich sync) --
        # Poll every 0.5s when the queue is empty (boot phase) so the
        # first items are loaded quickly; throttle to 3s during normal
        # operation to reduce disk I/O.
        queue_empty = self._presentation is not None and not self._presentation._queue
        poll_interval = 0.5 if queue_empty else 3.0
        if now - self._last_playlist_check >= poll_interval:
            self._last_playlist_check = now
            self._check_playlist_changed()

    def _check_playlist_changed(self) -> None:
        """Reload the slideshow queue if the backend has updated the playlist.

        Detects both additions and removals by comparing the backend
        playlist IDs with the frontend's in-memory queue:

        - Items in the backend playlist but NOT in the frontend queue
          are added via ``add_items()`` (preserves current position).
        - Items in the frontend queue but NOT in the backend playlist
          are removed via ``remove_items()`` (e.g. deleted files or
          disabled watch folders).
        - If the playlist is empty, the entire queue is reset.

        Uses ``set_queue()`` for the initial load and ``add_items()`` /
        ``remove_items()`` for incremental updates to avoid restarting
        the slideshow from the beginning on every Immich sync batch.
        """
        try:
            new_mtime = os.path.getmtime(self._playlist_path)
        except OSError:
            return  # Playlist file doesn't exist yet

        if new_mtime <= self._playlist_mtime:
            return  # No change

        self._playlist_mtime = new_mtime
        logger.info("Playlist updated by backend — loading new items")

        try:
            with open(self._playlist_path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            logger.warning("Failed to read playlist file — will retry")
            return

        items: list[MediaItem] = []
        for entry in data:
            try:
                item = MediaItem(
                    id=entry["id"],
                    original_path=Path(entry["original_path"]),
                    cached_path=Path(entry["cached_path"]),
                    media_type=MediaType(entry["media_type"]),
                    width=entry.get("width", 0),
                    height=entry.get("height", 0),
                    duration_seconds=entry.get("duration_seconds", 0.0),
                    thumbnail_path=Path(entry["thumbnail_path"])
                    if entry.get("thumbnail_path")
                    else None,
                    first_frame_path=Path(entry["first_frame_path"])
                    if entry.get("first_frame_path")
                    else None,
                    last_frame_path=Path(entry["last_frame_path"])
                    if entry.get("last_frame_path")
                    else None,
                    source=entry.get("source", "local"),
                    transcode_status=(
                        TranscodeStatus(entry["transcode_status"])
                        if entry.get("transcode_status")
                        else None
                    ),
                )
                items.append(item)
            except (KeyError, ValueError) as e:
                logger.debug("Skipping malformed playlist entry: %s", e)

        if not self._presentation:
            return

        if not items:
            # Playlist is empty — typically after a pipeline reset or
            # cache clear.  Reset the slideshow queue and re-show the
            # boot screen so the user sees the spinner instead of a
            # black screen while the pipeline rebuilds.
            logger.info("Backend playlist is empty — resetting slideshow queue")
            self._presentation.set_queue([])
            # Snap the curtain fully opaque BEFORE the boot screen comes back.
            #
            # The playlist emptying is the first sign that the pipeline is being
            # rebuilt, and it arrives independently of the curtain — so without
            # this the boot logo can appear while the curtain is still ramping
            # and be visible *through* a half-transparent black.  The user sees
            # the boot screen "before the curtain has completely blacked the
            # screen", which is exactly the tearing this is meant to hide.
            #
            # Snapped rather than sped up: there is no correct part-way alpha
            # here.  The boot screen must either be fully hidden or not shown at
            # all, so the curtain goes to black in one step and the OSD is then
            # covered from its very first frame.
            if getattr(self, "_curtain", None) is not None:
                self._curtain.hold_black_now("a pipeline rebuild")
            if getattr(self, "_boot_layer", None) is not None:
                self._boot_layer.reactivate()
                self._boot_was_active = True
                # The boot screen is up again, so it will wait on the first
                # item's ambient backdrop once more — and nothing else may be
                # built until it has gone.
                self._presentation.mark_boot_started()
            return

        if not self._presentation._queue:
            # Queue was empty (e.g. after reset above, or cold start).
            # Populate from scratch.
            self._presentation.set_queue(items)
            logger.info("Initialised slideshow queue with %d items", len(items))
            # If the initial background load found 0 items and this
            # hot-reload is the first time the queue gets populated,
            # notify the backend so the network monitor can unblock.
            self._notify_slideshow_started()
            return

        # ── Incremental diff: add new, update existing, remove stale ──
        backend_items = {item.id: item for item in items}
        frontend_ids = {item.id for item in self._presentation._queue}

        new_ids = set(backend_items.keys()) - frontend_ids
        removed_ids = frontend_ids - set(backend_items.keys())

        # Update metadata for items that exist in both — the backend
        # may have re-processed them (new dimensions, new frame paths
        # after re-transcode, etc.).  Without this, stale width/height/
        # first_frame_path/last_frame_path cause aspect ratio mismatches
        # and black frames during video transitions.
        updated = 0
        for item in self._presentation._queue:
            if item.id in backend_items:
                src = backend_items[item.id]
                if src.width > 0 and src.width != item.width:
                    item.width = src.width
                    updated += 1
                if src.height > 0 and src.height != item.height:
                    item.height = src.height
                    updated += 1
                if (
                    src.first_frame_path is not None
                    and src.first_frame_path != item.first_frame_path
                ):
                    item.first_frame_path = src.first_frame_path
                    updated += 1
                if src.last_frame_path is not None and src.last_frame_path != item.last_frame_path:
                    item.last_frame_path = src.last_frame_path
                    updated += 1
                if src.cached_path != item.cached_path:
                    item.cached_path = src.cached_path
                    updated += 1
        if updated:
            logger.info("Updated metadata for %d existing item(s)", updated)

        if new_ids:
            new_items = [item for item in items if item.id in new_ids]
            added = self._presentation.add_items(new_items)
            if added:
                logger.info(
                    "Added %d new items to slideshow (backend playlist: %d, frontend queue: %d)",
                    added,
                    len(items),
                    len(self._presentation._queue),
                )

        if removed_ids:
            # The frontend reliably restarts whenever the backend does (the
            # cage service rides along with the backend restart), so the old
            # "backend playlist is still building" race this guard protected
            # against is now handled by the restart itself — no stale larger
            # queue survives to be wrongly pruned.  Pruning unconditionally
            # here fixes live file deletions from watch folders leaving
            # stale items in the queue (which rendered as black screens).
            #
            # GUARD COMMENTED OUT FOR TESTING:
            #   if len(items) >= len(self._presentation._queue):
            removed = self._presentation.remove_items(removed_ids)
            if removed:
                logger.info(
                    "Removed %d items from slideshow (backend playlist: %d, frontend queue: %d)",
                    removed,
                    len(items),
                    len(self._presentation._queue),
                )
            # else:
            #     logger.debug(
            #         "Not pruning %d item(s) — backend playlist is still "
            #         "building (%d items vs frontend %d).  Items will be "
            #         "reconciled when the backend finishes processing.",
            #         len(removed_ids),
            #         len(items),
            #         len(self._presentation._queue),
            #     )

        if not new_ids and not removed_ids:
            logger.debug(
                "Playlist mtime changed but no items added or removed (backend: %d, frontend: %d)",
                len(items),
                len(self._presentation._queue),
            )

    def _reload_config(self) -> None:
        """Adopt a freshly written config and make the change visible at once.

        Split out of :meth:`_check_config_changed` so the reload is testable and
        so its two jobs are stated together.

        The re-present at the end is the part that matters to the user.  Saving
        the slideshow card already restarted nothing — ``routes/config.py`` only
        bounces the services for pipeline-affecting sections — so the frame has
        to pick the change up itself.  ``Presenter.reload_config`` clears the
        cached plans when the fit decision or the panel geometry moves, but
        clearing them only means the *next* ``_present_current()`` recomputes:
        without an immediate repaint the change lands whenever the slide clock
        next happens to tick, which for a long slide reads as "the setting did
        nothing".  Re-presenting here makes it instant.
        """
        old_log_level = self._config.system.get("log_level", "NONE")
        self._config = Config.load(self._config_path)
        if self._presentation:
            self._presentation.reload_config(self._config)
            # Repaint the frame already on screen so a fit/geometry change is
            # visible immediately rather than on the next slide.
            self._presentation.represent()
        # Re-apply file log level if it changed (matches backend behaviour)
        new_log_level = self._config.system.get("log_level", "NONE")
        if new_log_level != old_log_level:
            self._apply_file_log_level()

    def _get_config_mtime_ns(self) -> int:
        """Modification time of the config file in nanoseconds, or 0 if absent.

        Nanoseconds rather than float seconds so the change test is exact — the
        slideshow card writes with an atomic ``os.replace()``, and two saves can
        otherwise compare equal.
        """
        try:
            return self._config_path.stat().st_mtime_ns
        except OSError:
            return 0

    def _apply_file_log_level(self) -> None:
        """Apply the persisted log level to this process.

        Delegates to :mod:`metixel.shared.logging_setup` so the frontend cannot
        resolve ``system.log_level`` differently from the backend.  It used to
        have its own copy of the walk, and the two processes diverged on the
        default: one built its handlers at DEBUG and wrote a full log, while the
        other honoured ``NONE``.

        Both loggers and handlers are set.  Setting only the handlers is what made
        "Debug" inert — ``logging`` discards a record at the *logger* before any
        handler is consulted, so a handler level can only remove records, never
        add them.
        """
        level = logging_setup.parse_level(self._config.system.get("log_level", "NONE"))
        effective = logging_setup.apply_level(level)
        logger.info(
            "Frontend log level applied: %s (file=%s, metixel logger=%s)",
            self._config.system.get("log_level", "NONE"),
            logging.getLevelName(level),
            logging.getLevelName(effective),
        )

    # -- IPC -----------------------------------------------------------------

    def _process_ipc(self) -> None:
        """Process any pending IPC control messages."""
        msg = self._ipc_server.poll()
        if msg:
            logger.debug("IPC command: %s", msg.cmd)
            self._handle_control_message(msg)

    def _handle_control_message(self, msg: ControlMessage) -> None:
        """Handle a control message from the backend."""
        if not self._presentation:
            return

        if msg.cmd == "next":
            self._presentation.next_item()
        elif msg.cmd == "prev":
            self._presentation.prev_item()
        elif msg.cmd == "show_item":
            # Catch up first: the playlist is only polled every 3 s, so a
            # photo rotated or added a moment ago may be missing or stale.
            self._check_playlist_changed()
            shown = self._presentation.show_item(
                str(msg.args.get("id", "")), str(msg.args.get("path", ""))
            )
            if not shown:
                _show_feedback(self._overlay, "Show now", "That item can't be shown right now", 3.0)
        elif msg.cmd == "pause":
            self._presentation.pause()
            _show_feedback(self._overlay, "Control", "Slideshow paused", 3.0)
        elif msg.cmd == "resume":
            self._presentation.resume()
            _show_feedback(self._overlay, "Control", "Slideshow resumed", 3.0)
        elif msg.cmd == "toggle_pause":
            if self._presentation._paused:
                self._presentation.resume()
                _show_feedback(self._overlay, "Control", "Slideshow resumed", 3.0)
            else:
                self._presentation.pause()
                _show_feedback(self._overlay, "Control", "Slideshow paused", 3.0)
        elif msg.cmd == "screen_off":
            if self._backend:
                self._backend.display_power(False)
        elif msg.cmd == "screen_on":
            if self._backend:
                self._backend.display_power(True)
        elif msg.cmd == "show_test_pattern":
            layer = getattr(self, "_test_pattern_layer", None)
            if layer is not None and layer.show_pattern(str(msg.args.get("pattern", ""))):
                # Pause the slideshow underneath so a video does not keep
                # decoding behind a field the user is inspecting.  Remember
                # that *we* paused it, so clearing the pattern resumes only
                # a slideshow that was playing when the pattern was shown.
                if not self._test_pattern_paused_slideshow and not self._presentation.paused:
                    self._presentation.pause()
                    self._test_pattern_paused_slideshow = True
            else:
                logger.warning("Test pattern request ignored: %r", msg.args.get("pattern"))
        elif msg.cmd == "clear_test_pattern":
            layer = getattr(self, "_test_pattern_layer", None)
            if layer is not None and layer.clear() and self._test_pattern_paused_slideshow:
                self._test_pattern_paused_slideshow = False
                self._presentation.resume()
        elif msg.cmd == "switch_album":
            album_id = msg.args.get("album_id", "")
            self._presentation.switch_album(album_id)
        elif msg.cmd == "show_message":
            if self._overlay:
                msgs = self._overlay.get_layer("messages")
                if msgs is not None:
                    msgs.show(
                        title=msg.args.get("title", ""),
                        body=msg.args.get("body", ""),
                        severity=msg.args.get("severity", "info"),
                        duration=float(msg.args.get("duration", 5.0)),
                    )
        elif msg.cmd == "dismiss_message":
            if self._overlay:
                msgs = self._overlay.get_layer("messages")
                if msgs is not None:
                    msgs.dismiss(msg.args.get("message_id", ""))
        elif msg.cmd == "dismiss_all_messages":
            if self._overlay:
                msgs = self._overlay.get_layer("messages")
                if msgs is not None:
                    msgs.dismiss_all()
        elif msg.cmd == "curtain":
            # The backend asks for this before it restarts the services, so the
            # tearing of a teardown/rebuild is covered.  The frontend does not
            # perform the restart — it just goes black and holds, because it is
            # about to be killed and cannot report back.  Held indefinitely on
            # purpose: releasing would uncover the garbage the curtain is hiding,
            # and nothing is going to ask for a release, since the process that
            # would ask is the one being replaced.
            self.request_curtain(msg.args.get("reason", "a service restart"))
        else:
            logger.warning("Unknown IPC command: %s", msg.cmd)

    def _show_persistent_messages(self) -> None:
        """Show config-defined persistent messages on the overlay.

        Persistent messages have ``duration=0`` (never auto-dismiss).
        They stay on screen until cleared via the dismiss API or the
        web dashboard.
        """
        messages_cfg = self._config.messages
        if not messages_cfg.get("enabled", True):
            return
        persistent = messages_cfg.get("persistent", [])
        if not persistent:
            return
        msgs = self._overlay.get_layer("messages") if self._overlay else None
        if msgs is None:
            return
        for entry in persistent:
            msgs.show(
                title=entry.get("title", ""),
                body=entry.get("body", ""),
                severity=entry.get("severity", "info"),
                duration=0,  # persistent — never auto-dismiss
                icon=entry.get("icon", ""),
            )
        logger.info("Showed %d persistent message(s) on boot", len(persistent))

    # -- Shutdown ------------------------------------------------------------

    def _shutdown(self) -> None:
        """Clean up all resources."""
        self._running = False
        logger.info(
            "=" * 70 + "\n  METIXEL FRONTEND STOPPING  |  pid=%d  |  %s\n" + "=" * 70,
            os.getpid(),
            time.strftime("%Y-%m-%d %H:%M:%S"),
        )

        # Remove the heartbeat so a cleanly stopped frontend is reported as
        # "missing" immediately, rather than looking stale for 30 seconds.
        # Best-effort: the file is tmpfs telemetry, never worth failing over.
        self._stop_heartbeat()
        with contextlib.suppress(OSError):
            self._heartbeat_path.unlink()

        if self._ipc_server:
            self._ipc_server.stop()

        # ── Hold black as our last painted frame ─────────────────────────
        # A restart destroys this window and the compositor owns the screen from
        # here on, so nothing below can animate a fade — the loop that would drive
        # it has already exited.  What CAN be done is to leave black as the final
        # contents of the surface, so whatever the compositor shows during the
        # gap is black rather than a half-torn frame or the previous slide.
        #
        # Deliberately not a fade: at this point the transition would be an
        # animation over a surface that is about to stop being presented, so it
        # would be cut off part-way and read as a glitch of its own.
        #
        # Best-effort throughout — this is teardown, and blacking the screen must
        # never be the thing that prevents a clean exit.
        with contextlib.suppress(Exception):
            if self._overlay is not None and self._backend is not None:
                self._curtain.hold_black_now("shutdown")
                # The slideshow is deliberately not repainted: only the curtain
                # matters, and re-rendering the presenter would draw content back
                # over it.
                self._overlay.draw(self._backend)
                with contextlib.suppress(Exception):
                    self._backend.swap_buffers()

        if self._backend:
            # Ask the loop to finish before tearing the surface down.  For Qt
            # that means leaving exec(); calling destroy() underneath a running
            # event loop would leave the loop pumping a deleted window.
            with contextlib.suppress(Exception):
                self._backend.quit()
            self._backend.destroy()
            self._backend = None

        # Reap orphaned ffmpeg/ffprobe before exiting.  The frontend does not run
        # them itself (frames and thumbnails are the backend's job), but a
        # frontend-only restart — an OTA that just bounces cage, or a manual
        # `systemctl restart metixel-cage` — would otherwise let the backend's
        # in-flight workers keep grinding through the new process's first slides,
        # and a transcode is minutes long.  Doing it here covers the restart that
        # does NOT stop the backend, which is the case the backend's own teardown
        # cannot reach.  Best-effort: a failure to reap must never block exit.
        with contextlib.suppress(Exception):
            reaped = reap_media_workers()
            if reaped:
                logger.info("Reaped %d orphaned media worker(s) during shutdown", reaped)

        logger.info("Frontend shutdown complete")


def build_renderer(
    config_path: Path,
    backend: DisplayBackend | None = None,
) -> FrontendRenderer:
    """Composition root for the frontend process.

    Constructs :class:`FrontendRenderer` with the display backend selected
    by :func:`metixel.display.detect_backend` (or an injected backend for
    tests and alternate deployments).
    """
    return FrontendRenderer(config_path=config_path, backend=backend)
