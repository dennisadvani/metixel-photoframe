# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Rig preflight — verify the Tasmota smart plug that powers the Pi.

Read-only by design: it confirms the plug is reachable and presents the
expected MAC (the safety gate that stops a power cut landing on the wrong
device after a DHCP change) and that the relay state is legible.  It NEVER
toggles the relay — that would reboot the Pi mid-suite.

Uses only the ``rig_env`` fixture (not ``pi``), so it runs even while the Pi
is powered off — the very state the plug exists to recover from.  Skipped when
``TASMOTA_HOST`` is unset (the suite then falls back to ``sudo reboot`` over
SSH).  The actual power-cycle is exercised by ``boot_new_tree``/``power_cycle_pi``
inside the scenario runs, not here.
"""

from __future__ import annotations

from typing import Any

import pytest

from .rig import RigEnv, verify_plug

pytestmark = pytest.mark.pi


@pytest.fixture(scope="module")
def plug_env(rig_env: RigEnv) -> RigEnv:
    if not rig_env.tasmota_host:
        pytest.skip(
            "TASMOTA_HOST is not set — plug power control is disabled (SSH reboot fallback)"
        )
    return rig_env


def test_plug_presents_expected_mac(plug_env: RigEnv) -> None:
    """The device at TASMOTA_HOST is the rig's plug (MAC matches the anchor)."""
    identity: dict[str, Any] = verify_plug(plug_env)  # raises RigError on MAC mismatch
    expected = (plug_env.tasmota_mac or "").strip().upper()
    actual = str(identity["mac"] or "").strip().upper()
    assert expected, "TASMOTA_MAC is not set — the MAC safety gate cannot enforce anything"
    assert actual == expected, f"plug presents MAC {actual!r}, expected {expected!r}"
    assert identity["ip"], "plug did not report an IP address"


def test_plug_reports_relay_state(plug_env: RigEnv) -> None:
    """The relay state is legible (0 = off, 1 = on) — no toggle, read only."""
    identity = verify_plug(plug_env)
    assert identity["power"] in (0, 1), f"unexpected relay state: {identity['power']!r}"
