# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""``reconcile.sh`` must provision passwordless sudo for the ``pi`` user.

The backend runs as ``pi`` under systemd with no TTY and performs every
privileged action through ``sudo -n`` (``metixel.shared.subprocess.run_sudo``).
Without a NOPASSWD entry those calls fail with "a password is required" and
the feature breaks silently — AP/DHCP, reboot/shutdown, timezone, DDC/CI and
the OTA dependency self-heal all depend on it.

This was never provisioned by any version: the scripts assumed it because
Raspberry Pi OS used to ship ``/etc/sudoers.d/010_pi-nopasswd``, and the Pi
Foundation removed it.  These tests pin the fix (and its safety rails) so it
cannot be dropped again.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "reconcile.sh"


def _host_has_sudoers_dir() -> bool:
    try:
        return Path("/etc/sudoers.d").is_dir()
    except OSError:
        return False


def _host_rule_already_present() -> bool:
    """Whether the rule file exists — False when the host hides it (OSError).

    A host that denies stat inside /etc/sudoers.d also makes reconcile.sh's
    own ``[ -f ]`` test fail, so its dry-run still plans the write — the
    execution test remains valid and must not be skipped.
    """
    try:
        return Path("/etc/sudoers.d/010_pi-nopasswd").exists()
    except OSError:
        return False


@pytest.fixture(scope="module")
def reconcile_text() -> str:
    return SCRIPT.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def reconcile_code(reconcile_text: str) -> str:
    """The script with comment lines stripped.

    The rationale block legitimately *mentions* commands it must never run
    (same convention as ``test_first_run_wifi_radio.py``).
    """
    return "\n".join(
        line for line in reconcile_text.splitlines() if not line.lstrip().startswith("#")
    )


class TestSudoersRuleIsProvisioned:
    def test_writes_the_nopasswd_rule(self, reconcile_code: str) -> None:
        assert "pi ALL=(ALL) NOPASSWD: ALL" in reconcile_code

    def test_targets_the_standard_conventional_path(self, reconcile_code: str) -> None:
        """``010_pi-nopasswd`` is the name the Pi ecosystem already uses.

        Keeping the conventional path means an image that *does* still ship the
        old file converges to the same state as one that does not, and nothing
        else on the device needs to learn a Metixel-specific name.
        """
        assert "/etc/sudoers.d/010_pi-nopasswd" in reconcile_code

    def test_installs_with_mode_0440(self, reconcile_code: str) -> None:
        """sudo refuses to read a sudoers.d file that is group/other-writable.

        ``install -m 0440`` is what enforces that, so a refactor to a plain
        redirect would silently stop taking effect.
        """
        assert re.search(r"install\s+-m\s+0440", reconcile_code)

    def test_visudo_validates_before_installing(self, reconcile_code: str) -> None:
        """A malformed file in /etc/sudoers.d can lock out sudo entirely."""
        assert "visudo -c -f" in reconcile_code

    def test_rolls_back_if_the_directory_becomes_invalid(self, reconcile_code: str) -> None:
        """Re-validate in place and remove the file if sudo is now broken.

        ``/etc/sudoers`` may ``#includedir`` this directory, in which case a
        bad file here breaks sudo for every user — not just pi.
        """
        # The bare "--c" check (no -f) validates the whole sudoers tree.
        assert re.search(r"visudo -c(\s|$)", reconcile_code)
        assert re.search(r"rm -f \"\$\{SUDOERS_FILE\}\"", reconcile_code)

    def test_requires_the_pi_user_to_exist(self, reconcile_code: str) -> None:
        """Never write a rule for a user that is not on the device."""
        assert re.search(r"id -u pi", reconcile_code)


class TestSudoersBlockStaysSafe:
    def test_does_not_touch_the_user_owned_radio(self, reconcile_code: str) -> None:
        """Guard the rule-16 exception: adding sudo must not re-add the radio block."""
        assert "rfkill unblock" not in reconcile_code
        assert "nmcli radio wifi on" not in reconcile_code

    @pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
    @pytest.mark.skipif(
        not _host_has_sudoers_dir(),
        reason="/etc/sudoers.d absent on this host — the dry-run would skip the rule",
    )
    @pytest.mark.skipif(
        _host_rule_already_present(),
        reason="host already carries the rule — dry-run reports it converged, not a write",
    )
    def test_sudoers_write_is_planned_exactly_once_per_run(self, tmp_path: Path) -> None:
        """Rule 9: the sudoers file is written at most once per run, never
        from a polling loop or a retry.

        Executed, not grepped: ``reconcile.sh --dry-run`` runs for real (with
        a fake ``id`` on PATH so the ``pi``-user guard passes) and the sudoers
        write must be planned EXACTLY ONCE.  Wrapping the write in any loop —
        ``for``, ``while``, ``until``, a retry construct — would print the
        plan once per iteration and fail here; removing the write fails the
        lower bound.  (A source grep cannot make that claim: the script
        legitimately contains ``for arg in "$@"``, the data-tree loop and a
        ``while`` in the ancestor walk, none of which touch sudoers.)
        """
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        fake_id = bin_dir / "id"
        fake_id.write_text(
            '#!/bin/sh\nif [ "$1" = "-u" ]; then echo 0; fi\nexit 0\n',
            encoding="utf-8",
        )
        fake_id.chmod(0o755)

        install_root = tmp_path / "install"
        (install_root / "data").mkdir(parents=True)

        env = dict(os.environ)
        env["PATH"] = f"{bin_dir}:{env['PATH']}"
        env["METIXEL_INSTALL_ROOT"] = str(install_root)
        result = subprocess.run(
            ["bash", str(SCRIPT), "--dry-run", "--offline"],
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
        )
        assert result.returncode == 0, result.stdout + result.stderr

        plans = result.stdout.count("[dry-run] write /etc/sudoers.d/010_pi-nopasswd")
        assert plans == 1, (
            f"expected exactly one sudoers write plan per run, got {plans}\n{result.stdout}"
        )


class TestScriptIsSyntacticallyValid:
    def test_bash_syntax_check_passes(self) -> None:
        """A syntax error here would abort every install and OTA."""
        result = subprocess.run(
            ["bash", "-n", str(SCRIPT)],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr

    def test_section_numbers_are_sequential(self, reconcile_text: str) -> None:
        """Sections must be uniquely and consecutively numbered.

        The boot-config section was renumbered after inserting sudoers; a
        duplicate or skipped number is a real (if cosmetic) regression because
        the rationale comments cross-reference sections by number.
        """
        numbers = [int(n) for n in re.findall(r"^# (\d+)\. ", reconcile_text, flags=re.MULTILINE)]
        assert numbers == list(range(1, len(numbers) + 1)), f"gaps or dups: {numbers}"
