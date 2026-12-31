# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Workstation-side driver library for the netboot rig suite (``testing/pi``).

The rig is a physical Pi 5 that netboots over the LAN: EEPROM ``BOOT_ORDER``
prefers network boot, DHCP option 66 points at the NAS TFTP server, and the
kernel mounts an NFS v3 rootfs exported by the NAS.  Test scenarios swap the
NFS rootfs tree server-side (extract a pi-gen image → rsync to the export →
reboot), so any image can be booted without touching the SD card or the TFTP
boot files.

Everything here is stdlib-only.  Privileged workstation operations (loop
mounting image files, root rsync) require an active sudo session; the
conftest gates the suite on ``sudo -n true``.  NAS-side commands run through
TrueNAS CORE's root shell, so multi-line work is sent as a ``bash -s``
heredoc rather than tcsh-compatible one-liners.
"""

from __future__ import annotations

import base64
import json
import os
import pty
import re
import select
import shlex
import shutil
import struct
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: Marker ``scripts/update.sh`` prints when the swap + health-check succeed.
UPDATE_DONE_RE = re.compile(r"Update complete: (\S+) is now live")

#: Patterns that mean the update/install gave up (device rolled back or clone died).
#: These are the failure-path markers of ``scripts/update.sh`` + ``ota_install.sh``
#: (both the fresh-install/bootstrap and the OTA path run them), so a dead
#: install is detected instead of waited out.  Without the package/swap markers
#: an apt fetch abort (e.g. an unreachable mirror) left the completion marker
#: absent and the waiter sat out the FULL timeout on an already-dead install.
BOOTSTRAP_FAIL_PATTERNS = (
    "Rollback complete",  # update.sh rollback path (failure only)
    "fatal:",  # git clone / low-level failure
    "aborting install",  # ota_install.sh _fail (any package/install failure)
    "Update failed",  # update.sh staging-cleanup failure path
    "fresh install did not complete",  # update.sh dangling-live cleanup
)

#: OTA log the update script tees to (``data_dir()/cache/metixel-update.log``).
#: Append-only across updates (``tee -a``), so abort scanning is offset-scoped
#: to the current update — see :func:`wait_for_update`.
_OTA_LOG = "/opt/metixel/data/cache/metixel-update.log"

#: The one-line installer, downloaded from the repo's default branch at run time.
BOOTSTRAP_URL = (
    "https://raw.githubusercontent.com/dennisadvani/metixel-photoframe/main/scripts/bootstrap.sh"
)

#: yescrypt hash of "raspberry" — the stock Raspberry Pi OS default password.
#: Used ONLY as an offline fallback when creating the ``pi`` user in a vanilla
#: image tree whose key-based login has not been proven yet.  Test-rig
#: credential for a public default password; not a real secret.
PI_PASSWORD_HASH = "$y$j9T$x0IOpGG9XOtFvwEVnRNCj.$EV2lWJFtkBZnijhO6Wx4N7p5Z4L1uz6ppSWEP/pkF53"

#: systemd units every healthy Metixel device runs.
METIXEL_UNITS = ("metixel-backend", "metixel-cage", "metixel-cursor-hider", "seatd")


class RigError(RuntimeError):
    """A rig operation failed in a way the caller must surface as a test failure."""


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def load_env_file(path: Path) -> dict[str, str]:
    """Parse a minimal ``KEY=VALUE`` .env file without any dependencies."""
    env: dict[str, str] = {}
    if not path.is_file():
        return env
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        env[key] = value
    return env


@dataclass(frozen=True)
class RigEnv:
    """Every rig knob, loaded from ``testing/pi/.env``."""

    pi_host: str = ""
    pi_user: str = "pi"
    pi_password: str = ""
    pi_ssh_key: str = ""
    nas_host: str = ""
    nas_user: str = "root"
    nas_ssh_key: str = ""
    nas_export_path: str = ""
    tftp_dir: str = ""
    pigen_deploy_dir: str = ""
    image_new: str = ""
    image_old: str = ""
    image_vanilla: str = ""
    ota_target_version: str = ""
    bootstrap_channel: str = "stable"
    bootstrap_wifi_country: str = "AU"
    bootstrap_local: str = ""
    boot_timeout: int = 420
    service_timeout: int = 300
    ota_timeout: int = 2700
    bootstrap_timeout: int = 4200
    apply_rig_fixes: bool = True
    known_hosts: str = ""
    # Tasmota smart plug controlling the Pi's mains power.  The plug is DHCP
    # and may change IP; ``tasmota_mac`` is the stable anchor used to verify
    # we are talking to the right device before ever cutting power.
    tasmota_host: str = ""
    tasmota_mac: str = ""
    tasmota_off_wait: int = 5

    @classmethod
    def from_mapping(cls, raw: dict[str, str]) -> RigEnv:
        def s(key: str, default: str = "") -> str:
            return (raw.get(key) or "").strip() or default

        def i(key: str, default: int) -> int:
            value = (raw.get(key) or "").strip()
            try:
                return int(value) if value else default
            except ValueError:
                return default

        def b(key: str, default: bool) -> bool:
            value = (raw.get(key) or "").strip().lower()
            if not value:
                return default
            return value in ("1", "true", "yes", "on")

        return cls(
            pi_host=s("PI_HOST"),
            pi_user=s("PI_USER", "pi"),
            pi_password=s("PI_PASSWORD"),
            pi_ssh_key=s("PI_SSH_KEY"),
            nas_host=s("NAS_HOST"),
            nas_user=s("NAS_USER", "root"),
            nas_ssh_key=s("NAS_SSH_KEY"),
            nas_export_path=s("NAS_EXPORT_PATH"),
            tftp_dir=s("TFTP_DIR"),
            pigen_deploy_dir=s("PIGEN_DEPLOY_DIR"),
            image_new=s("IMAGE_NEW"),
            image_old=s("IMAGE_OLD"),
            image_vanilla=s("IMAGE_VANILLA"),
            ota_target_version=s("OTA_TARGET_VERSION"),
            bootstrap_channel=s("BOOTSTRAP_CHANNEL", "stable"),
            bootstrap_wifi_country=s("BOOTSTRAP_WIFI_COUNTRY", "AU"),
            bootstrap_local=s("BOOTSTRAP_LOCAL"),
            boot_timeout=i("BOOT_TIMEOUT", 420),
            service_timeout=i("SERVICE_TIMEOUT", 300),
            ota_timeout=i("OTA_TIMEOUT", 2700),
            bootstrap_timeout=i("BOOTSTRAP_TIMEOUT", 4200),
            apply_rig_fixes=b("RIG_APPLY_FIXES", True),
            known_hosts=s("RIG_KNOWN_HOSTS"),
            tasmota_host=s("TASMOTA_HOST"),
            tasmota_mac=s("TASMOTA_MAC"),
            tasmota_off_wait=i("TASMOTA_OFF_WAIT", 5),
        )


# ---------------------------------------------------------------------------
# SSH
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CmdResult:
    """Outcome of one remote command."""

    rc: int
    out: str
    err: str

    @property
    def ok(self) -> bool:
        return self.rc == 0

    @property
    def text(self) -> str:
        return (self.out + ("\n" + self.err if self.err else "")).strip()


class SshTarget:
    """Minimal SSH runner: key auth first, optional password fallback via pty."""

    def __init__(
        self,
        host: str,
        user: str,
        key_path: Path,
        password: str = "",
        known_hosts: Path | None = None,
    ) -> None:
        self.host = host
        self.user = user
        self.key_path = key_path
        self.password = password
        self.known_hosts = known_hosts
        self.destination = f"{user}@{host}"

    def _ssh_args(self, *, password_auth: bool = False) -> list[str]:
        args = [
            "ssh",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=8",
        ]
        if self.known_hosts is not None:
            args += ["-o", f"UserKnownHostsFile={self.known_hosts}"]
        if password_auth:
            args += [
                "-o",
                "BatchMode=no",
                "-o",
                "PreferredAuthentications=password,keyboard-interactive",
                "-o",
                "NumberOfPasswordPrompts=1",
            ]
        else:
            args += [
                "-o",
                "BatchMode=yes",
                "-o",
                "IdentitiesOnly=yes",
                "-i",
                str(self.key_path),
            ]
        return args + [self.destination]

    def run(
        self,
        command: str,
        timeout: int = 60,
        *,
        check: bool = False,
        use_password: bool = False,
        stdin: str | None = None,
    ) -> CmdResult:
        if use_password and self.password:
            result = self._run_pty(command, timeout)
        else:
            result = self._run_subprocess(command, timeout, stdin=stdin)
            if result.rc != 0 and "Permission denied" in result.err and self.password:
                result = self._run_pty(command, timeout)
        if check and not result.ok:
            raise RigError(
                f"remote command failed (rc={result.rc}) on {self.destination}: "
                f"{command.splitlines()[0]!r}\n{result.text[-2000:]}"
            )
        return result

    def _run_subprocess(self, command: str, timeout: int, *, stdin: str | None = None) -> CmdResult:
        cmd = self._ssh_args() + [command]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                # Remote output is arbitrary bytes: e.g. ``tail -c`` on a log
                # with pip progress bars can cut a UTF-8 sequence in half.
                # Replace undecodable bytes instead of crashing the caller.
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
                input=stdin,
            )
        except subprocess.TimeoutExpired:
            return CmdResult(124, "", f"ssh command timed out after {timeout}s")
        return CmdResult(proc.returncode, proc.stdout, proc.stderr)

    def _run_pty(self, command: str, timeout: int) -> CmdResult:
        """Run with password auth over a pty (no sshpass/pexpect dependency)."""
        cmd = self._ssh_args(password_auth=True) + [command]
        pid, fd = pty.fork()
        if pid == 0:  # child
            try:
                os.execvp(cmd[0], cmd)
            except OSError:
                os._exit(127)
        out = b""
        sent = False
        deadline = time.monotonic() + timeout
        try:
            while time.monotonic() < deadline:
                ready, _, _ = select.select([fd], [], [], 1)
                if fd in ready:
                    try:
                        chunk = os.read(fd, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    out += chunk
                    if not sent and b"assword" in out:
                        os.write(fd, (self.password + "\n").encode())
                        sent = True
                done, status = os.waitpid(pid, os.WNOHANG)
                if done == pid:
                    rc = os.WEXITSTATUS(status) if os.WIFEXITED(status) else 1
                    return CmdResult(rc, out.decode(errors="replace"), "")
            return CmdResult(124, out.decode(errors="replace"), "pty session timed out")
        finally:
            with suppress(OSError):
                os.close(fd)
            with suppress(OSError, ChildProcessError):
                os.kill(pid, 9)
                os.waitpid(pid, 0)


def forget_host_key(known_hosts: Path) -> None:
    """Drop the rig's known_hosts so a re-keyed device is accepted again.

    Every extracted tree brings its own (or freshly generated) SSH host keys,
    so the Pi's key changes on every tree swap.  ``accept-new`` only accepts
    *unknown* keys, hence the explicit wipe before each boot wait.
    """
    known_hosts.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Workstation-side privileged helpers
# ---------------------------------------------------------------------------


def require_sudo() -> None:
    proc = subprocess.run(["sudo", "-n", "true"], capture_output=True, check=False)
    if proc.returncode != 0:
        raise RigError("workstation sudo session required (loop-mount + root rsync) — run: sudo -v")


def _sudo(args: list[str], timeout: int = 7200) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sudo", "-n", *args], capture_output=True, text=True, timeout=timeout, check=False
    )


def _sudo_or_raise(args: list[str], timeout: int = 7200, what: str = "command") -> str:
    proc = _sudo(args, timeout=timeout)
    if proc.returncode != 0:
        raise RigError(
            f"sudo {what} failed (rc={proc.returncode}): {' '.join(args)}\n"
            f"{(proc.stderr or proc.stdout)[-2000:]}"
        )
    return proc.stdout


# ---------------------------------------------------------------------------
# Image resolution + extraction
# ---------------------------------------------------------------------------

# Release tags look like v1.2.6 or v1.2.5-beta.3.  The optional suffix only
# matches prerelease markers — image filenames append variant names like
# "-lite" that are NOT part of the tag (the device's releases/ dir is named
# by the bare tag).
_VERSION_RE = re.compile(r"v\d+\.\d+\.\d+(?:-(?:beta|alpha|rc|pre)\.?\d*)?")
#: Dev-built images carry no version tag; their release directory — and thus
#: the installed ``live`` target — is named after the short commit SHA, e.g.
#: ``image_2026-12-11-0957-metixel-trixie-arm64-dce7d7b-lite.img.xz``.  Bounded
#: by non-alphanumerics so date/time fragments in the name cannot match.
_COMMIT_RE = re.compile(r"(?<![0-9A-Za-z])[0-9a-f]{7}(?![0-9A-Za-z])")


def version_from_filename(name: str) -> str | None:
    """Extract the release tag — or dev-build commit SHA — from a deploy filename."""
    match = _VERSION_RE.search(name)
    if match:
        return match.group(0)
    commit = _COMMIT_RE.search(name)
    return commit.group(0) if commit else None


#: A dev/branch install names its release folder after the resolved commit id
#: (``git rev-parse --short HEAD``): 7 hex chars by default, but git's abbreviation
#: length is configurable, so anything from 6 up is accepted.  A release folder is
#: only ever a bare tag (``v1.2.6`` — never pure hex) or such a hash, so a pure-hex
#: name unambiguously identifies a dev/branch release.
_COMMIT_DIR_RE = re.compile(r"[0-9a-f]{6,}")


def is_commit_dir(name: str) -> bool:
    """True if *name* is a dev/branch release folder — a git commit hash.

    Suite-wide helper: a ``dev`` (or other non-tag) install lands in
    ``releases/<commit-hash>`` rather than ``releases/<tag>``, so a scenario that
    compares an installed release against a requested ref (``dev``) must accept
    the resolved hash instead of expecting the ref verbatim.
    """
    return bool(_COMMIT_DIR_RE.fullmatch(name))


def is_version_folder(name: str) -> bool:
    """True if *name* is a plausible release folder: a tagged version or a commit hash.

    Companion to :func:`is_commit_dir` for the cases where a release identifier
    may be *either* a tag (release image) or a dev commit hash (dev image),
    depending on which image/channel was used.
    """
    return bool(_VERSION_RE.search(name)) or is_commit_dir(name)


def list_deploy_images(env: RigEnv) -> list[Path]:
    """Metixel images in the pi-gen deploy dir, oldest → newest (by mtime).

    Returns ``[]`` when the deploy dir is unset/unreadable or holds no
    ``image_*`` files — callers decide whether that is an error.  Used by the
    standalone netboot picker so the offered images always reflect what is
    actually on disk rather than a stale hard-coded list.
    """
    deploy = Path(env.pigen_deploy_dir).expanduser() if env.pigen_deploy_dir else None
    if deploy is None or not deploy.is_dir():
        return []
    return sorted(
        (
            p
            for p in deploy.iterdir()
            if p.name.startswith("image_") and p.suffix in (".xz", ".img")
        ),
        key=lambda p: p.stat().st_mtime,
    )


def resolve_image(env: RigEnv, which: str) -> Path:
    """Resolve the image for a scenario: explicit .env path, else deploy dir.

    ``which`` is ``new`` (newest image in the deploy dir), ``old`` (oldest) or
    ``vanilla`` (explicit path only — never guessed).
    """
    explicit = {"new": env.image_new, "old": env.image_old, "vanilla": env.image_vanilla}[which]
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise RigError(f"{which} image not found: {path}")
        return path
    if which == "vanilla":
        raise RigError("IMAGE_VANILLA is not set in .env — provide the vanilla Trixie image path")
    deploy = Path(env.pigen_deploy_dir).expanduser() if env.pigen_deploy_dir else None
    if deploy is None or not deploy.is_dir():
        raise RigError(f"no explicit image and PIGEN_DEPLOY_DIR missing/unreadable: {deploy}")
    images = list_deploy_images(env)
    if not images:
        raise RigError(f"no image_*.img[.xz] files in {deploy}")
    return images[-1] if which == "new" else images[0]


@dataclass(frozen=True)
class RootfsPartition:
    """The rootfs partition located inside an image's MBR."""

    index: int  # 0-based MBR entry → device node p{index+1}
    offset: int  # bytes from the start of the image
    size: int  # bytes


def parse_mbr_rootfs(head: bytes) -> RootfsPartition:
    """Find the Linux (0x83) partition in an MBR-partitioned image head."""
    if len(head) < 512 or head[510:512] != b"\x55\xaa":
        raise RigError("image does not start with an MBR boot signature (0x55AA)")
    best: RootfsPartition | None = None
    for i in range(4):
        entry = head[0x1BE + i * 16 : 0x1BE + (i + 1) * 16]
        ptype = entry[4]
        lba, size = struct.unpack("<II", entry[8:16])
        if ptype == 0x83 and lba > 0 and size > 0:
            candidate = RootfsPartition(i, lba * 512, size * 512)
            if best is None or candidate.size > best.size:
                best = candidate
    if best is None:
        raise RigError("no Linux (0x83) partition found in the MBR")
    return best


def parse_mbr_bootfs(head: bytes) -> RootfsPartition:
    """Find the FAT boot partition (0xc, or the first valid entry) in an MBR head.

    The Pi's boot partition holds the kernel + DTBs + firmware the EEPROM/ROM
    netboot chain needs; its kernel version MUST match the rootfs module tree
    or the DRM drivers (vc4/v3d) never load and the display stays dead.
    """
    if len(head) < 512 or head[510:512] != b"\x55\xaa":
        raise RigError("image does not start with an MBR boot signature (0x55AA)")
    first: RootfsPartition | None = None
    for i in range(4):
        entry = head[0x1BE + i * 16 : 0x1BE + (i + 1) * 16]
        ptype = entry[4]
        lba, size = struct.unpack("<II", entry[8:16])
        if lba > 0 and size > 0:
            candidate = RootfsPartition(i, lba * 512, size * 512)
            if ptype == 0xC:
                return candidate
            if first is None:
                first = candidate
    if first is None:
        raise RigError("no valid partitions found in the MBR")
    return first


@dataclass(frozen=True)
class MountedImage:
    """A decompressed image with its loop device attached (partscan done)."""

    source: Path
    loop_dev: str
    workdir: Path


class ImageExtractor:
    """Decompresses a pi-gen image and loop-mounts its partitions read-only."""

    def __init__(self, workdir: Path | None = None) -> None:
        self.workdir = workdir or (Path.home() / ".cache" / "metixel-rig" / "extract")
        self.workdir.mkdir(parents=True, exist_ok=True)

    def _detach_stale_loops(self, backing: Path) -> None:
        """Detach loop devices left attached to *backing* by a killed run.

        ``finally`` cleanup does not run on SIGKILL, so a previous run can
        leave a loop device attached to the (since deleted) ``disk.img``.
        Best-effort only: a failure here must not abort the swap.
        """
        proc = _sudo(["losetup", "-a"], timeout=60)
        if proc.returncode != 0:
            return
        for line in proc.stdout.splitlines():
            dev, _, rest = line.partition(":")
            if str(backing) in rest:
                with suppress(RigError, subprocess.TimeoutExpired):
                    _sudo(["losetup", "-d", dev.strip()], timeout=60)

    @contextmanager
    def mounted(self, image: Path) -> Iterator[MountedImage]:
        """Decompress + loop-attach an image once; yield for partition mounts."""
        require_sudo()
        decompressed: Path | None = None
        loop_dev: str | None = None
        try:
            if image.suffix == ".xz":
                decompressed = self.workdir / "disk.img"
                self._detach_stale_loops(decompressed)
                with decompressed.open("wb") as fh:
                    proc = subprocess.run(
                        ["xz", "-dc", str(image)],
                        stdout=fh,
                        stderr=subprocess.PIPE,
                        check=False,
                        timeout=3600,
                    )
                if proc.returncode != 0:
                    raise RigError(
                        f"xz decompression failed (rc={proc.returncode}): "
                        f"{proc.stderr.decode(errors='replace')[-500:]}"
                    )
                source = decompressed
            else:
                source = image
            loop_out = _sudo_or_raise(
                ["losetup", "--find", "--partscan", "--show", "--read-only", str(source)],
                timeout=60,
                what="losetup",
            )
            loop_dev = loop_out.strip()
            deadline = time.monotonic() + 60
            while not Path(f"{loop_dev}p1").exists() and time.monotonic() < deadline:
                time.sleep(0.5)
            if not Path(f"{loop_dev}p1").exists():
                raise RigError(f"partition devices never appeared after partscan on {loop_dev}")
            yield MountedImage(source=source, loop_dev=loop_dev, workdir=self.workdir)
        finally:
            if loop_dev:
                with suppress(RigError, subprocess.TimeoutExpired):
                    _sudo(["losetup", "-d", loop_dev], timeout=60)
            if decompressed is not None:
                decompressed.unlink(missing_ok=True)

    @contextmanager
    def partition_mount(
        self, img: MountedImage, part: RootfsPartition, name: str
    ) -> Iterator[Path]:
        """Mount one partition of an already-attached image read-only.

        A killed run (SIGTERM/SIGKILL, e.g. a VS Code task terminal closed
        mid-swap) can leave the mountpoint mounted from the previous run, and
        the loop device attached.  Mounting over it stacks a second mount
        instead of failing, and the stale one then survives every later
        cleanup — so unmount any pre-existing mount first.
        """
        part_dev = f"{img.loop_dev}p{part.index + 1}"
        mount = img.workdir / name
        mount.mkdir(parents=True, exist_ok=True)
        with suppress(RigError, subprocess.TimeoutExpired):
            _sudo(["umount", str(mount)], timeout=60)
        _sudo_or_raise(["mount", "-o", "ro", part_dev, str(mount)], timeout=60, what="mount")
        try:
            yield mount
        finally:
            with suppress(RigError, subprocess.TimeoutExpired):
                _sudo(["umount", str(mount)], timeout=60)

    @contextmanager
    def rootfs(self, image: Path) -> Iterator[Path]:
        """Mount the image's rootfs (0x83) partition read-only."""
        with self.mounted(image) as img:
            part = parse_mbr_rootfs(img.source.open("rb").read(512))
            with self.partition_mount(img, part, "mnt") as mount:
                yield mount

    @contextmanager
    def bootfs(self, image: Path) -> Iterator[Path]:
        """Mount the image's boot (FAT) partition read-only."""
        with self.mounted(image) as img:
            part = parse_mbr_bootfs(img.source.open("rb").read(512))
            with self.partition_mount(img, part, "bootmnt") as mount:
                yield mount


# ---------------------------------------------------------------------------
# NAS-side operations
# ---------------------------------------------------------------------------


def rsync_tree(local_mount: Path, env: RigEnv, known_hosts: Path) -> None:
    """Mirror the extracted rootfs onto the NAS export (root-to-root, --delete).

    The device may still be running from the old tree; Linux keeps running
    processes on replaced files, and ``boot_new_tree`` reboots afterwards (or
    the device's own NFS-retry loop picks the finished tree up).
    """
    ssh_cmd = (
        f"ssh -i {env.nas_ssh_key} -o IdentitiesOnly=yes -o BatchMode=yes "
        f"-o StrictHostKeyChecking=accept-new -o UserKnownHostsFile={known_hosts}"
    )
    cmd = [
        "sudo",
        "-n",
        "rsync",
        "-a",
        "--delete",
        "-e",
        ssh_cmd,
        f"{local_mount}/",
        f"{env.nas_user}@{env.nas_host}:{env.nas_export_path}/",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=7200, check=False)
    if proc.returncode != 0:
        raise RigError(f"rsync to NAS failed (rc={proc.returncode}): {proc.stderr[-2000:]}")


# Binary boot artifacts to sync from each image's boot partition into the rig's
# TFTP dir.  The netboot kernel comes from TFTP, never from the rootfs — if it
# doesn't match the rootfs module tree, vc4/v3d never load, /dev/dri never
# appears and the display stays dead (console-only boot).  Syncing per image
# keeps kernel and modules from the same build.  The rig's OWN config.txt /
# cmdline.txt / issue / EEPROM signature are rig-owned (netboot-specific) and
# are never touched by this sync.
_BOOT_SYNC_INCLUDES = (
    "kernel*.img",
    "*.dtb",
    "overlays/***",
    "start*.elf",
    "fixup*.dat",
    "bootcode.bin",
    "LICENCE.broadcom",
)


def sync_boot_files(boot_mount: Path, env: RigEnv, known_hosts: Path) -> dict[str, str]:
    """Copy an image's boot artifacts into the rig's TFTP dir (no --delete)."""
    if not env.tftp_dir:
        return {"skipped": "TFTP_DIR not set — kernel may not match this image's modules"}
    ssh_cmd = (
        f"ssh -i {env.nas_ssh_key} -o IdentitiesOnly=yes -o BatchMode=yes "
        f"-o StrictHostKeyChecking=accept-new -o UserKnownHostsFile={known_hosts}"
    )
    filters: list[str] = []
    for pattern in _BOOT_SYNC_INCLUDES:
        filters += ["--include", pattern]
    filters += ["--exclude", "*"]
    cmd = [
        "sudo",
        "-n",
        "rsync",
        "-a",
        "-e",
        ssh_cmd,
        *filters,
        f"{boot_mount}/",
        f"{env.nas_user}@{env.nas_host}:{env.tftp_dir}/",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800, check=False)
    if proc.returncode != 0:
        raise RigError(f"boot-file sync failed (rc={proc.returncode}): {proc.stderr[-2000:]}")
    return {"synced": env.tftp_dir}


_PREP_SCRIPT_TEMPLATE = r"""set -u
R="__EXPORT__"
PUBKEY='__PUBKEY__'
HASH='__HASH__'
APPLY_FIXES='__FIXES__'
changes=""

# 1) fstab — comment out PARTUUID/mmcblk entries (an NFS root has no such devices;
#    stale entries would fail mount units at boot).
if [ -f "$R/etc/fstab" ]; then
  awk '
    {
      d = substr($0, 1, 1)
      hit = (index($0, "PARTUUID=") || index($0, "PARTLABEL=") || index($0, "/dev/mmcblk"))
      if (d != "#" && hit) print "# rig: " $0; else print
    }
  ' "$R/etc/fstab" > "$R/etc/fstab.rig" && mv "$R/etc/fstab.rig" "$R/etc/fstab"
  changes="$changes fstab"
fi

# 2) the pi user — bootstrap.sh and every unit hard-code `pi`.
if ! grep -q '^pi:' "$R/etc/passwd" 2>/dev/null; then
  if awk -F: '$3=="1000"{f=1} END{exit !f}' "$R/etc/passwd" 2>/dev/null; then
    echo "ERROR: uid 1000 is already taken in this image — cannot create pi offline" >&2
    exit 2
  fi
  printf 'pi:x:1000:1000:Metixel rig user:/home/pi:/bin/bash\n' >> "$R/etc/passwd"
  printf 'pi:x:1000:\n' >> "$R/etc/group"
  printf 'pi:%s:19000:0:99999:7:::\n' "$HASH" >> "$R/etc/shadow"
  mkdir -p "$R/home/pi/.ssh"
  if [ -d "$R/etc/skel" ]; then cp -a "$R/etc/skel/." "$R/home/pi/" 2>/dev/null || true; fi
  printf '%s\n' "$PUBKEY" > "$R/home/pi/.ssh/authorized_keys"
  chmod 755 "$R/home/pi"; chmod 700 "$R/home/pi/.ssh"; chmod 600 "$R/home/pi/.ssh/authorized_keys"
  chown -R 1000:1000 "$R/home/pi"
  changes="$changes pi-user-created"
else
  PI_UID=$(awk -F: '/^pi:/{print $3; exit}' "$R/etc/passwd")
  PI_GID=$(awk -F: '/^pi:/{print $4; exit}' "$R/etc/passwd")
  mkdir -p "$R/home/pi/.ssh"
  touch "$R/home/pi/.ssh/authorized_keys"
  KEY_BLOB=$(printf '%s' "$PUBKEY" | awk '{print $2}')
  if [ -n "$KEY_BLOB" ] && ! grep -qF "$KEY_BLOB" "$R/home/pi/.ssh/authorized_keys"; then
    printf '%s\n' "$PUBKEY" >> "$R/home/pi/.ssh/authorized_keys"
    changes="$changes pubkey-injected"
  fi
  chmod 700 "$R/home/pi/.ssh" 2>/dev/null || true
  chmod 600 "$R/home/pi/.ssh/authorized_keys"
  chown -R "${PI_UID}:${PI_GID}" "$R/home/pi"
  changes="$changes pi-user-verified(uid=${PI_UID})"
fi

# 2b) the account must be usable headlessly over SSH however the image shipped
# it: RasPi OS images carry `pi` locked with a /usr/sbin/nologin shell, and key
# auth then dies with "This account is currently not available" (a locked
# password is fine — pubkey auth does not consult it).  bootstrap.sh also
# launches via `sudo -n`, so the NOPASSWD drop-in must exist in both branches.
PI_SHELL=$(awk -F: '/^pi:/{print $7; exit}' "$R/etc/passwd" 2>/dev/null)
case "$PI_SHELL" in
  /bin/bash|/bin/sh|/usr/bin/bash|/usr/bin/sh) ;;
  *)
    awk -F: 'BEGIN{OFS=":"} /^pi:/{$7="/bin/bash"} {print}' "$R/etc/passwd" > "$R/etc/passwd.rig"
    chmod 644 "$R/etc/passwd.rig"
    mv "$R/etc/passwd.rig" "$R/etc/passwd"
    changes="$changes pi-shell-fixed(was=${PI_SHELL:-none})"
    ;;
esac
if [ ! -e "$R/etc/sudoers.d/99-metixel-rig" ]; then
  mkdir -p "$R/etc/sudoers.d"
  printf 'pi ALL=(ALL) NOPASSWD: ALL\n' > "$R/etc/sudoers.d/99-metixel-rig"
  chmod 440 "$R/etc/sudoers.d/99-metixel-rig"
  changes="$changes sudoers-ensured"
fi

# 3) repair builder-uid ownership classes on the app data tree (the Dec-2026
#    image shipped /home/pi and /opt/metixel/data as 1001:1001, which breaks
#    sshd StrictModes and the backend's atomic config writes).
if [ -d "$R/opt/metixel/data" ]; then
  chown -R 1000:1000 "$R/opt/metixel/data"
  if [ -L "$R/opt/metixel/live" ]; then chown -h 1000:1000 "$R/opt/metixel/live"; fi
  changes="$changes data-chowned"
fi

# 4) ensure sshd is enabled (vanilla RasPi OS images may ship it disabled;
#    pi-gen images may already ship the enablement symlink — both cases OK).
W="$R/etc/systemd/system/multi-user.target.wants"
SSH_UNIT=""
for cand in "$R/usr/lib/systemd/system/ssh.service" "$R/lib/systemd/system/ssh.service"; do
  if [ -f "$cand" ]; then SSH_UNIT="$cand"; break; fi
done
if [ -n "$SSH_UNIT" ] && [ ! -L "$W/ssh.service" ] && [ ! -e "$W/ssh.service" ]; then
  mkdir -p "$W"
  ln -s /usr/lib/systemd/system/ssh.service "$W/ssh.service"
  changes="$changes ssh-enabled"
fi

# 5) documented minimal rig fixes (headless operation):
#    - userconfig.service re-runs the interactive keyboard wizard every boot
#    - systemd-networkd-wait-online blocks network-online.target forever when
#      wlan0 is unconfigured (headless rigs never configure Wi-Fi)
if [ "$APPLY_FIXES" = "1" ]; then
  rm -f "$R/etc/systemd/system/multi-user.target.wants/userconfig.service"
  # Mask too: sshswitch.service (RasPi OS /boot/ssh switcher) re-enables
  # userconfig on every boot, so removing the wants link alone is not enough.
  # A mask (symlink to /dev/null) outranks any runtime `systemctl enable`.
  rm -f "$R/etc/systemd/system/userconfig.service"
  ln -s /dev/null "$R/etc/systemd/system/userconfig.service"
  OV="$R/etc/systemd/system/systemd-networkd-wait-online.service.d"
  mkdir -p "$OV"
  {
    printf '[Service]\n'
    printf 'ExecStart=\n'
    printf 'ExecStart=/usr/lib/systemd/systemd-networkd-wait-online --interface=eth0 --timeout=60\n'
  } > "$OV/override.conf"
  #    - netboot IPv6 half-state: the LAN advertises a ULA (fd00::/7) via RA,
  #      so eth0 gets an IPv6 source address but NO IPv6 default route.  RFC
  #      6724 then sorts the archive mirror's AAAA records ABOVE its A records;
  #      apt burns every attempt on the unreachable IPv6 (ENETUNREACH) and
  #      aborts the fetch instead of falling through to working IPv4, so a fresh
  #      bootstrap/OTA dies on an arbitrary package.  Disabling IPv6 on the
  #      INTERFACES drops the ULA source (IPv4 sorts first) while keeping the
  #      AF_INET6 family registered — nginx's stock default site still binds
  #      [::]:80.  (Kernel ipv6.disable=1 removes the family entirely and breaks
  #      the nginx package install instead — do NOT use it here.)  Netboot-only
  #      artifact; real devices keep IPv6.
  mkdir -p "$R/etc/sysctl.d"
  {
    printf 'net.ipv6.conf.all.disable_ipv6=1\n'
    printf 'net.ipv6.conf.default.disable_ipv6=1\n'
  } > "$R/etc/sysctl.d/99-rig-ipv4.conf"
  changes="$changes ipv6-interface-off"
  #    - netboot DNS gap: eth0's DHCP lease is owned by systemd-networkd (the
  #      kernel boots with ip=dhcp), while NetworkManager sees eth0 as
  #      "connected (externally)" and regenerates /etc/resolv.conf with NO
  #      nameserver; nothing propagates networkd's DNS.  Internet-dependent
  #      tests (OTA check, Immich, Google Photos) then fail on DNS resolution.
  #      Real SD/eMMC devices are unaffected (NM manages eth0 and writes DNS).
  #      Fix: NM stops managing resolv.conf (rc-manager=unmanaged), and a
  #      oneshot unit writes the DNS networkd received — lease first, with the
  #      default-route gateway as fallback.  Netboot-only artifact.
  mkdir -p "$R/etc/NetworkManager/conf.d"
  {
    printf '[main]\n'
    printf 'rc-manager=unmanaged\n'
  } > "$R/etc/NetworkManager/conf.d/99-rig.conf"
  mkdir -p "$R/usr/local/sbin"
  cat > "$R/usr/local/sbin/rig-dns" <<'RIG_DNS_SH'
#!/bin/sh
# Propagate the netboot DHCP DNS into /etc/resolv.conf.  See the prep script's
# "netboot DNS gap" note.  Prefers networkd's lease; falls back to the
# default-route gateway (the router is the DNS forwarder on this LAN).
set -u
OUT=/etc/resolv.conf
dns=""
i=0
while [ "$i" -lt 10 ]; do
  dns=$(grep -hoE 'DNS=[0-9.]+' /run/systemd/netif/leases/* 2>/dev/null | head -1 | cut -d= -f2)
  [ -n "$dns" ] && break
  i=$((i + 1))
  sleep 1
done
[ -z "$dns" ] && dns=$(ip route 2>/dev/null | sed -n 's|^default via \([0-9.]*\).*|\1|p' | head -1)
[ -z "$dns" ] && exit 0
rm -f "$OUT"
{
  echo "# Written by rig-dns.service (netboot DHCP DNS)"
  echo "nameserver $dns"
} > "$OUT"
RIG_DNS_SH
  chmod 755 "$R/usr/local/sbin/rig-dns"
  cat > "$R/etc/systemd/system/rig-dns.service" <<'RIG_DNS_UNIT'
[Unit]
Description=Rig: populate /etc/resolv.conf from the netboot DHCP lease
After=systemd-networkd.service network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/rig-dns
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
RIG_DNS_UNIT
  DNSW="$R/etc/systemd/system/multi-user.target.wants"
  mkdir -p "$DNSW"
  rm -f "$DNSW/rig-dns.service"
  ln -s /etc/systemd/system/rig-dns.service "$DNSW/rig-dns.service"
  changes="$changes netboot-dns"
  changes="$changes rig-fixes"
fi

echo "RIG_PREP_DONE:${changes}"
"""


def prep_tree_on_nas(nas: SshTarget, env: RigEnv, pubkey: str) -> dict[str, str]:
    """Apply the rig prep set to the exported tree (runs as bash on the NAS).

    The script is base64-encoded and piped through ``base64 -d | bash``: the
    NAS login shell is tcsh, whose heredoc handling is not bash-compatible
    (a ``bash -s <<'EOF'`` terminator line leaks through and executes as a
    command).  Base64 is a single safe token for any remote shell.
    """
    script = (
        _PREP_SCRIPT_TEMPLATE.replace("__EXPORT__", env.nas_export_path)
        .replace("__PUBKEY__", pubkey)
        .replace("__HASH__", PI_PASSWORD_HASH)
        .replace("__FIXES__", "1" if env.apply_rig_fixes else "0")
    )
    encoded = base64.b64encode(script.encode()).decode()
    # Base64's alphabet is shell-safe: a single quoted argument, any remote shell.
    command = f"printf '%s' '{encoded}' | base64 -d | bash"
    result = nas.run(command, timeout=600, check=True)
    changes: dict[str, str] = {}
    for line in result.out.splitlines():
        if line.startswith("RIG_PREP_DONE:"):
            for token in line.removeprefix("RIG_PREP_DONE:").split():
                name, _, detail = token.partition("(")
                changes[name] = detail.rstrip(")") if detail else "done"
    return changes


@dataclass(frozen=True)
class PreparedImage:
    """Result of preparing one scenario's tree on the NAS."""

    image: Path
    version: str | None
    changes: dict[str, str] = field(default_factory=dict)


def _step(label: str, *, elapsed: float | None = None) -> None:
    """Progress line for a tree-swap step (flushed: the swap is minutes long
    and the caller previously printed nothing until every step finished, so a
    healthy run looked stuck)."""
    suffix = f" ({elapsed:.0f}s)" if elapsed is not None else ""
    print(f"  {label}{suffix}", flush=True)


def prepare_image_path(
    env: RigEnv,
    nas: SshTarget,
    extractor: ImageExtractor,
    image: Path,
    pubkey: str,
    known_hosts: Path,
) -> PreparedImage:
    """Full server-side tree swap for an already-resolved *image*:
    extract → boot-sync → rsync → prep."""
    version = version_from_filename(image.name)
    changes: dict[str, str] = {}
    started = time.monotonic()
    _step(f"extract: decompressing + loop-mounting {image.name} ...")
    with extractor.mounted(image) as img:
        head = img.source.open("rb").read(512)
        boot_part = parse_mbr_bootfs(head)
        root_part = parse_mbr_rootfs(head)
        _step("boot-sync: copying boot partition to NAS TFTP dir ...")
        with extractor.partition_mount(img, boot_part, "bootmnt") as boot_mount:
            changes.update(sync_boot_files(boot_mount, env, known_hosts))
        _step(f"rsync: mirroring rootfs to {env.nas_user}@{env.nas_host}:{env.nas_export_path} ...")
        with extractor.partition_mount(img, root_part, "mnt") as root_mount:
            rsync_tree(root_mount, env, known_hosts)
        _step("rsync: done", elapsed=time.monotonic() - started)
    _step("prep: applying rig prep on the NAS ...")
    changes.update(prep_tree_on_nas(nas, env, pubkey))
    _step("tree swap complete", elapsed=time.monotonic() - started)
    return PreparedImage(image=image, version=version, changes=changes)


def prepare_image(
    env: RigEnv,
    nas: SshTarget,
    extractor: ImageExtractor,
    which: str,
    pubkey: str,
    known_hosts: Path,
) -> PreparedImage:
    """Resolve *which* (new/old/vanilla) and swap the tree to it."""
    return prepare_image_path(env, nas, extractor, resolve_image(env, which), pubkey, known_hosts)


# ---------------------------------------------------------------------------
# Tasmota smart plug — Pi mains-power control
# ---------------------------------------------------------------------------
# The rig Pi is powered through a Tasmota smart plug, which lets the suite do a
# TRUE power cut: the closest thing to a fresh boot from a swapped image, and
# the only refresh that still works when SSH is already dead (e.g. a kernel
# panic-looping before it ever brings the network up).  The plug is DHCP and
# may change IP, so:
#   * ``tasmota_mac`` is the stable anchor.  Every power action first verifies
#     the device at ``tasmota_host`` actually presents that MAC, so a drifted or
#     reassigned IP can never make us cut the wrong device's power.
#   * mDNS/hostname discovery is deliberately NOT used: the plug sits on a
#     different subnet than the workstation, so broadcast/.local discovery
#     cannot reach it and the LAN DNS does not carry the lease.  Pin a DHCP
#     reservation (or static IP) for the MAC and point ``TASMOTA_HOST`` at it.

_TASMOTA_TIMEOUT = 10


def _find_key(obj: object, key: str) -> object:
    """Depth-first search of nested JSON for the first occurrence of ``key``."""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for value in obj.values():
            found = _find_key(value, key)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = _find_key(value, key)
            if found is not None:
                return found
    return None


def tasmota_command(env: RigEnv, cmd: str, *, timeout: int = _TASMOTA_TIMEOUT) -> dict[str, Any]:
    """Send a Tasmota console command over HTTP; return the parsed JSON reply.

    Uses the firmware's ``/cm?cmnd=<urlencoded>`` interface (Tasmota 10.x).
    Raises ``RigError`` when the plug is unreachable or answers non-JSON.
    """
    host = env.tasmota_host
    if not host:
        raise RigError("TASMOTA_HOST is not set — cannot control the Pi's power")
    url = f"http://{host}/cm?cmnd=" + urllib.parse.quote(cmd)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            body = resp.read().decode(errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RigError(f"Tasmota plug unreachable at {host}: {exc}") from exc
    try:
        result: dict[str, Any] = json.loads(body)
    except json.JSONDecodeError as exc:
        raise RigError(f"Tasmota plug at {host} returned non-JSON: {body[:200]!r}") from exc
    return result


def verify_plug(env: RigEnv) -> dict[str, Any]:
    """Confirm the device at ``tasmota_host`` is the expected plug (by MAC).

    Returns the live identity (mac, hostname, ip, friendly_name, power).  When
    ``tasmota_mac`` is set it is the safety gate: a mismatch raises ``RigError``
    so a power cut can never land on the wrong device after a DHCP change.
    """
    reply = tasmota_command(env, "Status 0")
    status = reply.get("Status") if isinstance(reply, dict) else None
    status = status if isinstance(status, dict) else {}
    identity = {
        "mac": _find_key(reply, "Mac"),
        "hostname": _find_key(reply, "Hostname"),
        "ip": _find_key(reply, "IPAddress"),
        "friendly_name": status.get("FriendlyName") or status.get("DeviceName"),
        "power": status.get("Power"),
    }
    expected = (env.tasmota_mac or "").strip().upper()
    if expected:
        actual = str(identity["mac"] or "").strip().upper()
        if actual != expected:
            raise RigError(
                f"Tasmota plug at {env.tasmota_host} presents MAC {actual or '?'}, "
                f"expected {expected} — refusing to control power (wrong device?)"
            )
    return identity


def _reboot_device(pi: SshTarget, env: RigEnv, known_hosts: Path) -> str:
    """Reboot the Pi via the configured method; return the method name.

    With ``TASMOTA_HOST`` set the plug performs a hard OFF->ON power cut
    (identity-verified first); otherwise it falls back to ``sudo reboot`` over
    SSH.  Both paths forget the SSH host key afterwards, because a power cut
    re-reads the (possibly freshly rsynced) tree and its host keys may differ.
    """
    if env.tasmota_host:
        verify_plug(env)
        tasmota_command(env, "Power OFF")
        time.sleep(env.tasmota_off_wait)
        tasmota_command(env, "Power ON")
        forget_host_key(known_hosts)
        return "tasmota-plug"
    pi.run("sudo -n reboot", timeout=20)  # best effort; device may already be dying
    forget_host_key(known_hosts)
    return "ssh"


def power_cycle_pi(pi: SshTarget, env: RigEnv, *, known_hosts: Path) -> dict[str, Any]:
    """Hard power-cycle the Pi through the smart plug and wait for it to boot.

    The clean-refresh primitive: a true mains power cut, identity-verified,
    followed by the standard NFS-boot wait.  Use when SSH is unusable or a
    deterministic fresh boot is required.
    """
    if not env.tasmota_host:
        raise RigError("TASMOTA_HOST is not set — cannot power-cycle the Pi")
    _reboot_device(pi, env, known_hosts)
    return wait_for_boot(pi, env)


#: How long :func:`shutdown_pi` waits for the device to stop answering SSH
#: after requesting the shutdown.  A healthy Pi stops within seconds; the
#: bound only matters for a hung shutdown.
_SHUTDOWN_DOWN_TIMEOUT = 90

#: Extra wait after SSH stops answering, before cutting power: the final
#: ``systemd-shutdown`` phase (sync + unmount of the NFS root) runs after
#: sshd itself is gone, and cutting power mid-unmount is exactly what the
#: clean-shutdown step exists to avoid.
_SHUTDOWN_GRACE = 10


def shutdown_pi(
    pi: SshTarget,
    env: RigEnv,
    *,
    known_hosts: Path,
    down_timeout: int = _SHUTDOWN_DOWN_TIMEOUT,
) -> dict[str, Any]:
    """Cleanly shut the Pi down over SSH, then cut its mains power via the plug.

    Order matters: ``sudo poweroff`` lets systemd sync and unmount the NFS
    root before the rails go, so the NAS-side export never sees a dirty
    unmount; the plug cut that follows is what actually turns the board off
    (a halted Pi keeps its power rails live).  The plug is MAC-verified
    first — the same gate every other power action passes — and the SSH host
    key is forgotten afterwards, like every other power operation.

    Idempotent: a device already unreachable skips the shutdown entirely and
    goes straight to the plug.  Without ``TASMOTA_HOST`` the device is left
    halted but still powered (``method: "halt-only"``).  Returns
    ``{"method", "state"}`` where state is ``"down"`` (shutdown completed),
    ``"already-off"`` (was unreachable up front) or ``"still-answering"``
    (kept answering SSH until *down_timeout* — the shutdown may have hung;
    the power cut happens anyway).
    """
    if pi.run("true", timeout=10).ok:
        # Best effort: the connection may die mid-command as sshd stops —
        # that IS the shutdown starting.
        pi.run("sudo -n poweroff", timeout=20)
        state = "still-answering"
        deadline = time.monotonic() + down_timeout
        while time.monotonic() < deadline:
            if not pi.run("true", timeout=10).ok:
                state = "down"
                break
            time.sleep(2)
        if state == "down":
            time.sleep(_SHUTDOWN_GRACE)  # let the final sync + unmount finish
    else:
        state = "already-off"
    if not env.tasmota_host:
        return {"method": "halt-only", "state": state}
    verify_plug(env)
    tasmota_command(env, "Power OFF")
    forget_host_key(known_hosts)
    return {"method": "tasmota-plug", "state": state}


# ---------------------------------------------------------------------------
# Boot + stack verification
# ---------------------------------------------------------------------------


def wait_for_boot(pi: SshTarget, env: RigEnv, *, expect_nfs: bool = True) -> dict[str, Any]:
    """Wait until the device answers SSH and (by default) runs an NFS root."""
    deadline = time.monotonic() + env.boot_timeout
    last = ""
    while time.monotonic() < deadline:
        result = pi.run("findmnt -no SOURCE,FSTYPE /", timeout=25)
        if result.ok and result.out.strip():
            parts = result.out.split()
            info: dict[str, Any] = {
                "source": parts[0] if parts else "",
                "fstype": parts[1] if len(parts) > 1 else "?",
                "nfs": any("nfs" in p for p in parts[1:]),
            }
            if not expect_nfs or info["nfs"]:
                return info
            last = result.out.strip()
        time.sleep(5)
    raise RigError(
        f"device did not come up on an NFS root within {env.boot_timeout}s "
        f"(last root: {last or 'unreachable'}). If the device is off, power it on; "
        f"an SD fallback boot means the TFTP/NFS path failed."
    )


def boot_new_tree(pi: SshTarget, env: RigEnv, *, known_hosts: Path) -> dict[str, Any]:
    """Reboot the device so it picks up the freshly swapped tree, and wait.

    The reboot method is the Tasmota smart plug (hard power cut) when
    ``TASMOTA_HOST`` is configured, else ``sudo reboot`` over SSH.  Tolerates
    the device being unreachable when the reboot is issued (rsync may have
    killed SSH, or it may be mid panic-loop retrying NFS — either way the next
    successful boot lands on the complete tree).  Verifies via ``/proc/uptime``
    that a *fresh* boot actually happened; forces one more reboot if the old
    boot instance merely survived the swap.
    """
    pre = pi.run("cut -d' ' -f1 /proc/uptime 2>/dev/null || echo 0", timeout=15)
    pre_uptime = float(pre.out.strip() or 0) if pre.ok and pre.out.strip() else 0.0
    _reboot_device(pi, env, known_hosts)
    info = wait_for_boot(pi, env)
    post = pi.run("cut -d' ' -f1 /proc/uptime 2>/dev/null || echo 999999", timeout=15)
    post_uptime = float(post.out.strip() or 999999) if post.ok else 999999.0
    if pre_uptime > 0 and post_uptime >= pre_uptime:
        # Same boot instance survived — the reboot never took. Force one more.
        _reboot_device(pi, env, known_hosts)
        time.sleep(10)
        info = wait_for_boot(pi, env)
        info["forced_second_reboot"] = True
    return info


def wait_for_health(pi: SshTarget, *, timeout: int = 300, port: int = 8080) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = pi.run(
            f"curl -s --max-time 8 http://127.0.0.1:{port}/api/health || true", timeout=30
        )
        if result.out.strip():
            try:
                data: dict[str, Any] = json.loads(result.out)
            except json.JSONDecodeError:
                data = {}
            if data:
                return data
        time.sleep(10)
    raise RigError(f"health endpoint did not respond within {timeout}s")


def wait_for_slideshow_evidence(pi: SshTarget, *, timeout: int = 600) -> int:
    """Poll the cage journal until the frontend logs slideshow-ready evidence.

    A first boot runs Phase-2 optimisation on the shipped sample media before
    the playlist fills, so the boot screen can stay up for minutes after the
    health endpoint already answers — a one-shot grep races it.  Scans the
    whole boot journal (the rig's journald is volatile).  Returns the number
    of evidence lines found; 0 means none appeared within *timeout*.
    """
    deadline = time.monotonic() + timeout
    while True:
        result = pi.run(
            "journalctl -u metixel-cage -b --no-pager -o cat 2>/dev/null "
            "| grep -cE 'slideshow is ready|Boot screen dismissed' || true",
            timeout=30,
        )
        text = result.out.strip()
        count = int(text) if text.isdigit() else 0
        if count >= 1 or time.monotonic() >= deadline:
            return count
        time.sleep(15)


def _processing_status(pi: SshTarget) -> dict[str, Any]:
    """Read ``/api/health/processing-status``; ``{}`` when unreadable."""
    result = pi.run(
        "curl -s --max-time 8 http://127.0.0.1:8080/api/health/processing-status || true",
        timeout=20,
    )
    text = result.out.strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _playlist_item_count(pi: SshTarget) -> int:
    """Number of items in the live slideshow playlist (``/run/metixel/playlist.json``)."""
    result = pi.run("cat /run/metixel/playlist.json 2>/dev/null || true", timeout=20)
    text = result.out.strip()
    if not text:
        return 0
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return 0
    return len(data) if isinstance(data, list) else 0


def wait_for_processing_complete(
    pi: SshTarget,
    *,
    timeout: int = 1800,
    poll_interval: int = 10,
    grace: int = 90,
    stable_polls: int = 2,
) -> dict[str, Any]:
    """Block until the device has finished processing (optimising) its media.

    First boot runs the folder watcher's initial scan, then Phase-2
    optimisation over the discovered files, before the playlist is complete.
    Tests that run against a half-processed device race the pipeline — the
    display in particular stays on the boot screen until the playlist fills.

    The gate watches the *current state* rather than one-shot log events, so it
    is immune to the optimiser momentarily reporting an empty queue before the
    watcher has populated it (which would also make the backend's single
    ``initial processing complete`` log line fire prematurely).  It returns once
    both hold and stay stable across *stable_polls* consecutive polls:

      * ``/api/health/processing-status`` reports ``active == "complete"``
        (the optimisation queue has drained), and
      * the playlist holds at least one item (processing produced content).

    A device with no media to process — a vanilla image before any sync, whose
    default watch path is empty — never fills the playlist.  Rather than hang,
    the gate allows a *grace* window for work to appear after the queue first
    reads as complete; if nothing ever starts, it concludes there was nothing to
    process and returns with ``media_found`` False.

    Returns ``{"active", "playlist_items", "media_found"}``.  Raises RigError if
    processing is still not complete within *timeout*.
    """
    deadline = time.monotonic() + timeout
    grace_deadline: float | None = None
    stable = 0
    media_found = False
    snapshot: dict[str, Any] = {"active": None, "playlist_items": 0, "media_found": False}

    while time.monotonic() < deadline:
        active = _processing_status(pi).get("active")
        count = _playlist_item_count(pi)
        snapshot = {"active": active, "playlist_items": count, "media_found": media_found}

        if active == "complete" and count > 0:
            # Queue drained with a populated playlist — processing is done.
            media_found = True
            stable += 1
            if stable >= stable_polls:
                snapshot["media_found"] = True
                return snapshot
        elif active == "complete" and count == 0:
            # Drained but empty: either no media (legitimate) or the watcher has
            # not populated yet (a transient the app will soon overwrite).  Give
            # work a grace window to appear before concluding "nothing to do".
            stable = 0
            if grace_deadline is None:
                grace_deadline = time.monotonic() + grace
            elif time.monotonic() >= grace_deadline:
                snapshot["media_found"] = media_found
                return snapshot
        else:
            # A processing phase is active (or status not readable yet): the
            # device is working — keep waiting and reset any grace window.
            if active not in (None, "complete"):
                media_found = True
            stable = 0
            grace_deadline = None

        time.sleep(poll_interval)

    raise RigError(f"media processing did not complete within {timeout}s (last state: {snapshot})")


def installed_release(pi: SshTarget) -> str | None:
    """Version directory the ``live`` symlink points at (basename), or None."""
    result = pi.run("readlink /opt/metixel/live 2>/dev/null || true", timeout=15)
    target = result.out.strip()
    return target.rsplit("/", 1)[-1] if target else None


def unit_states(pi: SshTarget, units: tuple[str, ...] = METIXEL_UNITS) -> dict[str, str]:
    states: dict[str, str] = {}
    for unit in units:
        result = pi.run(f"systemctl is-active {unit}.service 2>/dev/null || true", timeout=15)
        states[unit] = result.out.strip() or "unknown"
    return states


def nrestarts(pi: SshTarget, unit: str) -> int:
    result = pi.run(
        f"systemctl show {unit}.service -p NRestarts --value 2>/dev/null || echo -1", timeout=15
    )
    try:
        return int(result.out.strip())
    except ValueError:
        return -1


def frontend_pid(pi: SshTarget) -> str | None:
    result = pi.run("pgrep -f 'metixel --mode frontend' | head -1 || true", timeout=15)
    pid = result.out.strip()
    return pid or None


def wait_units_active(
    pi: SshTarget, units: tuple[str, ...], *, timeout: int = 300
) -> dict[str, str]:
    """Poll until every unit reports ``active`` (first boot is slow: the
    backend self-heals dependencies and optimises initial media before the
    health endpoint answers).  Returns the final states for reporting."""
    deadline = time.monotonic() + timeout
    states: dict[str, str] = dict.fromkeys(units, "unknown")
    while time.monotonic() < deadline:
        states = unit_states(pi, units)
        if all(state == "active" for state in states.values()):
            return states
        time.sleep(10)
    return states


def verify_stack(
    pi: SshTarget, *, timeout: int = 300, require_units_active: bool = True
) -> dict[str, Any]:
    """Collect the full health report of a booted Metixel device.

    Order matters: wait for the health endpoint FIRST, then snapshot the unit
    states — the health endpoint only answers once the backend is fully up,
    whereas an early unit snapshot would catch first-boot services still
    inactive/activating (dependency self-heal + initial media optimisation).

    ``require_units_active=False`` is for the OLD side of an OTA scenario:
    older images may legitimately crash-loop their frontend (the Mesa/pi3d
    EGL regression), and the OTA path only needs the backend + health API.
    """
    health = wait_for_health(pi, timeout=timeout)
    if require_units_active:
        units = wait_units_active(pi, METIXEL_UNITS, timeout=timeout)
    else:
        units = unit_states(pi)
    return {
        "units": units,
        "health": health,
        "version": installed_release(pi),
        "frontend_pid": frontend_pid(pi),
        "cage_restarts": nrestarts(pi, "metixel-cage"),
    }


def collect_findings(pi: SshTarget) -> list[str]:
    """Report-only image-health findings (never fails a test by design)."""
    findings: list[str] = []
    failed = pi.run(
        "systemctl --failed --plain --no-legend --no-pager 2>/dev/null | awk '{print $1}' || true",
        timeout=20,
    )
    for unit in (line.strip() for line in failed.out.splitlines()):
        if unit:
            findings.append(f"failed unit: {unit}")
    wait_active = pi.run(
        "systemctl is-active systemd-networkd-wait-online.service 2>/dev/null || true", timeout=20
    )
    if "active" in wait_active.out:
        jobs = pi.run(
            "systemctl list-jobs --plain --no-legend --no-pager 2>/dev/null "
            "| grep -c network-online || true",
            timeout=20,
        )
        if jobs.out.strip().isdigit() and int(jobs.out.strip()) > 0:
            findings.append(
                "systemd-networkd-wait-online is blocking network-online.target "
                "(unconfigured wlan0?) — backend boot will stall without the rig override"
            )
    userconf = pi.run("systemctl is-enabled userconfig.service 2>/dev/null || true", timeout=20)
    if "enabled" in userconf.out:
        findings.append(
            "userconfig.service is enabled — interactive wizard will hog tty1 headlessly"
        )
    managers = pi.run(
        "systemctl is-enabled systemd-networkd NetworkManager 2>/dev/null || true", timeout=20
    )
    enabled_managers = [
        line.strip() for line in managers.out.splitlines() if line.strip() == "enabled"
    ]
    if len(enabled_managers) >= 2:
        findings.append("both systemd-networkd and NetworkManager are enabled (dual-manager image)")
    restarts = nrestarts(pi, "metixel-cage")
    if restarts > 0:
        findings.append(f"metixel-cage has restarted {restarts} time(s) since boot")
    return findings


def nginx_host_state(pi: SshTarget) -> dict[str, str]:
    """The device's nginx host state exactly as the host has it on disk and in systemd.

    Deliberately read-only and deliberately NOT the app's ``/api/ssl/status``:
    that reports what the *config* asks for, while ``systemctl`` +
    ``sites-enabled`` report what is actually running.  They diverge when nginx
    is up without the Metixel site — which dpkg will not do to a *disabled*
    unit (``deb-systemd-invoke`` refuses it), but an earlier HTTPS enable, a
    manual ``systemctl start``, or a frame whose host state was never
    re-converged all can — and whenever nginx's stock ``sites-enabled/default``
    placeholder survives, since that block holds :80 as ``default_server`` and
    shadows the dashboard proxy.

    It also reports the **unit preset declaration** in
    ``/etc/systemd/system-preset/99-metixel.preset``, because that is what makes
    the disabled state durable: systemd populates /etc from presets on the first
    boot of an image with an empty machine-id (``Detected first boot`` →
    ``Populated /etc with preset unit settings``), and nginx's preset is its
    default, ``enabled``.  Without the declaration, a frame that was installed
    correctly re-arms nginx on its very first boot.
    """
    result = pi.run(
        "\n".join(
            [
                'echo "active=$(systemctl is-active nginx 2>/dev/null || true)"',
                'echo "enabled=$(systemctl is-enabled nginx 2>/dev/null || true)"',
                "[ -e /etc/nginx/sites-enabled/default ] "
                '&& echo "default_site=linked" || echo "default_site=absent"',
                "[ -e /etc/nginx/sites-enabled/metixel ] "
                '&& echo "metixel_site=linked" || echo "metixel_site=absent"',
                "sudo -n iptables -t nat -C PREROUTING -p tcp --dport 80 "
                "-j REDIRECT --to-port 8080 2>/dev/null "
                '&& echo "redirect=present" || echo "redirect=absent"',
                "PRESET=/etc/systemd/system-preset/99-metixel.preset",
                'if sudo -n grep -qx "disable nginx.service" "$PRESET" 2>/dev/null; then',
                '  echo "preset_declaration=disable"',
                'elif sudo -n grep -qx "enable nginx.service" "$PRESET" 2>/dev/null; then',
                '  echo "preset_declaration=enable"',
                "else",
                '  echo "preset_declaration=absent"',
                "fi",
            ]
        ),
        timeout=60,
    )
    state: dict[str, str] = {}
    for line in result.out.splitlines():
        key, sep, value = line.partition("=")
        if sep and value.strip():
            state[key.strip()] = value.strip()
    return state


def ap_host_state(pi: SshTarget) -> dict[str, str]:
    """Live host state of the captive-portal units: hostapd, dnsmasq, and wlan0.

    ``reconcile.sh`` §6 unmasks and disables both because the backend's
    ``NetworkMonitor`` starts them itself — only when the frame has lost its
    network, and only after a grace period.  An auto-starting hostapd is not
    cosmetic: it takes wlan0 into AP mode inside the boot, on the very interface
    the frame uses to reach its network, and the hotspot is then visible to every
    client near the frame.

    It also reports the **unit preset declarations** for both units, because the
    disable has to survive the first boot of an image with an empty machine-id:
    systemd populates /etc from unit presets before it queues the boot transaction
    (``Detected first boot`` → ``Populated /etc with preset unit settings``), these
    units are named in no distro preset file, and systemd's default preset is
    ``enabled``.  A rig run measured exactly that — an exported tree with both
    units disabled booted with ``wlan0: AP-ENABLED``.
    """
    script = """\
set +e
PRESET=/etc/systemd/system-preset/99-metixel.preset
for u in hostapd dnsmasq; do
  echo "${u}_enabled=$(systemctl is-enabled "$u" 2>/dev/null || true)"
  echo "${u}_active=$(systemctl is-active "$u" 2>/dev/null || true)"
  if sudo -n grep -qx "disable ${u}.service" "$PRESET" 2>/dev/null; then
    echo "preset_${u}=disable"
  elif sudo -n grep -qx "enable ${u}.service" "$PRESET" 2>/dev/null; then
    echo "preset_${u}=enable"
  else
    echo "preset_${u}=absent"
  fi
done
echo "hostapd_processes=$(pgrep -xc hostapd 2>/dev/null || echo 0)"
APLOG=$(sudo -n journalctl -b --no-pager 2>/dev/null | grep -c 'wlan0: AP-ENABLED')
echo "ap_enabled_events=$APLOG"
"""
    result = pi.run(script, timeout=60)
    state: dict[str, str] = {}
    for line in result.out.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            state[key.strip()] = value.strip()
    return state


def unit_journal_tail(pi: SshTarget, unit: str, *, lines: int = 20) -> str:
    """Recent journal lines for one unit; ``""`` when they cannot be read.

    Evidence helper for host-state failures.  ``data/logs/*.log`` is empty by
    default (``system.log_level`` ships as ``NONE``), so the journal is the only
    record of what started, stopped, or converged a service — which is exactly
    what a host-state assertion needs to explain itself.
    """
    result = pi.run(
        f"sudo -n journalctl -u {unit} -b --no-pager -o short-iso 2>/dev/null "
        f"| tail -n {lines} || true",
        timeout=30,
    )
    return result.out.strip()


#: Unit-file states that mean "systemd will start this unit at boot".
BOOT_ENABLED_STATES = frozenset({"enabled", "enabled-runtime", "static", "indirect", "linked"})


def unit_enable_trace(pi: SshTarget, unit: str, *, newest: int = 12) -> str:
    """Evidence for HOW *unit* ended up enabled on a freshly booted tree.

    "nginx is enabled" on its own is not actionable, because enablement can land
    in three different places, and each one has a different owner:

    * the **image build** shipped the wants symlink (the shipped tree is wrong);
    * an **install/update** enabled it (``reconcile.sh`` / ``nginx_apply.sh``);
    * a **burst during boot** enabled a batch of units (whatever wrote the links
      lives outside the release — the netboot kit, an apt transaction's postinst,
      or a first-boot helper).

    The probes separate them: symlink timestamps say *when* enablement landed and
    whether neighbours share the same second (a shared timestamp = one actor
    enabling a batch); the ``unit=<name> comm=`` audit lines say *who* queued the
    start job (``comm="systemd"`` means the unit was already wanted when systemd
    built the boot transaction, ``comm="systemctl"`` means somebody asked for it
    explicitly); dpkg stamps distinguish ``deb-systemd-helper`` (dpkg-driven)
    from a plain symlink write; and the apt timers' last-trigger time shows
    whether a first-boot ``apt-daily`` run — the classic way a package re-arms a
    service the release had disabled — fired on that boot.

    Every probe is best-effort; returns ``""`` when nothing could be read.
    """
    script = f"""\
set +e
U="{unit}"
echo "unit-file-state: $(systemctl is-enabled "$U" 2>/dev/null)"
echo "preset: $(systemctl show "$U" -p UnitFilePreset --value 2>/dev/null)"
W=/etc/systemd/system/multi-user.target.wants/$U.service
D=/var/lib/systemd/deb-systemd-helper-enabled
echo "wants-link: $(stat -c %y "$W" 2>/dev/null || echo absent)"
echo "dpkg-stamp: $(stat -c %y "$D/$U.service" 2>/dev/null || echo absent)"
echo "dpkg-also: $(stat -c %y "$D/$U.service.dsh-also" 2>/dev/null || echo absent)"
echo "dpkg-log-lines: $(sudo -n wc -l < /var/log/dpkg.log 2>/dev/null || echo unreadable)"
echo "newest-wants-links:"
sudo -n stat -c '  %y  %n' /etc/systemd/system/*.wants/*.service 2>/dev/null \\
  | sort | tail -n {newest}
echo "start-job-author(this boot):"
sudo -n journalctl -b --no-pager -o short-iso 2>/dev/null \\
  | grep -oE "unit=$U comm=.[a-z-]+." | sort -u
echo "enablement-activity(this boot):"
sudo -n journalctl -b --no-pager -o short-iso 2>/dev/null \\
  | grep -iE 'Created symlink|preset|deb-systemd' | head -n 8
echo "apt-timers:"
systemctl show apt-daily.timer apt-daily-upgrade.timer \\
  -p LastTriggerUSec -p Persistent --value 2>/dev/null | paste -sd' '"""
    result = pi.run(script, timeout=90)
    return result.out.strip()


# ---------------------------------------------------------------------------
# Journal error gate
# ---------------------------------------------------------------------------

#: Regex matching error-level output in the Metixel units' journals: the
#: app's log-format level markers, uncaught Python tracebacks, and the
#: exception line that ends a traceback.  Exception lines are matched as
#: "line starts with a class name ending in Error/Exception" — application
#: log lines start with a timestamp digit, so the anchored alternative can
#: only hit raw traceback output.
_JOURNAL_APP_ERROR_RE = (
    r"\[ERROR\]|\[CRITICAL\]|\[FATAL\]"
    r"|Traceback \(most recent call last\)"
    r"|^[A-Za-z_][A-Za-z0-9_.]*(Error|Exception):"
)

#: Known-harmless journal error signatures the gate drops.  Each entry is a
#: regex matched against the full line; the comment records why the match is
#: safe to ignore.  Calibrated against the physical rig — additions must
#: carry a justification, not just silence noise.
_JOURNAL_ERROR_ALLOWLIST: tuple[tuple[str, str], ...] = (
    # brcmfmac (Pi 5 Broadcom Wi-Fi) emits this while tearing down AP mode —
    # observed during the controller's stale-AP cleanup after an unclean
    # power-cycle, while the AP itself started and ran fine (hostapd up for
    # its full 10-minute window).  Driver-internal teardown noise, not a
    # kernel health error; a genuine AP failure surfaces at app level (the
    # backend logs "AP start failed") and is still gated there.
    (r"brcmf_cfg80211_stop_ap: setting AP mode failed", "brcmfmac AP teardown noise (Pi 5)"),
    # One-shot brcmfmac scheduled-scan timeout, observed ~10s into a boot
    # while NetworkManager ran a background scan, on a boot where eth0 was
    # fully connected and wlan0 unmanaged (no AP involved, no functional
    # impact).  Driver-internal scan noise; a genuinely dead Wi-Fi stacks
    # follow-on messages (firmware crashes, app-level failures) that remain
    # gated.
    (r"brcmf_escan_timeout: timer expired", "brcmfmac scan timeout (Pi 5, boot-time, benign)"),
)

#: Error signatures that are safe to ignore ONLY on a netboot rig (NFS rootfs),
#: where the symptom cannot occur on real block-device hardware.  Applied only
#: when :func:`_is_netboot` detects an NFS root, so the same error on SD-card/
#: eMMC hardware is genuine and still fails the gate.
_NETBOOT_JOURNAL_ALLOWLIST: tuple[tuple[str, str], ...] = (
    # systemd-growfs-root grows the root partition to fill its block device.
    # On a netboot rig the rootfs is an NFS mount — there is no block device to
    # grow — so the unit fails harmlessly at every boot (leaving the system
    # "degraded").  A netboot artifact, not a device-health error; on real
    # hardware growfs succeeds and any failure here is genuine and still gated.
    (r"systemd-growfs-root|Grow Root File System", "growfs no-op on netboot NFS rootfs"),
)


def _is_netboot(pi: SshTarget) -> bool:
    """True if the device's root filesystem is an NFS mount (a netboot rig).

    The rig netboots (TFTP + NFS root); a real device boots from SD-card/eMMC.
    Used to scope netboot-only journal allowlist entries (e.g. the growfs
    no-op) so the same error on block-device hardware is still gated.
    """
    result = pi.run("findmnt -no FSTYPE / 2>/dev/null || true", timeout=15)
    return result.out.strip().lower() in ("nfs", "nfs4", "nfs4f")


def _journal_allowlisted(
    line: str, allowlist: tuple[tuple[str, str], ...] = _JOURNAL_ERROR_ALLOWLIST
) -> bool:
    """Whether *line* matches a known-harmless allowlist entry."""
    return any(re.search(pattern, line) for pattern, _reason in allowlist)


def scan_journal_errors(pi: SshTarget, *, since: str = "") -> dict[str, list[str]]:
    """Scan the journal for app and OS errors — the suite's error gate.

    Two scopes, both restricted to the current boot (``-b``):

    * **App** — the four Metixel units: error-level log records
      (``[ERROR]``/``[CRITICAL]``/``[FATAL]``), uncaught Python tracebacks,
      and traceback exception lines.  A priority filter is deliberately NOT
      used here: Python logging writes to stderr, which journald stores at
      info priority, so ``-p err`` would miss every application error.
    * **OS** — kernel messages at err priority and above (the kernel sets
      proper journal priorities, so ``-p err`` is exact there).

    Lines matching :data:`_JOURNAL_ERROR_ALLOWLIST` are dropped before the
    gate counts them.

    ``since`` restricts the scan to a time window (a systemd timestamp, e.g.
    a unit's ``ExecMainStartTimestamp``).  Scenario B uses it to gate only
    the post-OTA era: the OLD image's journal legitimately contains
    crash-loop noise (the EGL defect this suite exists to catch) and must
    not fire the gate.
    """
    since_arg = f" --since {shlex.quote(since)}" if since else ""
    units = " ".join(f"-u {unit}.service" for unit in METIXEL_UNITS)
    app = pi.run(
        f"journalctl -b{since_arg} --no-pager -o cat {units} 2>/dev/null "
        f"| grep -E '{_JOURNAL_APP_ERROR_RE}' || true",
        timeout=60,
    )
    kernel = pi.run(
        f"journalctl -k -b{since_arg} -p err --no-pager -o cat 2>/dev/null || true",
        timeout=60,
    )
    # Netboot-only exclusions (e.g. the growfs no-op on an NFS root) apply only
    # when the device is actually netbooting; on block-device hardware the same
    # error is genuine and stays gated.
    allowlist = _JOURNAL_ERROR_ALLOWLIST
    if _is_netboot(pi):
        allowlist = allowlist + _NETBOOT_JOURNAL_ALLOWLIST
    return {
        "app_errors": [
            line
            for line in app.out.splitlines()
            if line.strip() and not _journal_allowlisted(line, allowlist)
        ],
        "kernel_errors": [
            line
            for line in kernel.out.splitlines()
            if line.strip() and not _journal_allowlisted(line, allowlist)
        ],
    }


def journal_gate_problems(pi: SshTarget, *, since: str = "") -> list[str]:
    """Flat list of gate violations (``app: …`` / ``kernel: …``); empty = clean.

    Assertion helper for the scenario tests — see :func:`scan_journal_errors`.
    """
    scan = scan_journal_errors(pi, since=since)
    return [f"app: {line}" for line in scan["app_errors"]] + [
        f"kernel: {line}" for line in scan["kernel_errors"]
    ]


# ---------------------------------------------------------------------------
# OTA (scenario B)
# ---------------------------------------------------------------------------


def _http_json(
    url: str, *, payload: dict[str, Any] | None = None, timeout: int = 60
) -> dict[str, Any]:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST" if data is not None else "GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            result: dict[str, Any] = json.loads(resp.read().decode())
            return result
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")[:500]
        raise RigError(f"HTTP {exc.code} from {url}: {body}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RigError(f"cannot reach {url}: {exc}") from exc


def update_status(pi: SshTarget, env: RigEnv) -> dict[str, Any]:
    result = pi.run(
        "curl -s --max-time 10 http://127.0.0.1:8080/api/updates/status || true", timeout=30
    )
    if not result.out.strip():
        return {}
    try:
        status: dict[str, Any] = json.loads(result.out)
        return status
    except json.JSONDecodeError:
        return {}


def resolve_ota_target(env: RigEnv, status: dict[str, Any]) -> str | None:
    """Pinned target wins; otherwise discover a newer release on the channel.

    Returns ``None`` when nothing newer exists (the caller should skip rather
    than fire an update that would reinstall the same version).
    """
    if env.ota_target_version:
        return env.ota_target_version
    available = status.get("available") or {}
    channel = str(status.get("current_channel") or "stable")
    entry = available.get(channel) or {}
    if entry.get("is_newer") and entry.get("version"):
        return str(entry["version"])
    for candidate in available.values():
        if isinstance(candidate, dict) and candidate.get("is_newer") and candidate.get("version"):
            return str(candidate["version"])
    return None


def ota_apply(env: RigEnv, target: str | None) -> dict[str, Any]:
    url = f"http://{env.pi_host}:8080/api/updates/apply"
    payload: dict[str, Any] = {}
    if target:
        payload["version"] = target
    result = _http_json(url, payload=payload, timeout=120)
    if result.get("status") != "ok":
        raise RigError(f"OTA apply refused: {result.get('message', result)}")
    return result


def _ota_log_offset(pi: SshTarget) -> int:
    """Current byte size of the OTA log (0 when absent) — the scan baseline.

    :func:`wait_for_update` captures this right after the update is launched so
    its abort scan only ever sees bytes THIS update writes.  The log is
    ``tee -a`` append-only, so without a baseline a stale failure from an
    earlier update could false-positive the current one.
    """
    res = pi.run(f"stat -c %s {_OTA_LOG} 2>/dev/null || echo 0", timeout=15)
    out = res.out.strip()
    return int(out) if out.isdigit() else 0


def _ota_abort_detail(pi: SshTarget, start_offset: int) -> str | None:
    """Return the current update's log tail if the installer aborted, else None.

    Reads only the bytes written since *start_offset* (bounded to the last 16
    KiB) and scans for :data:`BOOTSTRAP_FAIL_PATTERNS`.  The backend launches
    ``update.sh`` detached and flips ``update_in_progress`` back off
    immediately, and only sets ``last_error`` on a LAUNCH failure — a
    script-level abort (apt fetch failure → rollback) is invisible to the
    status API, so the log is the only reliable signal.
    """
    # ``tail -c +N`` reads from byte N onward; pipe through a bounded tail so a
    # verbose install can't balloon the captured output.
    res = pi.run(
        f"tail -c +{start_offset + 1} {_OTA_LOG} 2>/dev/null | tail -c 16384 || true",
        timeout=25,
    )
    content = res.out
    for pattern in BOOTSTRAP_FAIL_PATTERNS:
        if pattern in content:
            return content[-3000:]
    return None


def wait_for_update(
    pi: SshTarget, env: RigEnv, *, previous: str | None, timeout: int
) -> dict[str, Any]:
    """Poll ``/api/updates/status`` until the installed version changes.

    The backend is intentionally stopped mid-update, so connection errors are
    expected and simply keep the loop alive.

    Also scans the OTA log for the installer's abort markers each tick, so a
    failed update (e.g. an apt fetch failure that rolls back) fails fast with
    the real error instead of waiting out the full timeout for a version change
    that will never come.
    """
    start_offset = _ota_log_offset(pi)
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        result = pi.run(
            "curl -s --max-time 10 http://127.0.0.1:8080/api/updates/status || true", timeout=30
        )
        if result.out.strip():
            try:
                last = json.loads(result.out)
            except json.JSONDecodeError:
                last = {}
            installed = str(last.get("installed_version") or "")
            if (
                installed
                and previous
                and installed != previous
                and not last.get("update_in_progress")
            ):
                return last
        abort = _ota_abort_detail(pi, start_offset)
        if abort is not None:
            raise RigError(f"update aborted — installer log tail:\n{abort}")
        time.sleep(15)
    raise RigError(
        f"update did not complete within {timeout}s — last status: {last}; "
        f"live symlink now: {installed_release(pi)}"
    )


# ---------------------------------------------------------------------------
# Bootstrap install (scenario C)
# ---------------------------------------------------------------------------


def run_bootstrap_install(pi: SshTarget, env: RigEnv) -> None:
    """Download (or push) bootstrap.sh and launch it detached on the device.

    Launched without a controlling TTY, the script's own reboot countdown
    takes the headless branch and reboots immediately after installing — so
    this call returns as soon as the installer is running, and
    :func:`wait_for_bootstrap` does the rest.
    """
    log = "/home/pi/bootstrap-rig.log"
    pi.run(f"rm -f {log}", timeout=15)
    if env.bootstrap_local:
        local = Path(env.bootstrap_local).expanduser()
        if not local.is_file():
            raise RigError(f"BOOTSTRAP_LOCAL not found: {local}")
        scp = [
            "scp",
            "-o",
            "BatchMode=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-i",
            str(pi.key_path),
        ]
        if pi.known_hosts is not None:
            scp += ["-o", f"UserKnownHostsFile={pi.known_hosts}"]
        scp += [str(local), f"{pi.destination}:/tmp/bootstrap.sh"]
        proc = subprocess.run(
            scp,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
        if proc.returncode != 0:
            raise RigError(f"scp bootstrap.sh failed: {proc.stderr[-500:]}")
    else:
        pi.run(
            f"wget -q -O /tmp/bootstrap.sh '{BOOTSTRAP_URL}' "
            f"|| curl -fsSL -o /tmp/bootstrap.sh '{BOOTSTRAP_URL}'",
            timeout=120,
            check=True,
        )
    sanity = pi.run("bash -n /tmp/bootstrap.sh && echo PARSE_OK", timeout=30)
    if "PARSE_OK" not in sanity.out:
        raise RigError("downloaded bootstrap.sh does not parse (bash -n failed)")
    launch = (
        f"sudo -n bash -c 'nohup bash /tmp/bootstrap.sh "
        f"--channel {env.bootstrap_channel} --wifi-country {env.bootstrap_wifi_country} "
        f">{log} 2>&1 &'"
    )
    pi.run(launch, timeout=30)


def wait_for_bootstrap(pi: SshTarget, env: RigEnv) -> str:
    """Poll the installer log for the completion marker; return the new version.

    Also waits out the installer's self-reboot (or triggers one if the device
    somehow stays up), so the caller lands on a freshly booted device.
    """
    log = "/home/pi/bootstrap-rig.log"
    deadline = time.monotonic() + env.bootstrap_timeout
    last_tail = ""
    while time.monotonic() < deadline:
        result = pi.run(f"tail -c 8000 {log} 2>/dev/null || true", timeout=25)
        last_tail = result.out
        match = UPDATE_DONE_RE.search(last_tail)
        if match:
            version = match.group(1)
            # Expect the installer's self-reboot; if the device lingers up, do it ourselves.
            rebooted = False
            reboot_deadline = time.monotonic() + 150
            while time.monotonic() < reboot_deadline:
                if not pi.run("true", timeout=10).ok:
                    rebooted = True
                    break
                time.sleep(10)
            if not rebooted:
                pi.run("sudo -n reboot", timeout=20)
                time.sleep(15)
            return version
        if any(pattern in last_tail for pattern in BOOTSTRAP_FAIL_PATTERNS):
            raise RigError(f"bootstrap failed early:\n{last_tail[-3000:]}")
        time.sleep(20)
    tail = last_tail[-3000:]
    raise RigError(f"bootstrap did not complete within {env.bootstrap_timeout}s; log tail:\n{tail}")


def assert_bare(pi: SshTarget) -> dict[str, Any]:
    """Assert the device is a vanilla image with no Metixel present."""
    opt = pi.run("test -e /opt/metixel && echo present || echo absent", timeout=15)
    units = pi.run(
        "systemctl list-unit-files 'metixel-*' --plain --no-legend --no-pager "
        "2>/dev/null | wc -l || true",
        timeout=15,
    )
    port = pi.run("ss -tln 2>/dev/null | grep -c ':8080 ' || true", timeout=15)
    opt_state = opt.out.strip() or "unknown"
    unit_count = int(units.out.strip()) if units.out.strip().isdigit() else -1
    port_count = int(port.out.strip()) if port.out.strip().isdigit() else -1
    checks: dict[str, Any] = {
        "opt_metixel": opt_state,
        "metixel_units": unit_count,
        "port_8080_listeners": port_count,
    }
    problems = []
    if opt_state != "absent":
        problems.append("/opt/metixel exists")
    if unit_count > 0:
        problems.append(f"{unit_count} metixel unit file(s) present")
    if port_count > 0:
        problems.append("something is already serving port 8080")
    if problems:
        raise RigError("device is not a bare vanilla image: " + "; ".join(problems))
    return checks


# ---------------------------------------------------------------------------
# External test suites — web-UI E2E + on-device functional
#
# Fired after each scenario's own checks (definition order puts them last in
# every scenario module, so the journal gate only ever scans the scenario's
# own era).  They close the coverage gap the rig tests cannot: the Playwright
# suite walks the real dashboard on the live frame, and the functional suite
# drives the Wi-Fi/AP/sudo/DDC hardware on the device itself.
# ---------------------------------------------------------------------------

#: Hard caps for the child suites.  Both are long by nature (the web suite
#: walks every dashboard route on a live frame; the functional suite drives
#: Wi-Fi/AP hardware), but a runaway must not hang the rig run forever — at
#: the cap the child is killed and reported as a failure.
WEB_TESTS_TIMEOUT = 45 * 60
FUNCTIONAL_TESTS_TIMEOUT = 60 * 60

_PI_DIR = Path(__file__).resolve().parent
_REPO_DIR = _PI_DIR.parents[1]

#: Stable location for the ssh/scp shim (see :func:`_ssh_shim_dir`) and for
#: the child suites' captured output, so a failed run is always reproducible
#: from the logs without re-running the scenario.
_SSH_SHIM_DIR = Path(tempfile.gettempdir()) / "metixel-rig-ssh-shim"
_SUITE_LOG_DIR = Path(tempfile.gettempdir())


def _ssh_shim_dir(env: RigEnv, known_hosts: Path) -> Path:
    """Write ``ssh``/``scp`` wrappers that carry the rig's identity, and return the dir.

    The web suite's global setup and ``scripts/run_functional_tests.sh`` both
    shell out to plain ``ssh``/``scp`` with no key or host-key options of their
    own.  The rig reaches the device with a dedicated key and a dedicated
    known_hosts (the host key changes with every tree swap), so the wrappers
    inject exactly the options :meth:`SshTarget._ssh_args` uses for key auth.
    Prepending the shim dir to ``PATH`` makes the child suites reach the Pi
    the same way the rig does, without touching the workstation's own
    ``~/.ssh``.
    """
    real_ssh = shutil.which("ssh")
    real_scp = shutil.which("scp")
    if not real_ssh or not real_scp:
        raise RigError("ssh/scp not found on the workstation PATH — cannot run the child suites")
    key = Path(env.pi_ssh_key).expanduser()
    if not key.is_file():
        raise RigError(f"Pi SSH key not found: {key}")
    opts = [
        "-o",
        "ConnectTimeout=10",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=8",
        "-o",
        f"UserKnownHostsFile={known_hosts}",
        "-o",
        "BatchMode=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-i",
        str(key),
    ]
    quoted = " ".join(shlex.quote(opt) for opt in opts)
    _SSH_SHIM_DIR.mkdir(parents=True, exist_ok=True)
    for tool, real in (("ssh", real_ssh), ("scp", real_scp)):
        wrapper = _SSH_SHIM_DIR / tool
        wrapper.write_text(f'#!/bin/sh\nexec {shlex.quote(real)} {quoted} "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
    return _SSH_SHIM_DIR


def _shim_path_env(shim: Path) -> dict[str, str]:
    """``PATH`` env mapping that puts the ssh/scp shim ahead of the system one."""
    return {"PATH": f"{shim}{os.pathsep}{os.environ.get('PATH', '')}"}


def _run_child_suite(
    cmd: list[str],
    *,
    cwd: Path,
    label: str,
    log_path: Path,
    timeout: int,
    extra_env: dict[str, str],
) -> str:
    """Run one child suite, capturing all output to *log_path*.

    Returns ``""`` on success, or a diagnostic (exit code + output tail + log
    path) on failure/timeout, so the calling test can assert on it directly.
    """
    env = {**os.environ, **extra_env}
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError:
        return f"{label}: command not found: {cmd[0]}"
    except subprocess.TimeoutExpired as exc:
        raw = exc.stdout or ""
        partial = raw.decode(errors="replace") if isinstance(raw, bytes) else raw
        log_path.write_text(partial, encoding="utf-8")
        return f"{label} timed out after {timeout // 60} min (partial log: {log_path})"
    output = (proc.stdout or "") + (proc.stderr or "")
    log_path.write_text(output, encoding="utf-8")
    if proc.returncode == 0:
        return ""
    tail = "\n".join(output.splitlines()[-40:])
    return f"{label} exited {proc.returncode} — full log: {log_path}\n--- last 40 lines ---\n{tail}"


def run_web_tests(env: RigEnv, known_hosts: Path, *, label: str) -> str:
    """Run the Playwright web-UI suite (``testing/web-tests``) against the live device.

    Returns ``""`` on success or a diagnostic on failure.  The dashboard URL
    targets the backend port directly (no dependency on the 80→8080 redirect);
    the destructive spec is opt-in (``RUN_DESTRUCTIVE`` unset → self-skips) and
    ``samba.spec.js`` self-skips without ``smbclient``.
    """
    npx = shutil.which("npx")
    if not npx:
        return (
            "web-UI suite: npx not found on PATH — install Node.js on the "
            "workstation, or pass --no-extra-suites"
        )
    web_dir = _PI_DIR.parent / "web-tests"
    if not (web_dir / "package.json").is_file():
        return f"web-UI suite: testing/web-tests not found at {web_dir}"
    shim = _ssh_shim_dir(env, known_hosts)
    extra_env = {
        **_shim_path_env(shim),
        # Port 80, NOT :8080.  The dashboard is reached through the iptables
        # 80→8080 REDIRECT (reconcile.sh), and ssl.spec.js derives its HTTPS
        # base from page.url() — a :8080 base would make it TLS-handshake the
        # plain-HTTP Flask port.  Port 80 is what the whole suite is written
        # against (the README default).
        "METIXEL_URL": f"http://{env.pi_host}",
        "METIXEL_HOST": env.pi_host,
        "METIXEL_SSH_USER": env.pi_user,
    }
    return _run_child_suite(
        [npx, "playwright", "test"],
        cwd=web_dir,
        label="web-UI suite",
        log_path=_SUITE_LOG_DIR / f"metixel-rig-web-{label}.log",
        timeout=WEB_TESTS_TIMEOUT,
        extra_env=extra_env,
    )


def run_functional_tests(env: RigEnv, known_hosts: Path, *, label: str) -> str:
    """Run the on-device functional suite via ``scripts/run_functional_tests.sh``.

    Returns ``""`` on success or a diagnostic on failure.  The script copies
    the latest local tests to the Pi and drives Wi-Fi/AP, sudo and the
    media/API stack over SSH; it treats skipped tests as failures (a skipped
    functional test proves nothing), so a green result means the device
    genuinely exercised every suite.  Needs ``testing/functional/.env`` with
    the Wi-Fi test credentials on the workstation (pushed to the device).
    """
    script = _REPO_DIR / "scripts" / "run_functional_tests.sh"
    if not script.is_file():
        return f"functional suite: launcher not found at {script}"
    shim = _ssh_shim_dir(env, known_hosts)
    return _run_child_suite(
        ["bash", str(script), env.pi_host, env.pi_user],
        cwd=_REPO_DIR,
        label="functional suite",
        log_path=_SUITE_LOG_DIR / f"metixel-rig-functional-{label}.log",
        timeout=FUNCTIONAL_TESTS_TIMEOUT,
        extra_env=_shim_path_env(shim),
    )
