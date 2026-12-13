# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Functional tests: Access Point (AP) mode on real hardware.

These run ON the Pi and start/stop hostapd + dnsmasq.  Starting the AP takes
wlan0 out of client mode, so this file is run in a SEPARATE pytest invocation
from the Wi-Fi tests (see scripts/run_functional_tests.sh) — the AP teardown
can't strand a Wi-Fi client mid-run.  Ethernet control is unaffected.
"""

from __future__ import annotations

import subprocess
import time

import pytest
from conftest import (
    raise_ap_through_backend,
    stop_ap_through_backend,
    wait_ap_broadcast,
)

from metixel.backend import network_manager as nm

pytestmark = pytest.mark.functional

#: How long to wait for hostapd to come up after start_ap_mode().
_AP_WAIT = 30


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60)


def _wait_for_ap(timeout: int = _AP_WAIT) -> bool:
    """Poll is_ap_mode_active() until hostapd is up or timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if nm.is_ap_mode_active():
            return True
        time.sleep(2)
    return False


def test_ap_start_broadcasts() -> None:
    """Raising the AP must put hostapd, the interface, and the AP subnet up.

    Driven THROUGH the backend, for the same reason ``test_ap_dhcp.py``'s fixture is:
    the daemon's NetworkController polls ``systemctl is-active hostapd`` every 5s and
    reads a unit disappearing as "AP died unexpectedly" → AP_EXHAUSTED (terminal).  A
    test raising hostapd in its own process is a second controller on the same unit,
    and the daemon then tears down the very AP the test is asserting on — which is how
    these tests came to fail as "hostapd broadcasts ''" on a healthy device.

    The assertions still check the real hostapd unit, the real interface, and the real
    AP address: only the *trigger* goes through the controller.
    """
    ok, detail = raise_ap_through_backend()
    assert ok, (
        f"the backend could not raise the AP: {detail}\n"
        "This suite needs the running backend in network test mode — run it via "
        "scripts/run_functional_tests.sh."
    )

    assert _wait_for_ap(), "hostapd did not become active in time"

    # hostapd must be running.
    result = _run(["systemctl", "is-active", nm.HOSTAPD_UNIT])
    assert result.stdout.strip() == "active", "hostapd is not active"

    # wlan0 must be in master (AP) mode.  This is the assertion that matters: hostapd
    # reports AP-ENABLED even when the driver left the interface in managed mode, in
    # which case the frame shows a PIN for a network no client can see.  iw lives in
    # /usr/sbin, which is not on the pi user's PATH — use the full path (read-only
    # query, no sudo).
    observed = wait_ap_broadcast()
    assert observed is not None, "wlan0's interface mode could not be read (`iw dev wlan0 info`)"
    assert observed[0], (
        f"wlan0 never entered AP/master mode (SSID on air: {observed[1]!r}). Diagnostics: "
        "`iw dev wlan0 info`, `sudo journalctl -u hostapd -n 30`, `iw dev wlan0 get power_save`"
    )

    # The AP subnet IP must be present.
    result = _run(["ip", "-4", "addr", "show", "wlan0"])
    assert "192.168.42.1" in result.stdout, "AP static IP 192.168.42.1 not assigned"


def test_ap_stop_cleans_up() -> None:
    """Stopping AP mode must stop hostapd and return wlan0 to managed mode."""
    ok, detail = stop_ap_through_backend()
    assert ok, f"the backend could not stop the AP: {detail}"

    # hostapd must be stopped — and dnsmasq with it (stop_ap_mode stops both).
    result = _run(["systemctl", "is-active", nm.HOSTAPD_UNIT])
    assert result.stdout.strip() != "active", "hostapd still active after stop"

    result = _run(["systemctl", "is-active", nm.DNSMASQ_UNIT])
    assert result.stdout.strip() != "active", "dnsmasq still active after stop"

    # The AP subnet IP must be gone — the start test asserted it present.
    result = _run(["ip", "-4", "addr", "show", "wlan0"])
    assert "192.168.42.1" not in result.stdout, (
        f"AP static IP 192.168.42.1 still assigned to wlan0:\n{result.stdout}"
    )

    # wlan0 must be back under NetworkManager's control and out of AP mode —
    # the negative mirror of the start test's checks.  (The old assertion was
    # just "wlan0" in `nmcli device status`, true in ANY state.)  NM
    # re-adopts the interface asynchronously after hostapd stops, so poll
    # briefly.  iw lives in /usr/sbin, which is not on the pi user's PATH
    # (same caveat as the start test).
    deadline = time.monotonic() + _AP_WAIT
    iw_out = ""
    nm_out = ""
    wlan0_states: list[str] = []
    while time.monotonic() < deadline:
        iw_out = _run(["/usr/sbin/iw", "dev", "wlan0", "info"]).stdout
        nm_out = _run(["nmcli", "-t", "-f", "DEVICE,STATE", "device", "status"]).stdout
        wlan0_states = [ln for ln in nm_out.splitlines() if ln.startswith("wlan0:")]
        is_ap = "type AP" in iw_out or "type master" in iw_out
        if not is_ap and wlan0_states and "unmanaged" not in wlan0_states[0]:
            break
        time.sleep(2)

    assert not ("type AP" in iw_out or "type master" in iw_out), (
        f"wlan0 still in AP/master mode after stop:\n{iw_out}"
    )
    assert wlan0_states, f"wlan0 missing from nmcli device status after stop:\n{nm_out}"
    assert "unmanaged" not in wlan0_states[0], (
        f"NetworkManager has not re-adopted wlan0 after stop:\n{nm_out}"
    )
