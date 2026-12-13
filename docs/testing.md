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

One green run is not repeatability.  The failure that matters is the one a run *leaves
behind* — radio state, a playlist entry, a sync folder — that makes the next run fail for a
reason unrelated to the code under test.  The gate therefore runs the whole suite
**sequentially** (never in parallel: one wlan0, one hostapd unit, one playlist, one config
file) and requires **consecutive** passes:

```bash
scripts/run_functional_gate.sh <pi-host> [<pi-user>] [--runs 3] [--with-web] [--web-only]
```

**Iterating on a known-good host: re-run the web suite only.**  A full gate costs roughly 45
minutes, most of it functional.  Once the functional runs have passed consecutively on a host,
they are not the thing under investigation — re-running them re-tests code that already
answered.  `--web-only` judges the Playwright suite with the same journal window and the same
counters in about a tenth of the time.  Go back to a full `--runs 3` gate when product code
under `src/metixel/` changes, because that is the half exercising the daemon, the pipeline and
the display.

Each run gets its own window of the frame's journal — measured on the **frame's** clock —
and the counters **fail the gate**, not just decorate the report: a run that passes while
writing tracebacks into a healthy device's log has a defect that no assertion noticed.  That
is how "the optimisation queue was processing media a sync had just deleted" and "a deleted
photo blacked the screen at 30 attempts a second" were found.  Noise that must stay at zero:
`AP died unexpectedly`, `Failed to process image|Failed to scan video|IMG failed|Could not read video`,
`rendering blank frame`, and any `[ERROR]`/`Traceback` on either unit.  `[OPTQ] IMG gone`,
`[OPTQ] VID gone`, `Slide is no longer on disk — skipping it`, `too small for the GPU` and
`Deferring N file(s) … still being processed` are expected: they are the honest replacements
for what used to arrive as tracebacks.  The web suite gets the same journal window, because
uploading and deleting real media through the dashboard is a path the functional suites
cannot reach.

`Could not read video` is the phrasing that replaced a JSON-decode traceback.  ffprobe used to
run with `-v quiet`, so its explanation was discarded before the failure reached the log and
the only trace was `Expecting value: line 1 column 1` — a deleted file, a truncated download
and a genuinely corrupt file looked identical, and nothing was greppable.  It runs with
`-v error` now and `probe_video` carries ffprobe's own reason, so when this counter is nonzero
the journal says *which* file and *why*.  If it ever names a file that reads fine afterwards,
the interesting question is what the frame was doing to it at that moment.

One line is excluded from the ERROR counter and counted separately as host noise: cage's
`[ERROR] [libinput] … event processing lagging behind by 21ms` about the cursor-hider's
virtual mouse while the machine is loaded.  Metixel's own ERROR/Traceback rule stays
absolute; a compositor scheduling complaint must not be able to mask a real failure *or*
manufacture one.  If it starts appearing on a quiet frame, the cursor hider's event rate is
the thing to look at.

### Implemented

| File | Verifies |
|---|---|
| `test_smoke.py` | Running backend/frontend stack: services active (no crash-loop), `/api/health` serves real data, frontend rendering |
| `test_sudo.py` | Passwordless sudo + privileged commands + hostapd/dnsmasq units present |
| `test_wifi.py` | WiFi scan/connect/forget + network state-machine transitions that drive the welcome/no-network/connected messages (ordered sequence; user-connection autoconnect is captured, suppressed, and restored) |
| `test_ap.py` | AP start broadcasts (hostapd active, wlan0 in AP mode with a real SSID, `192.168.42.1`); stop leaves hostapd/dnsmasq inactive, the AP IP gone, and wlan0 re-adopted by NetworkManager — both directions driven through the backend's `ap-start` / `ap-stop` |
| `test_ap_dhcp.py` | The AP is *usable*, not just broadcasting: dnsmasq parsed a DHCP range for the AP subnet, is bound to UDP/67, and completes a real DHCP exchange (guards the 1.2.4/1.2.5 conf-dir regression) |
| `test_media.py` | Core experience: a media file dropped into a watch folder is scanned, processed, and appears in the playlist; the slideshow advances on a `next` command (fails loudly if no baseline item exists) |
| `test_rotate_show.py` | Per-image actions end to end: rotate updates the file on disk and the playlist carries the new dimensions; "Show now" switches the running slideshow; the full-picture preview endpoint serves a real JPEG |
| `test_config.py` | Config save → persists to disk atomically → survives a backend restart (settings stick) |
| `test_captive_portal.py` | Captive-portal PIN validation: 4-digit requirement, wrong-PIN rejection, lockout after 3 attempts (skips when no AP/PIN active) |
| `test_immich.py` | Immich sync: server connection + API key auth, the two configured test albums exist, and a sync cycle downloads them into per-album folders with NEW files (pre-existing files never satisfy the assertion; skips without `.env` credentials) |
| `test_mqtt.py` | MQTT / Home Assistant: config round-trips through the API, `/api/system/mqtt-status` reports a sane state, direct broker connectivity (needs broker credentials in `.env`) |
| `test_ddc.py` | DDC/CI monitor control end-to-end via `/api/ddc/*` against real hardware: each write verified by polled readback, values captured before destructive steps and restored, factory-reset test last and verified against a pre-reset capture |
| `test_device_password.py` | Synced device password: console (`chpasswd`) + Samba (`smbpasswd`) change together; the restore step **raises** if the original password did not take effect (a leaked test password fails the run, never prints) |
| `test_google_photos.py` | Google Photos source: OAuth token round-trips through the API, the source status endpoint reports a sane state, downloads land in per-album folders, and a strict sync mirrors the configured album — switching albums deletes the previous album's files *and* its folder (needs credentials in `.env`) |
| `test_ssl.py` | HTTPS enable/disable through the API + nginx host state: cert generate/upload paths, site config applied, HTTP redirect follows `web.https_enabled` |

### Host state the network suites depend on

`test_wifi.py`, `test_ap.py`, `test_ap_dhcp.py` and `test_captive_portal.py` all act on
one wlan0 and one hostapd unit, so the state the frame is left in matters as much as the
code under test:

* **The daemon owns the AP.** `NetworkController` polls `systemctl is-active hostapd`
  every 5 s and reads a unit disappearing by itself as "AP died unexpectedly" →
  `AP_EXHAUSTED`.  Every suite therefore raises and stops the hotspot through
  `POST /api/network/ap-start` / `POST /api/network/ap-stop`, never by calling
  `start_ap_mode()` in its own process — and `ap-start` is also the only path that mints
  the portal PIN the captive-portal tests need.  `ap-stop` is the controller's own exit
  from `AP_ACTIVE`, so the stops a suite performs read in the journal as the ordinary
  `ap_active → ap_exhausted` transition; anything still logged as "died unexpectedly" is
  the radio genuinely failing, which is the signal worth having.
* **`AP_EXHAUSTED` is intended terminal behaviour, not a bug.** A disconnected frame must
  not broadcast a setup hotspot forever (`network.ap_max_duration_seconds`).  Nothing in
  the product re-arms it: the only ways out are a live upstream connection, `ap-start`,
  or a fresh process.  `run_functional_tests.sh` therefore restarts the backend — and the
  frontend with it, because `metixel-cage.service` declares
  `Requires=metixel-backend.service` — before the network suites: a fresh process builds
  a fresh state machine and stops a stale AP at init.
* **Settle instead of sleeping.** Wait for `GET /api/health?require=render` (the frontend
  actually beating, not merely Flask bound) and let the monitor's boot tick pass before
  raising an AP.  A suite that starts inside that window gets its `AP_ACTIVE` reverted
  and its PIN cleared, which shows up as "No PIN active" three tests later.

If a network suite failed and the frame is left mid-transition, work down this ladder —
in this order, and do not "fix" `AP_EXHAUSTED` in the product:

```bash
sudo systemctl restart metixel-cage.service metixel-backend
sudo systemctl stop hostapd dnsmasq; sudo nmcli device set wlan0 managed yes  # wlan0 still an AP?
sudo reboot                                                                  # radio/driver genuinely wedged
```

### Host state the media-sync suites depend on

`test_google_photos.py` and `test_immich.py` rewrite `sync.*` config and write real files
under `/opt/metixel/data/media/sync/`, so what a previous run left there is part of the
state the next run reads:

* **An `album_*` folder is an assertion.** The strict-mirror test switches the frame from a
  first album to a second and then requires the first album's folder to be gone.  A folder
  left behind by an interrupted run is indistinguishable from an album that still has media
  in it, so it must not be left behind: a strict sync now removes the folder it emptied and
  reports it as a sync error if something is still in the way, instead of suppressing the
  failed `rmdir()` and leaving the next run to wonder why the folder exists.
* **Settle before deleting, and honour a deferral.** The prune at the end of a sync cycle
  deletes the media that the same cycle's downloads fed to the optimiser, so a suite that
  switches albums without waiting hands the frame a race it was never meant to win.  Call
  `wait_for_pipeline_idle()` first: it reads the live queue (`pipeline` on
  `/api/health/processing-status`), not just the progress bar, and requires the answer to
  hold twice.  If the cycle then reports `deferred > 0`, that is the product working as
  designed — the busy file was left for the next cycle — so run another cycle and add the
  counts up rather than failing a healthy frame.
* **Queue noise is a test signal.** On a live frame the suites delete a lot of media while
  the optimisation queue is working through it.  A queued file that has already gone is
  dropped (`[OPTQ] IMG gone`) rather than marked `failed`: the old behaviour wrote one
  `Failed to process image` traceback per pruned photo, which looked exactly like the media
  pipeline breaking, and left `failed` entries for files that no longer exist.
* **A sync cycle can start without the test starting it.** The syncer runs a cycle on backend
  startup and the runner restarts the backend between suites, so a suite that POSTs
  `/api/google-photos/sync` straight away collides with a cycle it never triggered — and the
  syncer drops the duplicate.  `GET /api/google-photos/status` reports `syncing`, and
  `POST …/sync` answers `already_running`, so `_trigger_sync_and_wait()` waits for the
  in-flight cycle and retries rather than timing out on a request that was refused at once.
  Teardown cancels and awaits a cycle **before** clearing the sync directory: clearing it
  mid-download leaves `.gphoto_*.tmp` partials behind, and the leftover report added in the
  previous commit caught the teardown creating exactly the leftover it then complained about.
* **Do not hand-clean `media/sync/` between runs.** The suites compare the on-disk set with
  the library the API reports; deleting files out from under the watcher leaves the two
  disagreeing in ways that read as product failures.  Teardown is the suites' job.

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

**Host contract.** `global-setup.js` normalises the frame before anything runs (no web password,
HTTPS off, nginx stopped, port 80 serving plain HTTP) and then **settles** it: it waits for any
Google Photos cycle in flight and *then* for the media pipeline to be genuinely idle — nothing
queued, no file open, held across two consecutive reads.  A cycle in flight guarantees the
pipeline cannot stay idle, because every download is queued the moment the watcher sees it, and
the functional suites leave real albums configured behind them.  Media tests re-check both
themselves, but a suite that starts against a frame still rebuilding judges a frame that is
mid-work: fixtures listed late, tiles with no thumbnail, a filtered list smaller than the set a
test had just seeded — which surfaces as a missing control, not as the precondition that failed.
A test that needs a thumbnail waits for a thumbnail, because a file reaches the media list
before the optimiser reaches the file.

## Netboot rig suites (`testing/pi/`)

Workstation-driven tests against a physical Pi that **netboots** (TFTP boot
files + NFS root from the NAS), so image and upgrade paths are tested without
ever flashing an SD card.  Each scenario swaps the NFS rootfs tree
server-side (extract pi-gen image → root rsync → **hard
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

### Running the functional gates against code that is not released yet

Steps 4 and 5 run against what the **frame is running**, not what your working tree
contains: the functional suites talk to the live backend over HTTP, and the runner's
`METIXEL_SRC` points at `/opt/metixel/live/src`.  A `Sync Code (scp)` copy is enough for
the smoke and dashboard tests, but anything that exercises the **daemon's own behaviour**
(the network controller, restarts, OTA) has to be deployed the way a release is, or the
gate passes against the old code.

Commit first — including to a branch that is not merged — and ship that commit through the
real updater:

```bash
git bundle create /tmp/metixel-deploy.bundle HEAD
scp /tmp/metixel-deploy.bundle pi@<frame>:/home/pi/
ssh pi@<frame> "git clone -b <branch> /home/pi/metixel-deploy.bundle /home/pi/staged"
ssh pi@<frame> "sudo bash /home/pi/staged/scripts/update.sh <short-sha> --staged-dir /home/pi/staged"
```

`update.sh` stages `/opt/metixel/releases/<short-sha>`, installs strictly, reconciles the
host, flips `live`, health-checks and rolls back if the new release does not come up — so
the previous release is still there as the rollback target, and a test deploy is not a
risky act.

**Name the branch on the clone.** A bundle made from a named ref does not carry a HEAD
`git clone` can resolve: it warns `remote HEAD refers to nonexistent ref`, leaves an empty
tree, and the failure surfaces later as `scripts/update.sh: No such file or directory` —
after the bundle has already crossed the network.