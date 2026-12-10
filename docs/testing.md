# Metixel Testing Strategy

This document describes the layered testing strategy for Metixel and the
planned/implemented functional tests.  The goal is to catch breakage at the
**cheapest layer** possible so a broken app or experience never ships.

## Testing pyramid

```
        ┌──────────────┐
        │  Release gate │  ← OTA health-check + rollback (built-in)
        ├──────────────┤
        │  E2E (Playwright) │  ← web dashboard against live frame
        ├──────────────┤
        │  Functional (on-Pi) │  ← sudo, WiFi, AP, media, config, ...
        ├──────────────┤
        │  Unit tests   │  ← fast, CI, every PR
        └──────────────┘
```

| Layer | Where | Runs | Catches |
|---|---|---|---|
| **Unit tests** | `testing/unit_tests/` | CI, every PR | Logic regressions |
| **Functional (on-Pi)** | `testing/functional/` | On a real Pi, before release | Hardware/network/integration issues |
| **Netboot rig (image/upgrade)** | `testing/pi/` | Workstation → netbooted Pi + NAS | Image boot, OTA, and bootstrap-install regressions |
| **E2E (Playwright)** | `testing/web-tests/` | Workstation → live frame | Web UI regressions |
| **OTA health-check + rollback** | `scripts/update.sh` | On every upgrade | Release doesn't boot → auto-rollback |

## Functional test suites (`testing/functional/`)

These run ON a Raspberry Pi as the `pi` user against the **running** stack
(where applicable).  They are gated behind the `functional` pytest marker and
excluded from CI.  Run them with:

```bash
scripts/run_functional_tests.sh <pi-host> [<pi-user>] [--wifi-only]
```

### Implemented

| File | Verifies |
|---|---|
| `test_smoke.py` | Running backend/frontend stack: services active (no crash-loop), `/api/health` serves real data, frontend rendering |
| `test_sudo.py` | Passwordless sudo + privileged commands + hostapd/dnsmasq units present |
| `test_wifi.py` | WiFi scan/connect/forget + network state-machine transitions that drive the welcome/no-network/connected messages (ordered sequence; user-connection autoconnect is captured, suppressed, and restored) |
| `test_ap.py` | AP start broadcasts (hostapd active, wlan0 master, `192.168.42.1`); stop leaves hostapd/dnsmasq inactive, the AP IP gone, and wlan0 re-adopted by NetworkManager |
| `test_ap_dhcp.py` | The AP is *usable*, not just broadcasting: dnsmasq parsed a DHCP range for the AP subnet, is bound to UDP/67, and completes a real DHCP exchange (guards the 1.2.4/1.2.5 conf-dir regression) |
| `test_media.py` | Core experience: a media file dropped into a watch folder is scanned, processed, and appears in the playlist; the slideshow advances on a `next` command (fails loudly if no baseline item exists) |
| `test_rotate_show.py` | Per-image actions end to end: rotate updates the file on disk and the playlist carries the new dimensions; "Show now" switches the running slideshow; the full-picture preview endpoint serves a real JPEG |
| `test_config.py` | Config save → persists to disk atomically → survives a backend restart (settings stick) |
| `test_captive_portal.py` | Captive-portal PIN validation: 4-digit requirement, wrong-PIN rejection, lockout after 3 attempts (skips when no AP/PIN active) |
| `test_immich.py` | Immich sync: server connection + API key auth, the two configured test albums exist, and a sync cycle downloads them into per-album folders with NEW files (pre-existing files never satisfy the assertion; skips without `.env` credentials) |
| `test_mqtt.py` | MQTT / Home Assistant: config round-trips through the API, `/api/system/mqtt-status` reports a sane state, direct broker connectivity (needs broker credentials in `.env`) |
| `test_ddc.py` | DDC/CI monitor control end-to-end via `/api/ddc/*` against real hardware: each write verified by polled readback, values captured before destructive steps and restored, factory-reset test last and verified against a pre-reset capture |
| `test_device_password.py` | Synced device password: console (`chpasswd`) + Samba (`smbpasswd`) change together; the restore step **raises** if the original password did not take effect (a leaked test password fails the run, never prints) |
| `test_google_photos.py` | Google Photos source: OAuth token round-trips through the API, the source status endpoint reports a sane state (needs credentials in `.env`) |
| `test_ssl.py` | HTTPS enable/disable through the API + nginx host state: cert generate/upload paths, site config applied, HTTP redirect follows `web.https_enabled` |

### Planned (high value)

| Test | Layer | Priority | Status |
|---|---|---|---|
| Scheduled Immich sync | on-Pi | Medium | Planned |
| Scheduled display off | on-Pi | Medium | Planned |
| OTA upgrade + rollback | on-Pi | Medium | Planned |
| NTP time | on-Pi | Medium | Planned |
| Media library populating images/videos | on-Pi | Medium | Planned |
| Image/video optimisation + thumbnails | on-Pi | Medium | Planned |
| Graceful degradation (GPU mem, Immich down) | on-Pi | Low | Planned |

### Implemented (Playwright E2E — `testing/web-tests/`)

The Playwright suite runs from the workstation against a live frame (see
`testing/web-tests/README.md` for setup and the per-spec coverage table):

| Spec | Verifies |
|---|---|
| `walk.spec.js` | Every top-level route loads with no console/page/network errors (deterministic `networkidle` settle, not a fixed sleep) |
| `dashboard.spec.js` | Live stats, current media + playlist, prev/next/pause controls |
| `settings.spec.js` | Playback/optimisation save buttons; fields save → verified toast → reload-persist → restore |
| `sync.spec.js` | Immich/Google Photos cards: fields load, Test Connection awaits the API response and asserts the rendered verdict; Google Photos album add/remove, unsaved-row discard, enable-toggle row (sync endpoints are stubbed, never live) |
| `network.spec.js` | Live network status cross-checked against `/api/network/status` (blurb must agree with the payload in whatever connectivity state); Wi-Fi country field (no scan / AP toggle) |
| `media.spec.js` | Media library loads; filters; delete with confirmation; folder browser; infinite scroll; kebab actions (Show now switches the slideshow, Rotate updates file + tile); full-picture hover preview (open/pin/Escape) |
| `advanced.spec.js` | System info, updates, keyboard, clock/timezone, display save + restore |
| `security.spec.js` | Web-password login gate + device-password validation |
| `samba.spec.js` | Device password + SMB share reachable (Windows host only) |
| `destructive.spec.js` | Opt-in: restart-services button — arms a `waitForResponse` on the restart POST, then proves the service bounced via a down→up `/api/health` transition (`npm run test:destructive`) |

## Netboot rig suites (`testing/pi/`)

Workstation-driven tests against a physical Pi that **netboots** (TFTP boot
files + NFS root from the NAS), so image and upgrade paths are tested without
ever flashing an SD card.  Each scenario swaps the NFS rootfs tree
server-side (extract pi-gen image → ZFS snapshot → root rsync → **hard
power-cycle the Pi via a Tasmota smart plug**, falling back to `sudo reboot`
when no plug is configured).  All rig details and credentials live in
`testing/pi/.env` (gitignored); see `testing/pi/README.md` for setup,
prerequisites, and troubleshooting, and `testing/pi/RIG-SETUP.md` for building
the rig itself (DHCP/TFTP/NFS contract, generic — no specific OS or vendor
assumptions).  Gated behind the `pi` pytest marker; never runs in CI.

| Module | Verifies |
|---|---|
| `test_new_image.py` | Newest pi-gen image boots NFS-rooted; services, health API, frontend, and display all healthy (cage not crash-looping — the Dec-2026 Mesa/pi3d EGL regression signature); live release matches the image's version tag |
| `test_ota_upgrade.py` | Older image boots (backend + health API suffice — older images may carry the EGL frontend defect), then the real OTA path (`POST /api/updates/apply` → `scripts/update.sh`) lands a newer release: version advanced, stack fully healthy, no rollback, no reported error |
| `test_bootstrap_install.py` | Vanilla Trixie Lite image boots **bare**, then the documented one-line installer (`bootstrap.sh`, INSTALLATION.md Path B) produces a healthy Blue/Green install (`releases/<ver>`, `live` symlink, `data/`, units enabled) |
| `test_power_control.py` | Read-only preflight: the Tasmota smart plug that switches the Pi's mains is reachable and presents the expected MAC (the safety gate against cutting the wrong device after a DHCP change). Never toggles the relay |

Each module also collects **report-only image-health findings** (failed
units, `network-online.target` stalls from an unconfigured `wlan0`, the
`userconfig` keyboard wizard, dual network managers, cage restarts) and
surfaces them as pytest warnings — they inform image quality without failing
a run.  With `RIG_APPLY_FIXES=0` the trees are tested exactly as built.

Every scenario additionally ends with a **journal error gate**: the run fails
if the boot journal holds error-level output from the Metixel units
(`[ERROR]`/`[CRITICAL]`/`[FATAL]` records, uncaught Python tracebacks) or
kernel errors (`journalctl -k -p err`).  Known-harmless signatures are
dropped via a justified allowlist in `rig.py`; scenario B scans only the
post-OTA era so the old image's legitimate crash-loop noise cannot trip it.

## Release workflow

```
1. Make a change
2. Run unit tests + ruff + mypy (CI, fast)     ← catches logic bugs
3. Sync to Pi + run smoke test (~0.1s)         ← catches "did it boot?"
4. Run functional tests (~3 min)               ← catches hardware/network issues
5. Run Playwright E2E (testing/web-tests/)      ← catches web UI issues
6. Release (OTA health-check + rollback)       ← safety net
```