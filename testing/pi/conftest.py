# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Fixtures for the netboot rig suite (``testing/pi``).

These tests run on the WORKSTATION and drive a physical Pi 5 that netboots
(TFTP + NFS root) from a NAS.  Each scenario swaps the NFS rootfs tree
server-side, so no SD card is ever touched.  Gated behind the ``pi`` pytest
marker and excluded from CI (``testpaths`` points at ``testing/unit_tests``).

Prerequisites (see ``testing/pi/README.md``):
    * ``testing/pi/.env`` configured from ``.env.example`` (all rig details
      and credentials live there — never in the repo).
    * An active workstation sudo session (``sudo -v``) for image extraction
      and the root rsync to the NAS.
    * The Pi powered on and reachable at session start.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from .rig import CmdResult, ImageExtractor, RigEnv, SshTarget, load_env_file


def _require(cond: bool, message: str) -> None:
    if not cond:
        pytest.skip(message)


@pytest.fixture(scope="session")
def rig_env() -> RigEnv:
    env_path = Path(__file__).parent / ".env"
    _require(
        env_path.is_file(),
        "testing/pi/.env not found — copy .env.example to .env and fill in the rig details",
    )
    env = RigEnv.from_mapping(load_env_file(env_path))
    missing = [
        name
        for name, value in (
            ("PI_HOST", env.pi_host),
            ("PI_SSH_KEY", env.pi_ssh_key),
            ("NAS_HOST", env.nas_host),
            ("NAS_SSH_KEY", env.nas_ssh_key),
            ("NAS_EXPORT_PATH", env.nas_export_path),
        )
        if not value
    ]
    _require(not missing, f"testing/pi/.env is missing required values: {', '.join(missing)}")
    return env


@pytest.fixture(scope="session")
def sudo_session() -> None:
    proc = subprocess.run(["sudo", "-n", "true"], capture_output=True, check=False)
    _require(
        proc.returncode == 0,
        "workstation sudo session required (loop-mount + root rsync) — run: sudo -v",
    )


@pytest.fixture(scope="session")
def rig_known_hosts(rig_env: RigEnv) -> Path:
    raw = rig_env.known_hosts or "~/.cache/metixel-rig/known_hosts"
    path = Path(raw).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _make_target(env: RigEnv, *, which: str, known_hosts: Path) -> SshTarget:
    key = Path(getattr(env, f"{which}_ssh_key")).expanduser()
    password = env.pi_password if which == "pi" else ""
    user = env.pi_user if which == "pi" else env.nas_user
    host = env.pi_host if which == "pi" else env.nas_host
    return SshTarget(host, user, key, password=password, known_hosts=known_hosts)


@pytest.fixture(scope="session")
def pi(rig_env: RigEnv, rig_known_hosts: Path) -> SshTarget:
    target = _make_target(rig_env, which="pi", known_hosts=rig_known_hosts)
    probe: CmdResult = target.run("true", timeout=15)
    _require(
        probe.ok,
        f"Pi {rig_env.pi_host} is not reachable — power it on and wait for it to boot "
        "(the suite needs a live device to issue the first reboot)",
    )
    return target


@pytest.fixture(scope="session")
def nas(rig_env: RigEnv, rig_known_hosts: Path) -> SshTarget:
    return _make_target(rig_env, which="nas", known_hosts=rig_known_hosts)


@pytest.fixture(scope="session")
def workstation_pubkey(rig_env: RigEnv) -> str:
    key = Path(rig_env.pi_ssh_key).expanduser()
    pub = key.with_name(key.name + ".pub")
    _require(pub.is_file(), f"workstation public key not found: {pub}")
    return pub.read_text(encoding="utf-8").strip()


@pytest.fixture(scope="session")
def extractor() -> ImageExtractor:
    return ImageExtractor()
