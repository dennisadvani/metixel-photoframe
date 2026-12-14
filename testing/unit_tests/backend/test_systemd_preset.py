# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""``scripts/systemd_preset.sh`` — the declaration a disable has to have.

``systemctl disable`` removes a symlink; a systemd preset application puts it
back.  On the first boot of an image whose ``/etc/machine-id`` is empty PID 1 logs
``Detected first boot`` and populates /etc from unit presets *before* it queues the
boot transaction, and a unit named in no preset file takes systemd's default
preset: ``enable``.  Measured on a rig frame from an image that had passed every
``verify-image.sh`` check — the exported tree shipped nginx/hostapd/dnsmasq
disabled with no wants links, and 4 s into its first boot all three were
``enabled``: nginx held :80 with its own placeholder page instead of the dashboard,
and hostapd put wlan0 into AP mode on a frame nobody had asked to run a hotspot.

These tests drive the REAL write path, because the file content is the host state:

* ownership — nginx.service belongs to ``nginx_apply.sh``, hostapd/dnsmasq to
  ``reconcile.sh`` §6, and neither call may erase the other's declaration;
* a flip replaces the directive in place — systemd takes the LAST match in a preset
  file, so an accumulated opposite line is a live defect;
* idempotence — every update re-runs the callers, and a file that churned on each
  one would be SD-card wear for nothing (AGENTS.md rule 9);
* the reporting protocol (``unchanged`` / ``changed <n>``) the callers print from,
  so they never re-derive the decision and disagree with it.

The script writes through the ``METIXEL_SYSTEMD_PRESET_DIR`` seam, so no privileges
and no real systemd are involved; the on-device behaviour (``systemctl preset``
honouring the declaration) is covered by ``testing/functional/test_ssl.py`` and the
first-boot rig scenario in ``testing/pi/test_new_image.py``.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "systemd_preset.sh"
PRESET_NAME = "99-metixel.preset"


@pytest.fixture
def preset_dir(tmp_path: Path) -> Path:
    """The seam directory the script is pointed at (it creates the file itself)."""
    return tmp_path / "system-preset"


@pytest.fixture
def preset_file(preset_dir: Path) -> Path:
    return preset_dir / PRESET_NAME


def _run(*args: str, preset_dir: Path) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["METIXEL_SYSTEMD_PRESET_DIR"] = str(preset_dir)
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )


def _directives(preset_file: Path) -> list[str]:
    """Only the ``enable``/``disable`` lines: a preset file also carries comments."""
    lines = preset_file.read_text(encoding="utf-8").splitlines()
    return [line for line in lines if line.startswith(("enable ", "disable "))]


class TestWhereItWrites:
    """The file has to be in the directory systemd reads, under our name."""

    def test_production_paths(self) -> None:
        script = SCRIPT.read_text(encoding="utf-8")
        assert 'PRESET_DIR="${METIXEL_SYSTEMD_PRESET_DIR:-/etc/systemd/system-preset}"' in script
        assert f'PRESET_FILE="${{PRESET_DIR}}/{PRESET_NAME}"' in script
        # /etc/systemd/system-preset is the highest-priority preset directory and
        # 99- sorts after Debian's own 90-systemd.preset.
        assert "/etc/systemd/system-preset" in script
        assert "90-systemd.preset" in script

    def test_creates_the_file_with_the_directive_and_a_marker(
        self, preset_dir: Path, preset_file: Path
    ) -> None:
        result = _run("disable", "hostapd", preset_dir=preset_dir)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "changed 1"
        text = preset_file.read_text(encoding="utf-8")
        assert "disable hostapd.service" in text
        # A reader must know not to hand-edit it.
        assert "GENERATED FILE" in text
        assert "scripts/systemd_preset.sh" in text
        assert preset_file.stat().st_mode & 0o777 == 0o644

    def test_writes_its_own_directory(self, preset_dir: Path, preset_file: Path) -> None:
        """The seam directory need not pre-exist (an image build creates it here)."""
        assert not preset_dir.exists()
        assert _run("disable", "dnsmasq", preset_dir=preset_dir).returncode == 0
        assert preset_file.is_file()

    def test_it_is_the_only_script_that_writes_the_file(self) -> None:
        """One writer of the preset file.  A second one would erase the other's lines.

        Comments naming the path are welcome — that is how a reader finds the owner.
        Only ``systemd_preset.sh`` may hold the path or write to it.
        """

        def writes_the_file(script: Path) -> bool:
            code = [
                line
                for line in script.read_text(encoding="utf-8").splitlines()
                if not line.lstrip().startswith("#")
            ]
            joined = "\n".join(code)
            return PRESET_NAME in joined or "systemd/system-preset" in joined

        named = sorted(
            p.name for p in sorted((REPO_ROOT / "scripts").glob("*.sh")) if writes_the_file(p)
        )
        assert named == ["systemd_preset.sh"], f"{named} write the preset file outside its owner"


class TestPerUnitOwnership:
    """nginx_apply.sh and reconcile.sh share the file without fighting over it."""

    def test_a_second_call_keeps_the_first_units(self, preset_dir: Path, preset_file: Path) -> None:
        assert _run("disable", "nginx.service", preset_dir=preset_dir).returncode == 0
        result = _run("disable", "hostapd", "dnsmasq", preset_dir=preset_dir)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "changed 2"
        assert _directives(preset_file) == [
            "disable nginx.service",
            "disable hostapd.service",
            "disable dnsmasq.service",
        ]

    def test_an_enable_for_one_unit_leaves_the_others_disabled(
        self, preset_dir: Path, preset_file: Path
    ) -> None:
        _run("disable", "nginx.service", "hostapd", preset_dir=preset_dir)
        assert _run("enable", "nginx.service", preset_dir=preset_dir).returncode == 0
        text = preset_file.read_text(encoding="utf-8")
        assert "enable nginx.service" in text
        assert "disable nginx.service" not in text
        assert "disable hostapd.service" in text

    def test_reconciles_the_units_it_owns_in_one_call(
        self, preset_dir: Path, preset_file: Path
    ) -> None:
        """What reconcile.sh §6 actually asks for, verbatim."""
        result = _run("disable", "hostapd", "dnsmasq", preset_dir=preset_dir)
        assert result.returncode == 0, result.stderr
        directives = _directives(preset_file)
        assert "disable hostapd.service" in directives
        assert "disable dnsmasq.service" in directives


class TestDirectiveIntegrity:
    """systemd honours the LAST match, so stale or duplicate lines are defects."""

    def test_second_identical_call_is_a_no_op(self, preset_dir: Path, preset_file: Path) -> None:
        first = _run("disable", "hostapd", preset_dir=preset_dir)
        before = preset_file.read_bytes()
        mtime = preset_file.stat().st_mtime_ns
        second = _run("disable", "hostapd", preset_dir=preset_dir)
        assert first.stdout.strip() == "changed 1"
        assert second.stdout.strip() == "unchanged"
        assert preset_file.read_bytes() == before
        # No rewrite: a caller running on every update must not churn the file.
        assert preset_file.stat().st_mtime_ns == mtime

    def test_flipping_a_unit_replaces_the_directive_in_place(
        self, preset_dir: Path, preset_file: Path
    ) -> None:
        _run("disable", "nginx.service", preset_dir=preset_dir)
        result = _run("enable", "nginx.service", preset_dir=preset_dir)
        assert result.stdout.strip() == "changed 1"
        directives = _directives(preset_file)
        assert directives.count("enable nginx.service") == 1
        assert "disable nginx.service" not in directives

    def test_a_stale_opposite_line_is_removed(self, preset_dir: Path, preset_file: Path) -> None:
        """A hand-edited file with both directives must collapse to the requested one."""
        preset_file.parent.mkdir(parents=True, exist_ok=True)
        preset_file.write_text(
            "# hand-written\nenable nginx.service\ndisable nginx.service\n",
            encoding="utf-8",
        )
        assert _run("disable", "nginx.service", preset_dir=preset_dir).returncode == 0
        directives = _directives(preset_file)
        assert directives == ["disable nginx.service"]
        assert "# hand-written" in preset_file.read_text(encoding="utf-8")

    def test_duplicate_directives_for_one_unit_collapse(
        self, preset_dir: Path, preset_file: Path
    ) -> None:
        preset_file.parent.mkdir(parents=True, exist_ok=True)
        preset_file.write_text(
            "disable nginx.service\ndisable nginx.service\nenable hostapd.service\n",
            encoding="utf-8",
        )
        assert _run("disable", "nginx.service", preset_dir=preset_dir).returncode == 0
        directives = _directives(preset_file)
        assert directives.count("disable nginx.service") == 1
        assert "enable hostapd.service" in directives

    def test_lines_it_does_not_own_survive_verbatim(
        self, preset_dir: Path, preset_file: Path
    ) -> None:
        preset_file.parent.mkdir(parents=True, exist_ok=True)
        seed = "# someone else's preset file\nenable ssh.service\n\ndisable bluetooth.service\n"
        preset_file.write_text(seed, encoding="utf-8")
        assert _run("disable", "hostapd", preset_dir=preset_dir).returncode == 0
        text = preset_file.read_text(encoding="utf-8")
        for line in seed.splitlines():
            assert line in text
        assert "disable hostapd.service" in text


class TestNamesAndUsage:
    def test_bare_unit_names_gain_the_service_suffix(
        self, preset_dir: Path, preset_file: Path
    ) -> None:
        """Preset files are matched on the FULL unit name."""
        assert _run("disable", "hostapd", preset_dir=preset_dir).returncode == 0
        assert "disable hostapd.service" in _directives(preset_file)

    def test_other_unit_suffixes_are_left_alone(self, preset_dir: Path, preset_file: Path) -> None:
        assert (
            _run("disable", "logrotate.timer", "resolv.conf", preset_dir=preset_dir).returncode == 0
        )
        directives = _directives(preset_file)
        assert "disable logrotate.timer" in directives
        assert "disable resolv.conf" in directives
        assert "logrotate.timer.service" not in directives

    def test_accepts_colons_and_instance_names(self, preset_dir: Path, preset_file: Path) -> None:
        assert (
            _run("disable", "serial-getty@ttyAMA0.service", preset_dir=preset_dir).returncode == 0
        )
        assert "disable serial-getty@ttyAMA0.service" in _directives(preset_file)

    def test_rejects_a_unit_name_with_shell_metacharacters(
        self, preset_dir: Path, preset_file: Path
    ) -> None:
        for bad in (
            "nginx; rm -rf /",
            "nginx$(id)",
            "nginx `id`",
            "nginx|tee",
            "nginx&",
            "nginx *",
            "nginx/../x",
        ):
            result = _run("disable", bad, preset_dir=preset_dir)
            assert result.returncode == 1, f"{bad!r} was accepted"
            assert "unacceptable unit name" in result.stderr
        assert not preset_file.exists(), "a rejected invocation must not write the file"

    def test_requires_a_verb(self, preset_dir: Path) -> None:
        result = _run("hostapd", preset_dir=preset_dir)
        assert result.returncode == 1
        assert "no verb" in result.stderr

    def test_requires_units(self, preset_dir: Path) -> None:
        result = _run("disable", preset_dir=preset_dir)
        assert result.returncode == 1
        assert "no units" in result.stderr

    def test_rejects_two_verbs(self, preset_dir: Path) -> None:
        result = _run("enable", "disable", "hostapd", preset_dir=preset_dir)
        assert result.returncode == 1
        assert "two verbs" in result.stderr

    def test_rejects_an_unknown_flag(self, preset_dir: Path) -> None:
        result = _run("disable", "hostapd", "--now", preset_dir=preset_dir)
        assert result.returncode == 1
        assert "unknown argument" in result.stderr

    def test_dry_run_plans_without_writing(self, preset_dir: Path, preset_file: Path) -> None:
        result = _run("--dry-run", "disable", "hostapd", preset_dir=preset_dir)
        assert result.returncode == 0
        assert result.stdout.strip() == "changed 1"
        assert not preset_file.exists()

    def test_help_exits_cleanly(self, preset_dir: Path) -> None:
        result = _run("--help", preset_dir=preset_dir)
        assert result.returncode == 0
        assert "Usage:" in result.stdout
        assert "Exit codes:" in result.stdout


class TestCallersUseIt:
    """Both owners must go through this script rather than hand-writing the file."""

    def test_nginx_apply_delegates_the_nginx_directive(self) -> None:
        script = (REPO_ROOT / "scripts" / "nginx_apply.sh").read_text(encoding="utf-8")
        assert 'PRESET_HELPER="${SCRIPT_DIR}/systemd_preset.sh"' in script
        assert re.search(r"^\s*_apply_preset enable$", script, flags=re.MULTILINE)
        assert re.search(r"^\s*_apply_preset disable$", script, flags=re.MULTILINE)
        # It reports from the helper's protocol instead of re-deriving the decision.
        assert re.search(r'^\s+changed\*\) _plus "declared', script, flags=re.MULTILINE)

    def test_reconcile_declares_the_ap_units(self) -> None:
        script = (REPO_ROOT / "scripts" / "reconcile.sh").read_text(encoding="utf-8")
        call = re.search(
            r'bash "\$\{REPO\}/scripts/systemd_preset\.sh"[^\n]*\bdisable hostapd dnsmasq',
            script,
        )
        assert call, (
            "reconcile.sh §6 must declare hostapd/dnsmasq through scripts/systemd_preset.sh"
        )
        assert re.search(r"^\s*systemctl disable hostapd\b", script, flags=re.MULTILINE), (
            "the declaration does not replace the disable — the live unit state is still converged"
        )
        assert re.search(r"^\s*systemctl disable dnsmasq\b", script, flags=re.MULTILINE)
