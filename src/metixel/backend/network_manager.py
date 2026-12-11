# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Network Manager — Wi-Fi scanning, connection, and AP fallback.

Uses ``nmcli`` (NetworkManager CLI) for all Wi-Fi operations.  NetworkManager
is available on Trixie/Bookworm and handles wpa_supplicant safely behind the
scenes — no raw config-file editing needed.

AP (access point) mode is controlled via systemd units for hostapd and
dnsmasq, which are configured by ``scripts/setup_ap.sh``.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import subprocess
import tempfile
import time
from typing import Any

from metixel.shared.paths import live_dir

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Systemd units for AP mode (configured by scripts/reconcile.sh §6)
# ---------------------------------------------------------------------------

HOSTAPD_UNIT = "hostapd.service"
DNSMASQ_UNIT = "dnsmasq.service"

#: Config files the AP depends on.  Owned by reconcile.sh §6; listed here so
#: failures name the file that is actually wrong instead of just the unit.
HOSTAPD_CONF = "/etc/hostapd/hostapd.conf"
DNSMASQ_CONF = "/etc/dnsmasq.conf"

#: The AP subnet.  The Pi takes .1; clients get addresses from the range below.
AP_IP = "192.168.42.1"
AP_SUBNET_PREFIX = "192.168.42."
AP_DHCP_RANGE = "192.168.42.10,192.168.42.100"

#: Base SSID.  The broadcast name gets the last 6 hex digits of the Wi-Fi
#: adapter's MAC appended (see :func:`ap_ssid`) so several frames in one house
#: can be told apart in a Wi-Fi picker.  The bare base is kept as a constant
#: because documentation and the uninstall script match on it.
AP_SSID_BASE = "Metixel-Setup"

# How long to wait (seconds) for a connection attempt to succeed/fail
CONNECT_TIMEOUT = 30

# Well-known connectivity check URLs
DEFAULT_CONNECTIVITY_URL = "http://connectivity-check.ubuntu.com"

# ---------------------------------------------------------------------------
# Scan cache — populated before AP activation to avoid disconnecting clients
# ---------------------------------------------------------------------------

_cached_scan: list[dict[str, Any]] = []
_cached_scan_time: float = 0.0

# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _split_terse(line: str, maxsplit: int = -1) -> list[str]:
    """Split one line of ``nmcli -t`` output on UNESCAPED colons.

    Terse mode escapes ``:`` inside a value as ``\\:`` (and a backslash as
    ``\\\\``), so an SSID such as ``Home:Net`` arrives as ``Home\\:Net``.  A
    plain ``str.split(":")`` breaks such lines into the wrong number of
    fields; this splits on real separators only and unescapes the values.
    ``maxsplit`` behaves like :meth:`str.split` (``-1`` = unlimited).
    """
    fields: list[str] = []
    current: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "\\" and i + 1 < n:
            current.append(line[i + 1])
            i += 2
            continue
        if ch == ":" and (maxsplit < 0 or len(fields) < maxsplit):
            fields.append("".join(current))
            current = []
            i += 1
            continue
        current.append(ch)
        i += 1
    fields.append("".join(current))
    return fields


def _is_connected_state(state: str) -> bool:
    """Whether an nmcli device STATE means the link is genuinely up.

    NetworkManager reports ``connected`` for devices it manages itself, but
    ``connected (externally)`` when another manager owns the link — e.g.
    systemd-networkd configuring eth0 from the netboot kernel's ``ip=dhcp``
    parameter.  Both are real upstream connectivity; an exact
    ``state == "connected"`` match misses the external case and reports a
    healthy link as disconnected (triggering the captive-portal AP fallback).
    """
    return state == "connected" or state.startswith("connected ")


def is_wifi_radio_enabled() -> bool:
    """Check whether the Wi-Fi radio is enabled at the OS level.

    Returns False if Wi-Fi has been disabled via rfkill, raspi-config,
    or ``nmcli radio wifi off``.  The wlan0 interface may still exist
    but will show as "unavailable" in device status.

    This is a READ-ONLY status check and deliberately fails open (returns
    True when nmcli is unavailable) so a status request never blocks the
    user.  Do NOT use it to gate a mutation — use :func:`set_wifi_radio`,
    which reports the real command result.
    """
    try:
        result = subprocess.run(
            ["nmcli", "-t", "radio", "wifi"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.stdout.strip() == "enabled"
    except Exception:
        logger.debug("Wi-Fi radio check failed", exc_info=True)
        # If we can't determine, assume enabled (don't block the user)
        return True


def _find_rfkill_binary() -> str | None:
    """Resolve the absolute path to ``rfkill``, or None when not installed.

    The binary is package-installed at ``/usr/sbin/rfkill``, which is NOT on the
    PATH of a non-login shell (how systemd invokes the backend).  A bare
    ``command -v rfkill`` therefore fails on a perfectly healthy install, so the
    well-known locations are probed explicitly before falling back to PATH.

    This was the root cause of a silent WiFi-enablement failure: the guard
    failed, the step was skipped, and nothing was even logged.  Never replace
    this with a bare ``command -v rfkill``.
    """
    for candidate in ("/usr/sbin/rfkill", "/sbin/rfkill", "/usr/bin/rfkill", "/bin/rfkill"):
        if os.access(candidate, os.X_OK):
            return candidate
    found = shutil.which("rfkill")
    return found or None


def set_wifi_radio(enabled: bool) -> bool:
    """Enable or disable the Wi-Fi radio at the OS level.

    Returns True when the requested state was reached, False otherwise.  Unlike
    :func:`is_wifi_radio_enabled` this reports real failures rather than failing
    open — callers use the result to decide whether to persist a first-run
    marker, so a transient nmcli failure must be detectable.

    Enabling is deliberately THREE steps, in this order:

      1. ``rfkill unblock wifi`` / ``unblock wlan`` — clears a software RF-kill
         block.  A Raspberry Pi Imager image whose WiFi was disabled at imaging
         time arrives in exactly this state (``nmcli radio`` shows
         ``WIFI-HW=enabled WIFI=disabled``), and step 2 alone does NOT clear it.
         Both type names are unblocked: ``wifi`` is an alias that some builds
         resolve only to the wlan type, while ``wlan`` is the raw sysfs type.
      2. ``nmcli radio wifi on`` — re-enables the NetworkManager radio.
      3. ``nmcli device set wlan0 managed yes`` — re-adopts a device that was
         marked unmanaged while blocked.  Without this the radio reads as on but
         no connection is possible.

    Disabling is a single ``nmcli radio wifi off``; NetworkManager persists that
    choice itself, so nothing else is required (and nothing is written to
    config).

    All commands run via ``sudo -n`` — the backend service is unprivileged and
    relies on a NOPASSWD sudoers entry, the same mechanism as AP mode control.
    ``-n`` keeps this non-interactive: it fails fast instead of hanging on a
    password prompt in a daemonised process.
    """
    from metixel.shared.subprocess import run_sudo

    if not enabled:
        try:
            result = run_sudo(["nmcli", "radio", "wifi", "off"], timeout=10)
        except Exception:
            logger.warning("Wi-Fi radio disable failed", exc_info=True)
            return False
        if result.returncode != 0:
            logger.warning(
                "Wi-Fi radio disable returned rc=%d: %s",
                result.returncode,
                (result.stderr or "").strip()[-200:],
            )
            return False
        logger.info("Wi-Fi radio disabled")
        return True

    # ── Enable: rfkill unblock → radio on → device managed ─────────────
    rfkill_bin = _find_rfkill_binary()
    if rfkill_bin is None:
        # Not fatal: a device with no rfkill radio has nothing to unblock.
        # Logged at debug because a machine with no WiFi at all is normal.
        logger.debug("rfkill binary not found — skipping unblock")
    else:
        for radio_type in ("wifi", "wlan"):
            try:
                run_sudo([rfkill_bin, "unblock", radio_type], timeout=10)
            except Exception:
                # Best effort: a missing radio type is not an error, and the
                # nmcli step below is the one that actually matters.
                logger.debug("rfkill unblock %s failed", radio_type, exc_info=True)

    try:
        result = run_sudo(["nmcli", "radio", "wifi", "on"], timeout=10)
    except Exception:
        logger.warning("Wi-Fi radio enable failed", exc_info=True)
        return False
    if result.returncode != 0:
        logger.warning(
            "Wi-Fi radio enable returned rc=%d: %s",
            result.returncode,
            (result.stderr or "").strip()[-200:],
        )
        return False

    # Best effort — this only matters on a device that was blocked while
    # NetworkManager marked the interface unmanaged, which is rare enough that
    # a failure here must not report the whole enable as failed.
    if is_wifi_hardware_present():
        try:
            run_sudo(["nmcli", "device", "set", "wlan0", "managed", "yes"], timeout=10)
        except Exception:
            logger.debug("Could not set wlan0 managed", exc_info=True)

    logger.info("Wi-Fi radio enabled")
    return True


def ap_ssid_for_mac(mac: str) -> str:
    """Return the AP SSID for a Wi-Fi MAC address.

    ``Metixel-Setup-A1B2C3`` — the last 6 hex digits of the adapter's MAC,
    uppercase and with separators stripped.  Two frames in the same house
    therefore broadcast distinguishable names instead of two identical
    ``Metixel-Setup`` entries.

    Falls back to the bare :data:`AP_SSID_BASE` when *mac* has fewer than 6
    usable hex digits, so an unreadable MAC degrades to the old name rather
    than producing a truncated or empty one.

    This is the SINGLE definition of the name.  ``scripts/reconcile.sh``
    renders the same string into ``hostapd.conf`` using ``sed`` (it cannot
    import Python), so the two implementations are guarded against drift by
    ``testing/unit_tests/backend/test_ap_identity.py`` — which builds the
    expected SSID the same way the shell does and compares.
    """
    digits = "".join(c for c in mac if c in "0123456789abcdefABCDEF").upper()
    if len(digits) < 6:
        return AP_SSID_BASE
    return f"{AP_SSID_BASE}-{digits[-6:]}"


def _read_wifi_mac(device: str = "wlan0") -> str:
    """Read the MAC address of *device* from sysfs, or "" when unavailable.

    Read from ``/sys/class/net/<dev>/address`` rather than ``ip link`` so this
    works in a hardened unit without ``/usr/sbin`` on ``PATH`` and without
    spawning a process.  The permanent address (``address``) is used in
    preference to ``addr_assign_type``-varying values so the SSID is stable
    across reboots and re-flashes of the same board.
    """
    try:
        with open(f"/sys/class/net/{device}/address", encoding="ascii") as fh:
            return fh.read().strip()
    except OSError:
        logger.debug("Could not read MAC for %s", device, exc_info=True)
        return ""


def ap_ssid() -> str:
    """The SSID the AP will broadcast on this device.

    Derived from the live wlan0 MAC, matching what ``reconcile.sh`` renders
    into ``hostapd.conf`` on this same board.  Used for the on-screen PIN
    message and the web UI.

    CAVEAT: this is derived, not read back.  An SD card moved between boards
    keeps the PREVIOUS board's ``hostapd.conf`` until reconcile.sh next runs on
    an install/update, so the name broadcast can differ from the name shown
    here.  Reading the file back was tried and rejected: it is ``0600 root:root``
    (hostapd runs as root) and the backend runs as ``pi``, so loosening the mode
    or shelling out to ``sudo`` were the only ways to make it work — both worse
    than this known, self-correcting mismatch.  The UI therefore labels the
    name as "typically" to avoid asserting an exact string it cannot verify.
    """
    return ap_ssid_for_mac(_read_wifi_mac())


def has_saved_wifi_networks() -> bool:
    """Check whether any Wi-Fi networks are saved/configured for auto-connect.

    Returns True if NetworkManager has at least one saved Wi-Fi connection
    (regardless of whether it's currently in range).
    """
    try:
        result = subprocess.run(
            ["nmcli", "-t", "-f", "NAME,TYPE", "connection", "show"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        for line in result.stdout.strip().splitlines():
            parts = _split_terse(line)
            if len(parts) >= 2 and parts[1] == "wifi":
                return True
        return False
    except Exception:
        logger.debug("Saved Wi-Fi check failed", exc_info=True)
        return False


def is_wifi_hardware_present() -> bool:
    """Check whether WiFi hardware exists on this device.

    Returns False on models without built-in WiFi (e.g. Pi 2) or when
    the interface is absent.  The controller uses this to skip AP
    activation entirely rather than retrying indefinitely on devices
    that can never create an access point.
    """
    try:
        result = subprocess.run(
            ["ip", "link", "show", "wlan0"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return "wlan0:" in result.stdout
    except Exception:
        return False


def is_connected() -> bool:
    """Quick check: do we have a real network connection?

    Returns True if any non-loopback interface is connected AND has an IP
    that is NOT on the AP subnet (192.168.42.x).  The AP's own static IP
    is not a real upstream connection.

    On exception (e.g. nmcli timeout under heavy system load), returns
    ``True`` — assume connected rather than falsely activating AP fallback.
    The monitor re-checks every 10 s and will self-correct when nmcli
    becomes responsive again.
    """
    try:
        result = subprocess.run(
            ["nmcli", "-t", "-f", "DEVICE,STATE", "device", "status"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        for line in result.stdout.strip().splitlines():
            parts = _split_terse(line)
            if len(parts) >= 2:
                dev, state = parts[0], parts[1]
                # Exclude the AP's own IP — 192.168.42.x is the
                # captive portal subnet, not a real upstream link.
                if dev != "lo" and _is_connected_state(state) and _interface_has_real_ip(dev):
                    return True
        return False
    except Exception:
        logger.debug("is_connected() check failed — assuming connected", exc_info=True)
        return True


def is_ethernet_connected() -> bool:
    """Check specifically for an active Ethernet connection.

    Uses nmcli but only queries Ethernet devices — safe to call
    alongside an up AP (a different radio/bus), unlike WiFi checks
    which are blocked while hostapd is broadcasting.
    """
    try:
        result = subprocess.run(
            ["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "device", "status"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        for line in result.stdout.strip().splitlines():
            parts = _split_terse(line)
            if len(parts) >= 3 and parts[1] == "ethernet" and _is_connected_state(parts[2]):
                return True
        return False
    except Exception:
        return False


def is_wifi_connected() -> bool:
    """Check specifically whether the Wi-Fi interface (wlan0) is connected.

    Unlike :func:`is_connected` (which considers any interface, including
    Ethernet), this only reports the Wi-Fi link.  Used by the controller in
    functional-test mode so a live Ethernet uplink doesn't mask a broken
    Wi-Fi connection.
    """
    try:
        result = subprocess.run(
            ["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "device", "status"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        for line in result.stdout.strip().splitlines():
            parts = _split_terse(line)
            if len(parts) >= 3 and parts[1] == "wifi" and _is_connected_state(parts[2]):
                return True
        return False
    except Exception:
        return False


def _interface_has_real_ip(device: str) -> bool:
    """Check whether *device* has an IP outside the AP captive-portal subnet."""
    try:
        ip_result = subprocess.run(
            ["nmcli", "-t", "-f", "IP4.ADDRESS", "device", "show", device],
            capture_output=True,
            text=True,
            timeout=5,
        )
        for line in ip_result.stdout.strip().splitlines():
            if line.startswith("IP4.ADDRESS["):
                val = _split_terse(line, 1)[-1].split("/")[0].strip()
                if val and not val.startswith(AP_SUBNET_PREFIX):
                    return True
        return False
    except Exception:
        return True  # If we can't check, assume it's real (don't block)


def pre_scan_for_ap() -> None:
    """Scan for networks BEFORE activating AP mode.

    Call this while wlan0 is still in managed mode (before hostapd
    takes over).  Results are cached for 5 minutes and served to the
    captive portal without dropping connected clients.
    """
    global _cached_scan, _cached_scan_time
    try:
        subprocess.run(
            ["nmcli", "device", "wifi", "rescan"],
            capture_output=True,
            timeout=10,
        )
        time.sleep(10.0)
        networks = _parse_scan_results()
        if networks:
            _cached_scan = networks
            _cached_scan_time = time.monotonic()
            logger.info("Pre-scan cached %d network(s) for captive portal", len(networks))
    except Exception:
        logger.warning("Pre-scan for AP failed", exc_info=True)


def scan_networks() -> list[dict[str, Any]]:
    """Scan for visible Wi-Fi networks.

    When the AP is active, returns cached pre-scan data (the Pi's WiFi
    chip can't scan while in AP mode).  When the AP is not active,
    performs a live scan.

    Returns a list of dicts with keys:
        ssid, signal (0-100), security (e.g. "WPA2"), freq (MHz)
    """
    global _cached_scan, _cached_scan_time

    # Serve cached results when AP is active (avoid disconnecting clients).
    # NEVER do a live scan while the AP is broadcasting — it tears down
    # hostapd, drops connected clients, and kills the captive portal.
    # Pre-scan data (captured before AP activation) is served indefinitely.
    if is_ap_mode_active():
        if _cached_scan:
            logger.debug("Serving %d cached scan result(s)", len(_cached_scan))
        return list(_cached_scan) if _cached_scan else []

    # AP is NOT active — safe to do a live scan
    try:
        subprocess.run(
            ["nmcli", "device", "wifi", "rescan"],
            capture_output=True,
            timeout=10,
        )
        time.sleep(10.0)
        networks = _parse_scan_results()
        # Update cache
        if networks:
            _cached_scan = networks
            _cached_scan_time = time.monotonic()
        return networks
    except Exception:
        logger.warning("Wi-Fi scan failed", exc_info=True)
        return list(_cached_scan) if _cached_scan else []


def _parse_scan_results() -> list[dict[str, Any]]:
    """Parse nmcli wifi list output into a list of network dicts."""
    result = subprocess.run(
        ["nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY,FREQ", "device", "wifi", "list"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    networks: list[dict[str, Any]] = []
    seen: set[str] = set()
    for line in result.stdout.strip().splitlines():
        if not line:
            continue
        parts = _split_terse(line)
        if len(parts) < 2:
            continue
        ssid = parts[0].strip()
        if not ssid or ssid in seen:
            continue
        seen.add(ssid)
        try:
            signal = int(parts[1]) if len(parts) > 1 else 0
        except (ValueError, IndexError):
            signal = 0
        security = parts[2].strip() if len(parts) > 2 else ""
        try:
            freq = int(parts[3]) if len(parts) > 3 else 0
        except (ValueError, IndexError):
            freq = 0
        networks.append(
            {
                "ssid": ssid,
                "signal": signal,
                "security": security,
                "freq": freq,
            }
        )
    networks.sort(key=lambda n: n["signal"], reverse=True)
    return networks


#: Cached result of the nmcli ``--passwd-file`` capability probe (None = unknown).
_PASSWD_FILE_SUPPORT: bool | None = None


def _nmcli_supports_passwd_file() -> bool:
    """Return whether the installed nmcli accepts the global ``--passwd-file`` option.

    ``--passwd-file`` (which lets us hand the WPA passphrase to nmcli without
    putting it in argv) is only present on newer NetworkManager builds.  On
    builds like nmcli 1.52.x the option is rejected with ``Option
    '--passwd-file' is unknown`` — which made every captive-portal reconnect
    fail.  We probe once and cache the result; a probe failure defaults to
    False so the (working) inline fallback is used.
    """
    global _PASSWD_FILE_SUPPORT
    if _PASSWD_FILE_SUPPORT is not None:
        return _PASSWD_FILE_SUPPORT
    supported = False
    try:
        result = subprocess.run(
            ["nmcli", "--passwd-file", os.devnull, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        err = (result.stderr or "").lower()
        # Supported builds print the version (or a different, option-accepting
        # error); unsupported ones explicitly reject the option.
        supported = "unknown option" not in err and "--passwd-file" not in err
    except Exception:  # noqa: BLE001 — nmcli may be missing entirely
        supported = False
    _PASSWD_FILE_SUPPORT = supported
    if not supported:
        logger.warning(
            "nmcli does not support --passwd-file on this build — Wi-Fi "
            "passphrases will be passed via argv (visible in ps). Consider "
            "upgrading NetworkManager."
        )
    return supported


def _inline_password_args(args: list[str], password: str) -> list[str]:
    """Build nmcli args that pass the passphrase inline (no ``--passwd-file``).

    nmcli accepts the secret differently per subcommand:
    * ``device wifi connect <ssid>`` → append ``password <pw>``
    * ``connection add ...`` → append ``wifi-sec.psk <pw>``
    * ``connection up <con>`` → no secret argument needed (profile has it)
    """
    if "device" in args and "wifi" in args and "connect" in args:
        return [*args, "password", password]
    if args[0:2] == ["connection", "add"]:
        return [*args, "wifi-sec.psk", password]
    if args[0:2] == ["connection", "up"]:
        return args
    # Unknown command — best-effort inline secret.
    return [*args, "password", password]


def _nmcli_with_password(
    args: list[str], password: str, timeout: float
) -> subprocess.CompletedProcess[str]:
    """Run ``sudo nmcli <args>``, passing a Wi-Fi passphrase without breaking.

    When the installed nmcli supports ``--passwd-file`` the passphrase is
    written to a 0600 temp file and handed to nmcli via that option — so it
    never appears in the process argv (argv is world-readable via
    ``/proc/<pid>/cmdline`` / ``ps``, leaking the secret to any local
    process).  On nmcli builds that reject ``--passwd-file`` (e.g. 1.52.x)
    the secret is passed inline instead, so captive-portal reconnects keep
    working.  The temp file is deleted on every exit path.
    """
    if not password:
        return subprocess.run(
            ["sudo", "nmcli", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    if _nmcli_supports_passwd_file():
        fd, path = tempfile.mkstemp(prefix="metixel-wifi-", suffix=".secret")
        try:
            with os.fdopen(fd, "w") as f:
                # nmcli passwd-file format: ``<setting>.<property>:<value>``
                f.write(f"802-11-wireless-security.psk:{password}\n")
            os.chmod(path, 0o600)
            return subprocess.run(
                ["sudo", "nmcli", "--passwd-file", path, *args],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        finally:
            with contextlib.suppress(OSError):
                os.unlink(path)

    # Fallback: this nmcli build rejects --passwd-file → pass the secret inline.
    return subprocess.run(
        ["sudo", "nmcli", *_inline_password_args(args, password)],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def connect_to_network(ssid: str, password: str) -> tuple[bool, str]:
    """Connect to a Wi-Fi network.

    If the AP is active, stops it and returns wlan0 to NetworkManager
    control before attempting the connection.

    Args:
        ssid: The network SSID.
        password: The WPA2 passphrase (empty for open networks).

    Returns:
        (success, message) tuple.
    """
    if not ssid:
        return False, "SSID is required"

    # If AP is running, stop it so wlan0 can be used for client connection
    ap_was_active = is_ap_mode_active()
    if ap_was_active:
        stop_ap_mode()
        # After leaving AP mode, wlan0 needs a scan to discover networks.
        # Without this, nmcli fails with "No network with SSID 'X' found."
        time.sleep(2.0)
        subprocess.run(
            ["nmcli", "device", "wifi", "rescan"],
            capture_output=True,
            timeout=15,
        )
        time.sleep(3.0)  # Wait for scan results to populate

    try:
        result = _nmcli_with_password(
            ["-w", str(CONNECT_TIMEOUT), "device", "wifi", "connect", ssid],
            password,
            CONNECT_TIMEOUT + 10,
        )
        if result.returncode == 0:
            logger.info("Connected to Wi-Fi network: %s", ssid)
            return True, f"Connected to {ssid}"

        err = result.stderr.strip() or result.stdout.strip() or "Unknown error"
        logger.warning("Failed to connect to %s: %s", ssid, err)

        # Fallback: the one-shot ``device wifi connect`` path is unreliable on
        # some stacks (mixed WPA2/WPA3 routers missing key-mgmt in their beacon;
        # Broadcom brcmfmac reporting generic association failures that NM
        # surfaces as "Secrets were required, but not provided" even though the
        # profile it created holds the correct PSK).  Creating an explicit
        # WPA2-PSK profile instead is strictly more deterministic, so whenever
        # the one-shot fails and we have a password, retry via the profile
        # path.  Only skip when the network genuinely isn't there — retrying a
        # missing SSID can only produce another failure.
        if password and "no network with ssid" not in err.lower():
            logger.info("Retrying with explicit connection profile for %s", ssid)
            success, msg = _connect_with_profile(ssid, password)
            if success:
                return True, msg

        # Restart the AP if the connection failed — otherwise the
        # controller detects the missing AP as a crash, marks
        # AP_EXHAUSTED permanently, and the user is locked out.
        if ap_was_active:
            logger.info("Restarting AP after failed connection attempt")
            start_ap_mode()
        return False, _friendly_error(err)
    except subprocess.TimeoutExpired:
        logger.warning("Connection attempt to %s timed out", ssid)
        if ap_was_active:
            start_ap_mode()
        return False, "Connection timed out — please check the password and try again"
    except Exception:
        logger.exception("Connection attempt to %s failed", ssid)
        if ap_was_active:
            start_ap_mode()
        return False, "Connection failed — please try again"


def forget_network(ssid: str) -> bool:
    """Remove a saved Wi-Fi network from NetworkManager and disconnect."""
    try:
        result = subprocess.run(
            ["nmcli", "-t", "-f", "NAME,UUID", "connection", "show"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        uuid = None
        for line in result.stdout.strip().splitlines():
            parts = _split_terse(line)
            if len(parts) >= 2 and parts[0] == ssid:
                uuid = parts[1]
                break
        if uuid:
            subprocess.run(
                ["sudo", "nmcli", "connection", "delete", uuid],
                capture_output=True,
                timeout=10,
            )
            # Best-effort disconnect of wlan0 to trigger the AP fallback.  This
            # is CLEANUP, not part of the forget itself — the saved profile is
            # already deleted above, so the forget has succeeded.  A slow or
            # hung disconnect (e.g. wlan0 still deactivating, or residue from a
            # recent AP cycle) must NOT report the whole forget as failed.
            try:
                subprocess.run(
                    ["sudo", "nmcli", "device", "disconnect", "wlan0"],
                    capture_output=True,
                    timeout=10,
                )
            except (subprocess.TimeoutExpired, OSError):
                logger.warning(
                    "nmcli device disconnect wlan0 timed out while forgetting "
                    "%s — the profile is deleted; the AP fallback may take "
                    "longer to engage",
                    ssid,
                )
            logger.info("Forgot Wi-Fi network: %s", ssid)
            return True
        logger.debug("No saved connection found for SSID: %s", ssid)
        return False
    except Exception:
        logger.exception("Failed to forget network %s", ssid)
        return False


def get_connection_status() -> dict[str, Any]:
    """Get current network connection status.

    Checks all active interfaces (Wi-Fi and Ethernet) and returns details
    for the primary connected interface.  Wi-Fi is preferred for reporting
    when both are connected.

    Returns a dict with keys:
        connected (bool), interface_type ("wifi" | "ethernet" | ""),
        interface (str, e.g. "wlan0"), ssid (str, Wi-Fi only),
        signal (int 0-100, Wi-Fi only), ip (str)
    """
    status: dict[str, Any] = {
        "connected": False,
        "interface_type": "",
        "interface": "",
        "ssid": "",
        "ip": "",
        "signal": 0,
        "security": "",
        "wifi_radio_enabled": is_wifi_radio_enabled(),
        "has_saved_wifi": has_saved_wifi_networks(),
    }

    try:
        # ── Discover which interfaces are connected ──────────────────
        result = subprocess.run(
            ["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "device", "status"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        connected_ifaces: list[dict[str, str]] = []
        for line in result.stdout.strip().splitlines():
            parts = _split_terse(line)
            if len(parts) >= 3:
                dev, dev_type, state = parts[0], parts[1], parts[2]
                if dev != "lo" and _is_connected_state(state):
                    connected_ifaces.append(
                        {
                            "device": dev,
                            "type": dev_type,
                        }
                    )

        if not connected_ifaces:
            return status

        # Prefer Wi-Fi, fall back to Ethernet
        wifi = next((i for i in connected_ifaces if i["type"] == "wifi"), None)
        eth = next((i for i in connected_ifaces if i["type"] == "ethernet"), None)
        primary = wifi or eth
        if primary is None:
            return status  # Shouldn't happen, but be safe

        status["connected"] = True
        status["interface"] = primary["device"]

        if primary["type"] == "wifi":
            status["interface_type"] = "wifi"
            _fill_wifi_details(status, primary["device"])
        else:
            status["interface_type"] = "ethernet"
            _fill_ethernet_details(status, primary["device"])
    except Exception:
        logger.debug("Connection status check failed", exc_info=True)

    return status


def _fill_wifi_details(status: dict[str, Any], device: str) -> None:
    """Populate Wi-Fi-specific fields (SSID, signal, security) into status."""
    try:
        conn_result = subprocess.run(
            ["nmcli", "-t", "-f", "active,ssid,signal,security", "device", "wifi", "list"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        for line in conn_result.stdout.strip().splitlines():
            parts = _split_terse(line)
            if len(parts) >= 3 and parts[0] == "yes":
                status["ssid"] = parts[1].strip()
                with contextlib.suppress(ValueError, IndexError):
                    status["signal"] = int(parts[2])
                if len(parts) >= 4:
                    status["security"] = parts[3].strip()
                break
    except Exception:
        logger.debug("Wi-Fi detail fetch failed", exc_info=True)

    _fill_ip_address(status, device)


def _fill_ethernet_details(status: dict[str, Any], device: str) -> None:
    """Populate Ethernet-specific fields into status."""
    try:
        # Get the connection name for the Ethernet interface
        conn_result = subprocess.run(
            ["nmcli", "-t", "-f", "GENERAL.CONNECTION", "device", "show", device],
            capture_output=True,
            text=True,
            timeout=5,
        )
        for line in conn_result.stdout.strip().splitlines():
            if line.startswith("GENERAL.CONNECTION:"):
                name = _split_terse(line, 1)[-1].strip()
                if name:
                    status["ssid"] = name  # Reuse ssid field for connection name
                break
    except Exception:
        logger.debug("Ethernet detail fetch failed", exc_info=True)

    _fill_ip_address(status, device)


def _fill_ip_address(status: dict[str, Any], device: str) -> None:
    """Populate the IP address for a given device into status."""
    try:
        ip_result = subprocess.run(
            ["nmcli", "-t", "-f", "IP4.ADDRESS", "device", "show", device],
            capture_output=True,
            text=True,
            timeout=5,
        )
        for line in ip_result.stdout.strip().splitlines():
            if line.startswith("IP4.ADDRESS["):
                val = _split_terse(line, 1)[-1].split("/")[0].strip()
                if val:
                    status["ip"] = val
                    break
    except Exception:
        logger.debug("IP address fetch failed for %s", device, exc_info=True)


def _dnsmasq_dhcp_configured() -> bool:
    """Whether dnsmasq is actually configured to serve the AP's DHCP range.

    This is the guard that was missing when the AP broadcast fine but handed
    out no addresses — ``dnsmasq.service`` reported ``active`` while its config
    contained no ``dhcp-range`` at all, so ``start_ap_mode()`` returned True and
    every client sat at "Obtaining IP address…" forever.

    A running dnsmasq proves nothing on its own: with no ``dhcp-range`` it
    still starts (as a plain DNS forwarder) and still exits 0.  The check is
    therefore on the CONFIGURATION, deliberately:
      * the files dnsmasq will read — ``/etc/dnsmasq.conf`` plus any
        ``/etc/dnsmasq.d/*.conf`` it sources — must contain a ``dhcp-range``;
      * a ``dhcp-range`` is only honoured when its subnet matches the address
        wlan0 actually carries, so the range is checked against AP_SUBNET_PREFIX
        rather than merely being present.
    """
    try:
        import glob

        fragments: list[str] = []
        for path in [DNSMASQ_CONF, *sorted(glob.glob("/etc/dnsmasq.d/*.conf"))]:
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    fragments.extend(fh.read().splitlines())
            except OSError:
                continue

        for raw in fragments:
            line = raw.strip()
            if not line.startswith("dhcp-range="):
                continue
            if AP_SUBNET_PREFIX in line.split("=", 1)[1]:
                return True
        return False
    except Exception:
        # Never let a diagnostic check be the thing that blocks the AP.
        logger.debug("dnsmasq DHCP configuration check failed", exc_info=True)
        return True


def _unit_failure_detail(unit: str) -> str:
    """Return a one-line reason why *unit* is not active, for the log.

    ``systemctl is-active`` only ever answers ``inactive``/``failed`` — it says
    nothing about *why*, which is how this bug stayed invisible: the log read
    "dnsmasq failed to start" while the journal held the actual reason.  Pull
    the last journal line and the ``ExecStart`` status so the cause is in the
    backend log where the user (and a bug report) can see it.
    """
    detail = ""
    try:
        result = subprocess.run(
            ["journalctl", "-u", unit, "-n", "3", "--no-pager", "-o", "cat"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        lines = [ln.strip() for ln in result.stdout.splitlines() if ln.strip()]
        if lines:
            detail = lines[-1][-300:]
    except Exception:
        logger.debug("journalctl lookup failed for %s", unit, exc_info=True)

    if not detail:
        try:
            result = subprocess.run(
                ["systemctl", "show", "-p", "ExecMainStatus", "-p", "Result", unit],
                capture_output=True,
                text=True,
                timeout=5,
            )
            detail = result.stdout.strip().replace("\n", " ")
        except Exception:
            logger.debug("systemctl show failed for %s", unit, exc_info=True)

    return detail


def start_ap_mode() -> bool:
    """Start the access point (hostapd + dnsmasq).

    Releases wlan0 from NetworkManager control, starts hostapd to create
    the AP, then starts dnsmasq for DHCP/DNS.  The services must be
    installed and configured (see ``scripts/reconcile.sh`` §6).

    Returns False if the services are not installed or fail to start.
    """
    try:
        # ── Wait for wlan0 to appear ─────────────────────────────────
        # On a cold boot the Wi-Fi driver may still be initialising when
        # the network monitor fires.  Poll for the interface so we don't
        # fail silently and get locked out by the retry guard.
        wlan_ready = False
        for _ in range(30):  # up to 30 seconds
            try:
                result = subprocess.run(
                    ["ip", "link", "show", "wlan0"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if "wlan0:" in result.stdout:
                    wlan_ready = True
                    break
            except Exception:
                pass
            time.sleep(1.0)
        if not wlan_ready:
            logger.error("wlan0 interface not found — AP mode unavailable")
            return False

        # Verify services are installed before trying to start them
        for unit in (HOSTAPD_UNIT, DNSMASQ_UNIT):
            check = subprocess.run(
                ["systemctl", "list-unit-files", unit],
                capture_output=True,
                text=True,
                timeout=5,
            )
            # systemctl list-unit-files outputs "unit.service enabled" or
            # "unit.service masked" etc.  If the unit isn't found it prints
            # nothing for that line.
            if unit not in check.stdout:
                logger.error(
                    "%s not found — AP mode unavailable. Run: sudo bash %s/scripts/reconcile.sh",
                    unit,
                    live_dir(),
                )
                return False

        # Refuse to broadcast an AP that cannot hand out addresses.  A missing
        # dhcp-range is the one failure that looks like success from every
        # other angle: hostapd beacons, dnsmasq is "active", and the only
        # symptom is the client never getting an IP.  Detected BEFORE hostapd
        # starts so a misconfigured device fails loudly in the log instead of
        # advertising a network that cannot be joined usefully.
        if not _dnsmasq_dhcp_configured():
            logger.error(
                "dnsmasq has no dhcp-range for %s* — refusing to start the AP. "
                "Its configuration is missing or was never reconciled: check %s "
                "and /etc/dnsmasq.d/. Re-run: sudo bash %s/scripts/reconcile.sh",
                AP_SUBNET_PREFIX,
                DNSMASQ_CONF,
                live_dir(),
            )
            return False

        # Release wlan0 from NetworkManager so hostapd can take control.
        # Without this, NM keeps the interface in managed mode and
        # hostapd's AP-ENABLED has no effect (beacons aren't sent).
        subprocess.run(
            ["sudo", "nmcli", "device", "set", "wlan0", "managed", "no"],
            capture_output=True,
            timeout=5,
        )
        subprocess.run(
            ["sudo", "ip", "link", "set", "wlan0", "down"],
            capture_output=True,
            timeout=5,
        )

        # Disable kernel-level WiFi power management BEFORE starting
        # hostapd.  The brcmfmac driver has its own power saving that
        # suppresses beacons when enabled — the AP shows AP-ENABLED
        # but NO-CARRIER and is invisible to phones.  Must happen
        # before hostapd starts so it initialises with beacons on.
        subprocess.run(
            ["sudo", "iw", "dev", "wlan0", "set", "power_save", "off"],
            capture_output=True,
            timeout=5,
        )

        # Bring wlan0 UP before starting hostapd.  On the brcmfmac driver
        # the interface must be up (with power-save off) for hostapd to
        # actually switch it into AP mode — otherwise it stays in managed
        # mode with NO-CARRIER even though hostapd reports AP-ENABLED.
        subprocess.run(
            ["sudo", "ip", "link", "set", "wlan0", "up"],
            capture_output=True,
            timeout=5,
        )
        time.sleep(0.5)

        # Start hostapd — it creates the AP (sets interface to AP mode)
        subprocess.run(
            ["sudo", "systemctl", "start", HOSTAPD_UNIT],
            capture_output=True,
            timeout=10,
        )
        time.sleep(0.5)

        # Verify hostapd started
        result = subprocess.run(
            ["systemctl", "is-active", HOSTAPD_UNIT],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.stdout.strip() != "active":
            logger.error(
                "hostapd failed to start — AP mode unavailable (%s): %s",
                HOSTAPD_CONF,
                _unit_failure_detail(HOSTAPD_UNIT) or "no detail in journal",
            )
            subprocess.run(
                ["sudo", "systemctl", "stop", HOSTAPD_UNIT],
                capture_output=True,
                timeout=5,
            )
            return False

        # Bring up wlan0 with the AP static IP
        subprocess.run(
            ["sudo", "ip", "addr", "add", f"{AP_IP}/24", "dev", "wlan0"],
            capture_output=True,
            timeout=5,
        )
        subprocess.run(
            ["sudo", "ip", "link", "set", "wlan0", "up"],
            capture_output=True,
            timeout=5,
        )

        # Start dnsmasq after wlan0 is up (avoids "interface does not exist")
        subprocess.run(
            ["sudo", "systemctl", "start", DNSMASQ_UNIT],
            capture_output=True,
            timeout=10,
        )
        time.sleep(0.5)

        result = subprocess.run(
            ["systemctl", "is-active", DNSMASQ_UNIT],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.stdout.strip() != "active":
            logger.error(
                "dnsmasq failed to start — AP mode unavailable (%s): %s",
                DNSMASQ_CONF,
                _unit_failure_detail(DNSMASQ_UNIT) or "no detail in journal",
            )
            subprocess.run(
                ["sudo", "systemctl", "stop", HOSTAPD_UNIT, DNSMASQ_UNIT],
                capture_output=True,
                timeout=5,
            )
            return False

        logger.info("AP mode activated: SSID=%s, IP=%s", ap_ssid(), AP_IP)
        return True
    except Exception:
        logger.exception("Failed to start AP mode")
        return False


def stop_ap_mode() -> bool:
    """Stop the access point and restore normal Wi-Fi operation."""
    try:
        subprocess.run(
            ["sudo", "systemctl", "stop", HOSTAPD_UNIT, DNSMASQ_UNIT],
            capture_output=True,
            timeout=10,
        )
        # Remove static IP
        subprocess.run(
            ["sudo", "ip", "addr", "del", f"{AP_IP}/24", "dev", "wlan0"],
            capture_output=True,
            timeout=5,
        )
        # Return wlan0 to NetworkManager control
        subprocess.run(
            ["sudo", "nmcli", "device", "set", "wlan0", "managed", "yes"],
            capture_output=True,
            timeout=5,
        )
        logger.info("AP mode deactivated")
        return True
    except Exception:
        logger.exception("Failed to stop AP mode")
        return False


def is_ap_mode_active() -> bool:
    """Check whether the access point is currently active."""
    try:
        result = subprocess.run(
            ["systemctl", "is-active", HOSTAPD_UNIT],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.stdout.strip() == "active"
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _connect_with_profile(ssid: str, password: str) -> tuple[bool, str]:
    """Connect by creating an explicit connection profile.

    Used as a fallback when the one-shot ``nmcli device wifi connect`` fails.
    Two failure classes motivated this path:

    * Some routers (mixed WPA2/WPA3, certain TP-Link/ASUS models) don't
      advertise key-mgmt in their beacon, causing the one-shot connect to
      fail with "key-mgmt property is missing".
    * On some stacks (e.g. Broadcom brcmfmac on the Pi) the one-shot path
      fails at the association stage and NetworkManager surfaces the generic
      "Secrets were required, but not provided" even though the profile it
      created holds the correct PSK.  An explicit profile avoids that path.

    Creating a profile with explicit WPA2-PSK settings sidesteps both.

    The profile is named with the bare SSID (not a prefixed name) so it
    naturally replaces any orphan ``{ssid}`` profile left behind by a failed
    one-shot connect, and so ``forget_network()`` — which matches the SSID
    exactly — can also remove it.
    """
    con_name = ssid
    with contextlib.suppress(Exception):
        # Remove any stale profile from a previous attempt
        subprocess.run(
            ["sudo", "nmcli", "connection", "delete", con_name],
            capture_output=True,
            timeout=10,
        )

    try:
        _nmcli_with_password(
            [
                "connection",
                "add",
                "type",
                "wifi",
                "con-name",
                con_name,
                "ifname",
                "wlan0",
                "ssid",
                ssid,
                "wifi-sec.key-mgmt",
                "wpa-psk",
            ],
            password,
            15,
        )
        result = _nmcli_with_password(
            ["connection", "up", con_name],
            password,
            CONNECT_TIMEOUT + 10,
        )
        if result.returncode == 0:
            logger.info("Connected to %s via explicit profile", ssid)
            return True, f"Connected to {ssid}"
        else:
            err = result.stderr.strip() or result.stdout.strip() or "Unknown error"
            logger.warning("Profile connection to %s failed: %s", ssid, err)
            # Clean up the failed profile
            subprocess.run(
                ["sudo", "nmcli", "connection", "delete", con_name],
                capture_output=True,
                timeout=10,
            )
            return False, _friendly_error(err)
    except Exception:
        logger.exception("Profile connection to %s failed", ssid)
        return False, "Connection failed — please try again"


def _friendly_error(raw: str) -> str:
    """Convert nmcli error messages into user-friendly strings."""
    raw_lower = raw.lower()
    if "secrets were required but not provided" in raw_lower:
        return "Incorrect password — please try again"
    if "no network with ssid" in raw_lower:
        return "Network not found — it may be out of range"
    if "timeout" in raw_lower or "timed out" in raw_lower:
        return "Connection timed out — please check the password and try again"
    if "already connected" in raw_lower:
        return "Already connected to a network"
    if "key-mgmt" in raw_lower:
        return (
            "Network security type not recognised — the router may use "
            "an unsupported configuration such as WPA3-only"
        )
    # Return first meaningful line of the error
    for line in raw.splitlines():
        line = line.strip()
        if line and "error" in line.lower():
            return line[:200]
    return raw[:200] if raw else "Unknown error"
