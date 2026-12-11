# Netboot rig suite (`testing/pi`)

Workstation-driven tests for **image boot, OTA upgrade, and fresh-install**
paths on a physical Pi that netboots over the LAN — no SD-card flashing, ever.

## How the rig works

```
workstation (pytest, SSH + HTTP)
   ├── Pi 5  192.0.2.122   netboot: EEPROM BOOT_ORDER → DHCP opt 66 →
   │                        NAS TFTP (boot files) → NFS v3 root (rootfs tree)
   │                        ▲ mains power controlled by ↓
   ├── Tasmota smart plug   HTTP control of the Pi's relay (often a different
   │                        subnet than the workstation — see Power control)
   └── NAS  192.0.2.60     TFTP + NFS export of the rootfs tree (ZFS-backed)
```

Each scenario **swaps the NFS rootfs tree server-side**: extract the rootfs
partition from a pi-gen image → root rsync the tree → apply the minimal rig
prep → **hard power-cycle the Pi through the smart plug** (or `sudo reboot`
over SSH if no plug is configured).
The TFTP boot files are re-synced from each image's boot partition so the
kernel always matches the rootfs module tree.  The Pi's SD card is irrelevant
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

Every scenario additionally ends with a **journal error gate**
(`test_no_journal_errors`; scenario B: `test_ota_journal_clean`): the run
fails if the boot journal holds error-level output from the Metixel units
(`[ERROR]`/`[CRITICAL]`/`[FATAL]` log records, uncaught Python tracebacks,
traceback exception lines) or kernel errors (`journalctl -k -p err`).  A
priority filter is not used for the app scope on purpose — Python logging
lands in journald at info priority, so `-p err` would miss every
application error.  Known-harmless signatures are dropped through a
justified allowlist in `rig.py` (`_JOURNAL_ERROR_ALLOWLIST`); additions
must carry a reason, not just silence noise.  Scenario B scans only the
post-OTA era (from the backend's post-swap restart timestamp), so the old
image's legitimate crash-loop noise cannot trip the gate.

Every scenario module then also runs the two **external suites** against the
live device — `test_web_ui_suite` and `test_functional_suite`, defined last so
they always run after the journal gate (the service restarts and AP churn they
deliberately cause cannot pollute the gate's scan).  The web-UI suite is the
Playwright E2E suite (`testing/web-tests`) walked against the frame's live
dashboard; the functional suite is `testing/functional` via
`scripts/run_functional_tests.sh`, driving the Wi-Fi/AP, sudo and media/API
stacks **on the Pi** (skips are treated as failures there, so a green result
means every suite genuinely ran).  Together they cover what the rig's own
checks cannot see: broken page modules, wrong API paths, dead controls, a
non-functional hardware stack.  Both reach the Pi through an `ssh`/`scp` PATH
shim that injects the rig's key and known_hosts, so the device's per-tree-swap
host-key rotation cannot break them.  Captured output lands in
`/tmp/metixel-rig-web-<label>.log` and
`/tmp/metixel-rig-functional-<label>.log`; pass `--no-extra-suites` to skip
both for a quick iteration run.

`test_power_control.py` is a **read-only preflight**: it confirms the smart
plug is reachable and presents the expected MAC, and that the relay state is
legible.  It never toggles the relay (that would reboot the Pi mid-suite) and
runs even while the Pi is off, so it catches a drifted DHCP lease before a long
scenario does.

## Power control (Tasmota smart plug)

The Pi's mains power is switched by a **Tasmota** smart plug, so every scenario
refresh is a *true power cut* — the closest thing to a fresh boot from a swapped
image, and the only refresh that still works when SSH is already dead (a kernel
panic-looping before the network ever comes up).  When `TASMOTA_HOST` is unset
the suite silently falls back to `sudo reboot` over SSH.

**Why a fixed address, not discovery.**  The plug is DHCP and may change IP, but
mDNS/`.local` and broadcast discovery **cannot** be used to find it whenever the
workstation and the plug are on different subnets (the router won't forward
them, and the LAN DNS doesn't carry the lease).  So:

1. Read the plug's MAC once (Tasmota UI → Information, or
   `curl 'http://<ip>/cm?cmnd=Status 0'` → `StatusNET.Mac`).
2. Pin a **DHCP reservation** (or static IP) bound to that MAC on the plug's
   network, and set `TASMOTA_HOST` to that stable address.
3. Set `TASMOTA_MAC` to the same MAC.  Before **every** power action the suite
   reads `Status 0` and **refuses to cut power unless the device presents that
   MAC** — so a reassigned IP can never make it switch off the wrong device.

The plug is driven over its HTTP console API (`GET /cm?cmnd=<urlencoded>`,
Tasmota 10.x); `Power OFF` → wait `TASMOTA_OFF_WAIT` → `Power ON` is one cycle.

The same plug (and the same MAC gate) backs the **clean power-off** path:
`python -m testing.pi.power_off` — wrapped by the VS Code task **[Pi] Shut
Down + Power Off** — first shuts the Pi down over SSH (systemd syncs and
unmounts the NFS root, so the NAS export never sees a dirty unmount), then
cuts the relay.  A halted Pi keeps its power rails live, so the plug cut is
what actually turns it off; the task is idempotent and works on an
already-off device.  The matching power-on is **[Pi] Netboot Pi With Image**,
which power-cycles through the same plug and therefore also boots a
powered-off rig.

## Prerequisites

1. **A netbooting Pi rig** — building one from scratch (DHCP option 66, TFTP
   serial directory, NFS export requirements, EEPROM boot order, images) is
   documented generically in **[RIG-SETUP.md](RIG-SETUP.md)** — no specific
   router OS, DHCP server, or NAS product assumed.  Summary: `BOOT_ORDER=0xf12`,
   DHCP option 66 → your file server (option 67 left blank), TFTP dir named
   after the last 8 hex digits of the board serial, **no initramfs files** in
   the TFTP dir (the RPi initramfs has no NFS support and panics), NFS v3
   export of an unpacked rootfs tree.
2. **Workstation sudo** — image extraction loop-mounts and the root rsync need
   it.  Run `sudo -v` before a session (the suite skips with a clear message
   without it).
3. **The Pi powered on and reachable** at session start (the `pi` fixture probes
   it).  With the smart plug configured you can power it on first via the
   Tasmota UI or `curl 'http://<plug>/cm?cmnd=Power ON'`; from then on the suite
   uses the plug for every refresh reboot, so the Pi never needs manual
   attention again.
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

**Changed on the NAS** (all per scenario):
the rootfs tree (rsync `--delete`), then the rig prep: fstab PARTUUID
stripping, `pi` user creation/key injection (vanilla images), builder-uid
ownership repair, sshd enablement, and — with `RIG_APPLY_FIXES=1` — the
documented headless rig fixes (`userconfig.service` masked — RasPi OS
`sshswitch` re-enables it every boot, so unlinking is not enough;
`systemd-networkd-wait-online` bounded to eth0/60 s; and a netboot DNS fix
that repopulates `/etc/resolv.conf` from the DHCP lease).  Each image's **boot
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
- **Recovering from a bad tree swap** — the suite keeps no snapshots; the
  export tree is rebuilt from the source image on every swap, so just re-run
  the swap (or `python -m testing.pi.netboot_image <image>`) to restore a
  known-good tree.
- **OTA skipped: "nothing newer on channel"** — pin `OTA_TARGET_VERSION` in
  `.env` (tag, branch, or SHA).
- **First SSH after a swap prompts about a changed host key** — it shouldn't
  (the suite keeps a dedicated `known_hosts` and wipes it per swap); if you
  see it manually, `ssh-keygen -R <PI_HOST>`.
- **Power cycle didn't reboot the Pi / scenario hung waiting for boot** — the
  plug may not actually be on the Pi's supply.  Run the read-only preflight
  `.venv/bin/python -m pytest testing/pi/test_power_control.py -v` (checks
  reachability + MAC), and confirm the relay really cuts Pi power.  A MAC
  mismatch (`TASMOTA_MAC` ≠ the plug's `Status 0` MAC) makes the suite refuse
  to cut power by design.
- **Plug IP changed (DHCP)** — re-pin a DHCP reservation for `TASMOTA_MAC` and
  update `TASMOTA_HOST`; discovery can't cross the subnet boundary (see Power
  control).