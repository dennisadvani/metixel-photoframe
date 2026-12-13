# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for network_manager Wi-Fi passphrase handling.

Covers the ``--passwd-file`` capability probe and the inline-argv fallback for
nmcli builds (e.g. 1.52.x) that reject ``--passwd-file`` — which previously
made every captive-portal reconnect fail with ``Option '--passwd-file' is
unknown``.

Also covers ``connect_to_network()``'s explicit-profile rescue path: the
one-shot ``nmcli device wifi connect`` fails on some stacks (e.g. Broadcom
brcmfmac reporting generic association failures as "Secrets were required,
but not provided" with a correct PSK in the profile), and the explicit
WPA2-PSK profile path is the strictly more deterministic retry.
"""

from __future__ import annotations

import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest

from metixel.backend import network_manager as nm


@pytest.fixture(autouse=True)
def _reset_probe_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nm, "_PASSWD_FILE_SUPPORT", None)


def _fake_run(stdout: str = "", stderr: str = "", returncode: int = 0) -> tuple:
    calls: list[list[str]] = []

    def run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(
            args=cmd, returncode=returncode, stdout=stdout, stderr=stderr
        )

    return run, calls


class TestInlinePasswordArgs:
    def test_wifi_connect_appends_password(self) -> None:
        args = ["-w", "30", "device", "wifi", "connect", "MyNet"]
        assert nm._inline_password_args(args, "secret") == [*args, "password", "secret"]

    def test_connection_add_appends_psk(self) -> None:
        args = [
            "connection",
            "add",
            "type",
            "wifi",
            "con-name",
            "Metixel-MyNet",
            "ssid",
            "MyNet",
            "wifi-sec.key-mgmt",
            "wpa-psk",
        ]
        assert nm._inline_password_args(args, "secret")[-2:] == ["wifi-sec.psk", "secret"]

    def test_connection_up_unchanged(self) -> None:
        args = ["connection", "up", "Metixel-MyNet"]
        assert nm._inline_password_args(args, "secret") == args

    def test_unknown_command_appends_password(self) -> None:
        args = ["connection", "modify", "x"]
        assert nm._inline_password_args(args, "secret")[-2:] == ["password", "secret"]


class TestPasswdFileProbe:
    def test_unsupported_build(self, monkeypatch: pytest.MonkeyPatch) -> None:
        run, _ = _fake_run(stderr="Error: Option '--passwd-file' is unknown, try 'nmcli -help'.")
        monkeypatch.setattr(nm.subprocess, "run", run)
        assert nm._nmcli_supports_passwd_file() is False

    def test_supported_build(self, monkeypatch: pytest.MonkeyPatch) -> None:
        run, _ = _fake_run(stdout="nmcli tool, version 1.52.1")
        monkeypatch.setattr(nm.subprocess, "run", run)
        assert nm._nmcli_supports_passwd_file() is True

    def test_probe_failure_defaults_to_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(*_a: object, **_k: object) -> None:
            raise FileNotFoundError("nmcli not found")

        monkeypatch.setattr(nm.subprocess, "run", boom)
        assert nm._nmcli_supports_passwd_file() is False

    def test_result_cached(self, monkeypatch: pytest.MonkeyPatch) -> None:
        run, calls = _fake_run(stderr="Error: Option '--passwd-file' is unknown")
        monkeypatch.setattr(nm.subprocess, "run", run)
        assert nm._nmcli_supports_passwd_file() is False
        assert nm._nmcli_supports_passwd_file() is False
        assert len(calls) == 1  # probed once


class TestNmcliWithPassword:
    def test_fallback_uses_inline_args(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(nm, "_nmcli_supports_passwd_file", lambda: False)
        run, calls = _fake_run()
        monkeypatch.setattr(nm.subprocess, "run", run)
        args = ["-w", "30", "device", "wifi", "connect", "MyNet"]
        nm._nmcli_with_password(args, "secret", 40)
        assert calls[0] == ["sudo", "nmcli", *args, "password", "secret"]
        assert "--passwd-file" not in calls[0]

    def test_supported_uses_passwd_file_and_cleans_up(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(nm, "_nmcli_supports_passwd_file", lambda: True)
        run, calls = _fake_run()
        monkeypatch.setattr(nm.subprocess, "run", run)
        nm._nmcli_with_password(["connection", "up", "Metixel-MyNet"], "secret", 40)
        assert "--passwd-file" in calls[0]
        # The temp secret file must be cleaned up on every exit path.
        leftovers = [p for p in Path(tempfile.gettempdir()).glob("metixel-wifi-*") if p.is_file()]
        assert leftovers == []

    def test_no_password_skips_secret(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(nm, "_nmcli_supports_passwd_file", lambda: True)
        run, calls = _fake_run()
        monkeypatch.setattr(nm.subprocess, "run", run)
        nm._nmcli_with_password(["device", "wifi", "connect", "OpenNet"], "", 40)
        assert calls[0] == ["sudo", "nmcli", "device", "wifi", "connect", "OpenNet"]


class TestIsEthernetConnected:
    def test_connected_when_ethernet_device_up(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stdout = "eth0:ethernet:connected\nwlan0:wifi:connected\n"
        run, _ = _fake_run(stdout=stdout)
        monkeypatch.setattr(nm.subprocess, "run", run)
        assert nm.is_ethernet_connected() is True

    def test_disconnected_when_only_wifi_up(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stdout = "wlan0:wifi:connected\n"
        run, _ = _fake_run(stdout=stdout)
        monkeypatch.setattr(nm.subprocess, "run", run)
        assert nm.is_ethernet_connected() is False

    def test_disconnected_when_ethernet_down(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stdout = "eth0:ethernet:disconnected\n"
        run, _ = _fake_run(stdout=stdout)
        monkeypatch.setattr(nm.subprocess, "run", run)
        assert nm.is_ethernet_connected() is False

    def test_false_on_subprocess_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(*_: object, **__: object) -> None:
            raise OSError("nmcli missing")

        monkeypatch.setattr(nm.subprocess, "run", boom)
        assert nm.is_ethernet_connected() is False


class TestIsWifiConnected:
    def test_connected_when_wifi_device_up(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stdout = "eth0:ethernet:connected\nwlan0:wifi:connected\n"
        run, _ = _fake_run(stdout=stdout)
        monkeypatch.setattr(nm.subprocess, "run", run)
        assert nm.is_wifi_connected() is True

    def test_disconnected_when_only_ethernet_up(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stdout = "eth0:ethernet:connected\n"
        run, _ = _fake_run(stdout=stdout)
        monkeypatch.setattr(nm.subprocess, "run", run)
        assert nm.is_wifi_connected() is False

    def test_disconnected_when_wifi_down(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stdout = "wlan0:wifi:disconnected\n"
        run, _ = _fake_run(stdout=stdout)
        monkeypatch.setattr(nm.subprocess, "run", run)
        assert nm.is_wifi_connected() is False

    def test_false_on_subprocess_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(*_: object, **__: object) -> None:
            raise OSError("nmcli missing")

        monkeypatch.setattr(nm.subprocess, "run", boom)
        assert nm.is_wifi_connected() is False


class TestConnectedStateMatching:
    """nmcli reports ``connected (externally)`` when another manager owns the
    link — e.g. systemd-networkd configuring eth0 from the netboot kernel's
    ``ip=dhcp`` parameter.  Exact ``== "connected"`` matching missed that
    state and reported a healthy upstream as disconnected: the dashboard
    showed "disconnected" and the captive-portal AP fallback fired on a
    working network."""

    @pytest.mark.parametrize(
        ("state", "expected"),
        [
            ("connected", True),
            ("connected (externally)", True),
            ("connecting", False),
            ("connecting (getting IP configuration)", False),
            ("disconnected", False),
            ("unavailable", False),
            ("unmanaged", False),
            ("sleeping", False),
        ],
    )
    def test_is_connected_state(self, state: str, expected: bool) -> None:
        assert nm._is_connected_state(state) is expected

    def test_is_connected_accepts_externally_managed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        run, _ = _fake_run(stdout="lo:unmanaged\neth0:connected (externally)\n")
        monkeypatch.setattr(nm.subprocess, "run", run)
        monkeypatch.setattr(nm, "_interface_has_real_ip", lambda _dev: True)
        assert nm.is_connected() is True

    def test_is_connected_still_rejects_ap_only_ip(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The external state alone is not enough — the AP-subnet IP guard
        # still applies, so the captive portal's own IP never counts as uplink.
        run, _ = _fake_run(stdout="lo:unmanaged\neth0:connected (externally)\n")
        monkeypatch.setattr(nm.subprocess, "run", run)
        monkeypatch.setattr(nm, "_interface_has_real_ip", lambda _dev: False)
        assert nm.is_connected() is False

    def test_is_ethernet_connected_accepts_externally_managed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run, _ = _fake_run(stdout="eth0:ethernet:connected (externally)\n")
        monkeypatch.setattr(nm.subprocess, "run", run)
        assert nm.is_ethernet_connected() is True

    def test_is_wifi_connected_accepts_externally_managed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run, _ = _fake_run(stdout="wlan0:wifi:connected (externally)\n")
        monkeypatch.setattr(nm.subprocess, "run", run)
        assert nm.is_wifi_connected() is True

    def test_get_connection_status_accepts_externally_managed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            if cmd[4:6] == ["device", "status"]:
                stdout = "lo:unmanaged\neth0:ethernet:connected (externally)\n"
            elif len(cmd) > 3 and cmd[3] == "GENERAL.CONNECTION":
                stdout = "GENERAL.CONNECTION:Wired connection 1\n"
            elif len(cmd) > 3 and cmd[3] == "IP4.ADDRESS":
                stdout = "IP4.ADDRESS[1]:192.168.1.50/24\n"
            else:
                stdout = ""
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=stdout, stderr="")

        monkeypatch.setattr(nm.subprocess, "run", fake_run)
        status = nm.get_connection_status()
        assert status["connected"] is True
        assert status["interface"] == "eth0"
        assert status["interface_type"] == "ethernet"
        assert status["ip"] == "192.168.1.50"


class TestFindRfkillBinary:
    """The rfkill binary lives in /usr/sbin, which is NOT on the PATH of a
    non-login shell — the original cause of a silent WiFi-enablement failure.
    Well-known absolute paths must be probed before falling back to PATH."""

    def test_prefers_usr_sbin(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(nm.os, "access", lambda path, mode: path == "/usr/sbin/rfkill")
        assert nm._find_rfkill_binary() == "/usr/sbin/rfkill"

    def test_falls_back_to_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(nm.os, "access", lambda _p, _m: False)
        monkeypatch.setattr(nm.shutil, "which", lambda _n: "/opt/bin/rfkill")
        assert nm._find_rfkill_binary() == "/opt/bin/rfkill"

    def test_none_when_absent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(nm.os, "access", lambda _p, _m: False)
        monkeypatch.setattr(nm.shutil, "which", lambda _n: None)
        assert nm._find_rfkill_binary() is None


class TestSetWifiRadio:
    """set_wifi_radio must report real failures (unlike is_wifi_radio_enabled,
    which fails open) because callers persist a one-shot marker on success."""

    def test_enable_runs_rfkill_then_radio_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
        run, calls = _fake_run()
        monkeypatch.setattr(nm, "_find_rfkill_binary", lambda: "/usr/sbin/rfkill")
        monkeypatch.setattr(nm, "is_wifi_hardware_present", lambda: True)
        monkeypatch.setattr("metixel.shared.subprocess.run_cmd", run)

        assert nm.set_wifi_radio(True) is True

        assert calls[0] == ["sudo", "-n", "/usr/sbin/rfkill", "unblock", "wifi"]
        assert calls[1] == ["sudo", "-n", "/usr/sbin/rfkill", "unblock", "wlan"]
        # The nmcli step is what actually matters and must come after rfkill.
        assert calls[2] == ["sudo", "-n", "nmcli", "radio", "wifi", "on"]
        assert calls[3] == ["sudo", "-n", "nmcli", "device", "set", "wlan0", "managed", "yes"]

    def test_enable_survives_missing_rfkill(self, monkeypatch: pytest.MonkeyPatch) -> None:
        run, calls = _fake_run()
        monkeypatch.setattr(nm, "_find_rfkill_binary", lambda: None)
        monkeypatch.setattr(nm, "is_wifi_hardware_present", lambda: True)
        monkeypatch.setattr("metixel.shared.subprocess.run_cmd", run)

        assert nm.set_wifi_radio(True) is True
        # No rfkill calls, but nmcli still ran.
        assert calls[0] == ["sudo", "-n", "nmcli", "radio", "wifi", "on"]

    def test_enable_reports_nmcli_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        run, _ = _fake_run(returncode=1, stderr="Error: not authorised")
        monkeypatch.setattr(nm, "_find_rfkill_binary", lambda: None)
        monkeypatch.setattr(nm, "is_wifi_hardware_present", lambda: True)
        monkeypatch.setattr("metixel.shared.subprocess.run_cmd", run)

        assert nm.set_wifi_radio(True) is False

    def test_enable_false_on_exception(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(*_a: object, **_k: object) -> None:
            raise FileNotFoundError("nmcli missing")

        monkeypatch.setattr(nm, "_find_rfkill_binary", lambda: None)
        monkeypatch.setattr("metixel.shared.subprocess.run_cmd", boom)
        assert nm.set_wifi_radio(True) is False

    def test_disable_is_single_nmcli_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        run, calls = _fake_run()
        monkeypatch.setattr("metixel.shared.subprocess.run_cmd", run)

        assert nm.set_wifi_radio(False) is True
        # One call only — no rfkill, no managed re-adopt.
        assert calls == [["sudo", "-n", "nmcli", "radio", "wifi", "off"]]

    def test_disable_reports_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        run, _ = _fake_run(returncode=1, stderr="Error: not authorised")
        monkeypatch.setattr("metixel.shared.subprocess.run_cmd", run)
        assert nm.set_wifi_radio(False) is False


class TestIsWifiRadioEnabled:
    def test_enabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        run, _ = _fake_run(stdout="enabled\n")
        monkeypatch.setattr(nm.subprocess, "run", run)
        assert nm.is_wifi_radio_enabled() is True

    def test_disabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        run, _ = _fake_run(stdout="disabled\n")
        monkeypatch.setattr(nm.subprocess, "run", run)
        assert nm.is_wifi_radio_enabled() is False

    def test_fails_open_on_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(*_a: object, **_k: object) -> None:
            raise OSError("nmcli missing")

        monkeypatch.setattr(nm.subprocess, "run", boom)
        # Documented behaviour: a status check must not block the user.
        assert nm.is_wifi_radio_enabled() is True


class TestTerseSplit:
    """``nmcli -t`` escapes ``:`` inside values as ``\\:`` — an SSID such as
    ``Home:Net`` must survive parsing."""

    def test_split_unescapes_colon_and_backslash(self) -> None:
        assert nm._split_terse("Home\\:Net:70:WPA2:2412") == ["Home:Net", "70", "WPA2", "2412"]
        assert nm._split_terse("a\\\\b:c") == ["a\\b", "c"]
        assert nm._split_terse("plain") == ["plain"]
        assert nm._split_terse("") == [""]
        assert nm._split_terse("a::b") == ["a", "", "b"]

    def test_maxsplit_like_str_split(self) -> None:
        assert nm._split_terse("IP4.ADDRESS[1]:192.168.1.5/24", 1) == [
            "IP4.ADDRESS[1]",
            "192.168.1.5/24",
        ]
        assert nm._split_terse("GENERAL.CONNECTION:Wired\\:Home", 1)[-1] == "Wired:Home"

    def test_parse_scan_results_keeps_colon_in_ssid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        run, _ = _fake_run(stdout="Home\\:Net:70:WPA2:2412\nCafe:40::5180\n")
        monkeypatch.setattr(nm.subprocess, "run", run)
        nets = nm._parse_scan_results()
        assert [n["ssid"] for n in nets] == ["Home:Net", "Cafe"]
        assert nets[0]["signal"] == 70 and nets[0]["security"] == "WPA2"
        assert nets[0]["freq"] == 2412
        assert nets[1]["freq"] == 5180

    def test_fill_wifi_details_keeps_colon_in_ssid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        run, _ = _fake_run(stdout="yes:Home\\:Net:70:WPA2\n")
        monkeypatch.setattr(nm.subprocess, "run", run)
        status: dict = {}
        nm._fill_wifi_details(status, "wlan0")
        assert status["ssid"] == "Home:Net"
        assert status["signal"] == 70
        assert status["security"] == "WPA2"

    def test_forget_network_matches_escaped_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        run, calls = _fake_run(stdout="Home\\:Net:1111-2222\nOther:3333\n")
        monkeypatch.setattr(nm.subprocess, "run", run)
        assert nm.forget_network("Home:Net") is True
        assert ["sudo", "nmcli", "connection", "delete", "1111-2222"] in calls

    def test_forget_network_succeeds_when_disconnect_times_out(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A hung cleanup disconnect must not fail the forget.

        The saved profile is deleted first, so the forget has already
        succeeded; a slow/hung ``nmcli device disconnect wlan0`` is best-effort
        cleanup and must not turn the operation into a failure.
        """
        deleted: list[list[str]] = []

        def run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            if cmd[:4] == ["sudo", "nmcli", "device", "disconnect"]:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=10)
            if cmd[:4] == ["sudo", "nmcli", "connection", "delete"]:
                deleted.append(cmd)
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout="Home:1111-2222\n", stderr=""
            )

        monkeypatch.setattr(nm.subprocess, "run", run)
        assert nm.forget_network("Home") is True
        assert deleted == [["sudo", "nmcli", "connection", "delete", "1111-2222"]]


def _drive_connect(
    monkeypatch: pytest.MonkeyPatch,
    one_shot_rc: int,
    one_shot_stderr: str,
    password: str = "secret",
    profile_result: tuple[bool, str] = (True, "Connected to MyNet"),
) -> tuple[list[tuple[str, str]], bool, str]:
    """Drive ``connect_to_network`` with a faked one-shot result and a faked
    explicit-profile rescue.  Returns ``(profile_calls, success, message)``
    where ``profile_calls`` records each ``(ssid, password)`` handed to the
    rescue path."""
    profile_calls: list[tuple[str, str]] = []

    def fake_one_shot(
        args: list[str], _password: str, _timeout: float
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=["sudo", "nmcli", *args],
            returncode=one_shot_rc,
            stdout="",
            stderr=one_shot_stderr,
        )

    def fake_profile(ssid: str, pw: str) -> tuple[bool, str]:
        profile_calls.append((ssid, pw))
        return profile_result

    monkeypatch.setattr(nm, "is_ap_mode_active", lambda: False)
    monkeypatch.setattr(nm, "_nmcli_with_password", fake_one_shot)
    monkeypatch.setattr(nm, "_connect_with_profile", fake_profile)
    success, msg = nm.connect_to_network("MyNet", password)
    return profile_calls, success, msg


class TestConnectProfileFallbackGate:
    """``connect_to_network`` must retry the one-shot ``device wifi connect``
    failure via the explicit WPA2-PSK profile path for ANY failure that has a
    password — not only the historical ``key-mgmt`` trigger.  On the Pi's
    Broadcom brcmfmac stack a failed association surfaces as the generic
    "Secrets were required, but not provided" even though the profile holds
    the correct PSK, and the explicit-profile path connects to the same BSS.
    The single exception is a genuinely missing SSID, where a retry can only
    fail again."""

    def test_secrets_failure_retries_via_profile(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The real-world failure that motivated widening the gate.
        calls, success, msg = _drive_connect(
            monkeypatch,
            one_shot_rc=4,
            one_shot_stderr=(
                "Warning: password for '802-11-wireless-security.psk' not given "
                "in 'passwd-file' and nmcli cannot ask without '--ask' option.\n"
                "Error: Connection activation failed: Secrets were required, but not provided."
            ),
        )
        assert calls == [("MyNet", "secret")]
        assert success is True
        assert msg == "Connected to MyNet"

    def test_key_mgmt_failure_still_retries(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Regression guard: the original trigger must keep working.
        calls, success, _ = _drive_connect(
            monkeypatch,
            one_shot_rc=1,
            one_shot_stderr="Error: 802-11-wireless-security.key-mgmt: property is missing.",
        )
        assert calls == [("MyNet", "secret")]
        assert success is True

    def test_generic_failure_retries_via_profile(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Any other failure with a password now retries too.
        calls, success, _ = _drive_connect(
            monkeypatch,
            one_shot_rc=1,
            one_shot_stderr="Error: some unrelated activation failure",
        )
        assert calls == [("MyNet", "secret")]
        assert success is True

    def test_missing_ssid_does_not_retry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The network is genuinely gone — retrying can only fail again, and
        # the friendly "not found" message must survive.
        calls, success, msg = _drive_connect(
            monkeypatch,
            one_shot_rc=4,
            one_shot_stderr="Error: No network with SSID 'MyNet' found.",
        )
        assert calls == []
        assert success is False
        assert "not found" in msg.lower()

    def test_open_network_does_not_retry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # No password → the explicit WPA2-PSK profile path is not applicable.
        calls, success, _ = _drive_connect(
            monkeypatch,
            one_shot_rc=4,
            one_shot_stderr=(
                "Error: Connection activation failed: Secrets were required, but not provided."
            ),
            password="",
        )
        assert calls == []
        assert success is False

    def test_one_shot_success_skips_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls, success, msg = _drive_connect(monkeypatch, one_shot_rc=0, one_shot_stderr="")
        assert calls == []
        assert success is True
        assert msg == "Connected to MyNet"


class TestConnectWithProfileNaming:
    """The rescue profile must be named with the BARE SSID (not a
    ``Metixel-``-prefixed name) so it (a) replaces the orphan ``{ssid}``
    profile a failed one-shot connect leaves behind, and (b) can be removed by
    ``forget_network()``, which matches the SSID exactly."""

    def test_profile_uses_bare_ssid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        add_args: list[list[str]] = []
        up_args: list[list[str]] = []
        deletes: list[list[str]] = []

        def fake_with_password(
            args: list[str], _password: str, _timeout: float
        ) -> subprocess.CompletedProcess[str]:
            if args[0:2] == ["connection", "add"]:
                add_args.append(args)
            elif args[0:2] == ["connection", "up"]:
                up_args.append(args)
            return subprocess.CompletedProcess(
                args=["sudo", "nmcli", *args], returncode=0, stdout="", stderr=""
            )

        def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            if cmd[2:4] == ["connection", "delete"]:
                deletes.append(cmd)
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

        monkeypatch.setattr(nm, "_nmcli_with_password", fake_with_password)
        monkeypatch.setattr(nm.subprocess, "run", fake_run)

        success, _msg = nm._connect_with_profile("MyNet", "secret")
        assert success is True

        # The explicit profile is named with the bare SSID, never prefixed.
        add = add_args[0]
        con_name = add[add.index("con-name") + 1]
        assert con_name == "MyNet"
        assert not con_name.startswith("Metixel-")
        # It carries the explicit WPA2-PSK security the rescue exists for.
        assert add[add.index("wifi-sec.key-mgmt") + 1] == "wpa-psk"
        # The stale-profile delete targets the same bare name, so a failed
        # one-shot's orphan is replaced rather than accumulated.
        assert deletes and deletes[0][4] == "MyNet"
        # connection up brings up the bare-named profile.
        assert up_args and up_args[0][2] == "MyNet"


class TestScanCache:
    """Wi-Fi scan caching and the bounded live-scan retry.

    hostapd is a systemd service, so an AP outlives the backend process that
    started it — while the new process starts with an empty in-process cache and
    the radio cannot scan in AP mode.  Without a published cache the captive
    portal offers an empty network list exactly when the user needs it (a
    config-save restart while the frame sits in AP mode).  The last scan is
    therefore published to tmpfs and recovered on demand.
    """

    _NETWORKS: list[dict[str, Any]] = [
        {"ssid": "HomeNet", "signal": 72, "security": "WPA2", "freq": 2437}
    ]

    @pytest.fixture(autouse=True)
    def scan_store(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, Any]]:
        """Empty in-process cache plus an in-memory stand-in for the tmpfs file."""
        store: dict[str, dict[str, Any]] = {}

        def read(name: str = "update_state.json") -> dict[str, Any]:
            return dict(store.get(name, {}))

        def write(updates: dict[str, Any], *, name: str = "update_state.json", **_: object) -> bool:
            merged = dict(store.get(name, {}))
            merged.update(updates)
            store[name] = merged
            return True

        monkeypatch.setattr(nm, "_cached_scan", [])
        monkeypatch.setattr(nm, "read_runtime_state", read)
        monkeypatch.setattr(nm, "write_runtime_state", write)
        # These tests assert the SHAPE of the retry, not the wall clock.
        monkeypatch.setattr(nm, "SCAN_WAIT_SECONDS", 0.05)
        monkeypatch.setattr(nm, "SCAN_RETRY_WAIT_SECONDS", 0.05)
        monkeypatch.setattr(nm, "SCAN_POLL_SECONDS", 0.01)
        return store

    def _no_nmcli(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Fail loudly if the code touches nmcli (used for the AP-mode paths)."""

        def boom(*_a: object, **_k: object) -> None:
            raise AssertionError("must not touch nmcli while the AP is broadcasting")

        monkeypatch.setattr(nm, "_trigger_rescan", boom)
        monkeypatch.setattr(nm, "_parse_scan_results", boom)

    def test_ap_mode_recovers_the_previous_scan(
        self, monkeypatch: pytest.MonkeyPatch, scan_store: dict[str, dict[str, Any]]
    ) -> None:
        scan_store[nm.SCAN_CACHE_STATE_FILE] = {
            nm.SCAN_CACHE_KEY: {"stored_at": time.time(), "networks": self._NETWORKS}
        }
        monkeypatch.setattr(nm, "is_ap_mode_active", lambda: True)
        self._no_nmcli(monkeypatch)

        assert nm.scan_networks() == self._NETWORKS
        # Recovered once, then served from memory: no repeated tmpfs reads.
        assert nm._cached_scan == self._NETWORKS
        assert nm.scan_networks() == self._NETWORKS

    def test_ap_mode_without_any_cache_returns_empty(
        self, monkeypatch: pytest.MonkeyPatch, scan_store: dict[str, dict[str, Any]]
    ) -> None:
        monkeypatch.setattr(nm, "is_ap_mode_active", lambda: True)
        self._no_nmcli(monkeypatch)
        assert nm.scan_networks() == []

    def test_stale_recovered_scan_is_ignored(
        self, monkeypatch: pytest.MonkeyPatch, scan_store: dict[str, dict[str, Any]]
    ) -> None:
        stale = time.time() - nm.SCAN_CACHE_MAX_AGE_SECONDS - 60
        scan_store[nm.SCAN_CACHE_STATE_FILE] = {
            nm.SCAN_CACHE_KEY: {"stored_at": stale, "networks": self._NETWORKS}
        }
        monkeypatch.setattr(nm, "is_ap_mode_active", lambda: True)
        self._no_nmcli(monkeypatch)
        assert nm.scan_networks() == []

    def test_live_scan_publishes_to_runtime_state(
        self, monkeypatch: pytest.MonkeyPatch, scan_store: dict[str, dict[str, Any]]
    ) -> None:
        monkeypatch.setattr(nm, "is_ap_mode_active", lambda: False)
        monkeypatch.setattr(nm, "is_wifi_radio_enabled", lambda: True)
        calls: list[str] = []
        monkeypatch.setattr(nm, "_trigger_rescan", lambda: calls.append("rescan"))
        monkeypatch.setattr(nm, "_parse_scan_results", lambda: list(self._NETWORKS))

        assert nm.scan_networks() == self._NETWORKS
        assert calls == ["rescan"]  # populated on the first attempt: no second rescan
        published = scan_store[nm.SCAN_CACHE_STATE_FILE][nm.SCAN_CACHE_KEY]
        assert published["networks"] == self._NETWORKS

    def test_live_scan_retries_once_before_giving_up(
        self, monkeypatch: pytest.MonkeyPatch, scan_store: dict[str, dict[str, Any]]
    ) -> None:
        monkeypatch.setattr(nm, "is_ap_mode_active", lambda: False)
        monkeypatch.setattr(nm, "is_wifi_radio_enabled", lambda: True)
        calls: list[str] = []
        state = {"attempt": 0}

        def trigger() -> None:
            calls.append("rescan")
            state["attempt"] = len(calls)

        def parse() -> list[dict[str, Any]]:
            # The whole first window comes back empty, as it does on a radio
            # still returning from AP mode.
            return [] if state["attempt"] == 1 else list(self._NETWORKS)

        monkeypatch.setattr(nm, "_trigger_rescan", trigger)
        monkeypatch.setattr(nm, "_parse_scan_results", parse)

        assert nm.scan_networks() == self._NETWORKS
        assert calls == ["rescan", "rescan"]

    def test_disabled_radio_does_not_burn_the_scan_timeout(
        self, monkeypatch: pytest.MonkeyPatch, scan_store: dict[str, dict[str, Any]]
    ) -> None:
        monkeypatch.setattr(nm, "is_ap_mode_active", lambda: False)
        monkeypatch.setattr(nm, "is_wifi_radio_enabled", lambda: False)
        calls: list[str] = []
        monkeypatch.setattr(nm, "_trigger_rescan", lambda: calls.append("rescan"))
        monkeypatch.setattr(nm, "_parse_scan_results", lambda: [])

        assert nm.scan_networks() == []
        assert calls == []

    def test_empty_scan_never_overwrites_a_usable_cache(
        self, monkeypatch: pytest.MonkeyPatch, scan_store: dict[str, dict[str, Any]]
    ) -> None:
        scan_store[nm.SCAN_CACHE_STATE_FILE] = {
            nm.SCAN_CACHE_KEY: {"stored_at": time.time(), "networks": self._NETWORKS}
        }
        monkeypatch.setattr(nm, "is_ap_mode_active", lambda: False)
        monkeypatch.setattr(nm, "is_wifi_radio_enabled", lambda: True)
        monkeypatch.setattr(nm, "_trigger_rescan", lambda: None)
        monkeypatch.setattr(nm, "_parse_scan_results", lambda: [])

        assert nm.scan_networks() == []
        assert scan_store[nm.SCAN_CACHE_STATE_FILE][nm.SCAN_CACHE_KEY]["networks"] == self._NETWORKS

    def test_pre_scan_for_ap_publishes_and_keeps_cache_on_failure(
        self, monkeypatch: pytest.MonkeyPatch, scan_store: dict[str, dict[str, Any]]
    ) -> None:
        monkeypatch.setattr(nm, "_trigger_rescan", lambda: None)
        monkeypatch.setattr(nm, "_parse_scan_results", lambda: list(self._NETWORKS))
        nm.pre_scan_for_ap()
        assert nm._cached_scan == self._NETWORKS

        monkeypatch.setattr(nm, "_parse_scan_results", lambda: [])
        nm.pre_scan_for_ap()
        assert nm._cached_scan == self._NETWORKS


class TestApInterfaceVerification:
    """The AP activation path must know whether a client could actually join.

    hostapd reports AP-ENABLED and systemd reports the unit active even when the
    driver (brcmfmac on the Pi) has left wlan0 in managed mode with NO-CARRIER.
    Every other check in the stack passes in that state — including ``ap-status``
    and the on-screen PIN — while no client can find the network.
    """

    _IW_AP = """  Interface wlan0
  ifindex 3
  wdev 0x1
  addr b8:27:eb:05:23:fa
  type AP
  wiphy 0
  channel 6 (2437 MHz), width: 20 MHz
  ssid Metixel-Setup-0523FA
"""

    _IW_MANAGED = """  Interface wlan0
  ifindex 3
  addr b8:27:eb:05:23:fa
  type managed
  wiphy 0
"""

    def test_ap_mode_and_ssid_are_parsed(self) -> None:
        assert nm._ap_iface_state(self._IW_AP) == (True, "Metixel-Setup-0523FA")

    def test_interface_left_in_managed_mode_is_reported_as_not_ap(self) -> None:
        assert nm._ap_iface_state(self._IW_MANAGED) == (False, "")

    def test_pre_3_17_iw_reports_master_mode(self) -> None:
        assert nm._ap_iface_state("  Interface wlan0\n  type master\n  ssid X\n")[0] is True

    def test_a_deliberately_hidden_ssid_is_still_ap_mode(self) -> None:
        """``ignore_broadcast_ssid=1`` hides the network on purpose.

        The user's own hostapd.conf is preserved by reconcile.sh, so an interface in
        AP mode with no SSID on it is a configuration, not a failure.  Keying the
        whole check off the SSID would report a working AP as broken.
        """
        assert nm._ap_iface_state("  Interface wlan0\n  type AP\n") == (True, "")

    def test_ssid_containing_spaces_survives(self) -> None:
        assert nm._broadcast_ssid("        ssid Metixel Setup AP\n") == "Metixel Setup AP"

    def test_probe_uses_an_absolute_iw_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``iw`` lives in /usr/sbin, which is not on the backend's PATH.

        systemd runs the backend (and a bare ssh session runs the functional tests)
        with a PATH that does not include /usr/sbin, so a bare ``iw`` raises
        FileNotFoundError on a healthy install — and a caller that reads that as
        "the radio is not broadcasting" acts on a radio that is fine.
        """
        run, calls = _fake_run(stdout=self._IW_AP)
        monkeypatch.setattr(nm.subprocess, "run", run)
        monkeypatch.setattr(nm.shutil, "which", lambda _cmd: None)
        monkeypatch.setattr(nm.os, "access", lambda path, _mode: path == "/usr/sbin/iw")

        assert nm._observed_ap_state() == (True, "Metixel-Setup-0523FA")
        assert calls[0][0] == "/usr/sbin/iw", calls

    def test_probe_reports_no_evidence_when_iw_is_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """None (no evidence) must stay distinguishable from False (readable, not AP)."""
        run, calls = _fake_run(stdout=self._IW_AP)
        monkeypatch.setattr(nm.subprocess, "run", run)
        monkeypatch.setattr(nm.shutil, "which", lambda _cmd: None)
        monkeypatch.setattr(nm.os, "access", lambda _path, _mode: False)

        assert nm._observed_ap_state() is None
        assert not calls

    def test_wait_polls_until_the_interface_enters_ap_mode(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        answers = iter([(False, ""), (False, ""), (True, "Metixel-Setup-0523FA")])
        monkeypatch.setattr(nm, "_observed_ap_state", lambda interface="wlan0": next(answers))
        monkeypatch.setattr(nm.time, "sleep", lambda _s: None)

        assert nm._wait_for_ap_iface(timeout=5.0) == (True, "Metixel-Setup-0523FA")

    def test_wait_reports_missing_evidence_rather_than_a_dead_radio(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(nm, "_observed_ap_state", lambda interface="wlan0": None)
        monkeypatch.setattr(nm.time, "sleep", lambda _s: None)

        assert nm._wait_for_ap_iface(timeout=5.0) is None

    def test_wait_gives_up_at_the_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(nm, "_observed_ap_state", lambda interface="wlan0": (False, ""))
        monkeypatch.setattr(nm.time, "sleep", lambda _s: None)

        assert nm._wait_for_ap_iface(timeout=0.0) == (False, "")

    def test_start_ap_mode_does_not_restart_hostapd_on_a_bad_read(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A failed verification must not flap the unit the controller supervises.

        NetworkController calls this, then polls ``systemctl is-active hostapd`` on
        its 5s tick and treats a missing unit as "AP died unexpectedly" — a terminal
        AP_EXHAUSTED state that removes the device's only setup path.  Restarting
        here therefore turns a maybe-invisible hotspot into a guaranteed absent one.
        """

        def run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if "list-unit-files" in cmd:
                stdout = " ".join(cmd[2:]) + " enabled"
            elif "is-active" in cmd:
                stdout = "active"
            else:
                stdout = "wlan0: <BC:DE:FF:EE:00:00> inet 192.168.1.5/24"
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=stdout, stderr="")

        calls: list[list[str]] = []
        monkeypatch.setattr(nm.subprocess, "run", run)
        monkeypatch.setattr(nm, "_dnsmasq_dhcp_configured", lambda: True)
        monkeypatch.setattr(nm, "_wait_for_ap_iface", lambda interface="wlan0": (False, ""))
        monkeypatch.setattr(nm.time, "sleep", lambda _s: None)

        assert nm.start_ap_mode() is True
        assert all("restart" not in cmd for cmd in calls), calls
        assert any(cmd[:2] == ["sudo", "systemctl"] and "start" in cmd for cmd in calls), calls

    def test_public_helper_exposes_the_interface_state(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The web layer asks about clients, not about the unit."""
        monkeypatch.setattr(
            nm, "_observed_ap_state", lambda interface="wlan0": (True, "Metixel-Setup-0523FA")
        )

        assert nm.ap_interface_state() == (True, "Metixel-Setup-0523FA")
