# Netboot rig suite (`testing/pi`)

Workstation-driven tests for **image boot, OTA upgrade, and fresh-install**
paths on a physical Pi that netboots over the LAN — no SD-card flashing, ever.

## How the rig works

```
workstation (pytest, SSH)
   ├── Pi 5  192.0.2.122   netboot: EEPROM BOOT_ORDER → DHCP opt 66 →
   │                        NAS TFTP (boot files) → NFS v3 root (rootfs tree)
   └── NAS  192.0.2.60     TFTP + NFS export of the rootfs tree (ZFS-backed)
```

Each scenario **swaps the NFS rootfs tree server-side**: extract the rootfs
partition from a pi-gen image → ZFS-snapshot the export (rollback safety) →
root rsync the tree → apply the minimal rig prep → reboot the Pi.  The TFTP
boot files never change between scenarios.  The Pi's SD card is irrelevant
(the suite never touches it; a bare SD is only an SD-fallback safety net).

## Scenarios

| Module | What it proves |
|---|---|
| `test_new_image.py` | The newest pi-gen image boots netrooted and the full stack is healthy (services, health API, frontend, display reaches the slideshow, cage not crash-looping). Version matches the image's release tag. |
| `test_ota_upgrade.py` | An older image boots (backend + health API only — older images may legitimately crash-loop their frontend, the defect this suite exists to catch), then `POST /api/updates/apply` (the real web-UI OTA path → `scripts/update.sh` clone/install/swap/health-check) lands the device on a newer release, fully healthy, with no rollback. |
| `test_bootstrap_install.py` | A vanilla Trixie Lite image boots **bare**, then the documented one-line installer (`bootstrap.sh` from the repo's main branch, Path B in `docs/INSTALLATION.md`) installs Metixel and the device comes up healthy in the Blue/Green layout. |

Each module also runs **report-only image-health checks** (failed units,
network-online stalls, the userconfig wizard, dual network managers, cage
restarts) surfaced as pytest warnings — findings never fail a run.

## Prerequisites

1. **A netbooting Pi rig** — see the internal `metixel-pi-gen` repo's
   `docs/netboot-test-rig.md` for the full architecture (EEPROM boot order,
   DHCP options, TFTP layout, NFS export).  Summary: `BOOT_ORDER=0xf12`,
   DHCP option 66 → NAS, TFTP dir named after the last 8 hex digits of the
   board serial, **no initramfs files** in the TFTP dir (the RPi initramfs has
   no NFS support and panics), NFS v3 export of an unpacked rootfs tree.
2. **Workstation sudo** — image extraction loop-mounts and the root rsync need
   it.  Run `sudo -v` before a session (the suite skips with a clear message
   without it).
3. **The Pi powered on and reachable** at session start (the suite needs a
   live device to issue the first reboot).
4. **Images**: pi-gen outputs in `PIGEN_DEPLOY_DIR`, plus a vanilla Trixie
   Lite image for scenario C.
5. **Internet on the Pi** for scenarios B and C — OTA and bootstrap clone from
   GitHub (that *is* the real install path).

## Setup

```bash
cp testing/pi/.env.example testing/pi/.env   # then fill in your rig's values
sudo -v                                       # workstation sudo session
```

`.env` is gitignored — real addresses/credentials never enter the repo.

## Running

```bash
# one scenario (typical: 10–40 min each; OTA/bootstrap dominate)
.venv/bin/python -m pytest testing/pi/test_new_image.py -v

# everything, serially (~1.5–3 h: three tree swaps + installs)
.venv/bin/python -m pytest testing/pi/ -v

# selections
.venv/bin/python -m pytest testing/pi/ -v -k "ota"
```

Run from the repo root.  The suite is gated behind the `pi` marker and
excluded from CI (`testpaths` points at `testing/unit_tests`).

## What a scenario changes (and what it doesn't)

**Changed on the NAS** (all per scenario, snapshot-protected):
the rootfs tree (rsync `--delete`), then the rig prep: fstab PARTUUID
stripping, `pi` user creation/key injection (vanilla images), builder-uid
ownership repair, sshd enablement, and — with `RIG_APPLY_FIXES=1` — the two
documented headless fixes (`userconfig.service` masked — RasPi OS `sshswitch`
re-enables it every boot, so unlinking is not enough — and
`systemd-networkd-wait-online` bounded to eth0/60 s).  Each image's **boot
partition** is also synced into `TFTP_DIR` (kernel, DTBs, GPU firmware — the
rig's own `config.txt`/`cmdline.txt` are never touched), because the netboot
kernel must match the rootfs module tree or `vc4`/`v3d` never load and the
display stays dead.

**Never touched**: the TFTP boot files, the Pi's SD card, the workstation
repo (no commits), or anything outside the NAS export dataset.

## Troubleshooting

- **Suite skips: "Pi not reachable"** — power the Pi on; it netboots by
  itself (no console needed).
- **Suite skips: "sudo session required"** — `sudo -v`, then re-run.
- **Device came up on SD (`ext4` root, not NFS)** — the TFTP/NFS path failed;
  check the NAS services and that no initramfs files were added to the TFTP
  dir.
- **Rollback after a bad tree swap** — on the NAS:
  `zfs list -t snapshot -o name,creation ZFSVolume/metixel/rootfs` then
  `zfs rollback <dataset>@pre-suite-<epoch>` (the suite keeps the newest
  `SNAPSHOTS_TO_KEEP` snapshots).
- **OTA skipped: "nothing newer on channel"** — pin `OTA_TARGET_VERSION` in
  `.env` (tag, branch, or SHA).
- **First SSH after a swap prompts about a changed host key** — it shouldn't
  (the suite keeps a dedicated `known_hosts` and wipes it per swap); if you
  see it manually, `ssh-keygen -R <PI_HOST>`.