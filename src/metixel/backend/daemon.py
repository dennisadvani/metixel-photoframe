# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Backend Daemon — orchestrates sync engines, web server, MQTT, and input handlers.

This is the main entry point for the backend process. It starts all background
services and runs the Flask web server as the foreground thread.
"""

from __future__ import annotations

import contextlib
import logging
import os
import signal
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from metixel.backend.dependencies import ensure_runtime_dependencies
from metixel.backend.frontend_liveness import FrontendLiveness
from metixel.backend.state import StateManager
from metixel.shared.config import DEFAULT_CONFIG, parse_schedule_time
from metixel.shared.ipc import IPCClient
from metixel.shared.media_workers import reap_media_workers
from metixel.shared.paths import frontend_heartbeat_path, live_dir
from metixel.shared.paths import run_dir as default_run_dir
from metixel.shared.ports import Ports

if TYPE_CHECKING:
    from metixel.backend.mqtt_client import MQTTClient
    from metixel.backend.network_controller import NetworkController, NetworkState
    from metixel.backend.update_manager import UpdateManager

logger = logging.getLogger(__name__)

#: Total budget for waiting on background threads at shutdown.  Short on
#: purpose: they are daemon threads, so anything still alive when this expires
#: is abandoned and cannot delay interpreter exit.  The wait exists only to let
#: a loop that is mid-iteration finish cleanly.
_JOIN_TIMEOUT_S = 2.0


class BackendDaemon:
    """Main backend daemon that coordinates all background services.

    Services managed:
    - Web server (Flask) — foreground thread
    - Sync engine (Immich + folder watcher) — background threads
    - OptimisationQueue — background thread (image/video processing)
    - MQTT client — background thread
    - Input handlers (CEC, IR) — background threads
    """

    def __init__(
        self,
        config_path: Path,
        ports: Ports | None = None,
        run_dir: Path | None = None,
    ) -> None:
        self._config_path = config_path.resolve()
        self._ports = ports if ports is not None else Ports()
        # Honour METIXEL_RUN_DIR (same env var the frontend uses) so desktop
        # runs and tests can use a writable run directory; /run/metixel is the
        # systemd default on the Pi.
        self._state = StateManager(
            self._config_path,
            run_dir=run_dir or default_run_dir(),
        )
        self._ipc = IPCClient()
        self._running = False
        # Set once shutdown() has run so a second SIGTERM/SIGINT (or an
        # explicit call after the signal) is a no-op.
        self._shutdown_done = threading.Event()
        # Interruptible "please stop" signal for the polling loops.
        #
        # A loop that polls ``self._running`` with a plain ``time.sleep(30)``
        # cannot wake when shutdown is requested — it sleeps out the remainder
        # (up to 30 s) before noticing.  Because each such thread is joined
        # with a 5 s cap, a few sleeping threads turned every
        # ``systemctl restart`` into a 10-20 s outage.  Waiting on this event
        # instead makes the sleep return the instant :meth:`shutdown` runs.
        self._stop_event = threading.Event()
        self._config = self._state.config
        self._threads: list[threading.Thread] = []
        self._update_mgr: UpdateManager | None = None
        # Set by the web API when the frontend signals that the
        # slideshow has started — used to defer network checks.
        self._slideshow_started = threading.Event()
        # Frontend liveness for /api/health (see backend/frontend_liveness.py).
        # Built here so the tracker's identity-stability state survives across
        # health polls; the route only ever reads its snapshots.
        self.frontend_liveness = FrontendLiveness(frontend_heartbeat_path())
        # Display power state — read by Web UI / MQTT.  Initialised from the
        # schedule so HA gets the correct state on boot (MQTT starts before
        # the scheduler thread).  Falls back to True when schedule disabled.
        # Guarded: a malformed saved schedule must never prevent startup
        # (a crash here would crash-loop the service on every boot).
        try:
            self._display_on: bool = self._display_should_be_on()
        except Exception:
            logger.warning(
                "Could not evaluate the display schedule at startup — assuming display ON",
                exc_info=True,
            )
            self._display_on = True
        # The MQTT client (set in _start_mqtt_client) — used by
        # set_display_power() to push screen-state changes to HA immediately.
        self._mqtt_client: MQTTClient | None = None
        # DDC/CI monitor control — wired early so the web API can use it.
        self._ddc_service = self._build_ddc_service()

    # -- Service lifecycle ---------------------------------------------------

    def run(self) -> None:
        """Start all backend services. Blocks on the web server."""
        self._running = True
        logger.info(
            "\n" + "=" * 70 + "\n  METIXEL BACKEND STARTING  |  pid=%d  |  %s\n" + "=" * 70,
            os.getpid(),
            time.strftime("%Y-%m-%d %H:%M:%S"),
        )

        self._ensure_runtime_dependencies()
        self._ensure_first_run_wifi_radio()

        self._start_optimisation_queue()
        self._start_sync_engine()
        self._start_mqtt_client()
        self._start_input_handlers()
        self._start_network_monitor()
        self._start_update_manager()
        self._start_display_scheduler()
        self._install_signal_handlers()
        self._start_web_server()

        logger.info(
            "\n" + "=" * 70 + "\n  METIXEL BACKEND STOPPING  |  pid=%d  |  %s\n" + "=" * 70,
            os.getpid(),
            time.strftime("%Y-%m-%d %H:%M:%S"),
        )
        self._running = False
        self._ipc.close()
        self._join_threads()

    def shutdown(self) -> None:
        """Gracefully stop all services.  Safe to call more than once."""
        if self._shutdown_done.is_set():
            return
        self._shutdown_done.set()
        self._running = False
        # Wake every loop that is waiting on a stop signal FIRST, so they can
        # unwind while the rest of this teardown runs.  Without this the
        # threads only notice once their fixed sleep expires (the display
        # scheduler sleeps in 30 s chunks), which is what made a restart cost
        # 10-20 s of downtime.
        self._stop_event.set()
        # Ask the long-running workers to stop (best effort — they are daemon
        # threads, so a stuck one cannot block exit).
        for attr in ("_opt_queue", "_folder_watcher", "_keyboard_handler"):
            svc = getattr(self, attr, None)
            if svc is not None:
                with contextlib.suppress(Exception):
                    svc.stop()
        if self._update_mgr is not None:
            with contextlib.suppress(Exception):
                self._update_mgr.shutdown()
        # Persist any pending journal writes so the next boot resumes from
        # where we left off (no re-probe of unchanged, already-processed files).
        with contextlib.suppress(Exception):
            self._state.flush_journal()
        # Reap any ffmpeg/ffprobe still running.  Their `Popen` handles live in
        # the processing code, not here, and a transcode runs for minutes — so
        # without this the worker outlives the process and competes with the
        # replacement for the SD card while systemd reports the service as
        # restarted.  Best-effort by design: this is teardown, and a failure to
        # reap must never be what stops the shutdown.
        with contextlib.suppress(Exception):
            reaped = reap_media_workers()
            if reaped:
                logger.info("Reaped %d orphaned media worker(s) during shutdown", reaped)

    def _sleep(self, seconds: float) -> bool:
        """Sleep up to *seconds*, waking early when shutdown is requested.

        Returns ``False`` when the daemon is stopping, so polling loops can
        ``return`` immediately rather than running another iteration.

        This is the interruptible replacement for a bare ``time.sleep(N)`` in
        any loop that polls ``self._running``.  Use it for every wait in a
        long-running loop: a plain sleep holds the thread (and therefore the
        process teardown) until it expires, which is exactly the shutdown
        stall this method exists to prevent.
        """
        if self._stop_event.wait(timeout=seconds):
            return False
        return self._running

    def _join_threads(self) -> None:
        """Wait briefly for background threads to finish.

        Joins **concurrently**, not one at a time.  The previous sequential
        loop paid the per-thread timeout in full for every thread that did not
        wake promptly, so three stalled threads cost 3 × 5 s = 15 s of dead
        time on every restart.  Joining them against a single shared deadline
        bounds the total wait to `_JOIN_TIMEOUT_S` regardless of how many
        threads are still winding down.

        They are daemon threads, so anything still running after the deadline
        is abandoned rather than blocking interpreter exit.
        """
        deadline = time.monotonic() + _JOIN_TIMEOUT_S
        for t in self._threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if t.is_alive():
                t.join(timeout=remaining)

    def _install_signal_handlers(self) -> None:
        """Route SIGTERM/SIGINT through :meth:`shutdown`.

        systemd stops the service with SIGTERM; without a handler Python
        dies immediately and the journal flush, UpdateManager shutdown, IPC
        close and thread join in :meth:`run` never happen.  The handler runs
        ``shutdown()`` and then raises ``KeyboardInterrupt``, which
        werkzeug's ``serve_forever()`` swallows — so ``app.run()`` returns
        normally and :meth:`run` completes its usual teardown.

        Signal handlers can only be installed from the main thread; when
        ``run()`` is driven from elsewhere (tests, embedding) this is a
        logged no-op.
        """

        def _handle(signum: int, _frame: object) -> None:
            try:
                name = signal.Signals(signum).name
            except ValueError:
                name = str(signum)
            logger.info("Received %s — shutting down backend", name)
            self.shutdown()
            raise KeyboardInterrupt

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, _handle)
            except (ValueError, OSError):
                logger.debug("Cannot install handler for %s (not the main thread)", sig)

    def _ensure_runtime_dependencies(self) -> None:
        """Install any missing runtime Python dependencies on startup.

        A no-op on normal boots (everything is already installed). After an
        OTA from an older release this installs newly-required deps (e.g.
        pillow-heif) so a single upgrade resolves them — see
        ``metixel.backend.dependencies``. Failures are logged, never raised.
        """
        try:
            ensure_runtime_dependencies(live_dir())
        except Exception:  # noqa: BLE001 — dependency self-heal must never
            # block startup or crash the daemon.
            logger.exception("Runtime dependency self-heal failed (continuing)")

    # -- Service starters ----------------------------------------------------

    def _start_optimisation_queue(self) -> None:
        """Start the media optimisation queue in a background thread.

        Runs between the folder watcher (which feeds it metadata stubs)
        and the slideshow playlist (which consumes optimised items).
        Must be started BEFORE the folder watcher so the queue is
        available to receive items.
        """
        from metixel.backend.processing.optimisation_queue import OptimisationQueue

        self._opt_queue = OptimisationQueue(self._state)
        t = threading.Thread(
            target=self._opt_queue.run,
            name="optimisation-queue",
            daemon=True,
        )
        t.start()
        self._threads.append(t)
        logger.info("Optimisation queue started")

    def _start_sync_engine(self) -> None:
        """Start the media sync engine in a background thread.

        Handles both Immich API sync and local folder watching.
        The folder watcher is connected to the OptimisationQueue so
        discovered items flow through the complete pipeline.
        """
        config = self._state.config

        # Always start the Immich syncer thread — it performs the one-time
        # legacy layout migration at startup, and the ``enabled`` flag is
        # re-read every cycle (hot-reload), so enabling Immich sync from
        # the web UI takes effect without a backend restart.
        logger.info("Starting Immich sync engine")
        from metixel.backend.sync.immich import ImmichSyncer

        syncer = ImmichSyncer(
            self._state,
            http=self._ports.http,
            pipeline=getattr(self, "_opt_queue", None),
        )
        t = threading.Thread(target=syncer.run, name="immich-syncer", daemon=True)
        t.start()
        self._threads.append(t)

        # Google Photos mirrors one public shared album.  Started
        # unconditionally for the same reason as above: ``enabled`` is re-read
        # every cycle, so turning sync on in the web UI needs no restart.
        logger.info("Starting Google Photos sync engine")
        from metixel.backend.sync.google_photos import GooglePhotosSyncer

        gphotos_syncer = GooglePhotosSyncer(
            self._state,
            http=self._ports.http,
            pipeline=getattr(self, "_opt_queue", None),
        )
        # The web routes drive this same instance (Sync Now, Cancel, picking),
        # so its overlap guard and cancel flag cover manual and scheduled runs.
        self.google_photos_syncer = gphotos_syncer
        gt = threading.Thread(target=gphotos_syncer.run, name="google-photos-syncer", daemon=True)
        gt.start()
        self._threads.append(gt)

        if config.sync.get("local", {}).get("enabled", True):
            logger.info("Local folder sync enabled — starting folder watcher")
            from metixel.backend.sync.folder_watcher import FolderWatcher

            watcher = FolderWatcher(
                self._state,
                opt_queue=getattr(self, "_opt_queue", None),
            )
            self._folder_watcher = watcher
            t = threading.Thread(target=watcher.run, name="folder-watcher", daemon=True)
            t.start()
            self._threads.append(t)

    def _start_mqtt_client(self) -> None:
        """Start the MQTT client for Home Assistant integration."""
        config = self._state.config

        if config.mqtt.get("enabled", False):
            logger.info("MQTT enabled — starting client")
            from metixel.backend.mqtt_client import MQTTClient

            # Pass the daemon so the MQTT client can expose the real
            # screen-power state to Home Assistant.
            client = MQTTClient(self._state, self._ipc, mqtt=self._ports.mqtt, daemon=self)
            # Keep a reference so the web UI can report broker status.
            self._mqtt_client = client
            t = threading.Thread(target=client.run, name="mqtt-client", daemon=True)
            t.start()
            self._threads.append(t)

    def set_display_power(self, on: bool, source: str = "", quiet: bool = False) -> None:
        """Set the display-power state and notify every consumer.

        Single choke-point for ALL display-power changes (Web UI button,
        display scheduler, keyboard/CEC/IR remotes, MQTT commands).  It
        updates the daemon's flag, sends the ``screen_on``/``screen_off``
        IPC command to the frontend, and publishes the new state to MQTT
        immediately so Home Assistant's switch reflects reality regardless
        of which input changed it (no waiting for the 30s periodic publish).

        ``quiet=True`` (used by the scheduler's retry re-assert) still
        re-sends the IPC so a lost fire-and-forget message self-heals, but
        skips the MQTT publish and INFO log when the state is unchanged.
        """
        changed = self._display_on != bool(on)
        self._display_on = bool(on)
        from metixel.shared.ipc import ControlMessage

        self._ipc.send(ControlMessage(cmd="screen_on" if on else "screen_off"))
        if not (quiet and not changed):
            if self._mqtt_client is not None:
                self._mqtt_client.publish_screen_now()
            if source:
                logger.info("Display power set to %s (%s)", "ON" if on else "OFF", source)

    def _build_ddc_service(self):
        """Construct the DDC/CI service (port injection or real ddcutil adapter)."""
        from metixel.backend.display_control.ddc_service import DdcService
        from metixel.shared.adapters import DdcutilAdapter

        if self._ports.ddc is not None:
            controller = self._ports.ddc
        else:
            ddc_cfg = self._state.config.ddc
            try:
                timeout = float(ddc_cfg.get("timeout_seconds", 15.0) or 15.0)
            except (TypeError, ValueError):
                timeout = 15.0
            # ddcutil's cache location is owned by the systemd unit, not the
            # code: metixel-backend.service sets XDG_CACHE_HOME (required
            # because ProtectHome=yes makes /home read-only).  Reading it from
            # the environment keeps the unit the single source of truth, so the
            # shipped unit and the running service cannot drift apart.
            #
            # When the env var is both unset AND empty, pass cache_dir=None so
            # ddcutil keeps its own default ($HOME/.cache) — the right
            # behaviour for desktop/dev runs where ProtectHome does not apply.
            cache_env = os.environ.get("XDG_CACHE_HOME")
            controller = DdcutilAdapter(
                timeout=timeout,
                cache_dir=cache_env or None,
            )
        return DdcService(
            controller=controller,
            get_config=lambda: self._state.config.ddc,
        )

    def _start_input_handlers(self) -> None:
        """Start CEC and IR input handlers."""
        config = self._state.config

        if config.input.get("cec_enabled", True):
            from metixel.backend.input_handlers.cec import CECHandler

            cec = CECHandler(
                self._state,
                self._ipc,
                cec=self._ports.cec,
                display_power=self.set_display_power,
                display_is_on=lambda: self._display_on,
            )
            t = threading.Thread(target=cec.run, name="cec-handler", daemon=True)
            t.start()
            self._threads.append(t)

        if config.input.get("ir_enabled", False):
            from metixel.backend.input_handlers.ir import IRHandler

            ir = IRHandler(
                self._state,
                self._ipc,
                ir=self._ports.ir,
                display_power=self.set_display_power,
            )
            t = threading.Thread(target=ir.run, name="ir-handler", daemon=True)
            t.start()
            self._threads.append(t)

        if config.input.get("keyboard_enabled", True):
            from metixel.backend.input_handlers.keyboard import KeyboardHandler

            self._keyboard_handler = KeyboardHandler(
                config=config.input,
                ipc=self._ipc,
                display_power=self.set_display_power,
            )
            t = threading.Thread(
                target=self._keyboard_handler.run,
                name="kbd-handler",
                daemon=True,
            )
            t.start()
            self._threads.append(t)
            logger.info("Keyboard input handler started")

    def _ensure_first_run_wifi_radio(self) -> None:
        """Enable the WiFi radio once, on a device's very first boot.

        WHY THIS EXISTS
        --------------
        A Raspberry Pi Imager image (or a pi-gen build) can arrive with WiFi
        disabled at the OS level, which leaves an rfkill SOFT block on the wlan
        phy and makes NetworkManager report wlan0 as "unmanaged".  The device
        then boots with no network and — worse — the AP fallback cannot start
        either, because hostapd needs a live radio.  The user is left with a
        frame they cannot configure over the network at all.

        WHY IT RUNS ONCE, AND ONLY ONCE
        -------------------------------
        `network.wifi_radio_first_run_done` is the latch.  This deliberately
        runs exactly one time per device, so a user who turns WiFi off in the
        web UI is never overridden — not on the next boot, and not by an OTA.
        NetworkManager persists their `radio wifi off` choice itself, and once
        the latch is set nothing here touches the radio again.

        (This replaced a block in `scripts/reconcile.sh` that asserted the radio
        ON on every update.  Convergent state and user-owned state are
        contradictory; the radio is user-owned.)

        WHY IT IS SYNCHRONOUS AND BEFORE THE NETWORK MONITOR
        ---------------------------------------------------
        It must complete before `_start_network_monitor()`, because the network
        controller's first `tick()` may try to start the AP — which fails
        without a live radio, and on a network-less device the web-UI toggle is
        unreachable, so nothing could recover it.  It is a couple of subprocess
        calls on the first boot and a single dict lookup afterwards.

        Never raises: a failure is logged and retried on the next boot (the
        latch is only set once the radio is confirmed on).
        """
        try:
            if self._state.config.network.get("wifi_radio_first_run_done", False):
                return

            from metixel.backend.network_manager import (
                is_wifi_hardware_present,
                is_wifi_radio_enabled,
                set_wifi_radio,
            )

            # No wlan0 (Pi 2, Ethernet-only, desktop dev): nothing to enable.
            # The latch is deliberately NOT set here, so a device that later
            # gains a WiFi interface is still covered.
            if not is_wifi_hardware_present():
                logger.debug("No WiFi hardware — skipping first-run radio enable")
                return

            if not is_wifi_radio_enabled():
                logger.info("First run: WiFi radio is off — enabling it")
                if not set_wifi_radio(True):
                    # Do NOT set the latch: a transient nmcli failure should be
                    # retried on the next boot rather than silently swallowed.
                    logger.warning("First-run WiFi enable failed — will retry on next boot")
                    return
            else:
                logger.debug("First run: WiFi radio already enabled")

            # Exactly one write, ever, per device.  Recorded even when the radio
            # was already on, because either way the first-run decision has now
            # been made and the user owns the radio from here on.
            self._state.update_config("network", {"wifi_radio_first_run_done": True})
            logger.info("First-run WiFi radio check complete — radio now user-owned")
        except Exception:
            logger.warning("First-run WiFi radio check failed", exc_info=True)

    def _start_network_monitor(self) -> None:
        """Start the network monitor thread.

        Waits for the configured timeout after startup.  If no network
        connection is established by then, activates the AP fallback
        (captive portal) so the user can configure Wi-Fi.

        Once a connection is established, auto-deactivates the AP and
        dismisses the ``welcome_wifi`` persistent message (if present).
        """
        config = self._state.config
        network_cfg = config.network

        if not network_cfg.get("ap_fallback_enabled", True):
            logger.info("AP fallback disabled — skipping network monitor")
            return

        t = threading.Thread(
            target=self._network_monitor_loop,
            name="network-monitor",
            daemon=True,
        )
        t.start()
        self._threads.append(t)
        logger.info(
            "Network monitor started (timeout=%ds)", network_cfg.get("ap_timeout_seconds", 60)
        )

    def _network_monitor_loop(self) -> None:
        """Background loop: monitor connectivity and manage AP fallback.

        Delegates all state decisions to :class:`NetworkController` so
        the monitor thread and Flask request threads share a single
        source of truth for PIN/AP state.  The controller returns a
        list of *pending actions* — state transitions that happened
        (possibly on another thread) — and this loop drains them.
        """
        from metixel.backend.network_controller import (
            NetworkController,
            NetworkState,
        )

        config = self._state.config
        controller = NetworkController(config.network)
        self._network_controller = controller  # Expose for web routes

        timeout = config.network.get("ap_timeout_seconds", 60)

        # ── Wait for slideshow start signal ────────────────────────
        logger.info("Network monitor waiting for slideshow start signal")
        self._slideshow_started.wait(timeout=300.0)
        if not self._running:
            return
        logger.info(
            "Slideshow started — network monitor beginning countdown (%ds)",
            timeout,
        )

        # Give the boot screen time to finish its fade-out animation
        # before showing any messages (welcome, PIN, etc.).  The fade
        # takes ~0.8s; 10s also leaves headroom for a slow first render
        # on a Pi 2/3 so the message is not drawn under the boot layer.
        if not self._sleep(10.0):
            return

        # ── Initial boot: only wait if NOT already connected ──────
        # If Ethernet or saved WiFi is already up, show the welcome
        # message immediately.  Only delay when there's no network
        # (giving NetworkManager time to auto-connect saved WiFi).
        state, pin, actions = controller.tick()
        if state != NetworkState.CLIENT_CONNECTED:
            logger.info(
                "No network at boot — waiting %ds for auto-connect",
                timeout,
            )
            waited = 0
            while self._running and waited < timeout:
                if not self._sleep(5):
                    return
                waited += 5
                # Stop early if WiFi connects during the wait
                state, pin, actions = controller.tick()
                if state == NetworkState.CLIENT_CONNECTED:
                    logger.info("Network connected during countdown")
                    break

            if not self._running:
                return

        # Re-evaluate state after any wait
        state, pin, actions = controller.tick()

        if state == NetworkState.CLIENT_CONNECTED:
            logger.info("Network connected — AP fallback not needed")
            self._show_first_run_welcome()
        elif state == NetworkState.AP_ACTIVE and pin:
            logger.warning(
                "No network after %ds — activating PIN-gated AP fallback (PIN: %s)",
                timeout,
                pin,
            )
            self._show_pin_on_screen(pin)
            controller.mark_pin_displayed()

        # ── Drain initial actions (usually empty, but safe) ────────
        self._drain_actions(controller, actions)

        # ── Main monitoring loop ───────────────────────────────────
        while self._running:
            if not self._sleep(5):
                return

            state, pin, actions = controller.tick()
            self._drain_actions(controller, actions)

            # Safety net: dismiss PIN if we're connected but the
            # overlay is still showing (covers IPC delivery failures).
            if state == NetworkState.CLIENT_CONNECTED and controller.pin_displayed:
                self._dismiss_pin_message()
                controller.mark_pin_dismissed()

    # -- Action drainer ----------------------------------------------------

    def _drain_actions(
        self,
        controller: NetworkController,
        actions: list[NetworkState],
    ) -> None:
        """Execute side effects for each pending state transition."""
        from metixel.backend.network_controller import NetworkState

        for action in actions:
            if action == NetworkState.CLIENT_CONNECTED:
                logger.info("Network connected — deactivating AP fallback")
                self._dismiss_pin_message()
                controller.mark_pin_dismissed()
                self._show_connected_message()
                self._show_first_run_welcome()

            elif action == NetworkState.AP_ACTIVE:
                pin = controller.pin
                logger.warning("Activating AP fallback (PIN: %s)", pin)
                if pin:
                    self._show_pin_on_screen(pin)
                    controller.mark_pin_displayed()

            elif action == NetworkState.AP_EXHAUSTED:
                logger.info("AP exhausted — will not reactivate until reboot")
                self._dismiss_pin_message()
                controller.mark_pin_dismissed()
                try:
                    from metixel.shared.ipc import ControlMessage

                    self._ipc.send(
                        ControlMessage(
                            cmd="show_message",
                            args={
                                "title": "WiFi Offline",
                                "body": (
                                    "Could not reconnect. The WiFi setup portal "
                                    "will not appear again until the frame is "
                                    "rebooted."
                                ),
                                "severity": "warning",
                                "duration": 120,
                            },
                        )
                    )
                except Exception:
                    pass

            elif action == NetworkState.CLIENT_DISCONNECTED:
                logger.info("Network lost — grace period active")
                # No UI action — just waiting.  The boot layer or an
                # existing message can stay on screen.

    # -- On-screen helpers ------------------------------------------------

    def _show_pin_on_screen(self, pin: str) -> None:
        """Display the AP security PIN as a persistent message on the frame.

        Dismisses any existing messages first so the PIN doesn't stack
        on top of the welcome message or other persistent overlays.
        """
        try:
            from metixel.backend.network_manager import AP_IP
            from metixel.shared.ipc import ControlMessage

            # The SSID is shown as a PATTERN, not the derived name.
            #
            # ap_ssid() derives the name from the live wlan0 MAC, but hostapd
            # broadcasts whatever its own hostapd.conf contains — and that file
            # (0600 root:root) cannot be read by the backend to check.  An SD
            # card moved between boards therefore keeps the previous board's
            # name until reconcile.sh next runs, so printing a derived exact
            # string here can tell the user to join a network that does not
            # exist.  Naming the pattern is always true, and the device is
            # sitting in the room with them, so they can simply join the
            # "Metixel-Setup-…" network they can see.
            self._ipc.send(ControlMessage(cmd="dismiss_all_messages"))
            time.sleep(0.3)  # Brief pause so frontend processes dismiss
            self._ipc.send(
                ControlMessage(
                    cmd="show_message",
                    args={
                        "title": "Welcome to Metixel!",
                        "body": (
                            f"No network connection detected. "
                            f"To configure one, connect to the "
                            f"'Metixel-Setup-xxxxxx' WiFi, "
                            f"open http://{AP_IP} or http://metixel.local "
                            f"and use PIN {pin} to login."
                        ),
                        "severity": "info",
                        "duration": 0,  # persistent
                    },
                )
            )
            logger.info("PIN message sent to frontend (SSID pattern)")
        except Exception:
            logger.warning("Failed to send PIN message to frontend", exc_info=True)

    def _dismiss_pin_message(self) -> None:
        """Dismiss the PIN message from the frame display."""
        try:
            from metixel.shared.ipc import ControlMessage

            self._ipc.send(ControlMessage(cmd="dismiss_all_messages"))
        except Exception:
            logger.debug("Could not dismiss PIN message", exc_info=True)

    def _show_connected_message(self) -> None:
        """Show a post-connection confirmation on the frame display."""
        try:
            # Respect the suppress-popups config setting
            config = self._state.config
            if not config.messages.get("enabled", True):
                return

            from metixel.backend.network_manager import get_connection_status

            status = get_connection_status()
            ip = status.get("ip", "")
            if not ip or ip.startswith("192.168.42."):
                logger.debug("No real IP — skipping connected message")
                return
            iface_type = status.get("interface_type", "")
            label = "WiFi" if iface_type == "wifi" else "Ethernet"

            from metixel.shared.ipc import ControlMessage

            self._ipc.send(
                ControlMessage(
                    cmd="show_message",
                    args={
                        "title": f"Connected via {label}",
                        "body": (
                            f"{label} connected. Access Metixel at "
                            f"http://metixel.local or http://{ip}"
                        ),
                        "severity": "success",
                        "duration": 60,  # auto-dismiss after 60s
                    },
                )
            )
            logger.info("Connected message sent to frontend")
        except Exception:
            logger.warning("Failed to show connected message", exc_info=True)

    def _show_first_run_welcome(self) -> None:
        """Show a first-run welcome overlay on the frame display.

        Only triggers when ``system.first_run`` is ``True`` in config.
        After showing the message, sets the flag to ``False`` so the
        welcome is never shown again.

        If the frontend is not yet running (IPC send fails), the flag
        is NOT cleared — the web dashboard will still show its welcome
        banner on first access.
        """
        try:
            config = self._state.config
            if not config.system.get("first_run", False):
                return

            from metixel.backend.network_manager import get_connection_status

            status = get_connection_status()
            ip = status.get("ip", "")

            # Don't show welcome messages if there's no real IP —
            # is_connected() can return false positives under CPU load
            # when nmcli times out.
            if not ip or ip.startswith("192.168.42."):
                logger.debug("No real IP — skipping first-run welcome")
                return

            from metixel.shared.ipc import ControlMessage

            # Show three welcome messages sequentially on the frame display.
            # Each auto-dismisses after 2 minutes.
            messages = [
                {
                    "title": "Welcome to Metixel",
                    "body": (
                        f"Manage your photo frame via the Web UI at http://metixel.local or "
                        f"http://{ip}. Login to change passwords, configure slideshows, and "
                        "manage your media library. The web interface is unsecured by default."
                    ),
                },
                {
                    "title": "Upload photos via File Sharing",
                    "body": (
                        "Upload photos and videos to your media folder via SMB — "
                        "Windows: \\\\metixel\\metixel-media, "
                        "Mac: smb://metixel/metixel-media. "
                        "Or sync your Immich media to this photo frame via the Web UI."
                    ),
                },
                {
                    "title": "Enjoy Metixel!",
                    "body": (
                        "These messages will dismiss in 2 minutes. "
                        "Remove these messages in future by dismissing the "
                        "welcome banner in the Web UI. You can also remove all the "
                        "boot up messages in Advanced → System → Quiet Boot."
                    ),
                },
            ]

            for msg in messages:
                self._ipc.send(
                    ControlMessage(
                        cmd="show_message",
                        args={**msg, "severity": "info", "duration": 120},
                    )
                )
                time.sleep(0.5)  # brief pause so messages queue in order

            logger.info("First-run welcome messages sent to frontend")
        except Exception:
            logger.warning("Failed to show first-run welcome", exc_info=True)

    def _start_update_manager(self) -> None:
        """Start the OTA update manager in a background thread.

        Periodically checks GitHub for new versions on the configured
        channel.  Must be started BEFORE the web server so the
        UpdateManager is available to the API routes.
        """
        from metixel.backend.update_manager import UpdateManager

        self._update_mgr = UpdateManager(self._state, http=self._ports.http)
        t = threading.Thread(
            target=self._update_mgr.run,
            name="update-manager",
            daemon=True,
        )
        t.start()
        self._threads.append(t)
        logger.info("Update manager started")

    def _display_should_be_on(self) -> bool:
        """Whether the display should be on right now per the schedule.

        Returns ``True`` when the schedule is disabled (display stays on)
        or the current time falls inside the on-window.

        The on-window is ``[on_time, off_time)`` and supports wrap-around:
        when ``on_time < off_time`` the display is on during that same-day
        span (e.g. 07:00–22:00); when ``on_time > off_time`` the window
        wraps across midnight (e.g. on at 22:00 / off at 07:00 → on
        overnight, or on at 08:50 / off at 08:45 → on except 08:45–08:50).
        """
        config = self._state.config
        if not config.display.get("schedule_enabled", False):
            return True
        defaults = DEFAULT_CONFIG["display"]
        on_min = self._parse_time(
            config.display.get("schedule_on_time"), defaults["schedule_on_time"]
        )
        off_min = self._parse_time(
            config.display.get("schedule_off_time"), defaults["schedule_off_time"]
        )

        now = time.localtime()
        now_minutes = now.tm_hour * 60 + now.tm_min

        if on_min < off_min:
            # Same-day on-window.
            return on_min <= now_minutes < off_min
        # Wrapped (overnight) on-window: on from on_min through midnight
        # until off_min.  (on_min == off_min → always on.)
        return now_minutes >= on_min or now_minutes < off_min

    @staticmethod
    def _parse_time(value: object, default: str) -> int:
        """Parse an ``HH:MM`` schedule time to minutes since midnight.

        A malformed or out-of-range value (the web UI can post ``""``) is
        logged once per call and replaced by *default* — never raised, so a
        bad saved schedule cannot crash the daemon.
        """
        minutes = parse_schedule_time(value)
        if minutes is None:
            logger.warning("Invalid display schedule time %r — falling back to %s", value, default)
            minutes = parse_schedule_time(default)
            if minutes is None:  # pragma: no cover — defaults are always valid
                raise ValueError(f"Invalid default schedule time: {default!r}")
        return minutes

    def _start_display_scheduler(self) -> None:
        """Start the display power scheduler in a background thread.

        Checks the configured on/off schedule every 30 seconds and sends
        ``screen_on`` / ``screen_off`` IPC commands to the frontend when
        the display should change state.

        The display-power flag is initialised from the schedule in
        ``__init__`` (before MQTT connects) so Home Assistant receives the
        correct initial screen state on boot.
        """

        def _scheduler_loop() -> None:
            logger.info("Display scheduler started")
            last_state: bool | None = None  # None on first iteration
            # After a transition, keep re-asserting the state so a
            # fire-and-forget IPC lost while the frontend is still starting
            # (e.g. at boot) self-heals.  10 ticks × 30s = ~5 minutes.
            retries_left = 0

            while self._running:
                try:
                    if not self._state.config.display.get("schedule_enabled", False):
                        if not self._sleep(30):
                            return
                        continue

                    should_be_on = self._display_should_be_on()
                    if should_be_on != last_state:
                        last_state = should_be_on
                        retries_left = 10
                        # Route through the single choke-point so the flag,
                        # the frontend IPC, and the immediate MQTT publish all
                        # stay in sync with every other display-power source.
                        self.set_display_power(should_be_on, source="schedule")
                    elif retries_left > 0:
                        retries_left -= 1
                        # Quiet re-assert — the flag is unchanged, so MQTT and
                        # logs are not spammed; only the IPC is re-sent.
                        self.set_display_power(should_be_on, source="schedule", quiet=True)
                except Exception:
                    logger.debug("Display scheduler error", exc_info=True)

                if not self._sleep(30):
                    return

        t = threading.Thread(
            target=_scheduler_loop,
            name="display-scheduler",
            daemon=True,
        )
        t.start()
        self._threads.append(t)
        logger.info("Display scheduler started")

    def _start_web_server(self) -> None:
        """Start the Flask web server — this BLOCKS the main thread."""
        from metixel.backend.web.server import create_app

        opt_queue = getattr(self, "_opt_queue", None)
        update_mgr = getattr(self, "_update_mgr", None)
        app = create_app(
            self._state, self._ipc, opt_queue=opt_queue, update_mgr=update_mgr, daemon=self
        )
        web_config = self._state.config.web

        logger.info("Web server starting on %s:%d", web_config["host"], web_config["port"])
        app.run(
            host=web_config["host"],
            port=web_config["port"],
            debug=web_config.get("debug", False),
            threaded=True,
        )


def build_backend(
    config_path: Path,
    ports: Ports | None = None,
    run_dir: Path | None = None,
) -> BackendDaemon:
    """Composition root for the backend process.

    Constructs :class:`BackendDaemon` with its external dependencies.
    Ports left ``None`` resolve to the real adapters inside each service
    (default behaviour); tests and alternate deployments inject fakes.
    """
    return BackendDaemon(config_path, ports=ports, run_dir=run_dir)
