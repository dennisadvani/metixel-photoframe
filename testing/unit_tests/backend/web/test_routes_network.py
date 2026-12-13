# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Network API endpoints — with ``network_manager`` functions mocked."""

from __future__ import annotations

import json
import time
from unittest import mock

import pytest


def _wait_for_call(callable_mock, timeout: float = 3.0) -> None:
    """Busy-wait until a background thread has invoked the mock."""
    deadline = time.time() + timeout
    while time.time() < deadline and callable_mock.call_count == 0:
        time.sleep(0.01)


def _wait_for_len(items: list, minimum: int, timeout: float = 3.0) -> None:
    """Busy-wait until a background thread has appended to *items*."""
    deadline = time.time() + timeout
    while time.time() < deadline and len(items) < minimum:
        time.sleep(0.01)


class TestNetworkStatus:
    def test_status(self, client, monkeypatch):
        import metixel.backend.web.routes.network as net_mod

        monkeypatch.setattr(
            net_mod,
            "get_connection_status",
            lambda: {"ip": "10.0.0.5", "interface_type": "wifi"},
        )
        monkeypatch.setattr(net_mod, "is_ap_mode_active", lambda: False)
        monkeypatch.setattr(net_mod, "is_connected", lambda: True)

        resp = client.get("/api/network/status")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["ip"] == "10.0.0.5"
        assert data["ap_mode_active"] is False
        # The AP SSID is exposed so the dashboard can describe the real
        # (MAC-suffixed) hotspot name instead of a hardcoded one.
        assert data["ap_ssid"].startswith("Metixel-Setup")

    def test_status_reports_the_devices_own_ssid(self, client, monkeypatch):
        import metixel.backend.web.routes.network as net_mod

        monkeypatch.setattr(
            net_mod,
            "get_connection_status",
            lambda: {"ip": "10.0.0.5", "interface_type": "wifi"},
        )
        monkeypatch.setattr(net_mod, "is_ap_mode_active", lambda: False)
        monkeypatch.setattr(net_mod, "is_connected", lambda: True)
        monkeypatch.setattr(net_mod, "ap_ssid", lambda: "Metixel-Setup-A1B2C3")

        resp = client.get("/api/network/status")
        assert json.loads(resp.data)["ap_ssid"] == "Metixel-Setup-A1B2C3"


class TestNetworkScan:
    def test_scan(self, client, monkeypatch):
        import metixel.backend.web.routes.network as net_mod

        monkeypatch.setattr(net_mod, "scan_networks", lambda: [{"ssid": "Net1"}])
        monkeypatch.setattr(net_mod, "is_ap_mode_active", lambda: False)

        resp = client.get("/api/network/scan")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["networks"] == [{"ssid": "Net1"}]
        assert data["cached"] is False


class TestNetworkConnect:
    def test_requires_ssid(self, client):
        resp = client.post("/api/network/connect", json={})
        assert resp.status_code == 400

    def test_connect(self, client, monkeypatch):
        import metixel.backend.web.routes.network as net_mod

        fake = mock.MagicMock(return_value=(False, "could not connect"))
        monkeypatch.setattr(net_mod, "connect_to_network", fake)

        resp = client.post("/api/network/connect", json={"ssid": "MyWiFi", "password": "secret"})
        assert resp.status_code == 200
        assert json.loads(resp.data)["status"] == "ok"
        _wait_for_call(fake)
        fake.assert_called_once_with("MyWiFi", "secret")


class TestNetworkForget:
    def test_requires_ssid(self, client):
        resp = client.post("/api/network/forget", json={})
        assert resp.status_code == 400

    def test_forget(self, client, monkeypatch):
        import metixel.backend.web.routes.network as net_mod

        monkeypatch.setattr(net_mod, "forget_network", lambda ssid: True)
        resp = client.post("/api/network/forget", json={"ssid": "MyWiFi"})
        assert resp.status_code == 200
        assert json.loads(resp.data)["status"] == "ok"


class TestApStatus:
    @pytest.fixture(autouse=True)
    def _no_interface_evidence(self, monkeypatch):
        """Keep the class hermetic: never shell out to `iw` from a unit test."""
        import metixel.backend.web.routes.network as net_mod

        monkeypatch.setattr(net_mod, "ap_interface_state", lambda: None)

    def test_ap_active(self, client, monkeypatch):
        import metixel.backend.web.routes.network as net_mod

        monkeypatch.setattr(net_mod, "is_ap_mode_active", lambda: True)
        monkeypatch.setattr(net_mod, "is_connected", lambda: False)

        resp = client.get("/api/network/ap-status")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["active"] is True
        # Nothing generated a PIN here: the hotspot is up, the portal is not usable.
        assert data["pin_active"] is False
        # The SSID is reported so the UI never hardcodes a name: with several
        # frames in one house each broadcasts a MAC-suffixed SSID, and naming
        # the wrong one sends the user to a different access point.
        assert data["ssid"].startswith("Metixel-Setup")

    def test_ap_status_reports_this_devices_ssid(self, client, monkeypatch):
        import metixel.backend.web.routes.network as net_mod

        monkeypatch.setattr(net_mod, "is_ap_mode_active", lambda: False)
        monkeypatch.setattr(net_mod, "ap_ssid", lambda: "Metixel-Setup-12ABC3")

        resp = client.get("/api/network/ap-status")
        assert json.loads(resp.data)["ssid"] == "Metixel-Setup-12ABC3"

    def test_hotspot_without_a_pin_reports_pin_inactive(self, client, monkeypatch):
        """A broadcasting hotspot the controller has no PIN for is not usable.

        hostapd can be up without the controller being in AP_ACTIVE — a restart
        that tore down a stale AP, or anything that raised the hotspot outside
        the state machine.  ``validate_pin`` then rejects every code, which the
        user reads as "my PIN is wrong", so the status endpoint must be able to
        say "broadcasting, but no PIN".
        """
        import metixel.backend.web.routes.network as net_mod

        class _NoPinController:
            pin = ""

            def is_connection_in_use(self) -> bool:
                return False

        monkeypatch.setattr(net_mod, "is_ap_mode_active", lambda: True)
        monkeypatch.setattr(net_mod, "_get_controller", lambda: _NoPinController())

        data = json.loads(client.get("/api/network/ap-status").data)
        assert data["active"] is True
        assert data["pin_active"] is False

    def test_controller_pin_marks_the_portal_usable(self, client, monkeypatch):
        import metixel.backend.web.routes.network as net_mod

        class _PinnedController:
            pin = "1234"

            def is_connection_in_use(self) -> bool:
                return False

        monkeypatch.setattr(net_mod, "is_ap_mode_active", lambda: False)
        monkeypatch.setattr(net_mod, "_get_controller", lambda: _PinnedController())

        data = json.loads(client.get("/api/network/ap-status").data)
        assert data["active"] is True
        assert data["pin_active"] is True


class TestApStatusInterfaceMode:
    """`interface_ap_mode` separates "hostapd is running" from "a client can join".

    Without it, a frame whose driver left wlan0 in managed mode reports a healthy
    captive portal, shows the user a PIN, and offers a network their phone does not
    list.  Every other signal in the stack — the unit state, hostapd's own
    AP-ENABLED log line, dnsmasq handing out addresses — is green in that state.
    """

    @pytest.fixture(autouse=True)
    def _no_interface_evidence(self, monkeypatch):
        """Default to "could not read the radio", so each test states its own case."""
        import metixel.backend.web.routes.network as net_mod

        monkeypatch.setattr(net_mod, "ap_interface_state", lambda: None)
        monkeypatch.setattr(net_mod, "is_connected", lambda: False)

    def test_joinable_ap_reports_the_interface_in_ap_mode(self, client, monkeypatch):
        import metixel.backend.web.routes.network as net_mod

        monkeypatch.setattr(net_mod, "is_ap_mode_active", lambda: True)
        monkeypatch.setattr(net_mod, "ap_interface_state", lambda: (True, "Metixel-Setup-AABBCC"))

        data = json.loads(client.get("/api/network/ap-status").data)
        assert data["active"] is True
        assert data["interface_ap_mode"] is True

    def test_running_but_invisible_ap_reports_false(self, client, monkeypatch):
        import metixel.backend.web.routes.network as net_mod

        monkeypatch.setattr(net_mod, "is_ap_mode_active", lambda: True)
        monkeypatch.setattr(net_mod, "ap_interface_state", lambda: (False, ""))

        data = json.loads(client.get("/api/network/ap-status").data)
        # `active` stays true: the portal IS the way in, and callers still need to
        # know that.  The new field is what makes it diagnosable rather than deniable.
        assert data["active"] is True
        assert data["interface_ap_mode"] is False

    def test_no_ap_means_no_radio_read_at_all(self, client, monkeypatch):
        """This endpoint is polled by the SPA: no AP, no subprocess."""
        import metixel.backend.web.routes.network as net_mod

        monkeypatch.setattr(net_mod, "is_ap_mode_active", lambda: False)

        calls: list[None] = []

        def _probe() -> None:
            calls.append(None)
            return None

        monkeypatch.setattr(net_mod, "ap_interface_state", _probe)

        data = json.loads(client.get("/api/network/ap-status").data)
        assert data["active"] is False
        assert data["interface_ap_mode"] is None
        assert not calls


class TestApStart:
    """POST /api/network/ap-start — manual AP start (debugging aid).

    The failure path matters: this bug (the AP broadcasting with no DHCP) was
    hard to diagnose precisely because the endpoint answered "Failed to start
    AP mode" and the reason was discarded.  The response must point the caller
    at the log rather than inventing a cause.
    """

    def test_success_reports_the_devices_ssid(self, client, monkeypatch):
        import metixel.backend.network_manager as nm
        import metixel.backend.web.routes.network as net_mod

        monkeypatch.setattr(nm, "start_ap_mode", lambda: True)
        monkeypatch.setattr(nm, "ap_ssid", lambda: "Metixel-Setup-12ABC3")
        monkeypatch.setattr(net_mod, "ap_ssid", lambda: "Metixel-Setup-12ABC3")

        resp = client.post("/api/network/ap-start")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["status"] == "ok"
        assert data["ssid"] == "Metixel-Setup-12ABC3"
        assert "Metixel-Setup-12ABC3" in data["message"]

    def test_failure_message_directs_to_the_log(self, client, monkeypatch):
        import metixel.backend.network_manager as nm
        import metixel.backend.web.routes.network as net_mod

        monkeypatch.setattr(nm, "start_ap_mode", lambda: False)
        monkeypatch.setattr(net_mod, "ap_ssid", lambda: "Metixel-Setup")

        resp = client.post("/api/network/ap-start")
        assert resp.status_code == 500
        message = json.loads(resp.data)["message"]
        # Must not be a bare "failed" — the specific reason is in the log, and
        # the commonest cause is worth naming because it is invisible from the
        # client side (the SSID broadcasts fine; only DHCP is dead).
        assert "log" in message.lower()
        assert "IP address" in message

    def test_uses_controller_so_a_pin_is_generated(self, client, monkeypatch):
        """When a controller exists, go through its state machine.

        The PIN is only created in ``_transition_to(AP_ACTIVE)``.  Calling the
        module-level ``start_ap_mode()`` directly raised hostapd with no PIN,
        so ``validate_pin`` rejected every candidate — a portal that looks up
        but cannot be entered.  This pins the controller-first behaviour.
        """
        import metixel.backend.web.routes.network as net_mod

        calls: list[str] = []

        class FakeController:
            def force_ap_active(self) -> bool:
                calls.append("force")
                return True

        monkeypatch.setattr(net_mod, "_get_controller", lambda: FakeController())
        monkeypatch.setattr(net_mod, "ap_ssid", lambda: "Metixel-Setup-12ABC3")

        # The bare start must NOT be reached when a controller is available.
        import metixel.backend.network_manager as nm

        def _explode() -> bool:  # pragma: no cover - asserted not to run
            raise AssertionError("start_ap_mode() must not be called with a controller")

        monkeypatch.setattr(nm, "start_ap_mode", _explode)

        resp = client.post("/api/network/ap-start")
        assert resp.status_code == 200
        assert calls == ["force"]
        assert json.loads(resp.data)["ssid"] == "Metixel-Setup-12ABC3"

    def test_controller_failure_reports_500(self, client, monkeypatch):
        import metixel.backend.web.routes.network as net_mod

        class FakeController:
            def force_ap_active(self) -> bool:
                return False

        monkeypatch.setattr(net_mod, "_get_controller", lambda: FakeController())
        monkeypatch.setattr(net_mod, "ap_ssid", lambda: "Metixel-Setup")

        resp = client.post("/api/network/ap-start")
        assert resp.status_code == 500
        assert "log" in json.loads(resp.data)["message"].lower()


class TestApStop:
    """POST /api/network/ap-stop — the mirror image of ``ap_start``.

    Stopping the unit behind the controller's back is what wrote
    ``AP died unexpectedly — marking exhausted`` into the journal of a frame that had
    just been asked, over its own API, to stop broadcasting: the monitor only knows
    three exits from ``AP_ACTIVE``, and an API call was not one of them.  That false
    WARNING is indistinguishable from a real hostapd crash, which is the line that
    sends whoever is debugging the radio to the wrong conclusion.
    """

    def test_stops_through_the_controller(self, client, monkeypatch):
        import metixel.backend.network_manager as nm
        import metixel.backend.web.routes.network as net_mod

        calls: list[str] = []

        class FakeController:
            def stop_ap(self) -> bool:
                calls.append("stop")
                return True

        monkeypatch.setattr(net_mod, "_get_controller", lambda: FakeController())

        def _explode() -> bool:  # pragma: no cover - asserted not to run
            raise AssertionError("stop_ap_mode() must not be called with a controller")

        monkeypatch.setattr(nm, "stop_ap_mode", _explode)

        resp = client.post("/api/network/ap-stop")
        assert resp.status_code == 200
        assert calls == ["stop"]
        assert json.loads(resp.data)["status"] == "ok"

    def test_controller_failure_reports_500(self, client, monkeypatch):
        import metixel.backend.web.routes.network as net_mod

        class FakeController:
            def stop_ap(self) -> bool:
                return False

        monkeypatch.setattr(net_mod, "_get_controller", lambda: FakeController())

        resp = client.post("/api/network/ap-stop")
        assert resp.status_code == 500
        assert "log" in json.loads(resp.data)["message"].lower()

    def test_falls_back_to_the_manager_without_a_controller(self, client, monkeypatch):
        """No controller (a backend started without the monitor) must still work."""
        import metixel.backend.network_manager as nm
        import metixel.backend.web.routes.network as net_mod

        monkeypatch.setattr(net_mod, "_get_controller", lambda: None)
        monkeypatch.setattr(nm, "stop_ap_mode", lambda: True)

        resp = client.post("/api/network/ap-stop")
        assert resp.status_code == 200
        assert json.loads(resp.data)["status"] == "ok"


class TestNetworkRadio:
    """POST /api/network/radio — the user-facing OS radio toggle.

    This is the only way to change the radio: the backend never re-asserts it
    on boot or on an OTA, so a user's "off" is respected.
    """

    def test_requires_enabled_field(self, client):
        resp = client.post("/api/network/radio", json={})
        assert resp.status_code == 400

    def test_rejects_non_boolean_enabled(self, client):
        """`bool("false")` is True — a string would silently invert the
        request, so non-boolean values must be rejected outright."""
        resp = client.post("/api/network/radio", json={"enabled": "false"})
        assert resp.status_code == 400

    def test_enable_calls_set_wifi_radio(self, client, monkeypatch):
        import metixel.backend.network_manager as nm

        calls = []
        monkeypatch.setattr(nm, "is_wifi_hardware_present", lambda: True)
        monkeypatch.setattr(nm, "set_wifi_radio", lambda en: (calls.append(en), True)[1])

        resp = client.post("/api/network/radio", json={"enabled": True})
        assert resp.status_code == 200
        assert json.loads(resp.data)["status"] == "ok"
        assert calls == [True]

    def test_enable_reports_failure(self, client, monkeypatch):
        import metixel.backend.network_manager as nm

        monkeypatch.setattr(nm, "is_wifi_hardware_present", lambda: True)
        monkeypatch.setattr(nm, "set_wifi_radio", lambda en: False)

        resp = client.post("/api/network/radio", json={"enabled": True})
        assert resp.status_code == 500

    def test_400_when_no_wifi_hardware(self, client, monkeypatch):
        import metixel.backend.network_manager as nm

        monkeypatch.setattr(nm, "is_wifi_hardware_present", lambda: False)

        resp = client.post("/api/network/radio", json={"enabled": True})
        assert resp.status_code == 400

    def test_disable_blocks_when_ap_active(self, client, monkeypatch):
        """Turning the radio off under an active AP would strand the user
        mid-setup - the exact situation the AP exists to resolve."""
        import metixel.backend.network_manager as nm
        import metixel.backend.web.routes.network as net_mod

        called = []
        monkeypatch.setattr(nm, "is_wifi_hardware_present", lambda: True)
        monkeypatch.setattr(nm, "set_wifi_radio", lambda en: called.append(en) or True)
        # Patched on net_mod: network.py binds this name at import time.
        monkeypatch.setattr(net_mod, "is_ap_mode_active", lambda: True)
        monkeypatch.setattr(net_mod, "is_connected", lambda: False)

        resp = client.post("/api/network/radio", json={"enabled": False})
        assert resp.status_code == 409
        data = json.loads(resp.data)
        assert data["reason"] == "ap_active"
        assert called == [], "radio must not be touched while the AP is active"

    def test_disable_allowed_when_connected(self, client, monkeypatch):
        """Disabling while connected is allowed (not blocked) — the operator
        may be switching to Ethernet.  The response is flushed first."""
        import metixel.backend.network_manager as nm
        import metixel.backend.web.routes.network as net_mod

        called = []
        monkeypatch.setattr(nm, "is_wifi_hardware_present", lambda: True)
        monkeypatch.setattr(nm, "set_wifi_radio", lambda en: called.append(en) or True)
        monkeypatch.setattr(net_mod, "is_ap_mode_active", lambda: True)
        # Connected → the AP-active block is bypassed.
        monkeypatch.setattr(net_mod, "is_connected", lambda: True)

        resp = client.post("/api/network/radio", json={"enabled": False})
        assert resp.status_code == 200
        _wait_for_len(called, 1)
        assert called == [False]

    def test_disable_allowed_when_ap_inactive(self, client, monkeypatch):
        import metixel.backend.network_manager as nm
        import metixel.backend.web.routes.network as net_mod

        called = []
        monkeypatch.setattr(nm, "is_wifi_hardware_present", lambda: True)
        monkeypatch.setattr(nm, "set_wifi_radio", lambda en: called.append(en) or True)
        monkeypatch.setattr(net_mod, "is_ap_mode_active", lambda: False)

        resp = client.post("/api/network/radio", json={"enabled": False})
        assert resp.status_code == 200
        _wait_for_len(called, 1)
        assert called == [False]


class _FakeController:
    """Minimal NetworkController stand-in exposing what the routes use."""

    def __init__(self, pin: str = "1234"):
        self.pin = pin
        self.begun = 0
        self.ended = 0

    def validate_pin(self, candidate: str):
        if candidate == self.pin:
            return True, "ok"
        return False, "Incorrect PIN. 2 attempt(s) remaining."

    def begin_connection(self) -> None:
        self.begun += 1

    def end_connection(self) -> None:
        self.ended += 1

    def on_wifi_connected(self) -> None:
        pass


class _FakeDaemon:
    def __init__(self, controller):
        self._network_controller = controller


class TestPinSessionGate:
    """POST /network/connect is refused until the session has passed
    /network/validate-pin — while the controller has an active PIN."""

    def _wire(self, app, monkeypatch, pin: str = "1234") -> _FakeController:
        import metixel.backend.web.routes.network as net_mod

        ctl = _FakeController(pin)
        app.config["METIXEL_DAEMON"] = _FakeDaemon(ctl)
        monkeypatch.setattr(net_mod, "connect_to_network", lambda s, p: (False, "nope"))
        return ctl

    def test_connect_refused_without_pin_validation(self, app, monkeypatch):
        ctl = self._wire(app, monkeypatch)
        client = app.test_client()
        resp = client.post("/api/network/connect", json={"ssid": "MyWiFi", "password": "x"})
        assert resp.status_code == 403
        assert ctl.begun == 0

    def test_wrong_pin_does_not_unlock(self, app, monkeypatch):
        self._wire(app, monkeypatch)
        client = app.test_client()
        resp = client.post("/api/network/validate-pin", json={"pin": "9999"})
        assert resp.status_code == 403
        assert json.loads(resp.data)["valid"] is False
        resp = client.post("/api/network/connect", json={"ssid": "MyWiFi", "password": "x"})
        assert resp.status_code == 403

    def test_validated_session_can_connect_once(self, app, monkeypatch):
        ctl = self._wire(app, monkeypatch)
        client = app.test_client()
        resp = client.post("/api/network/validate-pin", json={"pin": "1234"})
        assert resp.status_code == 200
        assert json.loads(resp.data)["valid"] is True
        with client.session_transaction() as sess:
            assert sess.get("portal_pin_ok") is True

        resp = client.post("/api/network/connect", json={"ssid": "MyWiFi", "password": "x"})
        assert resp.status_code == 200
        assert ctl.begun == 1
        # The grant is single-use: cleared after the connect kickoff.
        with client.session_transaction() as sess:
            assert "portal_pin_ok" not in sess
        resp = client.post("/api/network/connect", json={"ssid": "MyWiFi", "password": "x"})
        assert resp.status_code == 403

    def test_no_pin_active_means_no_gate(self, app, monkeypatch):
        ctl = self._wire(app, monkeypatch, pin="")
        client = app.test_client()
        resp = client.post("/api/network/connect", json={"ssid": "MyWiFi", "password": "x"})
        assert resp.status_code == 200
        assert ctl.begun == 1

    def test_other_session_cannot_reuse_grant(self, app, monkeypatch):
        self._wire(app, monkeypatch)
        a = app.test_client()
        b = app.test_client()
        assert a.post("/api/network/validate-pin", json={"pin": "1234"}).status_code == 200
        assert b.post("/api/network/connect", json={"ssid": "W", "password": ""}).status_code == 403


class TestBodyTypes:
    def test_connect_rejects_non_string_ssid(self, client):
        resp = client.post("/api/network/connect", json={"ssid": 123})
        assert resp.status_code == 400

    def test_connect_rejects_non_string_password(self, client):
        resp = client.post("/api/network/connect", json={"ssid": "x", "password": {"a": 1}})
        assert resp.status_code == 400

    def test_forget_rejects_non_string_ssid(self, client):
        resp = client.post("/api/network/forget", json={"ssid": ["x"]})
        assert resp.status_code == 400

    def test_validate_pin_rejects_non_string_pin(self, client):
        resp = client.post("/api/network/validate-pin", json={"pin": 1234})
        assert resp.status_code == 400
