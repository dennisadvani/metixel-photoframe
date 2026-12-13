# Netboot rig setup — building your own

How to reproduce the network-boot test rig that `testing/pi` drives, on **your**
network, with **your** server stack.  This document is deliberately
implementation-agnostic: it describes the *contract* each piece of
infrastructure must fulfil (DHCP options, TFTP layout, NFS export properties)
rather than any particular router OS, DHCP server, TFTP daemon, or NAS
product — implement the contract with whatever you already run.

Nothing here is specific to any one rig: every address, path, serial and MAC
below is a `<placeholder>`.

## Why netboot?

The suite validates **image boot → OTA upgrade → fresh install** on a physical
Pi without ever flashing an SD card.  The Pi boots entirely over the LAN —
boot files via TFTP, root filesystem via NFS — so a "release" is just a file
tree on a server.  The suite swaps that tree server-side per scenario and
reboots (over SSH, or through a network-controllable power switch — see the
README's *Power control* section).  Zero hardware intervention per test.

## Topology

```
        (1) DHCP: address + option 66 ─────────────┐
                                                   ▼
   your DHCP server (any router) ────────►   the test Pi
                                                   │
        (2) TFTP: boot files      (3) NFS: rootfs  │
   your file server ◄──────────────────────────────┘
   (TFTP root + NFS export of an unpacked rootfs tree)

   your workstation ── SSH ──► Pi and file server (drives the suite)
```

You need:

| Piece | Requirement |
|---|---|
| Test Pi | Any netbooting Raspberry Pi with Ethernet (the suite was built on a Pi 5; the boot chain below is the Pi 5 ROM's — older models differ slightly) |
| File server | Any machine that can run a TFTP service and an NFS v3 server, with disk space for several rootfs trees (~5–10 GB each) |
| DHCP | Any server that supports a per-client DHCP option (66) — most router firmwares and DHCP servers do |
| Workstation | Linux with `sudo` (the suite loop-mounts images and rsyncs as root), SSH keys to the Pi and the file server |
| SD card (optional) | Only for the one-time first boot in step 1; afterwards a bare/empty card is a useful fallback detector |
| Power switch (optional) | Network-controllable mains outlet for deterministic power cycles; see README → *Power control* |

## The boot chain, end to end

1. **Bootloader boot order** — the Pi's EEPROM is set to prefer network boot:
   `BOOT_ORDER=0xf12`.  The digits read right-to-left, rightmost first:
   `1`=SD, `2`=network, `4`=USB, `6`=NVMe, `F`=repeat.  So `0xf12` = network →
   SD → repeat forever.  Two traps: `0xf21` (a common guess) means *SD first*
   and never reaches the network digit, and the factory default contains no
   network entry at all.  Apply the setting with the Raspberry Pi EEPROM
   configuration mechanism (see the Raspberry Pi network-boot documentation;
   the value is what matters, any tooling that writes it works).  Verify after
   a reboot: `vcgencmd bootloader_config | grep BOOT_ORDER`.
2. **DHCP** — the Pi gets its address normally (the kernel command line ends
   with `ip=dhcp`).  In addition, the Pi's client entry must offer
   **DHCP option 66 (TFTP server / boot-server address)** set to your file
   server's address.  Scope option 66 to the Pi alone (per-client entry or
   MAC reservation) so other devices are unaffected.  Leave **option 67 (boot
   filename) empty**: the Pi 5's ROM drives its own fetch sequence, and a
   bootfile value makes it request that file directly — which is never a
   bootable format.
3. **TFTP** — the ROM fetches from a directory named after the **last 8 hex
   digits of the board serial** (e.g. serial `0123456789abcdef` → directory
   `89abcdef`).  This is Pi 5 ROM behaviour; older guides for Pi 2/3/4 describe
   full-serial directories, and serving only those makes a Pi 5 fail silently.
   The directory must contain the boot partition of a built image (see step 5)
   **with two edits**: no `initramfs*` files (critical — see pitfalls), and a
   `cmdline.txt` patched for an NFS root (see below).
4. **NFS root** — the file server exports an **unpacked rootfs tree** (a plain
   directory, not a disk image) with the properties in the table below.  The
   suite rsyncs image rootfs trees into it, root-to-root, so numeric ownership
   survives; the backing filesystem must preserve POSIX uid/gid/permissions.
5. **Images** — scenarios A/B boot pre-built images with Metixel installed;
   scenario C boots a stock Raspberry Pi OS Lite image and installs via
   `scripts/bootstrap.sh`.  Build the A/B images with your own automated
   image-build pipeline from a recent release.

### NFS export requirements

| Requirement | Value | Why |
|---|---|---|
| NFS version | **v3** (mandatory) | the kernel's `nfsroot=` uses v3 |
| Authentication | AUTH_SYS only (no Kerberos) | minimal ROM/kernel client |
| Access | read-write | the Pi writes its whole data tree; the suite rsyncs trees into the export |
| Root mapping | remote root → real root (no root squash) | the suite writes as root; the Pi's services run as root |
| Ownership | preserve numeric uid/gid | the app's data tree is owned by uid 1000 |
| Allowed clients | the Pi + the workstation only | test-only export |
| Layout | unpacked directory tree | the suite rsyncs root-to-root; servers that cannot mount ext4 disk images cannot serve a loop-mounted root either |

### `cmdline.txt` (the one rig-owned file in the TFTP dir)

Take the image's stock `cmdline.txt` and replace the root-device arguments
(`root=PARTUUID=… rootfstype=ext4 fsck.repair=yes …`) with the NFS-root
directives, keeping the console arguments:

```
root=/dev/nfs nfsroot=<file-server-address>:<export-path>,vers=3 rw ip=dhcp rootwait
```

Leave IPv6 alone here — do **not** add `ipv6.disable=1`.  On a LAN that
advertises IPv6 without a working IPv6 path the rig device takes a ULA
(fd00::/7) address from RA but has no IPv6 default route, so apt sorts the
archive's AAAA records above its A records, burns its attempts on the
unreachable IPv6 ("Network is unreachable"), and aborts the install instead of
falling through to working IPv4.  The suite fixes this at the *interface* level
(its prep script writes `net.ipv6.conf.{all,default}.disable_ipv6=1` to
`/etc/sysctl.d/99-rig-ipv4.conf`): that drops the ULA source so apt uses IPv4,
while the AF_INET6 family stays registered.  The family must stay — nginx's
stock default site binds `[::]:80`, and kernel-level `ipv6.disable=1` removes
the family, so `nginx -t` fails ("socket() [::]:80 failed (97: Address family
not supported)") and the nginx package install aborts.

This file belongs to the rig, not to any image — the suite never overwrites
it (its boot-file sync copies only kernel/DTB/firmware artifacts).

## Step by step

### 1. One-time SD boot, EEPROM boot order, and your board's serial

Flash any Raspberry Pi OS to an SD card and boot the Pi once.  Then:

- Set `BOOT_ORDER=0xf12` in the bootloader EEPROM (step 1 above) and reboot.
- Read the board serial (also shown on the boot diagnostics screen):

  ```bash
  serial=$(cat /proc/device-tree/serial-number | tr -d '\0')
  echo "${serial: -8}"   # the TFTP directory name you will create
  ```

After this the SD card is optional — the Pi netboots whenever it powers on.
Leaving a bare (non-bootable) card inserted is a feature: a Pi that comes up
from SD instead of NFS tells you the network path broke.

### 2. DHCP

Add a per-client entry (or reservation) for the Pi's MAC on your DHCP server:

- **Option 66** = `<file-server-address>`
- **Option 67** = *empty / unset*

That is the entire DHCP contract.  Everything else (address, netmask, gateway,
DNS) is ordinary.

### 3. TFTP

- Create a TFTP root you control, and inside it the serial directory from
  step 1: `<tftp-root>/<last-8-hex-of-serial>/`.
- Populate it with the boot partition of a built image: the FAT first
  partition of the image contains `config.txt`, `cmdline.txt`,
  `kernel8.img`, `kernel_2712.img`, the `*.dtb` files, `overlays/`,
  `fixup*.dat`, `start*.elf`, `bootcode.bin` — copy all of them.
- **Delete every `initramfs*` file** (`initramfs8`, `initramfs_2712`).  The
  stock Raspberry Pi initramfs contains zero kernel modules — no NFS client —
  so the bootloader hands over to an `/init` that cannot mount the root, and
  the kernel panic-loops roughly every 60 s.  The image's kernel already has
  the NIC driver and the whole NFS client built in; the initramfs is not just
  unnecessary here, it is fatal.
- Patch `cmdline.txt` as shown above.
- Verify the kernel really has NFS built in (from the image's rootfs tree):

  ```bash
  grep -E "fs/nfs|sunrpc|lockd|genet" lib/modules/*/modules.builtin
  ```

You do **not** need to maintain these files by hand per image: point the
suite's `TFTP_DIR` at the serial directory and it syncs each prepared image's
boot partition there automatically (kernel/DTBs/firmware only — your
`cmdline.txt` and `config.txt` are never touched).  This matters because the
TFTP kernel must match the rootfs module tree: a kernel from a newer image
than the tree leaves the display drivers unloaded and the screen dead.

### 4. NFS

Export the directory that will hold the rootfs tree, meeting every row of the
requirements table above.  Create it empty (or with a throwaway tree) — the
suite's first scenario rsyncs the first image's rootfs into it, and every
subsequent swap re-rsyncs the tree over it.

### 5. Images

- **Scenarios A/B** need bootable images with Metixel pre-installed
  (Blue/Green layout under `/opt/metixel`, services enabled).  Build them with
  your own image pipeline and keep the outputs in one directory
  (`PIGEN_DEPLOY_DIR` in `.env`).  The suite extracts each image's rootfs and
  boot partition itself — you never prepare trees manually.
- **Scenario C** needs only a stock Raspberry Pi OS **Lite** image (arm64);
  the suite creates the `pi` user offline and the device installs Metixel via
  the documented one-line installer.

### 6. Workstation and `.env`

- Passwordless (or cached) `sudo` on the workstation — extraction loop-mounts
  and the root rsync need it (`sudo -v` before a session).
- An SSH key authorized on the Pi and on the file server.
- Copy `testing/pi/.env.example` to `testing/pi/.env` and fill in the values
  this document produced:

| `.env` key | What it is |
|---|---|
| `PI_HOST` | the Pi's address (reserve it — the suite reboots the Pi constantly) |
| `NAS_HOST` / `NAS_USER` / `NAS_SSH_KEY` | the file server |
| `NAS_EXPORT_PATH` | the exported rootfs directory, as the server sees it |
| `TFTP_DIR` | `<tftp-root>/<last-8-hex-of-serial>` — the suite syncs boot files here |
| `PIGEN_DEPLOY_DIR`, `IMAGE_NEW`, `IMAGE_OLD`, `IMAGE_VANILLA` | your built images |
| `TASMOTA_HOST` / `TASMOTA_MAC` | optional power switch (README → *Power control*) |

### 7. Verify the first boot

Power-cycle the Pi.  It should netboot without any console attached.  Checks:

```bash
ssh pi@<PI_HOST> 'findmnt -no SOURCE,FSTYPE /'   # <file-server>:<export>  nfs
ssh pi@<PI_HOST> 'systemctl is-active metixel-backend metixel-cage'
ssh pi@<PI_HOST> 'curl -s http://127.0.0.1:8080/api/health'
```

Then run the suite's preflight and first scenario:

```bash
.venv/bin/python -m pytest testing/pi/test_power_control.py testing/pi/test_new_image.py -v
```

## Common pitfalls

| Symptom | Cause |
|---|---|
| Pi ignores the network, boots from SD or nothing | `BOOT_ORDER` wrong (`0xf21` = SD-first; factory default has no network digit) or EEPROM setting never applied |
| TFTP "file not found", then silent retry loop | serial directory named with the **full** serial — the Pi 5 ROM requests the **last 8 hex digits** |
| Kernel panic ~every 60 s, "no /init" on the boot screen | `initramfs*` files present in the TFTP dir — remove them |
| Boots but no network / no NFS root | option 66 missing or not scoped to the Pi; option 67 wrongly set to a bootfile |
| NFS root mounts but services fail oddly | export allows root only with squash, or does not preserve numeric ownership |
| Display dead, console-only boot (kernel/modules mismatch) | TFTP kernel newer/older than the rootfs tree's modules — let the suite sync boot files per image (`TFTP_DIR`) |
| Pi comes up with `ext4` root instead of NFS | it fell back to the SD card — the TFTP/NFS path failed; re-check steps 2–4 |

## What the suite automates (so you don't do it by hand)

Per scenario the suite: extracts the image (rootfs **and** boot partition),
syncs boot files into `TFTP_DIR`, rsyncs the rootfs tree
root-to-root, and prepares it — strips stale `fstab` block-device entries,
creates/verifies the `pi` user and injects the workstation key, repairs
builder-uid ownership, ensures sshd is enabled, masks the first-boot wizard,
bounds `network-online` to the wired interface — then reboots (SSH or power
switch) and verifies the full stack.  Your manual job is exactly steps 1–6
above, once.