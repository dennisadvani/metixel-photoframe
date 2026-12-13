# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for NetworkController functional-test mode.

Covers the ``METIXEL_NETWORK_TEST_MODE`` seam: when enabled, Ethernet is
ignored for connectivity decisions so WiFi/AP functional tests can run while
the Pi stays reachable over Ethernet.  Production behaviour (flag absent) is
unchanged.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest

from metixel.backend import network_controller as nc
from metixel.backend.network_controller import NetworkController, NetworkState


@pytest.fixture(autouse=True)
def _no_real_cli(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No test in this file may reach a real subprocess (CONTRIBUTING.md).

    The controller shells out through network_manager for every radio/CLI
    decision: ``__init__`` consults ``is_ap_mode_active()`` — and stops a
    stale AP via ``_stop_ap()`` — so CONSTRUCTION alone runs ``systemctl``;
    on a Pi with the AP genuinely up it would tear it down with ``sudo``.
    ``tick()`` and the state transitions probe further (interfaces, saved
    networks, AP start/scan).  Inert defaults are installed here; tests that
    need a specific answer override with their own ``monkeypatch.setattr``,
    which runs later and wins.
    """
    monkeypatch.setattr(nc, "is_ap_mode_active", lambda: False)
    monkeypatch.setattr(nc, "is_ethernet_connected", lambda: False)
    monkeypatch.setattr(nc, "is_wifi_connected", lambda: False)
    monkeypatch.setattr(nc, "is_wifi_hardware_present", lambda: False)
    monkeypatch.setattr(nc, "has_saved_wifi_networks", lambda: False)
    monkeypatch.setattr(nc, "is_connected", lambda: False)
    monkeypatch.setattr(nc, "pre_scan_for_ap", lambda: None)
    monkeypatch.setattr(nc, "_start_ap", lambda: False)

    stopped: list[bool] = []

    def _stop() -> bool:
        stopped.append(True)
        return True

    monkeypatch.setattr(nc, "_stop_ap", _stop)
    yield
    assert stopped == [], (
        "a test drove _stop_ap — the real implementation runs "
        "`sudo systemctl stop hostapd dnsmasq`; patch it explicitly if that "
        "is intended"
    )


class TestTestModeFlag:
    def test_disabled_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(nc._TEST_MODE_ENV, raising=False)
        assert nc._test_mode_enabled() is False

    def test_enabled_when_set_to_1(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(nc._TEST_MODE_ENV, "1")
        assert nc._test_mode_enabled() is True

    def test_disabled_for_other_values(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(nc._TEST_MODE_ENV, "true")
        assert nc._test_mode_enabled() is False


class TestEthernetIgnoredInTestMode:
    def test_ethernet_ignored_when_test_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(nc._TEST_MODE_ENV, "1")
        ctrl = NetworkController({})
        # Even if the real ethernet check would report connected, test mode
        # forces it to False.
        monkeypatch.setattr(nc, "is_ethernet_connected", lambda: True)
        assert ctrl._is_ethernet_connected() is False

    def test_ethernet_checked_when_not_test_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(nc._TEST_MODE_ENV, raising=False)
        ctrl = NetworkController({})
        monkeypatch.setattr(nc, "is_ethernet_connected", lambda: True)
        assert ctrl._is_ethernet_connected() is True

    def test_any_connected_ignores_ethernet_in_test_mode(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(nc._TEST_MODE_ENV, "1")
        ctrl = NetworkController({})
        monkeypatch.setattr(nc, "is_ethernet_connected", lambda: True)
        monkeypatch.setattr(nc, "is_wifi_connected", lambda: False)
        # Ethernet alone must NOT count as connected in test mode.
        assert ctrl._is_any_connected() is False

    def test_any_connected_uses_wifi_in_test_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(nc._TEST_MODE_ENV, "1")
        ctrl = NetworkController({})
        monkeypatch.setattr(nc, "is_ethernet_connected", lambda: True)
        monkeypatch.setattr(nc, "is_wifi_connected", lambda: True)
        assert ctrl._is_any_connected() is True


class TestForceApActive:
    """``force_ap_active()`` — the debug/test entry point into the AP state.

    This exists because raising hostapd behind the controller's back (the old
    ``/api/network/ap-start`` behaviour) produced a live AP with NO PIN, since
    the PIN is only generated in ``_transition_to(AP_ACTIVE)``.  A portal with
    no PIN can never validate anything.
    """

    def test_generates_a_pin(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ctrl = NetworkController({})
        monkeypatch.setattr(nc, "_start_ap", lambda: True)
        monkeypatch.setattr(nc, "pre_scan_for_ap", lambda: None)
        ctrl._state = NetworkState.CLIENT_DISCONNECTED

        assert ctrl.force_ap_active() is True
        assert ctrl._state == NetworkState.AP_ACTIVE
        assert len(ctrl.pin) == 4 and ctrl.pin.isdigit()

    def test_idempotent_when_already_active(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ctrl = NetworkController({})
        monkeypatch.setattr(nc, "_start_ap", lambda: True)
        monkeypatch.setattr(nc, "pre_scan_for_ap", lambda: None)
        ctrl._state = NetworkState.CLIENT_DISCONNECTED

        assert ctrl.force_ap_active() is True
        first_pin = ctrl.pin
        # A second call must not re-raise the AP or rotate the PIN out from
        # under a client that is mid-validation.
        assert ctrl.force_ap_active() is True
        assert ctrl.pin == first_pin

    def test_reports_failure_when_ap_cannot_start(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ctrl = NetworkController({})
        monkeypatch.setattr(nc, "_start_ap", lambda: False)
        monkeypatch.setattr(nc, "pre_scan_for_ap", lambda: None)
        ctrl._state = NetworkState.CLIENT_DISCONNECTED

        assert ctrl.force_ap_active() is False
        # A failed start must not leave a PIN claiming an AP that isn't there.
        assert ctrl.pin == ""


def _raise_ap(ctrl: NetworkController, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Put *ctrl* in ``AP_ACTIVE`` with a PIN and return the ``_stop_ap`` call log.

    The real `_stop_ap` runs `sudo systemctl stop hostapd dnsmasq`, so it is replaced by
    a recorder in every test that drives a stop — the autouse fixture forbids the real
    one precisely so a test cannot silently act on the radio of the machine it runs on.
    """
    monkeypatch.setattr(nc, "_start_ap", lambda: True)
    monkeypatch.setattr(nc, "pre_scan_for_ap", lambda: None)

    stopped: list[str] = []

    def _stop() -> bool:
        stopped.append("stop")
        return True

    monkeypatch.setattr(nc, "_stop_ap", _stop)
    # The tick has an early return for an Ethernet-only device (no wlan0), which the
    # autouse fixture's default would otherwise take — the AP branches never run.
    monkeypatch.setattr(nc, "is_wifi_hardware_present", lambda: True)

    ctrl._state = NetworkState.CLIENT_DISCONNECTED
    assert ctrl.force_ap_active() is True
    return stopped


class TestStopAp:
    """``stop_ap()`` — the controller-side exit for a deliberate AP stop.

    The monitor reads "hostapd is gone while I am AP_ACTIVE" as a crash, because the only
    exits it knows are a reconnect, the ``ap_max_duration_seconds`` timer and a guarded
    connection attempt.  The old ``/api/network/ap-stop`` stopped the unit itself, so every
    manual stop — and every functional-test teardown — logged
    ``AP died unexpectedly — marking exhausted`` on a device behaving exactly as told.  A
    false WARNING that looks identical to a real hostapd crash is worse than no WARNING:
    it is what sends whoever debugs the radio to the wrong conclusion.
    """

    def test_deliberate_stop_leaves_ap_active_before_the_tick(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        ctrl = NetworkController({})
        stopped = _raise_ap(ctrl, monkeypatch)

        with caplog.at_level(logging.WARNING, logger="metixel.backend.network_controller"):
            assert ctrl.stop_ap() is True
            # The monitor tick that follows must find nothing to be surprised by.
            ctrl.tick()

        assert ctrl.state == NetworkState.AP_EXHAUSTED
        assert stopped == ["stop"]
        assert not [r for r in caplog.records if "died unexpectedly" in r.getMessage()]

    def test_stop_clears_the_pin(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A stopped AP must not keep advertising a PIN that nothing will accept."""
        ctrl = NetworkController({})
        _raise_ap(ctrl, monkeypatch)
        assert ctrl.pin != ""

        assert ctrl.stop_ap() is True
        assert ctrl.pin == ""

    def test_genuine_crash_is_still_reported(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The guard must not swallow the real failure mode it was added to avoid.

        hostapd dying on its own (driver reset, config error, OOM) has to stay visible:
        nothing here marks the AP as "stopped on request".
        """
        ctrl = NetworkController({})
        _raise_ap(ctrl, monkeypatch)

        monkeypatch.setattr(nc, "is_ap_mode_active", lambda: False)
        with caplog.at_level(logging.WARNING, logger="metixel.backend.network_controller"):
            ctrl.tick()

        assert ctrl.state == NetworkState.AP_EXHAUSTED
        assert any("died unexpectedly" in r.getMessage() for r in caplog.records)

    def test_stops_an_ap_the_controller_never_raised(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An AP the state machine does not own still has to come down.

        hostapd surviving a reboot, or a manual ``systemctl start hostapd``, leaves wlan0
        in master mode with no PIN anyone can validate — and blocks the interface from
        rejoining a network.  The stop endpoint has to fix that even when the controller
        thinks there is no AP to stop.
        """
        monkeypatch.delenv(nc._TEST_MODE_ENV, raising=False)
        ctrl = NetworkController({})
        stopped = _raise_ap(ctrl, monkeypatch)
        assert ctrl.stop_ap() is True  # now AP_EXHAUSTED, AP down

        # A stale unit reappears while the controller is not in AP_ACTIVE.
        monkeypatch.setattr(nc, "is_ap_mode_active", lambda: True)
        ctrl._state = NetworkState.CLIENT_CONNECTED
        stopped.clear()

        assert ctrl.stop_ap() is True
        assert stopped == ["stop"]
        assert ctrl.state == NetworkState.CLIENT_CONNECTED

    def test_noop_when_no_ap_exists_anywhere(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Nothing up, nothing to do — and no `sudo systemctl stop` for the sake of it."""
        monkeypatch.delenv(nc._TEST_MODE_ENV, raising=False)
        ctrl = NetworkController({})
        stopped = _raise_ap(ctrl, monkeypatch)
        assert ctrl.stop_ap() is True
        stopped.clear()

        monkeypatch.setattr(nc, "is_ap_mode_active", lambda: False)
        ctrl._state = NetworkState.CLIENT_CONNECTED

        assert ctrl.stop_ap() is True
        assert stopped == []


class TestStateMachineInTestMode:
    def test_disconnected_when_only_ethernet_in_test_mode(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With test mode on and only ethernet up, the controller must NOT
        report CLIENT_CONNECTED — it should fall through to AP fallback."""
        monkeypatch.setenv(nc._TEST_MODE_ENV, "1")
        monkeypatch.setattr(nc, "is_wifi_hardware_present", lambda: True)
        monkeypatch.setattr(nc, "is_ethernet_connected", lambda: True)
        monkeypatch.setattr(nc, "is_wifi_connected", lambda: False)
        monkeypatch.setattr(nc, "has_saved_wifi_networks", lambda: False)
        monkeypatch.setattr(nc, "pre_scan_for_ap", lambda: None)
        monkeypatch.setattr(nc, "_start_ap", lambda: True)

        ctrl = NetworkController({})
        # First tick: CLIENT_CONNECTED → CLIENT_DISCONNECTED (ethernet ignored).
        state, _, _ = ctrl.tick()
        assert state == NetworkState.CLIENT_DISCONNECTED
        # Second tick: no saved networks → AP immediately.
        state, _, _ = ctrl.tick()
        assert state == NetworkState.AP_ACTIVE

    def test_connected_via_wifi_in_test_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(nc._TEST_MODE_ENV, "1")
        monkeypatch.setattr(nc, "is_wifi_hardware_present", lambda: True)
        monkeypatch.setattr(nc, "is_ethernet_connected", lambda: True)
        monkeypatch.setattr(nc, "is_wifi_connected", lambda: True)

        ctrl = NetworkController({})
        state, _, _ = ctrl.tick()
        assert state == NetworkState.CLIENT_CONNECTED


class TestApStartFailureRestoresEntryClock:
    def test_state_entered_restored_when_ap_start_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A failed ``_start_ap()`` must restore ``_state_entered`` along with
        ``_state`` — otherwise the grace-period clock restarts and the next
        retry waits a whole extra ``ap_grace_period_seconds``."""
        import time

        monkeypatch.setattr(nc, "is_ap_mode_active", lambda: False)
        monkeypatch.setattr(nc, "pre_scan_for_ap", lambda: None)
        monkeypatch.setattr(nc, "_start_ap", lambda: False)

        ctrl = NetworkController({"ap_grace_period_seconds": 300})
        ctrl._state = NetworkState.CLIENT_DISCONNECTED
        entered = time.monotonic() - 1000.0
        ctrl._state_entered = entered

        ctrl._transition_to(NetworkState.AP_ACTIVE)

        assert ctrl._state == NetworkState.CLIENT_DISCONNECTED
        assert ctrl._state_entered == entered
        assert ctrl._pending_actions == []
        assert ctrl._pin == ""
        # The retry is still due immediately (elapsed >= grace period).
        assert ctrl._elapsed() >= 300

    def test_state_entered_updated_when_ap_start_succeeds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import time

        monkeypatch.setattr(nc, "is_ap_mode_active", lambda: False)
        monkeypatch.setattr(nc, "pre_scan_for_ap", lambda: None)
        monkeypatch.setattr(nc, "_start_ap", lambda: True)

        ctrl = NetworkController({})
        ctrl._state = NetworkState.CLIENT_DISCONNECTED
        ctrl._state_entered = time.monotonic() - 1000.0

        ctrl._transition_to(NetworkState.AP_ACTIVE)

        assert ctrl._state == NetworkState.AP_ACTIVE
        assert ctrl._elapsed() < 5
