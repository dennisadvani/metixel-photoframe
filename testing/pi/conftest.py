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

from .rig import CmdResult, ImageExtractor, RigEnv, SshTarget, forget_host_key, load_env_file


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
    """The Pi as an SSH target — deliberately NOT probed when a plug is configured.

    The suite's job is to *establish* the device's state: every scenario swaps
    the NAS tree (server-side, no Pi involved) and power-cycles through the
    identity-verified smart plug, so neither step needs the Pi reachable up
    front.  Requiring a reachable device at session start would gate the whole
    run on whatever state the previous run left behind — including a stale
    host key the suite's own key rotation can produce (``accept-new`` refuses
    *changed* keys).  With the plug configured, reachability is demanded only
    after a known tree is in place (``wait_for_boot``), where failing to come
    up is a genuine defect worth failing on — not a skip.

    Without a plug, ``sudo reboot`` over SSH is the only reboot lever, so a
    live device is a true prerequisite there; the stale host key is wiped
    first so it cannot mask reachability.
    """
    target = _make_target(rig_env, which="pi", known_hosts=rig_known_hosts)
    if rig_env.tasmota_host:
        return target
    forget_host_key(rig_known_hosts)
    probe: CmdResult = target.run("true", timeout=15)
    _require(
        probe.ok,
        f"Pi {rig_env.pi_host} is not reachable and TASMOTA_HOST is not set — without a "
        "plug the suite can only reboot the device over SSH, so it must be up at session start",
    )
    return target


@pytest.fixture(scope="session")
def nas(rig_env: RigEnv, rig_known_hosts: Path) -> SshTarget:
    target = _make_target(rig_env, which="nas", known_hosts=rig_known_hosts)
    probe: CmdResult = target.run("true", timeout=15)
    _require(
        probe.ok,
        f"rig NAS {rig_env.nas_host} is not reachable — the tree swap cannot run",
    )
    return target


@pytest.fixture(scope="session")
def workstation_pubkey(rig_env: RigEnv) -> str:
    key = Path(rig_env.pi_ssh_key).expanduser()
    pub = key.with_name(key.name + ".pub")
    _require(pub.is_file(), f"workstation public key not found: {pub}")
    return pub.read_text(encoding="utf-8").strip()


@pytest.fixture(scope="session")
def extractor() -> ImageExtractor:
    return ImageExtractor()
