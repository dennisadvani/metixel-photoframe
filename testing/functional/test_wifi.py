# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Functional tests: Wi-Fi scan/connect/forget + the network state-machine
transitions that drive the welcome / no-network / connected messages.

These run ON the Pi with ``METIXEL_NETWORK_TEST_MODE=1`` so the controller
ignores Ethernet for connectivity decisions — the Pi stays reachable over
Ethernet (SSH) while the Wi-Fi radio is exercised.

The tests run in a LOGICAL ORDER (pytest runs them in file order) so each
test's precondition is set by the previous one:

    1. scan            — radio enabled + test SSID visible
    2. no-network→AP   — no WiFi connected → controller enters AP_ACTIVE
                         (drives the "No network connection detected" + PIN
                         welcome message)
    3. AP stays up     — while still disconnected, the AP must remain up
    4. connect→welcome — connect to the test WiFi → controller enters
                         CLIENT_CONNECTED (drives the "Connected via WiFi" +
                         first-run welcome message)
    5. forget          — drop ONLY the test network (the profile this suite
                         created); the user's other saved connections are
                         never deleted — their autoconnect is merely
                         suppressed for the run and restored in teardown
    6. AP exhausted    — with no network again, the AP comes up and then
                         expires after its max duration (drives the "WiFi
                         Offline" warning)

A single module-scoped controller is shared so state carries across tests.
The module-scoped ``wifi_preconditions`` fixture establishes the
"no WiFi connected" precondition (disconnect + forget the test network +
temporarily suppress autoconnect on the user's other saved networks) and
RESTORES the captured autoconnect values in its finalizer, so a real frame
is left with its saved networks intact whether the run passes or fails.
"""

from __future__ import annotations

import logging
import os
import subprocess
import time
from collections.abc import Iterator
from typing import Any

import pytest

from metixel.backend import network_manager as nm
from metixel.backend.network_controller import NetworkController, NetworkState

logger = logging.getLogger(__name__)

pytestmark = pytest.mark.functional

#: How long to wait for a Wi-Fi connection to come up.
_CONNECT_WAIT = 45
#: How long to wait for the AP to come up on hardware.
_AP_WAIT = 30
#: Real-ish grace period before the AP activates (seconds).
_GRACE = 30
#: Shortened AP max duration so the exhausted test stays quick (seconds).
_AP_MAX = 60


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60)


def _wait_for_connected(timeout: int = _CONNECT_WAIT) -> bool:
    """Poll until the Wi-Fi LINK specifically is up, or timeout.

    ``nm.is_connected()`` accepts any interface with a real IP — Ethernet
    included — and this suite keeps Ethernet up for SSH control, so it would
    report "connected" no matter what Wi-Fi did.  ``is_wifi_connected()`` is the
    assertion the suite actually needs.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if nm.is_wifi_connected():
            return True
        time.sleep(2)
    return False


def _wait_for_ap(timeout: int = _AP_WAIT) -> bool:
    """Poll is_ap_mode_active() until hostapd is up or timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if nm.is_ap_mode_active():
            return True
        time.sleep(2)
    return False


def _ensure_ap_down(reason: str) -> None:
    """Stop a leftover AP so that a LIVE Wi-Fi scan is legal.

    scan_networks() refuses to scan while hostapd broadcasts (it would drop
    captive-portal clients) and serves its cached pre-scan instead — a cache
    this freshly started pytest process does not have.  An AP left up by an
    earlier run therefore used to make the scan test fail with an empty list.
    """
    if not nm.is_ap_mode_active():
        return
    logger.warning("AP is active (%s) — stopping it so a live scan is possible", reason)
    nm.stop_ap_mode()
    deadline = time.monotonic() + _AP_WAIT
    while time.monotonic() < deadline:
        if not nm.is_ap_mode_active():
            time.sleep(3)  # wlan0 needs a moment back in managed mode
            return
        time.sleep(2)
    pytest.fail(
        "hostapd could not be stopped — a live Wi-Fi scan is impossible while the "
        "AP is broadcasting. Check `systemctl status hostapd` on the Pi."
    )


def _scan_until_found(ssid: str, attempts: int = 2) -> list[dict[str, Any]]:
    """scan_networks() until *ssid* shows up, or attempts run out.

    A single scan is now internally patient, but the radio still needs a moment
    after an AP teardown, so one more bounded round keeps the test honest about
    the environment instead of about a 2-second window.
    """
    networks: list[dict[str, Any]] = []
    for attempt in range(1, attempts + 1):
        networks = nm.scan_networks()
        if any(n.get("ssid") == ssid for n in networks):
            return networks
        logger.warning(
            "scan attempt %d/%d found %d network(s), not %r",
            attempt,
            attempts,
            len(networks),
            ssid,
        )
    return networks


def _list_wifi_connections() -> list[str]:
    """Names of every saved Wi-Fi connection (nmcli ``NAME`` field).

    ``nmcli -t`` escapes a colon inside a value as ``\\:``, so a plain
    ``split(":")`` shatters names like ``Home:Net``.  The TYPE field is
    always last, so split there and unescape the name.
    """
    result = _run(["nmcli", "-t", "-f", "NAME,TYPE", "connection", "show"])
    names: list[str] = []
    for line in result.stdout.strip().splitlines():
        parts = line.split(":")
        if len(parts) >= 2 and parts[-1] == "wifi":
            name = ":".join(parts[:-1]).replace("\\:", ":")
            if name:
                names.append(name)
    return names


def _get_autoconnect(name: str) -> str | None:
    """The current ``connection.autoconnect`` value ("yes"/"no"), or None."""
    result = _run(["nmcli", "-t", "-f", "connection.autoconnect", "connection", "show", name])
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def _set_autoconnect(name: str, value: str) -> None:
    _run(["sudo", "nmcli", "connection", "modify", name, "connection.autoconnect", value])


def _ensure_no_wifi_connected(test_ssid: str) -> dict[str, str]:
    """Disconnect WiFi and make sure nothing auto-reconnects.

    Establishes the "no network" precondition the message tests need, on a
    REAL frame without destroying user state:

    * Every saved Wi-Fi connection's ``connection.autoconnect`` is captured
      and (except for the test network's own profile) set to ``no`` so
      NetworkManager cannot silently reconnect after the disconnect.  The
      captured values are returned and MUST be restored by the caller —
      the module-scoped :func:`wifi_preconditions` fixture does that in its
      finalizer, even when a test fails.
    * Only the TEST network's saved profile is deleted (it is the profile
      this suite created via ``connect_to_network``).  The user's other
      saved connections are NEVER deleted — an earlier version of this
      helper forgot every wifi connection on the device, which on a real
      frame destroyed the owner's saved networks.

    The disconnect isn't instantaneous: NetworkManager may take a moment
    to fully drop the link after ``nmcli disconnect``.  Instead of a fixed
    sleep, poll ``is_wifi_connected()`` until it reports down so the first
    controller tick sees a genuinely disconnected state.

    Returns:
        ``{connection_name: previous_autoconnect}`` for the connections
        whose autoconnect was suppressed (the test SSID is excluded — its
        profile is deleted instead).
    """
    # Suppress autoconnect FIRST, so NM cannot reconnect the instant the
    # link drops.
    suppressed: dict[str, str] = {}
    for name in _list_wifi_connections():
        current = _get_autoconnect(name)
        if current is None:
            continue
        if name == test_ssid:
            # This profile belongs to the test and is deleted below.
            continue
        suppressed[name] = current
        if current == "yes":
            _set_autoconnect(name, "no")

    # Disconnect wlan0 (no-op if already disconnected).
    _run(["sudo", "nmcli", "device", "disconnect", "wlan0"])

    # Forget ONLY the test network's profile, if one exists.
    if test_ssid:
        nm.forget_network(test_ssid)

    # Wait for the Wi-Fi link to actually drop (bounded wait — don't hang).
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if not nm.is_wifi_connected():
            return suppressed
        time.sleep(0.5)
    # Link still up after the bound — proceed anyway; the controller's own
    # first tick will re-evaluate and the subsequent polls will catch up.
    logger.warning("Wi-Fi did not fully disconnect within 15s — continuing")
    return suppressed


@pytest.fixture(scope="module")
def wifi_preconditions(wifi_creds: dict[str, str]) -> Iterator[dict[str, str]]:
    """Establish (and later restore) the "no WiFi connected" precondition.

    Module-scoped with a finalizer so the captured autoconnect values are
    restored even when a test fails or errors — the device must be left
    with its saved networks exactly as found.
    """
    suppressed = _ensure_no_wifi_connected(wifi_creds["ssid"])
    yield suppressed
    for name, autoconnect in suppressed.items():
        _set_autoconnect(name, autoconnect)
        logger.info("Restored autoconnect=%s for saved connection %r", autoconnect, name)


@pytest.fixture(scope="module")
def controller() -> NetworkController:
    """A module-scoped controller in functional-test mode.

    Shared across the ordered tests so state carries from one to the next.
    """
    assert os.environ.get("METIXEL_NETWORK_TEST_MODE") == "1", (
        "Wi-Fi functional tests must run with METIXEL_NETWORK_TEST_MODE=1 "
        "so Ethernet is ignored for connectivity."
    )
    return NetworkController(
        {
            "ap_grace_period_seconds": _GRACE,
            "ap_max_duration_seconds": _AP_MAX,
        }
    )


def test_wifi_scan_finds_test_network(wifi_creds: dict[str, str]) -> None:
    """The configured test SSID must be visible in a live scan."""
    # A disabled radio makes every scan return empty.  Rather than a confusing
    # "SSID not found", fail with a clear message.
    #
    # Note the backend deliberately does NOT re-enable the radio here: it is
    # user-owned state, enabled once on first boot and then left alone (see
    # BackendDaemon._ensure_first_run_wifi_radio).  On a test device that has
    # already booted once, the radio being off means someone turned it off —
    # so this is an environment problem, not something the test should fix.
    assert nm.is_wifi_radio_enabled(), (
        "Wi-Fi radio is disabled at the OS level (nmcli radio wifi). "
        "Turn it on from the web UI (Network -> WiFi Radio), or run "
        "`sudo rfkill unblock wifi && sudo nmcli radio wifi on`."
    )
    # An AP left up by an earlier run makes a live scan impossible, so clear it
    # before asking for one.
    _ensure_ap_down("left over from an earlier run")

    networks = _scan_until_found(wifi_creds["ssid"])
    ssids = {n["ssid"] for n in networks}
    assert wifi_creds["ssid"] in ssids, (
        f"test SSID {wifi_creds['ssid']!r} not found in scan; found: {sorted(ssids)}"
    )


def test_no_network_triggers_ap(
    controller: NetworkController, wifi_preconditions: dict[str, str]
) -> None:
    """With no WiFi connected (and nothing saved able to auto-connect), the
    controller must transition to AP_ACTIVE after the grace period — which
    drives the "No network connection detected" + PIN welcome message on
    screen."""
    # Establish the no-network precondition via the fixture: it disconnects,
    # forgets ONLY the test network, and suppresses autoconnect on the
    # user's other saved networks (restored at module teardown).  The
    # fixture argument is what runs it — the map is not needed here.
    del wifi_preconditions

    # First tick: CLIENT_CONNECTED → CLIENT_DISCONNECTED (no WiFi, ethernet ignored).
    state, _, _ = controller.tick()
    assert state == NetworkState.CLIENT_DISCONNECTED

    # Wait the grace period, then tick → AP_ACTIVE.
    time.sleep(_GRACE + 2)
    state, pin, actions = controller.tick()
    assert state == NetworkState.AP_ACTIVE, f"expected AP_ACTIVE after grace period, got {state}"
    assert pin, "AP_ACTIVE must generate a PIN for the welcome message"
    assert NetworkState.AP_ACTIVE in actions, (
        "AP_ACTIVE must be queued as a pending action so the daemon shows "
        "the no-network welcome message"
    )

    # The AP must actually come up on hardware.
    assert _wait_for_ap(), "hostapd did not become active in time"


def test_ap_stays_up_while_no_network(controller: NetworkController) -> None:
    """While disconnected, the AP must stay up (the "no network" welcome
    stays on screen)."""
    assert controller.state == NetworkState.AP_ACTIVE, (
        "AP must already be active from the previous test"
    )
    assert _wait_for_ap(), "AP is not up"

    # A few ticks later, still disconnected → AP must remain active.
    for _ in range(3):
        time.sleep(2)
        state, _, _ = controller.tick()
        assert state == NetworkState.AP_ACTIVE, (
            f"AP dropped while still disconnected (state={state})"
        )
        assert nm.is_ap_mode_active(), "hostapd stopped while still disconnected"


def test_connect_transitions_to_connected_and_generates_welcome(
    controller: NetworkController, wifi_creds: dict[str, str]
) -> None:
    """Connecting to the test WiFi must transition the controller to
    CLIENT_CONNECTED — which drives the "Connected via WiFi" message and the
    first-run welcome on screen."""
    assert controller.state == NetworkState.AP_ACTIVE, "AP must be active before connecting"

    # Connect to the test network (stops the AP, connects WiFi).
    ok, message = nm.connect_to_network(wifi_creds["ssid"], wifi_creds["password"])
    if not ok and "no network with ssid" in message.lower():
        # Leaving AP mode hands wlan0 back to NetworkManager, and the chip needs
        # a moment before its scan list is populated again.  One bounded retry
        # (with a fresh scan) separates that race from a genuinely wrong SSID.
        logger.warning("connect failed (%s) — rescanning and retrying once", message)
        _scan_until_found(wifi_creds["ssid"])
        ok, message = nm.connect_to_network(wifi_creds["ssid"], wifi_creds["password"])
    assert ok, f"connect_to_network failed: {message}"
    assert _wait_for_connected(), "Wi-Fi did not reach a connected state in time"

    # Notify the controller that WiFi is connected.
    controller.on_wifi_connected()

    # The controller must now be CLIENT_CONNECTED — the daemon's
    # _drain_actions shows the "Connected via WiFi" + welcome messages.
    # (on_wifi_connected() already queued the CLIENT_CONNECTED action; a
    # subsequent tick() clears the queue, so we assert the state directly.)
    assert controller.state == NetworkState.CLIENT_CONNECTED, (
        "controller must be CLIENT_CONNECTED after on_wifi_connected()"
    )

    # The AP must be torn down once connected.
    assert not nm.is_ap_mode_active(), "AP still active after connecting"


def test_wifi_forget_restores_state(
    controller: NetworkController, wifi_creds: dict[str, str]
) -> None:
    """Forgetting the test network must succeed and drop the Wi-Fi link.

    Ethernet stays up for control, so we assert the Wi-Fi interface is no
    longer connected — not that nothing is connected at all.
    """
    assert nm.forget_network(wifi_creds["ssid"]), "forget_network failed"

    # Give NetworkManager a moment to drop the link.
    time.sleep(3)
    status = nm.get_connection_status()
    # The primary interface may be ethernet (control link) — that's fine.
    # What matters is that Wi-Fi is no longer the connected interface.
    assert status["interface_type"] != "wifi", (
        "still connected via Wi-Fi after forgetting the network"
    )


def test_ap_exhausted_after_max_duration(controller: NetworkController) -> None:
    """After forgetting the network, the AP comes back up; once it stays up
    past its max duration with no connection, the controller must transition
    to AP_EXHAUSTED — which drives the "WiFi Offline" warning message."""
    # After forget, nothing can auto-connect (the user's other saved
    # networks have autoconnect suppressed for this run) → the controller
    # returns to AP_ACTIVE.
    state, _, _ = controller.tick()
    if state != NetworkState.AP_ACTIVE:
        # May need a second tick to leave CLIENT_CONNECTED → DISCONNECTED → AP.
        state, _, _ = controller.tick()
    assert state == NetworkState.AP_ACTIVE, f"expected AP_ACTIVE after forgetting, got {state}"
    assert _wait_for_ap(), "AP did not come up after forgetting"

    # Wait past the max duration, then tick → AP_EXHAUSTED.
    time.sleep(_AP_MAX + 2)
    state, _, actions = controller.tick()
    assert state == NetworkState.AP_EXHAUSTED, (
        f"expected AP_EXHAUSTED after max duration, got {state}"
    )
    assert NetworkState.AP_EXHAUSTED in actions, (
        "AP_EXHAUSTED must be queued so the daemon shows the WiFi Offline warning"
    )
    # The AP is stopped on exhaustion.
    assert not nm.is_ap_mode_active(), "AP still active after exhaustion"
