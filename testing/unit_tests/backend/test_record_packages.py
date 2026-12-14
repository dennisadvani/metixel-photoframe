# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""``scripts/record_packages.sh`` — the managed-package manifest recorder.

``data/installed_packages.json`` is what tells a later update which apt/pip
packages METIXEL installed, and therefore which ones it may purge when the new
release stops needing them (``scripts/update.sh`` step [3/8]).  Both install
paths must produce it: a device gets it from ``update.sh`` step [8/8]; a freshly
built image gets it from metixel-pi-gen stage 01, which runs ``ota_install.sh``
directly and never runs ``update.sh``.  An image without it gives a new frame a
blind first OTA (nothing to compare against, so nothing is ever retired).

The script needs no root, network or systemd, so these tests run it for real
against a temp ``METIXEL_INSTALL_ROOT``: parsing rules (comments, pins, extras),
the create-if-missing data dir, the refusal to overwrite a manifest with an
empty one, and the delegation guards that keep the two install paths identical.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "record_packages.sh"
UPDATE_SH = REPO_ROOT / "scripts" / "update.sh"


@pytest.fixture
def release(tmp_path: Path) -> Path:
    """A minimal release checkout with both requirements files."""
    repo = tmp_path / "releases" / "v1.4.0"
    repo.mkdir(parents=True)
    (repo / "requirements-system.txt").write_text(
        "# comment line\n"
        "nginx-light\n"
        "iptables-persistent;  # trailing comment marker form\n"
        "python3-pil>=11.0\n"
        "\n",
        encoding="utf-8",
    )
    (repo / "requirements-pip.txt").write_text(
        "Flask==3.0.3\npillow-heif ; python_version >= '3.10'\nwatchdog[watchdog]==6.0.0\n",
        encoding="utf-8",
    )
    return repo


@pytest.fixture
def install_root(tmp_path: Path) -> Path:
    root = tmp_path / "install"
    (root / "data").mkdir(parents=True)
    return root


def _run(repo: Path | None, install_root: Path) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["METIXEL_INSTALL_ROOT"] = str(install_root)
    args = ["bash", str(SCRIPT)] + ([str(repo)] if repo is not None else [])
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


def _manifest(install_root: Path) -> dict[str, list[str]]:
    path = install_root / "data" / "installed_packages.json"
    data: dict[str, list[str]] = json.loads(path.read_text(encoding="utf-8"))
    return data


class TestScriptHygiene:
    def test_bash_syntax_check_passes(self) -> None:
        result = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr

    def test_is_executable(self) -> None:
        assert os.access(SCRIPT, os.X_OK), "record_packages.sh must be executable"


class TestRecording:
    def test_records_both_manifests(self, release: Path, install_root: Path) -> None:
        result = _run(release, install_root)
        assert result.returncode == 0, result.stderr
        manifest = _manifest(install_root)
        assert manifest["apt"] == ["nginx-light", "iptables-persistent", "python3-pil"]
        assert manifest["pip"] == ["Flask", "pillow-heif", "watchdog"]

    def test_defaults_to_the_live_release(self, release: Path, install_root: Path) -> None:
        """No argument means ``${METIXEL_INSTALL_ROOT}/live``, like ota_install.sh."""
        live = install_root / "live"
        live.symlink_to(release)
        result = _run(None, install_root)
        assert result.returncode == 0, result.stderr
        expected = ["nginx-light", "iptables-persistent", "python3-pil"]
        assert _manifest(install_root)["apt"] == expected

    def test_creates_the_data_dir_when_absent(self, release: Path, tmp_path: Path) -> None:
        install_root = tmp_path / "fresh-install"
        result = _run(release, install_root)
        assert result.returncode == 0, result.stderr
        assert _manifest(install_root)["pip"], "manifest not written under a new install root"

    def test_is_idempotent_and_overwrites_the_previous_set(
        self, release: Path, install_root: Path
    ) -> None:
        (install_root / "data" / "installed_packages.json").write_text(
            json.dumps({"apt": ["gone-package"], "pip": ["gone-package"]}), encoding="utf-8"
        )
        result = _run(release, install_root)
        assert result.returncode == 0, result.stderr
        manifest = _manifest(install_root)
        assert "gone-package" not in manifest["apt"] + manifest["pip"]
        assert _run(release, install_root).returncode == 0, "second run must be a clean no-op"
        assert _manifest(install_root) == manifest

    def test_refuses_to_write_an_empty_manifest(self, tmp_path: Path) -> None:
        """An empty manifest reads as "Metixel installed nothing", which makes the
        next update purge everything it previously recorded."""
        empty_repo = tmp_path / "releases" / "v0.0.0"
        empty_repo.mkdir(parents=True)
        install_root = tmp_path / "install"
        (install_root / "data").mkdir(parents=True)
        (install_root / "data" / "installed_packages.json").write_text(
            json.dumps({"apt": ["nginx-light"], "pip": ["Flask"]}), encoding="utf-8"
        )
        result = _run(empty_repo, install_root)
        assert result.returncode == 1
        assert "Refusing" in result.stderr
        # The previous manifest survives intact — a refused run must be a no-op.
        assert _manifest(install_root) == {"apt": ["nginx-light"], "pip": ["Flask"]}

    def test_missing_release_checkout_fails(self, tmp_path: Path, install_root: Path) -> None:
        result = _run(tmp_path / "releases" / "v9.9.9", install_root)
        assert result.returncode == 1
        assert "release checkout not found" in result.stderr


class TestCallersDelegate:
    """One implementation, two callers.  Duplication here is how the image build
    ended up shipping no manifest at all."""

    def test_update_sh_delegates_instead_of_inlining(self) -> None:
        update = UPDATE_SH.read_text(encoding="utf-8")
        assert "scripts/record_packages.sh" in update, "update.sh must call the shared recorder"
        # The manifest is a JSON document; if the writer reappears in update.sh it
        # has been duplicated rather than delegated.
        assert "json.dump" not in update, "update.sh must not write the manifest itself"
        # Step [3/8] (purge) must stay BEFORE the record step: it reads the
        # PREVIOUS manifest, which the record step overwrites.
        assert update.index("Removing obsolete managed packages") < update.index(
            "Recording installed package manifest"
        )

    def test_generated_ota_script_stays_a_bootstrap(self) -> None:
        """The OTA script the backend generates must not grow its own install logic.

        It hands off to ``scripts/update.sh`` (AGENTS.md rule 17), so the manifest
        is recorded there — never in the generated script, which is written by
        whatever release the device is currently running.
        """
        source = (REPO_ROOT / "src" / "metixel" / "backend" / "update_manager.py").read_text(
            encoding="utf-8"
        )
        assert "record_packages.sh" not in source
        assert "scripts/update.sh" in source, (
            "the generated OTA script must hand off to scripts/update.sh, which owns "
            "the install steps and the manifest"
        )
