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

import dataclasses
import subprocess
from pathlib import Path

import pytest

from .rig import CmdResult, ImageExtractor, RigEnv, SshTarget, forget_host_key, load_env_file


def _require(cond: bool, message: str) -> None:
    if not cond:
        pytest.skip(message)


def pytest_addoption(parser: pytest.Parser) -> None:
    """Per-run selection of the rig's images and target branches/channels.

    Each option overrides the corresponding ``testing/pi/.env`` value for a
    single run, so a scenario can be aimed at a different image or branch
    without editing the file (and without the choice leaking into other runs).
    The branch-shaped options (``--ota-target``, ``--bootstrap-channel``) accept
    a release tag, a branch name such as ``dev``, or a commit SHA — ``dev`` is
    how you install unreleased fixes (e.g. the Mesa/EGL shim) that no stable
    release carries yet.
    """
    group = parser.getgroup("metixel-pi-rig", "Metixel Pi netboot rig selection")
    group.addoption(
        "--image-new",
        action="store",
        default=None,
        metavar="PATH",
        help="scenario A image (overrides IMAGE_NEW): path to a pi-gen image",
    )
    group.addoption(
        "--image-old",
        action="store",
        default=None,
        metavar="PATH",
        help="scenario B 'old' image (overrides IMAGE_OLD): path to a pi-gen image",
    )
    group.addoption(
        "--image-vanilla",
        action="store",
        default=None,
        metavar="PATH",
        help="scenario C base image (overrides IMAGE_VANILLA): path to a vanilla OS image",
    )
    group.addoption(
        "--ota-target",
        action="store",
        default=None,
        metavar="REF",
        help="scenario B OTA target (overrides OTA_TARGET_VERSION): a release tag, "
        "a branch (e.g. dev), or a commit SHA",
    )
    group.addoption(
        "--bootstrap-channel",
        action="store",
        default=None,
        metavar="CHANNEL",
        help="scenario C bootstrap channel (overrides BOOTSTRAP_CHANNEL): "
        "stable | beta | dev — dev installs the latest dev branch, including "
        "unreleased fixes such as the Mesa/EGL shim",
    )
    group.addoption(
        "--bootstrap-local",
        action="store",
        default=None,
        metavar="PATH",
        help="scenario C: push this local bootstrap.sh instead of downloading it "
        "(overrides BOOTSTRAP_LOCAL)",
    )
    group.addoption(
        "--pi-host",
        action="store",
        default=None,
        metavar="HOST",
        help="Pi under test (overrides PI_HOST): an IP address or hostname",
    )
    group.addoption(
        "--no-extra-suites",
        action="store_true",
        default=False,
        help="skip the web-UI (Playwright) and on-device functional suites that "
        "otherwise run after every scenario",
    )


#: CLI option → RigEnv field it overrides (see :func:`pytest_addoption`).
_CLI_OVERRIDES: tuple[tuple[str, str], ...] = (
    ("--pi-host", "pi_host"),
    ("--image-new", "image_new"),
    ("--image-old", "image_old"),
    ("--image-vanilla", "image_vanilla"),
    ("--ota-target", "ota_target_version"),
    ("--bootstrap-channel", "bootstrap_channel"),
    ("--bootstrap-local", "bootstrap_local"),
)


@pytest.fixture(scope="session")
def rig_env(pytestconfig: pytest.Config) -> RigEnv:
    env_path = Path(__file__).parent / ".env"
    _require(
        env_path.is_file(),
        "testing/pi/.env not found — copy .env.example to .env and fill in the rig details",
    )
    env = RigEnv.from_mapping(load_env_file(env_path))
    # --pi-host overrides PI_HOST for this run, so it also satisfies the
    # PI_HOST requirement (same as netboot_image.load_env).
    missing = [
        name
        for name, value in (
            ("PI_HOST", env.pi_host),
            ("PI_SSH_KEY", env.pi_ssh_key),
            ("NAS_HOST", env.nas_host),
            ("NAS_SSH_KEY", env.nas_ssh_key),
            ("NAS_EXPORT_PATH", env.nas_export_path),
        )
        if not value and not (name == "PI_HOST" and pytestconfig.getoption("--pi-host"))
    ]
    _require(not missing, f"testing/pi/.env is missing required values: {', '.join(missing)}")
    # Per-run branch/image selection overrides the .env values (see
    # pytest_addoption).  Only options actually passed on the command line are
    # applied, so an unset option leaves the .env value untouched.
    overrides = {
        field: value
        for option, field in _CLI_OVERRIDES
        if (value := pytestconfig.getoption(option)) is not None
    }
    if overrides:
        env = dataclasses.replace(env, **overrides)
    return env


@pytest.fixture(scope="session")
def sudo_session() -> None:
    proc = subprocess.run(["sudo", "-n", "true"], capture_output=True, check=False)
    _require(
        proc.returncode == 0,
        "workstation sudo session required (loop-mount + root rsync) — run: sudo -v",
    )


@pytest.fixture(scope="session")
def extra_suites(pytestconfig: pytest.Config) -> None:
    """Skip gate for the post-scenario web-UI/functional suites.

    The suites run after every scenario by default (they close the coverage
    gap the rig tests cannot — real dashboard E2E and on-device hardware);
    ``--no-extra-suites`` opts out for a quick iteration run.
    """
    if pytestconfig.getoption("--no-extra-suites"):
        pytest.skip("--no-extra-suites given — web/functional suites disabled for this run")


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
