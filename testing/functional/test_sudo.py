# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Functional tests: passwordless sudo access on the Pi.

The backend relies on ``sudo -n`` (NOPASSWD) for privileged operations —
Wi-Fi/AP control (nmcli, iw, hostapd/dnsmasq), systemctl, timezone, reboot,
and shutdown.  These tests verify the ``pi`` user can actually run them
without a password prompt.

This is the ONE module the suite deliberately does not skip when the host is
a Pi whose sudo prerequisite is unmet (see ``pytest_collection_modifyitems``).
Gating these tests behind the condition they assert is what let a
passwordless-sudo-less device report 50 green "skipped" tests instead of a
single red failure.
"""

from __future__ import annotations

import subprocess

import pytest

pytestmark = pytest.mark.functional

#: The exact remediation shown on failure — a bare assertion message left the
#: operator guessing at scope, and the wrong scope (blanket NOPASSWD) is a
#: security decision that should not be inferred from a test failure.
_SUDO_HELP = (
    "passwordless sudo is required for the 'pi' user, e.g.\n"
    "    echo 'pi ALL=(ALL) NOPASSWD: ALL' | sudo tee /etc/sudoers.d/010_pi-nopasswd\n"
    "    sudo chmod 440 /etc/sudoers.d/010_pi-nopasswd\n"
    "Verify with: sudo -n true && echo OK"
)


def _run_sudo(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sudo", "-n", *cmd],
        capture_output=True,
        text=True,
        timeout=30,
    )


def _root_is_nfs() -> bool:
    """True if the root filesystem is an NFS mount (a netboot rig).

    Read from ``/proc/mounts`` (no subprocess, no sudo) so it works in any
    shell.  A netboot rig mounts its rootfs over NFS; a real device boots from
    SD-card/eMMC (ext4/fat/etc.).
    """
    try:
        with open("/proc/mounts", encoding="ascii") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 3 and parts[1] == "/":
                    return parts[2] in ("nfs", "nfs4", "nfs4f")
    except OSError:
        pass
    return False


def _failed_unit_names() -> set[str]:
    """Names of the units currently in the failed state (read-only, no sudo)."""
    result = subprocess.run(
        ["systemctl", "--failed", "--plain", "--no-legend", "--no-pager"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    return {line.split()[0] for line in result.stdout.splitlines() if line.strip()}


def _netboot_growfs_degraded() -> bool:
    """True if the system is ``degraded`` ONLY by the netboot growfs artifact.

    On a netboot rig the rootfs is NFS, so ``systemd-growfs-root`` — which grows
    a *block-device* root partition — has nothing to grow and fails at every
    boot, leaving the system ``degraded`` through no fault of the device.  That
    is the benign case :func:`test_sudo_privileged_commands` must tolerate.  On
    block-device hardware growfs succeeds, so a degraded state (or a degraded
    state caused by anything other than growfs alone) is a genuine defect and is
    NOT tolerated.
    """
    return _root_is_nfs() and _failed_unit_names() == {"systemd-growfs-root.service"}


def test_sudo_nopasswd_works() -> None:
    """The pi user must have passwordless sudo (``sudo -n true``).

    Asserts directly rather than taking the ``sudo_ok`` fixture: the fixture
    is truthful, but a failing assertion here names the cause, whereas a
    fixture-consumed boolean hides which command actually failed.
    """
    result = _run_sudo(["true"])
    assert result.returncode == 0, (
        f"sudo -n true failed (rc={result.returncode}): {result.stderr.strip()}\n{_SUDO_HELP}"
    )


@pytest.mark.parametrize(
    "cmd",
    [
        ["systemctl", "is-system-running"],
        ["nmcli", "-t", "general", "status"],
        ["ip", "link", "show"],
        ["timedatectl", "show", "-p", "Timezone"],
    ],
)
def test_sudo_privileged_commands(cmd: list[str]) -> None:
    """Common privileged commands must run under sudo -n without a prompt."""
    result = _run_sudo(cmd)
    if (
        result.returncode != 0
        and cmd == ["systemctl", "is-system-running"]
        and result.stdout.strip() == "degraded"
        and _netboot_growfs_degraded()
    ):
        # ``is-system-running`` exits non-zero whenever the system is not fully
        # "running" — that is the system STATE, not a sudo failure.  The
        # ``degraded`` on stdout proves sudo RAN the command (a sudo failure
        # leaves stdout empty and a password error on stderr).  On a netboot rig
        # the NFS rootfs makes systemd-growfs-root fail at every boot (nothing
        # to grow), which alone leaves the system degraded — a benign artifact,
        # so tolerate it.  Anything else (sudo failure, or a degraded state from
        # a different/other unit) still fails the assertion below.
        return
    assert result.returncode == 0, f"sudo -n {' '.join(cmd)} failed: {result.stderr.strip()}"


def test_sudo_iw_available() -> None:
    """iw (used to disable power-save for AP mode) must be present."""
    result = _run_sudo(["iw", "--version"])
    assert result.returncode == 0, "iw is not installed"


def test_sudo_hostapd_dnsmasq_units_present() -> None:
    """The AP units must exist (even if not running)."""
    for unit in ("hostapd.service", "dnsmasq.service"):
        result = _run_sudo(["systemctl", "list-unit-files", unit])
        assert result.returncode == 0
        assert unit in result.stdout, f"{unit} is not installed"
