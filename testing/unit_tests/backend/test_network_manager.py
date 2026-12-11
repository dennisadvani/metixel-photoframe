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
from pathlib import Path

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
