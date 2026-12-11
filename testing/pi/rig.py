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
import struct
import subprocess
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
BOOTSTRAP_FAIL_PATTERNS = ("Rollback complete", "fatal:")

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
    nas_zfs_dataset: str = ""
    tftp_dir: str = ""
    snapshots_to_keep: int = 3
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
            nas_zfs_dataset=s("NAS_ZFS_DATASET"),
            tftp_dir=s("TFTP_DIR"),
            snapshots_to_keep=i("SNAPSHOTS_TO_KEEP", 3),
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
    images = sorted(
        (
            p
            for p in deploy.iterdir()
            if p.name.startswith("image_") and p.suffix in (".xz", ".img")
        ),
        key=lambda p: p.stat().st_mtime,
    )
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

    @contextmanager
    def mounted(self, image: Path) -> Iterator[MountedImage]:
        """Decompress + loop-attach an image once; yield for partition mounts."""
        require_sudo()
        decompressed: Path | None = None
        loop_dev: str | None = None
        try:
            if image.suffix == ".xz":
                decompressed = self.workdir / "disk.img"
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
        """Mount one partition of an already-attached image read-only."""
        part_dev = f"{img.loop_dev}p{part.index + 1}"
        mount = img.workdir / name
        mount.mkdir(parents=True, exist_ok=True)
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


def nas_snapshot(nas: SshTarget, dataset: str, keep: int) -> str | None:
    """ZFS-snapshot the export dataset (rollback safety) and prune old ones."""
    if not dataset:
        return None
    name = f"pre-suite-{int(time.time())}"
    nas.run(f"zfs snapshot {dataset}@{name}", timeout=120, check=True)
    listing = nas.run(
        f"zfs list -t snapshot -o name -H -s creation {dataset} 2>/dev/null | grep pre-suite-",
        timeout=60,
    )
    snaps = [line.strip() for line in listing.out.splitlines() if "pre-suite-" in line]
    for stale in snaps[: max(0, len(snaps) - keep)]:
        nas.run(f"zfs destroy {stale}", timeout=120)
    return name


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
    snapshot: str | None
    changes: dict[str, str] = field(default_factory=dict)


def prepare_image(
    env: RigEnv,
    nas: SshTarget,
    extractor: ImageExtractor,
    which: str,
    pubkey: str,
    known_hosts: Path,
) -> PreparedImage:
    """Full server-side tree swap: resolve → extract → snapshot → boot-sync → rsync → prep."""
    image = resolve_image(env, which)
    version = version_from_filename(image.name)
    snapshot = nas_snapshot(nas, env.nas_zfs_dataset, env.snapshots_to_keep)
    changes: dict[str, str] = {}
    with extractor.mounted(image) as img:
        head = img.source.open("rb").read(512)
        boot_part = parse_mbr_bootfs(head)
        root_part = parse_mbr_rootfs(head)
        with extractor.partition_mount(img, boot_part, "bootmnt") as boot_mount:
            changes.update(sync_boot_files(boot_mount, env, known_hosts))
        with extractor.partition_mount(img, root_part, "mnt") as root_mount:
            rsync_tree(root_mount, env, known_hosts)
    changes.update(prep_tree_on_nas(nas, env, pubkey))
    return PreparedImage(image=image, version=version, snapshot=snapshot, changes=changes)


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


def _journal_allowlisted(line: str) -> bool:
    """Whether *line* matches a known-harmless allowlist entry."""
    return any(re.search(pattern, line) for pattern, _reason in _JOURNAL_ERROR_ALLOWLIST)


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
    return {
        "app_errors": [
            line for line in app.out.splitlines() if line.strip() and not _journal_allowlisted(line)
        ],
        "kernel_errors": [
            line
            for line in kernel.out.splitlines()
            if line.strip() and not _journal_allowlisted(line)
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


def wait_for_update(
    pi: SshTarget, env: RigEnv, *, previous: str | None, timeout: int
) -> dict[str, Any]:
    """Poll ``/api/updates/status`` until the installed version changes.

    The backend is intentionally stopped mid-update, so connection errors are
    expected and simply keep the loop alive.
    """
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
