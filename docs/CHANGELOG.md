# Changelog

All notable changes to Metixel Photoframe will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- **`GET /api/health` now reports a restart that is already scheduled.** Saving
  pipeline-affecting settings restarts the backend about two seconds **after**
  the save's own response has flushed, so every client asking "is it healthy?"
  got an honest YES from a process about to be replaced — and the restart landed
  inside whatever ran next. `restart_pending` names the units and the reason, or
  is `null` when nothing is queued. It is bounded deliberately: a restart that
  failed stops being advertised, so a healthy device can never look pending
  forever. The functional suite and the dashboard test harness settle on it
  instead of guessing at a sleep, so a settings save that bounced the service out
  from under a test no longer surfaces as a failure in some unrelated test.

### Fixed

- **A backend restart could leave the captive portal with no networks.**
  hostapd is a systemd service, so the AP outlives the backend process that
  raised it — and a restarted backend starts with an empty in-process scan
  cache while the radio cannot scan in AP mode at all. Anyone opening the
  setup page after a config-save restart got an empty network list. The last
  scan is now published to tmpfs (`/run/metixel/wifi_scan.json`) and recovered
  on demand (within an hour), so a restart costs RAM, never flash.
- **Wi-Fi scans that returned nothing.** `nmcli device wifi rescan` is
  asynchronous, but the code read the list back once after a fixed 10 s sleep —
  which frequently still came back empty, especially right after the AP came
  down. Scans now poll until results appear and take one more rescan before
  giving up, which also makes the common case faster (~2 s instead of 10 s).
  `connect_to_network` waits for the SSID it is about to join instead of
  guessing at a sleep, removing the "No network with SSID … found" failure
  after AP teardown, and a disabled radio returns immediately rather than
  burning the scan timeout to produce an empty list.

- **`/api/network/ap-status` could report a captive portal that cannot be
  used.** A hotspot can be broadcasting while the controller holds no PIN — a
  restart that tore down a stale AP, or anything that raised hostapd outside the
  state machine — and such a portal rejects **every** code, which the user reads
  as "my PIN is wrong". The endpoint now answers `pin_active` alongside
  `active`, and the docs say which one PIN validation must check.

- **A frame could advertise a hotspot no device could find.** `start_ap_mode()` checked
  that hostapd and dnsmasq were *active*, which is not the same claim: the Pi's
  brcmfmac driver can leave wlan0 in managed mode with NO-CARRIER while hostapd reports
  AP-ENABLED. Every other signal in the stack agrees in that state — the unit is active,
  `ap-status` says the portal is up, the frame shows the PIN, dnsmasq hands out addresses
  on an interface nobody can join — so the failure was invisible. wlan0's interface mode
  is now read back off the radio before the AP is declared activated; the log says what
  the radio actually did rather than what was intended, and `ap-status` answers
  `interface_ap_mode` (true / false / null) so "running but invisible" is a fact the API
  can report instead of a guess.
- **That check would have lied if it had shipped as written.** `iw` lives in `/usr/sbin`,
  which is not on the PATH systemd gives the backend — the same trap that already bit
  `rfkill` and the functional suite — so a bare `iw` fails on a healthy device and a
  "read the radio" check reads that as a silent radio. Paths are resolved explicitly now,
  and "could not read the interface" is kept distinct from "the interface is not an AP":
  only the second one is evidence. The verification also deliberately does **not** restart
  hostapd: the NetworkController polls `systemctl is-active hostapd` every 5 s and reads a
  flap as "AP died unexpectedly" → `AP_EXHAUSTED`, which is terminal and would turn a
  maybe-invisible hotspot into a guaranteed absent one. Activation still fails **open**.

- **A deliberate AP stop was logged as a crash.** `POST /api/network/ap-stop` called
  `stop_ap_mode()` directly, i.e. it took hostapd down behind the state machine's back.
  The monitor's only known exits from `AP_ACTIVE` are a reconnect, the
  `ap_max_duration_seconds` timer and a guarded connection attempt, so it reported the
  disappearance as `AP died unexpectedly — marking exhausted`: a WARNING claiming a hostapd
  failure on a frame doing exactly what it had just been told to do, indistinguishable in
  the journal from the real crash it exists to catch. Stopping now goes through
  `NetworkController.stop_ap()`, which leaves `AP_ACTIVE` under the same lock and logs the
  ordinary `ap_active → ap_exhausted` transition. The terminal outcome is unchanged on
  purpose — a hotspot the user switched off stays off until connectivity returns or
  `ap-start` is called again — and a genuine crash is still reported, which the tests now
  pin from both sides.

- **A freshly imaged frame shipped nginx's placeholder site on port 80.** The image build
  installs nginx in the chroot, where `nginx-common`'s postinst links its own
  `sites-enabled/default` placeholder and `deb-systemd-helper enable` creates the unit's wants
  symlink; the only convergence that follows is the offline one, whose disabled branch removed
  the Metixel site and symlink-disabled the service but left the placeholder linked. A shipped
  image therefore carried a live `default_server` on :80 with `web.https_enabled=false`, and
  whenever nginx was running, a LAN client reached nginx's placeholder instead of the dashboard
  (measured on the rig frame: `Server: nginx` on `http://<frame>/`, and the dashboard only after
  nginx was stopped and the placeholder removed).

  Two claims from the first pass at this diagnosis were falsified by replaying the failure on the
  device, and are recorded here so they are not reintroduced. First, a **disabled** nginx is not
  resurrected by a package transaction: `apt-get install --reinstall nginx nginx-common nginx-light`
  answers "nginx.service is a disabled or a static unit not running, not starting it" and leaves the
  unit disabled and inactive; `deb-systemd-helper`'s `was-enabled` test goes false as soon as the
  wants symlink recorded in `.dsh-also` is missing, which is exactly the link `systemctl disable`
  removes; and the placeholder re-link clause is fresh-install only (`[ -z $2 ]`), so a reinstall
  does not bring it back. Second, enabling did **not** roll back: `nginx -t` succeeds while a foreign
  nginx holds :80 (it only warns `conflicting server name "_" on 0.0.0.0:80, ignored`), and the
  enable cycle's real failure was a race in the test — it waited for *nginx to be active*, which the
  leftover process already satisfied, then read `/api/ssl/status` before the deferred host-state
  apply had run.

  What nothing healed is the broken state itself: host state converges at install/update and on a
  web-UI toggle, so a frame already running nginx with `https_enabled=false` stayed broken until
  someone touched HTTPS. `scripts/nginx_apply.sh` now unlinks the stock site on **every** run,
  enabled or disabled, offline included (the file in `sites-available` is left alone — only its
  enablement is Metixel-owned state); the enabled path takes over a nginx that is running *without*
  the Metixel site instead of reloading over it, so the rendered site is the one that comes up; and
  the rollback no longer restores the placeholder, re-asserting the 80→8080 redirect instead when it
  had stopped a foreign nginx. Disabling deliberately leaves dpkg's `deb-systemd-helper` stamps in
  place: deleting them is what would let a later transaction re-apply the distro preset. The header
  note records the measured behaviour so nobody "fixes" it.

- **`systemctl disable nginx` did not survive the first boot of a fresh image.** The rig guard failed
  an image that `verify-image.sh` had passed: the exported tree shipped `nginx.service` disabled, with
  no dpkg stamp and no wants symlink, yet 4 s into the frame's first boot the unit was `enabled` **and**
  `active`, holding port 80 with nginx's placeholder. The author is systemd itself. An empty
  `/etc/machine-id` — which every freshly written image has — makes PID 1 announce `Detected first
  boot`, and before it queues the boot transaction it logs `Populated /etc with preset unit settings`:
  it applies unit **presets** to `/etc`. nginx is named in no distro preset file, so its preset is
  systemd's default, `enabled`, and the sweep re-creates the wants symlink the install had just removed
  — for nginx and every other preset-default unit at once (nginx, hostapd, dnsmasq, rsync,
  systemd-networkd, rpi-usb-gadget-ics, systemd-pcrlock-*, systemd-confext, stamped inside the same
  16 ms). Two things the earlier diagnosis had wrong: the re-arm involves no package transaction at
  all, and it is not netboot-specific — every real frame runs this sweep on its very first boot, so
  the shipped plain-HTTP state was only ever correct until that boot. A reboot does not repeat it
  (machine-id is no longer empty), which is what made the state look unexplainable.
  `scripts/systemd_preset.sh` now writes the declaration where the sweep reads it,
  `/etc/systemd/system-preset/99-metixel.preset`, updated **per unit** because the units have
  different owners: `nginx_apply.sh` declares `disable nginx.service` with HTTPS off and
  `enable nginx.service` with HTTPS on (the cert-missing degraded path declares `disable`,
  because that is the state it actually converges), and `reconcile.sh` §6 declares
  `disable hostapd.service` + `disable dnsmasq.service`. Both write it under `--offline` too,
  because the sweep runs on the device *after* the image is built. Verified on the frame: with
  the file present, `systemctl preset nginx` **and** `systemctl preset-all` remove the wants
  symlink and leave the unit disabled; without it both re-arm it.
  `unit_enable_trace()` is what named the actor: symlink timestamps (one shared timestamp means
  one batch), the `comm=` audit field (systemd's own transaction, not a request), and the dpkg
  stamps.

- **A fresh frame booted a hotspot nobody asked for.** The same sweep that re-armed nginx
  re-armed the captive-portal units. `reconcile.sh` §6 unmasks and disables `hostapd` and
  `dnsmasq` because the backend's `NetworkMonitor` raises the AP fallback itself — only after a
  grace period, and only once the frame has failed to reach its network — yet the rig frame
  booted with both `enabled` and the journal logging `Started hostapd.service` /
  `wlan0: AP-ENABLED` 4 s into the boot. wlan0 is the interface the frame uses to join the
  user's network, so this was visible from any room the frame sat in: an open hotspot, up
  before the backend had evaluated anything. Same fix at the same owner (§6 now asks
  `scripts/systemd_preset.sh` for both declarations), and `test_new_image` now asserts the
  live state *and* the declarations: a later `NetworkMonitor` stop makes a tree that booted a
  hotspot read clean, so only the declaration proves the next image.

- **A built image shipped no package manifest.** `data/installed_packages.json` is written by
  `update.sh` step [8/8], but the image builder runs `scripts/ota_install.sh` directly and never
  runs `update.sh`, so a new frame's first OTA had nothing to compare against: it could not tell
  which packages Metixel installed, so packages a later release drops were never retired and
  every package had to be re-verified blind. The recorder is now its own script
  (`scripts/record_packages.sh`), called by `update.sh` and by pi-gen stage 01 alike, so the two
  install paths cannot drift; it refuses to overwrite an existing manifest with an empty one
  (an empty manifest reads as "Metixel installed nothing", which makes the next update purge
  everything it recorded).

### Testing

- **The first-boot rig guard now asserts every Metixel disable, not just nginx's.**
  `test_new_image.test_ships_no_autostart_access_point` checks `hostapd`/`dnsmasq` are neither
  wanted at boot nor declared `enable` in the unit preset, with the live hotspot state
  (running processes, this boot's `wlan0: AP-ENABLED` events) attached as evidence rather
  than asserted — `NetworkMonitor` stops the AP later, so only the declarations say what the
  *next* image will do. `rig.ap_host_state()` reads it, and both AP host-state guards attach
  `rig.unit_enable_trace()` output, which is what identified systemd's preset sweep as the
  actor instead of leaving "somehow it was enabled" as the finding.
- **`test_systemd_preset.py` pins the preset file's integrity.** The per-unit merge is the
  part two owners can silently corrupt: a flip must replace the directive in place (systemd
  takes the last match), a duplicate must collapse, another owner's lines must survive
  verbatim, an unchanged request must not rewrite the file or bump its mtime, and a rejected
  unit name must not write anything. It also asserts that only `systemd_preset.sh` holds the
  path outside comments, and that `nginx_apply.sh` *asks* the owner for the directive — driven
  by running a copy of the converger beside a stand-in helper that records what it was asked.
- **The AP suites stopped racing the daemon for one hostapd unit.** They raised the
  hotspot by calling `start_ap_mode()` in their own process while the running backend's
  `NetworkController` was doing the same on its own schedule — and that controller polls
  `systemctl is-active hostapd` every 5 s and reads the test's churn as "AP died
  unexpectedly" → `AP_EXHAUSTED`, so it tore down the AP mid-suite and the failure landed
  on whichever test happened to be running. `test_ap.py` and the `ap_up` fixture now raise
  it through `POST /api/network/ap-start`, which is also the only path that mints the
  portal PIN. They take the AP down first and then **keep asking** while they wait: an
  `ap-start` that lands before the daemon has noticed that stop is answered as a no-op
  ("already `AP_ACTIVE`, still holding the old PIN") for an interface that is already
  down, and a single ask cannot tell that from "still starting" — the suite used to sit
  in its poll for the full timeout.
- **The functional suite no longer ends with a hotspot broadcasting.** The AP modules
  leave the portal up between themselves (the PIN tests need it) but the invocation now
  tears it down at session end. Left running, it has to be repaired by the runner's
  post-run report — and a hot AP at the *start* of the next run changes what the Wi-Fi
  suite measures, because a live scan is illegal in AP mode.
- **The AP tests now wait for the radio, not the systemd unit.** They read the interface
  mode and SSID off `iw dev wlan0 info`, which stays empty until wlan0 has actually
  entered AP mode — so a freshly raised AP made three of them fail as "hostapd broadcasts
  `''`" on a device that was fine a second later. They now poll for it, and fail with the
  commands that diagnose a radio that never starts beaming.
- **The runner now hands the network suites a fresh controller, and stops stranding the
  display while it does it.** `AP_EXHAUSTED` is intentional terminal behaviour — a
  disconnected frame must not broadcast a setup hotspot forever — and nothing in the
  product re-arms it, so the only reliable reset is a new process: the state machine is
  rebuilt and a stale AP is stopped at init. `run_functional_tests.sh` now restarts the
  services that way before the network suites. Doing so exposed a real trap in the runner
  itself: enabling and disabling network test mode restarted **only** `metixel-backend`,
  and because `metixel-cage.service` declares `Requires=metixel-backend.service`, that
  stopped the frontend and never brought it back — the AP suite ran against a black frame
  and the post-run repair step hid it. Service restarts now name both units in one
  transaction.
- **The AP fixture no longer tears down a hotspot that is already working.** Tearing down
  a healthy AP is what writes `AP died unexpectedly — marking exhausted` into the log of a
  device that is fine, and that is precisely the line that sends the next person debugging
  the wrong thing. It now re-raises only when the portal is not demonstrably usable
  (interface not in AP mode, or no live PIN), asking the radio as well as the API. The
  other half of that noise was not the harness's to fix: every intentional stop was
  misreported by the daemon itself, and that is fixed in the product (see **Fixed** — a
  deliberate AP stop was logged as a crash).  Measured on the frame: the AP +
  captive-portal invocation went from 2 `AP died unexpectedly` entries in the device's
  journal to 0, with the same 13 tests passing.
- **An AP failure now quotes the daemon's own state transitions.** The suite attaches the
  last few `network_controller` / `network_manager` journal lines to the message, so "the
  AP never came up" becomes "`ap_exhausted → ap_active` never ran", or "auto-stopped after
  `ap_max_duration_seconds`".
- **`docs/testing.md` gained the host-state contract** the network suites depend on: the
  daemon owns the AP, `AP_EXHAUSTED` is expected terminal behaviour, suites settle instead
  of sleeping, and there is a recovery ladder (restart both services → release wlan0 from
  AP mode → reboot) for a run that leaves the frame mid-transition. It also records how to
  run the gates against **unreleased** code: the suites talk to the running backend, so a
  change to the daemon's own behaviour has to reach the frame through `update.sh`
  (`--staged-dir`) or the gate passes against the previous release — and a bundle made from
  a named ref needs `git clone -b`, or the clone is silently empty.
- **The functional runner now checks the frame before and after a run.** A
  pre-flight removes a test-mode drop-in left behind by an interrupted run
  (it silently changes what the Wi-Fi suites measure), stops a hotspot still
  broadcasting from that run, and insists the frontend heartbeat is fresh; the
  run ends by reporting services, hotspot state and heartbeat, and repairing
  what it can. It also turns out `metixel-cage` declares
  `Requires=metixel-backend.service`: stopping the backend stops the display,
  and a later plain `start` does **not** bring it back — so pausing the backend
  now pauses and resumes the frontend with it. Without that, every suite after
  the Wi-Fi suite ran against a black screen and failed as "no current media".
- **Captive-portal PIN tests now require a PIN.** They used to trust
  `ap-status.active`, which is true for a hotspot the controller never raised —
  so `test_ap.py` leaving hostapd running made the PIN tests fail with
  "No PIN active". The fixture now drops a PIN-less hotspot and asks the
  controller to raise its own, and skips with the real reason if it cannot.
- **The functional Wi-Fi suite no longer races the daemon.** Both the suite's
  own `NetworkController` and the running backend's controller drive the same
  hostapd unit and wlan0, so whichever ticked last decided the result — and
  which one that was depended on a test-mode drop-in left behind by an earlier
  run. `run_functional_tests.sh` now pauses the backend for the Wi-Fi suite
  (nothing in it talks to the backend over HTTP) and brings it back afterwards,
  clears any stale drop-in, adds SSH keepalives plus a single retry when a
  session dies mid-suite (rc=255 is ssh, not pytest), and the suite now stops a
  leftover AP before scanning, retries a scan, re-checks the **Wi-Fi** link
  rather than any interface, and retries the post-AP connect race.
- **The Playwright pre-flight now guarantees the frame is in a known state.**
  `global-setup.js` verifies — and repairs — the state the suite assumes: no web
  password, HTTPS off, nginx stopped, and `METIXEL_URL` answering plain HTTP. It
  probes the backend's direct `:8080` origin over SSH so it stays readable even
  while port 80 is mid-redirect, and it aborts the run with a precise message
  instead of letting 47 misleading failures cascade. The dashboard pause/resume
  test now waits for the playlist to converge after the restarts the previous
  test schedules, which is what made it flaky.
- **MQTT functional test tolerates a transient broker.** A TCP-level failure
  reaching the broker is retried three times with the reason logged, so a
  momentary LAN/broker hiccup no longer reddens an otherwise green run, while a
  genuinely dead broker still fails loudly.
- **Scenario A now proves the image ships plain-HTTP host state, before either
  suite runs.** `test_new_image.py::test_ships_plain_http_host_state` reads the
  device directly (`systemctl is-active/is-enabled nginx`, which
  `sites-enabled` entries are linked, the live 80→8080 redirect) and fails with
  the offending half named. The two Dec-2026 failures it would have caught each
  cost a full suite downstream: a 65-minute rig run ended in a Playwright global-setup
  abort and an HTTPS enable cycle that failed its `site_enabled` assertion.
  `rig.nginx_host_state()` is deliberately not `/api/ssl/status` — that reports
  what the config asks for, not what is running. When the guard trips on a live
  nginx, `rig.unit_journal_tail()` appends that unit's journal to the failure:
  `system.log_level` ships as `NONE`, so `data/logs/*.log` is empty and the
  journal is the only record of what put nginx on the port.
- **The HTTPS functional cycle waits for the converged host state.** The enable
  half of `test_ssl.py::test_https_enable_cycle` waited for `nginx active` and
  then read `/api/ssl/status`; on a frame that already had nginx running that
  gate was satisfied before the deferred apply had even started, so it asserted
  against the pre-apply filesystem. It now waits for nginx active **and**
  `sites-enabled/metixel` linked, and asserts the stock `default` site is gone —
  the shipped-image defect that half of the Dec-2026 run was really about.
- **`ensureHttpsDisabled()` checks both halves of plain HTTP.** It used to return
  as soon as `https_enabled` read false, so a frame whose nginx had been started
  underneath the app left every page navigating a placeholder site; it now also
  requires nginx to be stopped, and re-sends `POST /api/ssl/disable` in that case
  because that endpoint schedules the same host-state convergence reconcile.sh runs.
- **`scripts/nginx_apply.sh` and `scripts/record_packages.sh` are unit-tested for
  real.** New seams (`METIXEL_NGINX_DIR`, `METIXEL_NGINX_BIN`) plus env-driven fake
  `systemctl is-active` / `nginx -t` let the site/symlink plans, the foreign-nginx
  takeover, the no-restore rollback and the manifest parsing (pins, comments,
  extras, the empty-manifest refusal) run end to end without root or a network.

## [1.3.0]

### Added

- **Per-source relaxed TLS verification** — the Immich and Google Photos
  cards gained a **Relax certificate verification** checkbox
  (`sync.immich.ssl_relaxed`, `sync.google_photos.ssl_relaxed`). Off by
  default: an invalid or self-signed certificate fails the connection.
  It is an opt-in escape hatch for users who cannot install a proper CA
  cert; uploading one via the CA Certificate dropdown remains the safer
  option, and the UI says so. The certificate upload controls also gained
  a custom styled **file picker** (replacing the native file input), and
  the navigation drawer now supports card sub-lists.

- **Reconnect-reload cooldown** in the dashboard SPA: a reconnect after a
  connection failure reloads the page at most once per 20 s window.  The
  stamp lives in `sessionStorage` so it survives the reload itself (an
  in-memory stamp re-arms on every page and the storm continues).  Without
  it, a flickering link — or a browser-side rewrite of requests — turns
  every reconnect into a full reload (measured 186 navigations in 30 s
  under 50 % API failure; 4 with the cooldown).
- **HTTPS for the web dashboard + trusted CA certificates for sync
  sources** (System → Security → **HTTPS & Certificates**). Two flavours of
  TLS, both configured entirely from the web UI:  *Inbound — the dashboard itself.* Enabling HTTPS starts a minimal
  **nginx reverse proxy** (`nginx-light`) in front of Flask: ports **80 and
  443 both listen** at the same time, and an optional (off by default)
  redirect sends plain HTTP to HTTPS. A **self-signed certificate is
  generated automatically** on first enable (CN `metixel.local`, SANs for
  localhost / loopback / the hostname / the current LAN address), or you can
  **upload your own** certificate + key — as files or pasted PEM. Uploads
  are validated server-side: the pair must match, encrypted keys are
  rejected, and expiry / self-signed status are reported as warnings. The
  whole nginx host state (site config, symlinks, service, and the 80→8080
  iptables redirect, which is removed while nginx owns port 80 and restored
  when HTTPS is off) is converged by `scripts/nginx_apply.sh` — invoked by
  `reconcile.sh` on every install/update and by the backend the moment a
  setting changes. nginx is installed with Metixel but **only runs while
  HTTPS is enabled**, so devices that never use it pay no memory. Toggles
  answer immediately and converge the host state in the background (the
  response rides the very connection the toggle reconfigures, so answering
  after the flip would lose it), and the HTTP→HTTPS redirect answers **308**
  so dashboard POSTs survive it (browsers downgrade POST→GET on 301).

  *Outbound — trusting your servers.* Upload a server's **CA certificate**
  once in the same card, then select it per source: the Immich and Google
  Photos cards each gained a **CA Certificate** dropdown (used by both the
  connection test and every sync request). This lets the frame talk to an
  Immich instance — or any HTTPS endpoint — with a self-signed or
  private-CA certificate. Removing a CA resets any source selecting it to
  system verification and says so.

  New config keys: `web.https_enabled`, `web.redirect_http_to_https`,
  `web.ssl_cert_path`, `web.ssl_key_path`, `web.ssl_cert_cn`,
  `sync.immich.ssl_ca_cert`, `sync.google_photos.ssl_ca_cert`. New API:
  `/api/ssl/*`. New system dependency: `nginx-light`; new Python
  dependency: `cryptography` (auto-installed on update).

- **Google Photos sync** — a second sync source alongside Immich, on the
  Sources page. Add as many shared albums as you like: paste a Google Photos
  album's share link into a row and press **Save**; the frame mirrors each
  whole album into its own `media/sync/google_photos/album_<album key>/`
  subfolder, keyed on Google's immutable album id (the Immich convention), so
  renaming the album never renames the folder — re-reading every album
  on the poll interval, so photos you add arrive on their own. With strict
  sync on (the default), photos removed from an album leave the frame too — but
  never after a sync that could only read part of it; album folders no row
  references (an edited link, a removed row) are removed as well. Upgrades from
  the earlier flat layout move existing downloads into the album folder instead
  of re-fetching them. The **X** on a row removes one album after a
  confirmation — its row and its folder, never the others — and discards an
  unsaved row outright. The single-link config of the first release migrates
  into a one-row list automatically.

  No Google account access is involved. Google retired the Library API's read
  scopes on 31 March 2025, so the album's public share page is read instead
  (first page from the embedded data, the rest via Google's internal
  continuation rpc): it is **undocumented and can break when Google changes its
  web UI**, the album must be shared by link, and videos may fail. Every
  pagination loop is capped (200 pages / 50,000 items / 10 MB per response) and
  a partial read still downloads what it found, reporting the gap.

  It comes with a connection test, live progress, cancellation and a scheduled
  pass. Files are named from the item's media key — so an item already on the
  frame is never fetched twice — with the extension taken from the download
  itself. The sync folder is protected the same way the Immich one is: the
  Media Library refuses to delete files inside it, and the folder browser
  refuses to delete the folder itself.

- **Media Library: Show now, Rotate, and full-picture preview.** Each tile's
  ⋮ menu gains **Show now** (the frame cuts straight to that item and carries
  on from there) and, for images, **Rotate left / Rotate right**. Synced
  (Immich / Google Photos) items now get the menu too, without Delete.
  Rotating a JPEG is lossless — only its EXIF orientation tag changes; PNG, BMP,
  single-frame GIF and WebP have their pixels turned. Rotating a synced photo
  changes only Metixel's copy: the original in Google Photos or Immich is
  untouched, and the confirmation message says so. The rotation survives later
  syncs, but is lost if the file is removed and downloaded again. The rotated
  photo is swapped into the slideshow at once, so Show now works immediately.

  Hovering a thumbnail pops up the whole picture beside it, with its longest
  edge at 250% of the thumbnail's width. Clicking it (or tapping it on a phone)
  opens a large version instead.

### Removed

- **"Upgrade OS & Reboot" action** (Updates page) and its API endpoint
  (`POST /api/updates/apt-upgrade`). A full OS upgrade could pull newer Mesa
  packages that break the display stack, leaving the frontend in a restart
  loop behind a black screen with no self-service recovery. OS updates are
  deliberately not offered from the frame; the device stays on its validated
  OS.

### Fixed

- Image thumbnails ignored EXIF orientation, so phone photos that play upright
  on the frame could show sideways in the Media Library. Image dimensions in
  the library now also follow the orientation. Existing sideways thumbnails are
  rebuilt on the next start, or when the photo is rotated.
- Photos played from their original file could be stretched when their EXIF
  orientation turns them a quarter, because layout used the unrotated size.
- A photo needing rotation was rejected ("Image optimisation failed") if any
  unrelated EXIF tag was malformed. Such photos now play, preview and rotate.
- **DSI panels (Raspberry Pi Touch Display 2) now work.** Built-in DSI/DPI
  panels have no EDID, so `cage_launch.sh` and
  `WlrOutput.disable_empty_outputs()` treated them as phantom HDMI ports and
  switched them off. Cage was left with no output and the frontend restarted
  in a loop (screen flicker, slideshow never appeared). DSI/DPI outputs are
  now never disabled, and `DisplayPower` accepts a DSI/DPI connector without
  an EDID.
- **Display sleep on DSI panels.** `DisplayPower.set()` now tries the panel
  backlight (`/sys/class/backlight/*/bl_power`) first, so sleep schedules work
  without removing cage's only output. HDMI-only frames have no backlight
  device and keep the existing behaviour.
- **A Mesa update could prevent Metixel from starting.** Mesa changed how
  `EGL_RENDERABLE_TYPE` is validated, breaking pi3d's EGL context creation.
  A compatibility shim in the display backend restores the previous
  behaviour on newer Mesa.
- **Wi-Fi connect failing on Broadcom hardware.** On some stacks (brcmfmac
  on the Pi) the one-shot `nmcli` connect path fails with generic association
  errors that NetworkManager misreports as "Secrets were required, but not
  provided", even though the saved profile holds the correct PSK. The
  explicit-profile retry — which does connect — now also fires on these
  association failures, not only on key-mgmt errors.
- **A healthy wired link reported as disconnected.** NetworkManager reports
  `connected (externally)` when another manager owns the link (e.g.
  systemd-networkd configuring eth0 from the netboot kernel's `ip=dhcp`
  parameter). The uplink checks matched only the exact `connected` state, so
  the dashboard showed "disconnected" and the captive-portal AP fallback
  fired on a working network. Both states now count as connected.
- **Wi-Fi forget reported failure on a slow cleanup.** `forget_network`
  deletes the saved profile first, so the follow-up `nmcli device disconnect`
  is only best-effort cleanup; a hung or slow disconnect (wlan0 still
  deactivating, residue from a recent AP cycle) raised a timeout and made the
  whole forget report as failed. The disconnect is now wrapped so its timeout
  is logged as a warning and the (successful) forget still succeeds.
- **The installer's "stable" channel could offer a pre-release.** Tag-name
  heuristics ("no dash in the name ⇒ stable") misread releases published
  with GitHub's `--prerelease` flag — a pre-release is a property of the
  *release*, not of the tag string. `bootstrap.sh` now resolves the channel
  through the GitHub releases API and its `prerelease` flag, and the channel
  descriptions were clarified.
- **The first runtime-state write was suppressed on a freshly booted
  machine.** The write throttle compared `time.monotonic()` (time since
  boot) against a `0.0` "never written" sentinel, so any machine with an
  uptime shorter than the throttle window silently skipped its first write —
  on a Pi, suppressing the first update-check stamp after power-on. The
  sentinel is now `None`.
- **Material icons rendered at Google Fonts' default 24px.** Google Fonts
  serves an unlayered `.material-symbols-outlined { font-size: 24px }`
  rule, and unlayered author styles beat layered ones — so every layered
  rule sizing an icon silently lost. All icon font-sizes now live in an
  unlayered block. The media menu's kebab dots are additionally drawn in
  CSS (three symmetric dots) instead of the `more_vert` glyph, whose
  odd-width ink rendered off-centre at subpixel positions.
- **PWA manifest icons 404'd on every load** — `site.webmanifest` pointed
  at the site root instead of `/static/favicon/`.

### Behind the scenes

- **Pi hardware test-rig suite (`testing/pi/`)** — integration tests that
  drive real devices end-to-end over the network: a fresh `bootstrap.sh`
  install onto a vanilla Trixie Lite image, booting the latest pi-gen image
  over netboot, and an OTA upgrade from an older image, each verifying the
  Metixel stack, display, and journal. The rig library (`testing/pi/rig.py`)
  controls a Tasmota smart plug for **true power cycles** (with a MAC safety
  gate so a reassigned IP can never cut the wrong device), clean SSH
  shutdown + power-off so the NFS export never sees a dirty unmount, a
  journal-error gate that catches boot errors, and fail-fast scanning of the
  installer log so an aborted install reports the real error instead of
  timing out. Rig IPv6 is disabled for LANs that advertise it without a
  working path. Documented in `docs/testing.md` and `testing/pi/README.md`.
- **Tests & CI hardened** — the nginx-status test is now hermetic (stubs the
  filesystem probe instead of only `shutil.which`), `cryptography` is
  mirrored into the CI dependency list so mypy resolves the SSL imports,
  vacuous test assertions were replaced with falsifiable behavioural checks,
  the DHCP tests validate AP names and suffixes, and `@playwright/test` was
  bumped to 1.65.2.
- **Dev tooling** — a bash `sync-to-pi` script (Linux twin of the PowerShell
  one) that asks for the SSH password once instead of repeatedly.

### Thanks

- **@JoshWG** (Joshua Goldstein) for the **Google Photos sync** contribution
  (PR #64), and the rotate / hover-preview work behind the Media Library
  entry above (PR #68).
- **@thomas912** (Thomas) for **DSI panel support** — the Raspberry Pi Touch
  Display 2 fix under Fixed (PR #69).
## [Unreleased] — 2.0.0

**This is a breaking release.** The rendering stack was replaced, so the display
backend, the video player, and the dependencies are all different. Read
[Upgrading](#upgrading-to-200) below before updating.

### Upgrading to 2.0.0

- **A Raspberry Pi 4 or newer is recommended.** 2.0.0 runs on a Pi 2, Pi 3, or
  Pi Zero 2 W, but only manually — the weekly auto-update deliberately holds
  2.0.0 back on those boards (see [1.2.5](#125)), so you will need to install it
  from the Updates card or the release selector. If in doubt, stay on 1.2.5: it
  is the last release with the old renderer and remains fully supported.
- **The upgrade path is automatic.** `update.sh` installs the new packages,
  removes the retired ones (pi3d, VLC, pysdl2), swaps the release, and health-checks
  it. The first boot after upgrading will reconfigure the boot loader and restart
  the frontend; the screen may be blank for a few seconds longer than usual.
- **Nothing in `config.json` needs editing.** Retired keys are simply ignored.
  If you had set `METIXEL_DISPLAY_BACKEND=dispmanx` or `=pi3d` by hand, remove
  it — that override is no longer a valid value and the frontend will refuse to
  start with a message naming the valid ones.
- **Rolling back is safe.** The previous release stays on disk, so the Updates
  card can switch back to it at any time.

### Added

- **Take a screenshot from the dashboard** (System card).  The **Take
  Screenshot** button captures what the panel is showing *right now* and writes
  a PNG to the **Screenshot Dir**, which defaults to `media/screenshots/` —
  inside the existing media Samba share, so screenshots can be collected over
  the network without SSH.  Files are named `screenshot-YYYYMMDD-HHMMSS.png`.
  A **Clear Screenshots** button empties the folder; nothing prunes it
  automatically, deliberately, because an unbounded background writer is the
  SD-card wear the card warns about.
  - The capture is done by `grim`, asking the compositor for its output over
    `wlr-screencopy`.  That is what makes the file match the panel: a Qt item
    grab would miss the video surface (a `VideoOutput` in the scene) and would
    come out unrotated, because rotation is a compositor output transform rather
    than a Qt one.
  - `grim` is added to `requirements-system.txt`, so it arrives on existing
    devices with their next update.
- **The Slideshow Settings card is now fully wired to the frontend** — image
  duration, transition duration, transition style, fit mode, smart cover and
  shuffle all take effect on save, with no service restart.  Previously fit
  mode, smart cover and shuffle were stored but never read, and a transition
  style change was ignored until the frame was rebooted.
  - **Fit Mode no longer offers "Fill (stretch)"**, which the new framing engine
    cannot honour (it has no aspect-distorting mode).  A config that still says
    `fill` is treated as `cover` and the dropdown normalises on load.

### Changed

- **The renderer is now Qt Quick + Qt Multimedia, running Wayland-native under
  `cage`.** The pi3d + VLC stack is gone. The whole surface is one `Frame.qml`
  scene whose declaration order *is* the framing specification, so the layers
  composite in a single pass with no depth buffer.  `QT_QPA_PLATFORM=wayland` is
  pinned in `metixel-cage.service` rather than left to auto-detection, because Qt
  silently falls back to `xcb` when no native plugin is found — and under `cage`
  there is no X server, so the symptom was a black screen with no obvious cause.
  A misconfiguration now aborts loudly at startup instead.
- **Measured against the software path it replaces**, on the same 60 fps
  production-format clip: 59.91 fps presented, 99.72 % of frames vsync-locked,
  for 35.5 % of one core — against 182 % for the software renderer, which
  decoded, scaled and converted on the CPU before uploading. Recomposition also
  became retained-mode: repainting an unchanged frame cost 83 % of a core
  before, and 0.9 % now.
- **Video plays *inside* the slideshow scene, not on top of it.** It is a
  `VideoOutput` declared between the artwork and the ring layers, so video is
  simply another item in the scene — the rings and the overlay composite over it
  with no special cases. Overlays (messages, boot screen) now render above video
  correctly, which the old design could not do — it covered the slideshow with a
  separate window and hoped nothing needed to appear over it. The last-frame swap
  timer, the window-ordering rules, and the video-hole machinery (an artwork
  rectangle left unpainted until the first frame existed) are all gone.
- **Video is decoded on the GPU by Qt Multimedia**, pinned to its FFmpeg backend
  in `metixel-cage.service` (`QT_MEDIA_BACKEND=ffmpeg`) rather than left to a
  runtime default that differs across builds and distributions. Where hardware
  decode is unavailable the pipeline compensates during OPTIMISE instead:
  `VideoProcessor` re-encodes to a codec profile chosen per board, so what
  reaches the frame is something that board can decode in hardware.
- **A Pi 5 has no working H.264 decoder**, so it continues to transcode to H.265
  — the only codec with a hardware path there. This was nearly undone: the
  original plan was to "fix" Pi 5 by switching it to H.264, which would have
  removed its only hardware decode.
- **Virtual mat and frame rendering** from a vendored framing engine
  (`metixel.framing`). Geometry is computed in millimetres and returned as a
  `RenderPlan`, so the mat, moulding and artwork rectangles are one data
  structure that any backend can draw. Note that a mat's four bands are only
  equal when the artwork aspect exactly matches the panel; the configured style
  fraction is the *shortest* ring and the opposite axis carries the excess.
- **Overlays compose declaratively.** Layers are described as a list of typed
  `OverlayElement`s (rect / image / text) with a z-order instead of being drawn
  imperatively, and are painted in ascending z so the previous depth-buffer
  convention is preserved.

### Removed

- **pi3d, python-vlc and pysdl2 are gone**, along with the VLC system
  packages. They are uninstalled during the upgrade, including on a device that
  was never upgraded through the updater and so has no package ledger — in that
  case the previous release's own dependency manifests are used to work out what
  to remove. A package that cannot be removed is reported rather than silently
  left behind. The retired configuration keys
  `slideshow.video_player_backend`, `video.player_backend` and
  `timeouts.vlc_start` no longer exist — there is exactly one player now, so a
  surviving key would be a setting the user could change with no effect.
- **`dispmanx_backend.py` and the GL shader sources are deleted**, and
  `DisplayBackend` is reduced to a `present(plan)` surface. A backend must now
  also implement `schedule(tick)`, so a new backend cannot inherit a render loop
  by accident.

### Fixed

- **The frontend composited an unchanging frame 31 times a second.**  The tick
  called `update()` unconditionally, so a completely static slide burned ~83% of
  a core.  Qt was never at fault: `update()` is an explicit request to repaint,
  and a `paintEvent` draws whatever the widget has stored, so Qt cannot skip a
  repaint it was asked for.  Benchmarked on a Pi 5, an idle Qt event loop used
  **0.9% CPU to run 178 timer ticks and paint once**.  The canvas now repaints
  only when the picture actually changed — an identity comparison on the plan,
  image and alpha, which the presenter caches for the whole slide — and overlay
  layers report whether their own animation moved, so the manager can skip the
  pass entirely.  Three related defects went with it:
  - `MessageLayer.render()` read the clock itself, so the painted position came
    from something no change signal could observe; it worked only because every
    animation phase also happened to mutate `alpha` or `state`.  The slide
    position is now derived from the tick time stored by `update()`.
  - The canvas was restacked (`raise_()`) every frame — a compositor request for
    an order that was already in place.  Z-order is now owned by the surface-mode
    switch, which is the thing that actually decides it.
  - An emptied overlay was dropped instead of presented as empty, so the canvas
    was never told to clear the last message.  It was invisible only because the
    message had already slid off the edge.
  Guarded by `testing/unit_tests/frontend/test_overlay_repaint.py` and
  `TestRepaintIsRequestedOnlyOnChange` in
  `testing/unit_tests/display/test_qt_compositing.py`.
- **The frontend rendered at nearly double the configured frame rate on the
  Qt backend.**  The render loop used `QTimer.setInterval(0)`, on the theory that
  "the presenter's own slide clock decides when a frame actually changes".  The
  first half is true and the second is not — the tick repaints unconditionally —
  so a 0 ms interval means "fire as soon as the event loop can drain".  Measured
  on a Pi 5: **56 fps against a configured 30**.  `display.fps_limit` had been
  plumbed all the way into `create()` and was then never read (the tkinter backend
  has always honoured it).  The interval is now derived from the limit — 33 ms at
  30 fps, never below 1 ms, with a missing or non-positive value falling back to
  the default rather than to unbounded rendering.  Measured: **156% → 83% CPU**,
  FPS 31.2 against a target of 30.  The cost is up to one interval of extra input
  latency, which at 30 fps is imperceptible.  Guarded by
  `testing/unit_tests/display/test_tick_interval.py`.
- **The crossfade still looked too fast for its configured duration.**  The
  incoming layer's alpha *was* ramped 0 → 1 across the whole window, but through
  `ease_in_out_cubic`, which does almost nothing for the first and last ~20% of
  it: 90% of the change happened inside the middle ~54%.  A configured 5 s
  dissolve therefore read as a ~2.5 s one.  The ramp is now linear, so 10% of the
  duration is 10% of the fade.  Guarded by
  `testing/unit_tests/frontend/test_transitions.py`, which asserts proportionality
  — the previous tests only checked the endpoints, which an S-curve satisfies
  perfectly.
- **The dashboard's screenshot capture failed on every device**
  (`failed to create display`).  `metixel-backend.service` set `ProtectHome=yes`,
  which masks `/home`, `/root` **and** `/run/user` — and `/run/user/1000` is where
  cage publishes its Wayland socket.  grim could never reach the compositor,
  whatever environment it was handed, which is why the capture worked over SSH
  (unsandboxed) but failed from the dashboard.
  - The unit now masks the two home trees explicitly instead
    (`ProtectHome=no` plus `InaccessiblePaths=/home /root`): the same hardening
    for what matters, leaving `/run/user` alone.  `BindPaths=` does **not** work
    as a fix — systemd applies the `Protect*` mounts after the bind mounts, so
    the mask wins.
  - This also restores the backend's `wlr-randr` monitor-mode fallback behind
    `/api/health/display/modes`, which had been failing silently for the same
    reason and returning the hardcoded resolution list instead.
  - Guarded by `testing/unit_tests/display/test_host_config_guards.py`, so
    re-adding `ProtectHome=yes` now fails a test with the reason attached.
- **The crossfade dimmed the panel and made "Transition Duration" look
  ineffective.**  The canvas composites the incoming artwork *over* the outgoing
  one on an opaque background, so fading **both** layers (the old "complementary
  alpha" pair, `1 - t` and `t`) double-counts the outgoing layer's transparency:
  the frame becomes `next·t + outgoing·(1-t)²`, which is 25% dark at the
  midpoint.  It also bunches the motion — the mix reached 50/50 at about 16% of
  the window and the rest of the duration barely changed, so 1.5 s and 5 s looked
  much the same.
  - A crossfade now holds the outgoing layer fully opaque and dissolves the
    incoming one over it, giving a true `next·t + outgoing·(1-t)`.
    `fade_through_black` still fades both, because its dip to black is the
    intended effect.
  - Measured on a Pi 5 by screenshotting a transition: the old pair produced a
    midpoint brightness of 73.25 where a correct dissolve gives 112.7 (and the
    old model predicts 73.8) — a value below *both* photos' brightness, which no
    correct blend can produce.  After the fix every sample stays inside the two
    photos' range and rises monotonically to the new photo.
  - Guarded by `testing/unit_tests/frontend/test_transitions.py`, which asserts
    the layers always cover the frame (no dimming) and that the transition is
    genuinely half-way through at half-way.
- **`vlc_start` never had a matching entry in the timeout defaults**, so the
  timeout it described was not actually applied. Removed rather than repaired.
- **The obsolete-package removal step removed nothing on a device that had never
  been upgraded through the updater.** Those devices (a fresh image, or an
  install from the legacy monolithic script) have no package ledger, and the
  step treated a missing ledger as "nothing to remove" — so VLC survived on
  exactly the devices 2.0.0 is meant to clean up. It now reconstructs the
  previous dependency set from the previous release's own manifests.
- **The obsolete-package removal step reported success even when `apt` or `pip`
  failed.** Failures are now surfaced with the reason, so a retired player cannot
  linger unnoticed. This remains non-fatal by design — a purge failure must not
  block a release — but it is no longer silent.
- **"File Log Level: Debug" produced no debug output at all** — in the log file
  *or* on the dashboard.  `system.log_level` was wired only to the *handler*
  levels, but Python's `logging` discards a record at the **logger** before any
  handler is consulted.  The root logger was pinned at `INFO` (raiseable only by
  the developer-only `--debug` flag), so a handler's level could only ever remove
  records, never add them.  Two consequences:
  - a device set to `Debug` wrote no debug lines to `metixel-backend.log` /
    `metixel-frontend.log`;
  - the Logs card's live view — whose ring buffer is documented as always
    capturing DEBUG — could never show a single Debug line, so its Debug filter
    was dead.

  Levels are now applied by a new single owner, `metixel.shared.logging_setup`:

  | sink | level |
  |---|---|
  | log file | `system.log_level` exactly — the user's choice, and the only sink that costs SD-card writes |
  | Logs card (ring buffer, RAM-only) | always Info and above, and Debug when Debug is selected, so the card is never blank under the default `NONE` |
  | `metixel` logger | the most permissive of those, and no further, so record-creation cost is only paid when something can observe it |

  The root logger is deliberately *not* opened up, so third-party DEBUG chatter
  (urllib3 logs every connection-pool event) can neither fill the log file nor
  evict useful lines from the 500-entry ring buffer.
- **Every Metixel log line appeared twice on the Logs card.**  The ring buffer was
  attached to *both* the root logger and `metixel`.  A record propagates up the
  hierarchy and `logging` does not de-duplicate a handler shared between an
  ancestor and a descendant, so each record was captured twice.  It is now
  attached to the root logger only — which sees everything anyway, third-party
  lines included.
- **The name → level map and the "apply the level" logic existed in four places**
  (the CLI bootstrap, the API route, the frontend renderer, and the Logs card's
  HTML).  Each process resolving the same setting through its own copy is how the
  backend and frontend previously disagreed — one wrote a full DEBUG log while the
  other honoured `NONE`.  Both now go through `metixel.shared.logging_setup`.
  Guarded by `testing/unit_tests/test_main_logging.py`, which now asserts the
  *observable* outcome (a debug line actually reaching a sink) rather than handler
  levels — asserting handler levels is why the old tests stayed green throughout.

### Internal

- `metixel.framing` is Qt-free and `DisplayBackend`-free, enforced by a test, so
  the geometry can be exercised without a display.

## [1.2.6]

### Added

- **Delete folders from the folder browser** — the browse modal can now remove
  a folder tree under the media folder, instead of only adding one. A folder
  that is itself a configured watch path also has that entry removed from the
  config, so the browser and the watch list cannot drift apart.
- **Delete files from the Media Library** — the Media page can delete a single
  file, which also drops its processing-journal entry and its cached thumbnails
  and frames. Files owned by a sync source (Immich, or anything under a `sync`
  folder) are refused: the syncer owns them and would restore them on its next
  run.
- **Per-device captive-portal SSID** — the setup hotspot is now named
  `Metixel-Setup-<MAC>` (e.g. `Metixel-Setup-A1B2C3`, the last six hex digits of
  the Wi-Fi adapter's MAC), so two frames being set up in the same room are no
  longer indistinguishable. `network_manager.ap_ssid_for_mac()` and
  `scripts/reconcile.sh` derive it through the same pipeline.

### Security

- **Auth bypass on the web API.** All of `/api/network/*` and `/api/control`
  were exempt from the login gate, so any LAN client could scan or join Wi-Fi,
  toggle the hotspot, or send IPC commands. Network exemptions are now limited
  to four captive-portal routes and only while the setup hotspot is active. The
  control route is exempt only for loopback callers.
- **CSRF check.** State-changing API requests must carry a matching `Origin` or
  `Referer` header, otherwise 403. Header-less clients such as `curl` still
  pass.
- **Sessions outlived a password change.** A random auth-generation token is
  now rotated whenever the web password is set or cleared, which invalidates
  every other session.
- **Captive-portal PIN was UI-only.** Anyone on the setup hotspot could `POST`
  to the connect route directly. The PIN grant is now enforced server-side,
  stored in the session, and single-use.
- **Path traversal into `rmtree`.** The Immich remove-album route deleted a
  directory built from an unvalidated request id. It now enforces a strict id
  regex and a resolved-path containment check.
- **Thumbnail route served arbitrary JPEGs.** A recursive fallback search under
  the media folder is gone; only strictly named files inside the thumbnail and
  video cache directories are served.
- **State change on `GET`.** Applying a Wi-Fi country code ran `sudo iw reg
  set` from a GET query parameter. It moved to a POST route with a two-letter
  uppercase regex.
- **Injection into system files.** Newlines in NTP server names could inject
  `timesyncd` directives, and control characters in the device password could
  corrupt the `chpasswd` and `smbpasswd` input. Both are now rejected.
- **Type validation everywhere.** Non-string JSON fields across the auth,
  network, security, logs, time, and Immich routes now return `400` instead of
  crashing with a `500`.
- **Dashboard bug that disabled auth.** Saving only the session timeout with an
  empty password field silently cleared the web password. Clearing now needs an
  explicit confirm button.

### Fixed

- **Runaway ffmpeg.** A subprocess timeout killed only the `cpulimit` wrapper
  and left `ffmpeg` frozen under `SIGSTOP`; a new session-group helper kills the
  whole tree.
- **Daemon shutdown.** `SIGTERM` now runs a proper shutdown that flushes the
  processing journal and stops all worker threads, and is idempotent. Bad saved
  schedule times no longer crash-loop the service at boot, and config writes
  sanitise them.
- **Permanent re-encode loop.** Cached files produced by the libx264 fallback
  on an H.265 profile were judged wrong-codec and re-encoded every boot.
  Several `ffprobe` level and pixel-format parsing bugs are fixed alongside.
- **Data loss on unmounted shares.** The folder watcher treated files under a
  missing watch root as deleted and purged playlist, journal, and cache entries.
  Deletions under absent roots are now ignored until the root returns.
- **Update manager.** It could `rm -rf` the release it was running from,
  restarted services synchronously inside the HTTP request, and misnamed
  release folders by stripping the leading `v`. The update script gained a guard
  against deleting the live release and a fix for nested clones on the dev
  channel.
- **Input handlers.** An unplugged USB remote caused a 100 % CPU `epoll` spin;
  devices are now dropped and rescanned every 5 seconds. The CEC key map was
  wrong against the spec, so volume keys blanked the screen.
- **Network manager.** `nmcli` terse output was split on every colon, so SSIDs
  containing a colon broke status, scan, and forget-network.
- **Frontend presentation engine.** Fixes for a stale preload racing a newer
  one, a layout cache keyed on reusable object ids, VLC surviving a frontend
  restart, pause not stopping VLC in half the video states, wrong-index skips
  after removing items, and a re-scan on video toggle that wiped
  backend-processed metadata.
- **Display backends.** The texture-update fallback discarded the new handle,
  the Tk backend never cleared the canvas and grew without bound, and the boot
  layer leaked GPU textures on reactivate.
- **Smaller fixes.** An Immich temp-file leak on failed downloads, log tail
  fusing lines at chunk boundaries, oversized video thumbnails, a palette-image
  thumbnail crash, cache cleanup deleting frame files that nothing regenerates,
  an optimisation worker thread dying on any exception, and the dashboard
  showing "backend down" on any 4xx.

### Captive portal

The setup hotspot broadcast `Metixel-Setup` but never handed out an address —
the phone sat on "Obtaining IP address…" forever, because `hostapd.conf`
existed while `/etc/dnsmasq.conf` carried no `dhcp-range`. The AP was half
configured.

- **The `conf-dir=` line must come first.** Debian's stock `dnsmasq.conf` ends
  with its own `conf-dir=` line, so the AP sidecar written by the old code was
  sourced after the stock defaults (including `interface=`) and was silently
  ineffective. The include now sits at the top of the file.
- **Binding is late-safe.** `interface=wlan0` is replaced by `bind-dynamic` plus
  `except-interface=lo`, so dnsmasq no longer fails to start when `wlan0`
  initialises after it.
- **Readiness is judged by configuration, not existence.** Provisioning
  verifies `dnsmasq` by its configuration and systemd unit rather than
  `command -v`, and `/etc/dnsmasq.conf` is detected by the settings it contains
  (27 KB of stock comments and a real `dhcp-range` are not the same thing).
- **`start_ap_mode()` refuses to broadcast without DHCP**, and surfaces the
  systemd logs instead of failing silently.
- **`scripts/fixups/v1.2.6-fix-ap-dhcp.sh` repairs existing devices** on
  upgrade. It stays a fixup rather than moving into `reconcile.sh` because both
  defects depend on device history: blindly re-prepending the include would
  stack duplicate header comments, and the AP SSID rename is one-way (a device
  already renamed is indistinguishable from one a user renamed by hand).
  `reconcile.sh` §6 keeps the device converged from that point on.

### Behind the scenes

- **Documentation updated to reflect reality** — mtime polling rather than
  inotify, config under `/opt/metixel/data`, no `etc/` directory, the Blue/Green
  `live` layout, Python 3.11, LF line endings, an iptables redirect rather than
  nginx, the Apache 2.0 licence, and a much fuller API reference including the
  new CSRF and exemption rules. The README and install guide now state that the
  OS username must be `pi`.
- **Scripts hardened** — `bootstrap.sh` and `update.sh` refuse to run without a
  `pi` user, `release.sh` parsed a two-line version output as the version string,
  the pre-commit hook was not executable and double-bumped the version, and the
  precache and uninstall scripts pointed at stale paths.
- **Tests** — six new test files plus extensions to about 25 existing ones cover
  every fix above, including the captive-portal DHCP lease end-to-end over a
  `veth` pair (`testing/functional/test_ap_dhcp.py`) and the backend
  AP-identity unit tests (`testing/unit_tests/backend/test_ap_identity.py`),
  which run the fixup script and the Python helper through the same pipeline to
  keep their SSID formatting in step. The display-backend test also stops
  leaking Wayland environment variables, which made it fail under WSL.

## [1.2.5]

### Features

- **Wi-Fi radio toggle in the web UI (`POST /api/network/radio`).** The
  **Network Status** card now has a **WiFi Radio** switch that turns Wi-Fi on or
  off at the OS level, replacing the previous instruction to use `raspi-config`
  or `nmcli` by hand. Turning it off is blocked while the setup hotspot is
  active, and the response is flushed before the radio drops so the caller's own
  connection isn't killed mid-request.
- **Web dashboard password** — System → Security can now protect the
  dashboard and its API with a login screen. Passwords are stored as salted
  hashes, sessions use a signed `HttpOnly` cookie with a configurable idle
  timeout (default 30 minutes), and login locks out for 5 minutes after 5
  failed attempts. Leave the password empty for the previous open dashboard;
  a forgotten password can be cleared from the console
  (`python -m metixel --clear-web-password`).
- **Automatic updates no longer cross the 2.0.0 hardware floor on a Pi 3.**
  The upcoming 2.0.0 runs best on a Raspberry Pi 4 or newer, so the weekly **auto-update**
  now refuses to install 2.0.0+ on a Pi 2, Pi 3, Pi Zero 2 W, or a board whose
  model cannot be detected.  The release is held back rather than partly
  applied, and the weekly stamp is not written, so the schedule is not
  consumed by an update that never ran.

  **Manual installs are unaffected** — the Install button and the release
  selector still work, so a user can read the changelog and upgrade by hand.

  The Updates card shows an amber notice whenever a release is being
  withheld, naming the version and linking to the changelog.  Releases
  below 2.0.0 (i.e. all current 1.x updates) continue to install
  automatically on every board.
- **Synced device password** — changing the Device Password (System →
  Security) now updates the SSH console password and the Samba share password
  together, so the two stores can never drift apart. A partially failed change
  is reported instead of silently leaving them out of sync.
- **Monitor control (DDC/CI)** — a Playback-page Monitor Control card offers
  brightness, contrast, input source, and other VCP features. Metixel probes
  the attached display with `ddcutil` and only shows controls the monitor
  actually reports (requires I²C access and a DDC-capable display).
- **Resolution, refresh rate and rotation** — display settings can now pick
  the resolution/refresh rate from the monitor's real supported modes and
  rotate the screen 0/90/180/270°. The change is applied automatically
  (frontend restart), and a resolution/rotation change re-optimises media
  for the new canvas size. Video playback is only available in landscape
  (0°/180°); at 90°/270° it is disabled with a warning in the UI.
- **Scheduled automatic updates** — updates can now be installed automatically
  on a chosen weekday and time. The schedule is randomised once on first boot
  so a fleet of frames doesn't all update at the same moment.
- **Install, rollback and OS upgrades from the UI** — the Updates card lists
  available releases for manual install, can roll back to any previously
  installed release (switches the live symlink — no re-download), and adds
  an "Upgrade OS & Reboot" action that runs a full `apt upgrade`.
- **Redesigned web UI** — the dashboard is rebuilt on Tailwind CSS and the
  former Settings/Image Sync/Advanced pages are reorganised into
  purpose-based pages: **Sources** (folders + Immich), **Playback**
  (slideshow, display/monitor, clock), **Optimisation** (image/video
  processing), and **System** (info, updates, security, keyboard, MQTT).

### Behind the scenes

- **`scripts/reconcile.sh` — the single owner of convergent host state.**
  Idempotent, supports `--dry-run`, runs on **every** update (from the new
  release's copy) *and* on fresh install. It converges the persistent data
  tree, systemd units, I²C/ddcutil, Wi-Fi power saving, the port 80→8080
  redirect, Samba values, the captive-portal config and linger. It refuses to
  run outside a release directory, because its unit-shipping checks would
  otherwise misread a stray directory.
- **`scripts/configure_boot.sh` — boot configuration, applied at provisioning
  and by a one-time fixup.** `/boot/firmware/config.txt` is deliberately
  excluded from reconciliation: it is the device's own file, and a change only
  takes effect after a reboot. Re-asserting `gpu_mem` on every update would
  silently override a value the user deliberately chose and schedule an
  unrelated, reboot-dependent behaviour change.
- **`scripts/bootstrap.sh` — a thin, one-line installer.** It installs `git`,
  obtains a checkout (clone, or `--local DIR` for development), writes the
  installer's answers to `data/init.json`, then **delegates to
  `scripts/update.sh`**. Installing and updating therefore run the *same* code
  path, so a fresh install also exercises staging, the health check and
  rollback. Because `bootstrap.sh` is tiny and stable it rarely changes, so it
  rarely needs promoting to `main` before an installer change can be tested.
  Supports `--dry-run`, `--channel`, `--wifi-country`, `--repo` and
  `--skip-boot-config`, and refuses to run over an existing installation.
- **`data/init.json` — installer answers as a partial config overlay.** The
  installer no longer hand-writes `config.json` (which duplicated the schema in
  shell and bypassed validation). It writes a partial overlay using the same
  schema, which the application merges then renames to `init.json.applied`.
  The rename makes presence the "not yet applied" signal, so a crash before the
  merge retries instead of silently losing the answers. `reconcile.sh` reads the
  same file for host state, so neither component depends on the other running
  first.
- **`--dry-run` for `scripts/update.sh`.** Prints the plan and exits without
  staging, installing, swapping or restarting anything — including disarming the
  destructive cleanup trap.
- **`--staged-dir` for `scripts/update.sh`.** Accepts an already-cloned checkout
  instead of cloning. Used by `bootstrap.sh` (which must clone anyway, since it
  needs `update.sh` to exist first) and by local development to install a
  working tree without pushing.
- **`reconcile.sh` left intermediate data directories root-owned.** It chowned
  only the exact directory it was asked about, but `mkdir -p` creates the whole
  missing chain. On a device where `data/media` already existed but
  `data/media/sync` did not, the `media/sync/immich` entry created `sync` as
  root and chowned only `immich`, leaving the pi-run Immich worker unable to
  create `album_<id>/` or download an asset into it. Ownership is now repaired
  for root-owned *ancestors* as well, both before and after the `mkdir`, so an
  already-broken tree is healed on the next reconcile rather than needing a
  fresh install. The walk stops at `data/` itself, so `/opt/metixel` stays
  root-owned, and chowns remain non-recursive (no walk of a media library).
- **`system.log_level` was ignored on a fresh install.** The file-handler level
  was applied only *after* the handler was created, and only when `config.json`
  already existed — but on a fresh device it does not (`Config.load` creates it
  later, inside the daemon). So handlers were built at DEBUG and a device
  configured `log_level: NONE` still wrote a full log on its first run. The
  frontend — starting second, by which time the file existed — honoured NONE, so
  the two processes disagreed: backend logged everything, frontend nothing. The
  level is now resolved *before* handler construction, via a lightweight read of
  `system.log_level` that does not require the config to exist.
- **The Wi-Fi radio is now owned by the application, not by host
  reconciliation.** `scripts/reconcile.sh` no longer runs `rfkill unblock` or
  `nmcli radio wifi on`. That block was "convergent", which is precisely the
  bug: it re-asserted the radio on *every* update, silently undoing a user's
  deliberate `nmcli radio wifi off`. The radio is instead enabled **exactly
  once** per device, on first boot
  (`BackendDaemon._ensure_first_run_wifi_radio`), latched by the new
  `network.wifi_radio_first_run_done` config key. This still fixes the original
  failure — a Pi Imager/pi-gen image whose Wi-Fi was disabled at imaging time
  leaves an rfkill soft block and an unmanaged `wlan0`, which the app clears
  with the same three-step sequence — while making a user's "off" survive both
  reboots and OTA updates. The first-run marker is only written once enabling
  succeeds, so a transient `nmcli` failure retries on the next boot rather than
  being swallowed. Guarded by
  `testing/unit_tests/backend/test_first_run_wifi_radio.py`, which also asserts
  `reconcile.sh` contains no radio commands.
- **No more empty `data/etc/`.** That directory existed only to hold the retired
  `logging.conf`. Nothing creates it, and no migration carries a left-over
  `logging.conf` forward — it would re-seed a file nothing reads.
- **A fresh install shipped with no sample media.** The demo gallery
  (`data/media/sample_media`, 16 files) is tracked in git, but seeding it lived
  only in the old standalone installer — which the new `bootstrap.sh` install
  path never runs. `update.sh` now seeds it from the staged release. It is
  gated on a **fresh install**: an upgrade must never re-add the gallery, or a
  user who deliberately deleted the samples would find them back after every
  release. It never overwrites existing files and is non-fatal.
- **The install aborted on `error: uninstall-no-record-file` for numpy.**
  `numpy` was declared with conflicting constraints: apt provides
  `python3-numpy` (Debian Trixie ships 2.2.4) while `requirements-pip.txt`
  demanded `numpy>=1.24,<2.0`. pip saw the apt version violated the cap, tried
  to downgrade, could not uninstall the Debian package (no `RECORD` file), and
  aborted the whole update. Two fixes:
  - the stale `<2.0` upper bound was removed (the code uses no numpy-2.0-removed
    APIs, and pi3d declares no numpy ceiling);
  - `--ignore-installed` was restored on **all three** pip invocations so pip
    never attempts to uninstall an apt-owned package. That flag was present in
    the original setup script, documented as exactly this workaround, and was
    lost when pip installs moved into `ota_install.sh`.
- **CI's type check failed on the Python 3.13 job.** `requirements-ci.txt`
  leaves `numpy` uncapped, and numpy **2.5.0 requires Python >= 3.12** and ships
  stubs using PEP 695 `type X = ...` syntax. The 3.11 CI job never installs it
  (the version is invalid there) so it passed, but the 3.13 job resolved it
  legitimately and mypy — deliberately pinned to `python_version = "3.11"` so it
  checks against our *minimum* supported interpreter — refused to parse the
  stubs at that target:
  `numpy/__init__.pyi:737: error: Type statement is only supported in Python 3.12 and greater [syntax]`.
  The type checker was right to object; the dependency range was wrong. CI now
  caps numpy at `<2.5` — the whole 2.4.x series still supports Python 3.11 and
  parses at a 3.11 target — with a comment explaining why. The cap is
  **CI-scoped only** — production still leaves numpy uncapped because it comes
  from apt, so this does not reintroduce the `uninstall-no-record-file` conflict
  above.
- **apt installs could block on a debconf prompt.** `iptables-persistent` asks
  "Save current IPv4 rules?", and debconf prompts have no timeout — so a headless
  first install hung forever. `ota_install.sh` now runs every apt command with
  `DEBIAN_FRONTEND=noninteractive`, and with `--force-confold` so a package
  upgrade can never prompt about or replace a host-owned config.
- **`apt-get update` was never run before installing packages**, so a device with
  stale lists could fail to resolve a package and abort. It now refreshes first,
  but only when a requirement is actually missing, and non-fatally (one
  unreachable repo must not abort an update whose packages are already cached).
- **A fresh install could not bootstrap itself at all.** `update.sh` assumed a
  Blue/Green layout already existed, but on a bare device nothing had created it:
  `mkdir` for the log tee failed (losing the update log entirely) and staging
  died with `mv: ... No such file or directory`. The layout directories are now
  created up front, and `live` is established *before* the install step, so
  `ota_install.sh` does not mistake a fresh device for a legacy monolithic
  install and self-migrate into an empty release. A failed first install now
  removes its dangling `live` symlink instead of leaving the device subtly
  broken, and the pre-swap cleanup handler is guarded against running twice.
- **The web UI's log view and the on-disk log disagreed.** Two causes:
  - The backend and frontend both loaded `logging.conf`, which hardcoded a
    single log path, so each process attached its own `RotatingFileHandler` to
    the **same file**. Two processes rotating one file truncate each other's
    output — most lines never reached disk. Each process now writes its **own**
    log (`metixel-backend.log` / `metixel-frontend.log`), and the Logs page
    shows both, merged chronologically.
  - `system.log_level` was not reliably applied: the level walk iterated
    `Logger.manager.loggerDict`, which omits handlers attached to *named*
    loggers (`metixel.backend.*`, `metixel.frontend.*`), so those kept DEBUG and
    wrote to disk even when INFO was selected. The walk now covers the whole
    hierarchy (and the runtime control reuses it, so startup and runtime cannot
    diverge).
- **`last_check` was rewritten to `config.json` every 5 minutes**, causing
  needless SD-card wear. The background loop ran every 60 s and the timestamp
  write sat outside the response cache, so it was rewritten on every cache miss.
  Transient runtime values now live in **tmpfs** (`/run/metixel/update_state.json`
  via `shared/runtime_state.py`) instead of flash, with a per-key write throttle
  as a second guard. `config.json` is no longer touched by routine update checks,
  which also stops the inotify event that made the frontend reload its config.
- **The advertised update interval was not enforced.** `MIN_CHECK_INTERVAL` was
  an unreferenced constant and `check_interval_hours` was only ever *displayed* —
  the UI said "Checks every 6 hours" while the code polled every 60 s (bounded
  only by the 5-minute response cache). The interval is now honoured, floored at
  `MIN_CHECK_INTERVAL` so a user cannot configure a GitHub-polling hammer.
- **Removed two dead fields.** `update.last_rollback` was written but never read
  by anything (not even the API), and `update.last_update` was exposed on
  `/api/updates/status` but consumed by no client. Both writes and both schema
  entries were deleted rather than left to rot. `channel` (a user preference) and
  `last_auto_update` (gates the weekly schedule — losing it on reboot would
  re-fire the window) remain persistent.
- **The "Dev (latest commits)" update channel was missing from the UI.** The
  dropdown, the channel list and the description table had been renamed to a
  `main` channel that the backend never populates — it publishes
  `stable`/`beta`/`dev`. Selecting it therefore showed no version, no "Install
  Update" button and no description, which is indistinguishable from being up to
  date. The UI now offers `dev` again, and the phantom `main` channel was removed
  from `set_channel`'s accepted set and from the version-ref resolver so it can
  no longer be selected or silently accepted. Added a consistency test pinning
  the UI selector, the JS channel list, the installer scripts and the backend's
  published channels to one another so this drift cannot recur.
- **Stale systemd units on upgrade.** `/etc/systemd/system` is not part of the Blue/Green symlink swap, so a device could run NEW code under OLD units  a `metixel-cage.service` still launching `python3 -m metixel` directly instead of `scripts/cage_launch.sh` (so phantom HDMI outputs were never disabled and the cursor-hider was never triggered), and a `metixel-backend.service` whose `ExecStartPre` did not match the release. Units are now installed atomically on every update, backed up first, and restored on rollback.
- **`data/config` no longer created.** The backend unit's `ExecStartPre` and
  the installer both created a `data/config` directory that does not exist by
  design (`config.json` lives at `data/config.json`). Directory creation and
  ownership now have exactly one owner.
- **Data tree ownership is reconciled as root.** `paths.ensure_data_dirs()` was removed: the app runs as `pi` and cannot `chown` a directory left root-owned
  by an installer, which was the actual cause of
  `PermissionError: /opt/metixel/data/logs` crash-loops.
- **The installer silently dropped the WiFi country on a fresh device.** The
  old code guarded its config write with `if os.path.exists(config.json)`, but nothing created `config.json` at that point — so the block was a no-op and the choice was lost. Answers now go to `init.json`, which the app always consumes.
- **DDC/CI monitor control reliability** — brightness/contrast and other
  monitor controls could intermittently report "No DDC/CI-capable monitor
  detected" or "no adjustable DDC features", especially on marginal DDC buses
  (e.g. a Pi 3 with an older HDMI monitor). Two root causes are fixed:
  - The per-command `ddcutil` timeout was too short (5 s). A single
    `capabilities` probe can take 5–9 s on some monitors, so the probe timed
    out before it could return features. The default is now 15 s, configurable
    via `ddc.timeout_seconds`.
  - `ddcutil`'s cache (`$HOME/.cache/ddcutil`) is unwritable under the backend
    service's `ProtectHome=yes` hardening, so every probe re-ran the slow I²C
    timing. The adapter now points `XDG_CACHE_HOME` at a writable
    `/opt/metixel/data/cache/ddcutil`, and a one-time fixup provisions that
    directory on existing devices.
  - Feature probing/caching was refactored, and a one-time device fixup enables
    the `i2c-dev` kernel module so monitor control works on devices installed
    before DDC existed.
- **Portrait-mode media optimisation fixed** — images and videos are now
  optimised to the effective post-rotation screen size (e.g. 1200×1920 for a
  1920×1200 panel rotated 90°), resolved once the frontend reports the real
  resolution at boot instead of optimising at the raw config size.
- **Keyboard-map page now matches reality** — it displays the full effective
  key map (built-in defaults merged with stored overrides) instead of only
  the stored overrides.
- **Backend log-directory ownership** — the backend service unit now ensures
  its log directories are created with correct ownership at startup.
- **Update & rollback hardening** — reinstalling a release that already exists
  locally now deletes the stale copy first; only atomic-era (Blue/Green)
  releases are offered for install and rollback.
- **Screen-PIN groundwork** — the backend and API for an optional on-screen
  PIN (4–6 digits, unlock timeout, attempt lockout) are in place, ready for
  the upcoming on-screen interface; it is a separate credential and is not
  yet exposed in the current UI.
- **Admin & install tooling** — added an uninstall script and a legacy
  monolithic setup script for testing the Blue/Green migration, and updated
  the setup/migration/OTA scripts for the new layout.
- **Test-suite overhaul** — tests were consolidated under `testing/` and
  extended with on-device functional suites (DDC/CI, MQTT, device password +
  Samba end-to-end, captive portal/Wi-Fi, media, smoke) plus new unit and
  web tests against the redesigned UI.
- **`scripts/reconcile.sh` now derives host state from configuration.** It reads
  `config.json` (falling back to `init.json`) for the WiFi regulatory domain and
  applies it, along with the `smbd` service and the Samba account for `pi`.
  These were previously setup-only, so they never reached an existing device on
  upgrade. (The Wi-Fi radio itself is no longer reconciled — see the entry
  above.)
- **The clone is no longer shallow.** `git clone --depth 1` was removed: the
  application relies on a real `.git` on the device
  (`update_manager._resolve_repo_root()`, `git reset --hard`, and local
  debugging patches). A shallow clone silently broke all three.
- **`etc/config.example.json` deleted.** It was a redundant second copy of the
  schema; `DEFAULT_CONFIG` in `shared/config.py` is authoritative and the
  application creates `config.json` itself on first start.
- **`scripts/fixups/` is now reserved for genuine one-time repairs.** Four
  convergent fixups were retired into `reconcile.sh`: `v1.2.5-cursor-hider`,
  `v1.2.6-ddc-cache`, `v1.4.0-i2c-dev` and `v1.5.0-systemd-units`. Fixups run
  *once ever*, so a mistake in one can never be corrected — convergent state
  belongs in `reconcile.sh`. Already-repaired devices stay repaired (the ledger
  means a retired entry simply never re-runs).
  `v1.2.1-gpu-mem` is **retained**, because boot config is not convergent; it
  now delegates to `configure_boot.sh` so it shares one implementation with the
  installer.

### Removed

- **`scripts/setup_trixie_metixel.sh` deleted.** Installing and updating now run
  **one** code path (`bootstrap.sh` → `update.sh`), so a separate fresh-install
  script was both redundant and a maintenance trap: every change had to be made
  and tested twice, and the installer had to be promoted to `main` before it
  could be tested at all. The installer also no longer duplicates host
  configuration — it delegates package installation and host config to the
  shared `ota_install.sh` and `reconcile.sh`, so a fresh install and an upgrade
  converge to the same host.
- **`scripts/migrate_to_atomic.sh` deleted, with the migration bridge in
  `ota_install.sh`.** The atomic layout has been the only install path since
  1.2.2, and `update.sh` creates `releases/<version>` and flips `live` *before*
  invoking `ota_install.sh` — so the migration could only ever fire via the old
  bootstrap on a pre-1.2.2 device. The last monolithic release (1.2.1) predates
  every script in the current flow, so such a device must be re-imaged.
  `ota_install.sh` now **fails closed** when `/opt/metixel/live` is missing or
  dangling, instead of guessing at the layout: `live` is an invariant, so a
  missing symlink means the *caller* is wrong, not that the device needs
  migrating.
  `scripts/legacy_setup_trixie_metixel.sh` is **retained** — it builds a
  monolithic install so the atomic layout can still be exercised on real
  hardware (image builds, manual verification). It is a testing helper rather
  than an end-user installer, so it is unaffected by the removal above.

## [1.2.4]

### Added

- **Fallback to nearest existing ancestor in the folder browser** — when a
  configured watch path no longer exists, the browser now walks up to the
  nearest existing ancestor and shows that instead of an empty/broken tree,
  instead of just logging a warning.
- **Updates page shows the installed version** — the update-status display now
  surfaces the currently-installed version alongside the available release.

### Changed

- **Samba share path updated after migration** — the Samba config now points at
  the new media location (`/opt/metixel/data/media/`) so shared folders keep
  working after a device moves to the Blue/Green layout.
- **Dev release folder named after the commit id** — OTA `dev` releases stage
  into a folder keyed by the commit id to avoid overlapping with overlapping
  dev builds.
- **Package-removal logic corrected** — `update.sh` distinguishes managed vs
  pre-existing packages more carefully and only removes obsolete
  Metixel-managed ones.

### Fixed

- **Upload progress spinner direction** — the `sync` icon now spins clockwise,
  matching Material design guidelines.

## [1.2.2-beta.1]

### Added

- **Atomic Blue/Green OTA updates** — the install root is now separated into
  persistent data (`/opt/metixel/data/`: config, logs, media, cache) and
  disposable versioned application code (`/opt/metixel/releases/<version>/`
  + `/opt/metixel/live` symlink). Updates stage a new release, install its
  system/pip packages **strictly** (any failure aborts before the swap), back
  up the config, atomically flip the `live` symlink, health-check the new
  release, and roll back (symlink flip + config restore) on failure.
  `scripts/update.sh` performs the workflow; `scripts/migrate_to_atomic.sh`
  migrates an older monolithic install in place without losing user data.
- **Package lifecycle management** — Metixel-managed packages are tracked in
  `/opt/metixel/data/installed_packages.json`; updates install new and remove
  obsolete managed packages (apt/pip), never touching pre-existing ones.
- **Self-migrating upgrade** — a device still on the old monolithic
  layout is transparently bridged: the new `ota_install.sh` detects the flat
  layout and runs `migrate_to_atomic.sh` (moving data to `/data`, code to
  `/releases/<version>`, creating the `live` symlink, rewriting systemd units)
  before installing. No manual migration step is required on upgrade.
- **Versioned device fixups** — `ota_install.sh` runs one-time repair scripts
  from `scripts/fixups/` (listed in `scripts/fixups/manifest.txt`) to fix
  device-level issues that aren't packages or config files (e.g. `gpu_mem` in
  `/boot/firmware/config.txt`). Each runs exactly once per device, tracked in
  `/opt/metixel/data/installed_fixups.json`, and is warn-and-continue.

### Changed

- `logging.conf` now lives at `/opt/metixel/data/etc/logging.conf` (all
  persistent config under `/data`); `__main__.py` resolves it via
  `data_dir()/etc/logging.conf` instead of `config_path.parent.parent`
  arithmetic.
- **CEC dependency fixed** — the Debian `python3-libcec` package does not exist
  in Trixie and was aborting the strict OTA install. Removed it from
  `requirements-system.txt`; the PyPI `cec` package (python-cec, which the code
  actually uses) is now tracked in `requirements-pip.txt`.
- **Migration `PYTHONPATH` rewrite hardened** — now handles both
  `PYTHONPATH=/opt/metixel/src` and `PYTHONPATH=/opt/metixel` (no `/src`), fixing
  a crash-loop on devices whose unit lacked the `/src` suffix.
- **Migration package manifest fixed** — `installed_packages.json` now reads the
  requirements manifests from the release dir (where the code moved), not the
  now-empty install root.
- **GPU-mem fixup hardened** — now removes duplicate `gpu_mem=` lines and
  appends a single `gpu_mem=128` (the last duplicate line previously won).
- **Folder browser now resolves against `/data`** — `browse.py` used
  `install_root() / "media"` and the settings-page JS hardcoded the `/opt/metixel/`
  base prefix, both of which broke folder selection after media moved to
  `/opt/metixel/data/media/`. Both now use the persistent data dir
  (`data_dir()` / `/opt/metixel/data/`).
- **StateManager journal path** — now resolves the cache dir via
  `resolve_install_path` (data-relative) instead of `install_root`.
- **Migration robustness for clean monolithic installs** — `migrate_to_atomic.sh`
  now (1) treats a partial/aborted migration (stray `data/`, no valid `live`
  symlink) as repairable rather than "already migrated", (2) chowns the entire
  install root to `pi:pi` so the service can write (fixes a crash-loop where
  `pi` couldn't create `data/config`), (3) makes every data/code move idempotent
  on re-entry, and (4) enables the services after installing canonical units.
  `ota_install.sh` self-migration detection now keys off a *valid* `live`
  symlink so it bridges partial states too.
- **Migration preserves the whole media/logs/cache folders** — the migration no
  longer pre-creates `data/{media,cache,logs}` as empty placeholders (which
  silently orphaned the real top-level folders, losing custom watch folders).
  It now `mv`s the **entire** top-level `media/`, `logs/`, and `cache/` folders
  into `/data` (with a copy-merge fallback on re-entry), so user-created custom
  subfolders added to the watched local folders are never lost.

### Changed

- All code paths now resolve persistent data (config, logs, media, cache)
  through `src/metixel/shared/paths.py` against `/opt/metixel/data/`.
- The OTA bootstrap (`update_manager._build_update_script`) now delegates to
  `scripts/update.sh` instead of in-place `git fetch`/`git reset --hard`.
- `scripts/ota_install.sh` is **strict by default** (fails on any apt/pip
  error); the legacy tolerant mode is preserved behind `--continue-on-error`.
- systemd units and setup/build scripts use the Blue/Green layout.

## [1.2.1]

### Fixed

- **Captive-portal Wi-Fi reconnect failing for secured networks** — the
  beta.13 security hardening passes the WPA passphrase to `nmcli` via
  `--passwd-file` so it never appears in `argv`.  On nmcli builds that
  reject that option (e.g. nmcli 1.52.x, which errors with ``Option
  '--passwd-file' is unknown``), every connect to a password-protected
  network through the captive portal failed with a "WiFi Connection
  Failed" popup; only a reboot (which lets NetworkManager re-associate a
  previously-saved profile) recovered.  `network_manager` now probes the
  installed nmcli once for `--passwd-file` support and falls back to
  passing the passphrase inline (`password <pw>` for one-shot connects,
  `wifi-sec.psk <pw>` for profile creation) when it's unsupported — so
  secured-network reconnects work on all builds, with a logged warning on
  the less-secure fallback.  Guarded by new `testing/unit_tests/backend/test_network_manager.py`.

## [1.2.0]

### Added

- **Startup dependency self-heal** — on boot the backend reads
  `requirements-pip.txt`, detects any missing runtime dependency via
  `importlib.metadata`, and installs it as **root** through
  `sudo -n systemd-run` into the system dist-packages. This makes a **single
  OTA** resolve newly-required deps (e.g. `pillow-heif` for HEIC/HEIF) even
  for devices upgrading from older code whose OTA bootstrap didn't install
  them. The install runs via `systemd-run` (a fresh, non-hardened unit)
  because the hardened backend service (`ProtectHome`/`ProtectSystem`) can
  neither write to `~/.local` nor the system packages — keeping deps in the
  same location the OTA uses.
- **OTA regression tests** — `testing/unit_tests/backend/test_update_manager.py` (bootstrap
  hand-off + `scripts/ota_install.sh` content) and
  `testing/unit_tests/backend/test_dependencies.py` (self-heal detects missing deps and
  installs as root/system-wide, never `--user`).
- **Confirm dialog + accessibility improvements** — destructive actions use a
  confirmation dialog; browse buttons and modal controls gained accessible
  labels and Escape-to-close; media error vs empty states render clearly.
- **Favicon** for the web dashboard.

### Changed

- **OTA updates now apply the NEW version's dependency steps** — the update
  script is a **thin bootstrap** that only stops services, checks out the
  target, then hands off to `scripts/ota_install.sh` from the freshly
  checked-out repo (system packages + `pip install -e .` +
  `requirements-pip.txt`). Upgrades therefore install new/changed system and
  pip deps regardless of what the previously-running code knew.
- **Dev channel restored** in the web UI update channel selector (Stable /
  Beta / Dev).
- **Display power management** — quiet mode suppresses redundant MQTT/log
  spam when the display state is unchanged, and schedule handling was
  improved for wrap-around schedules that span midnight.

### Fixed

- **HEIC/HEIF media skipped during optimisation** — `pillow-heif` was never
  installed by OTA because runtime deps only lived in the pyproject optional
  extras (skipped by `pip install -e .`). Runtime pip deps are now installed
  on every upgrade (and self-healed on boot).

## [1.1.10-beta.14]

### Changed

- **"Optimising images" bar counts only real optimisations** — the bar now
  advances only for images that actually create a new cache entry, matching
  the "Transcoding video" bar.  Cache hits (a valid cached image already
  exists) are still processed to return a `MediaItem` and ensure a thumbnail,
  but no longer fill the bar — so re-scanning an already-optimised library
  doesn't inflate progress.  Backed by a new `_image_requires_optimisation`
  helper that checks the cache file's existence/size.
- **"Transcoding video" bar starts at `0/Total`** — Phase B writes an explicit
  `0/N` progress line when the encode phase begins, so the bar shows `0/5`
  immediately instead of staying blank until the first encode finishes.
- **Folder-browser default is the media folder** — the browse endpoint now
  starts at `<install root>/media` (instead of the install root) so users
  open the browser where their photos/videos live.  The route also uses the
  shared `install_root()` helper instead of hardcoding the Linux-only
  `/opt/metixel` path, so browsing works in the desktop (Windows) dev
  environment too.

### Fixed

- **Folder-browser modal never opened** — the modal element had an inline
  `style="display:none"`, which overrode the `.modal.open { display: flex }`
  class that the JS toggles, so the dialog stayed invisible on every page.
  The redundant inline style was removed (the `.modal` CSS already hides it
  by default).
- **Browse buttons / modal controls not wired up on other pages** — the
  `.btn-browse` buttons and the modal's dismiss handlers (Cancel button,
  backdrop click) were bound inside the Settings page loader, so they only
  worked after the Settings page had been visited.  All folder-browser
  controls (open buttons, Cancel, backdrop click, and a new Escape-to-close)
  are now bound at module load time, so they work on the Settings, Image Sync
  and Advanced pages regardless of navigation order.

### Added

- **Browse endpoint tests** — `testing/unit_tests/backend/web/test_routes_browse.py`
  (8 tests) covering subdirectory listing (files/hidden excluded, sorted),
  empty directories, parent-path reporting, 404/400 error cases, relative
  paths resolved against the install root, and the media-folder default.

## [1.1.10-beta.13]

### Added

- **Shared infrastructure modules** (`metixel/shared/`) — new reusable
  primitives that centralise previously hand-rolled (and drifting)
  patterns across the codebase:
  - `io.py` — `atomic_write_json` / `atomic_write_text` (temp-file +
    `os.replace` with unified `fsync`) and `read_json` (safe-default
    JSON read).
  - `paths.py` — `install_root()` / `resolve_install_path()` and
    `run_dir()` / `run_path()` for the `/opt/metixel` and `/run/metixel`
    path resolution that was inlined across ~17 files.
  - `subprocess.py` — `run_cmd` / `run_sudo` / `schedule_sudo` unifying
    the three divergent sudo + delayed-restart forms.
  - `media.py` — accepted-file-extension sets, the "first 1 MB + last
    1 KB" `content_hash`, and the `(mtime_ns, size)` `fingerprint`,
    folding the 8× hash and 5× extension-set copies.
  - `retry.py` — `retry` with exponential `backoff_delays`.
- **Hardware introspection adapters** (`display/hardware.py`) — extracted
  from `dispmanx_backend.py`: `GpuInfo` (GPU memory + DRM driver, with a
  lock-guarded TTL cache), `WlrOutput` (wlr-randr output detection +
  power, with a lock-guarded cache) and `DisplayPower` (display on/off via
  wlr-randr or DRM DPMS).  The display backend now delegates to these
  instead of inlining subprocess/vcgencmd logic.
- **Media service** (`backend/web/media_service.py`) — extracted the
  Flask-free filesystem logic out of `routes/media.py` (cache/path
  resolution, image/video probing, thumbnail lookup, upload
  sanitisation/dedup, resized-frame serving, cache clearing).  The route
  module stays thin and the logic is independently testable.
- **System metrics service** (`backend/system_metrics.py`) — extracted the
  health-metric subsystem out of `StateManager` (`get_system_health` and
  all CPU/memory/swap/disk/cache sizing).  `StateManager` now delegates to
  an injected `SystemMetrics`; the CPU-jiffies delta cache is lock-guarded
  so concurrent web + MQTT polls are safe.

### Changed

- **Deduped content hashing and extension sets** — `ImageProcessor`,
  `VideoProcessor`, the thumbnail/worker helpers, folder watcher, web
  media route, and presentation engine now share `shared/media`.
- **Centralised atomic writes and path resolution** — config, state
  manager, folder watcher, optimisation queue, renderer, engine, MQTT
  client, immich sync and the web routes now use `shared/io` and
  `shared/paths` instead of inlining temp-file/`os.replace` and
  `/opt/metixel` / `/run/metixel` literals.
- **Unified sudo scheduling** — the web system route's delayed-restart
  logic now delegates to `shared/subprocess.schedule_sudo`.
- **Centralised web layer** (`backend/web/helpers.py`) — new shared
  `jsonify_error` (single `{status, error, message}` error shape),
  `get_body` / `require_fields` (JSON body parsing + validation), and
  `get_daemon_component` (safe daemon-attribute access).  Route modules
  now use these instead of repeating `request.get_json(...)`,
  `jsonify({"error": ...})`, and `current_app.config.get(...)` /
  `getattr(daemon, "_x")` boilerplate.  `server.py` registers global
  Flask 400/404/405/500 handlers so unhandled exceptions and malformed
  requests return the unified error shape instead of Flask's default
  HTML/JSON.
- **Split up god-classes** — the three biggest god-classes were broken up:
  - `dispmanx_backend.py` (~1150 lines) delegates GPU introspection,
    wlr-randr output detection and display power to `display/hardware.py`.
  - `routes/media.py` delegates all filesystem logic to
    `backend/web/media_service.py` (the route keeps thin aliases for the
    existing test/monkeypatch contract).
  - `StateManager` delegates its health-metric subsystem to
    `backend/system_metrics.py`.
  Each extracted service thread-locks its mutable state (TTL caches, the
  CPU-jiffies delta, and the web file-list pagination cache).
- **End-user documentation** — rewrote `docs/USER_GUIDE.md` as a complete
  setup + feature guide (overview, installation, Wi-Fi setup, dashboard,
  Immich & MQTT deep-dives, keyboard mapping, OTA updates, troubleshooting)
  with screenshot placeholders in `docs/images/`; added a new `docs/FAQ.md`;
  folded the standalone Wi-Fi setup guide into the user guide; and documented
  the default SSH/Samba logins (`pi` / `raspberry`) with a change-them security
  tip, plus the required Immich API-key scopes (`asset.read`,
  `asset.download`, `album.read`, `album.download`).

### Security

- **Sanitised OTA update script inputs** — `UpdateManager._write_and_launch_update_script`
  now shell-quotes every externally-influenced value (`repo_root`,
  `target_ref`, `channel`, `log_path`) with `shlex.quote` before embedding
  them in the generated bash script, so a crafted git ref / channel /
  version can never break out of the embedded string literals and inject
  shell commands.
- **Wi-Fi passphrases no longer appear in process argv** — `network_manager`
  writes the WPA passphrase to a 0600 temp file and passes it to `nmcli`
  via `--passwd-file` instead of appending `password <value>` (or
  `wifi-sec.psk <value>`) to the command line, where it was world-readable
  via `/proc/<pid>/cmdline` / `ps`.  The temp file is deleted on every
  exit path.
- **Bounded update-check threads** — repeated update checks (manual button,
  channel switches) now go through `UpdateManager.check_for_updates_async`,
  which coalesces rapid triggers so at most one on-demand check thread is
  alive at any time instead of spawning an unbounded number.
- **Immich cancel race fixed** — `ImmichSyncer.cancel()` now sets the
  cancellation flag under `_sync_lock` (matching the locked reset at the
  start of each cycle), and all flag reads use a lock-protected
  `_is_cancel_requested()`, so a cancel arriving while a new cycle is
  starting can no longer be silently lost.
- **`dispmanx_backend` texture cap aligned with the ≤3 rule** — the
  GPU-resident texture ceiling is now `_max_textures = 3` (matching the
  documented current/next/blend limit and the GPU-log format) instead of
  the previous `8`.
- **Single upload-size source of truth** — the 2 GiB upload cap is now
  defined once as `media_service.MAX_UPLOAD_BYTES` and reused for Flask's
  `MAX_CONTENT_LENGTH` in `server.py`, removing the duplicated literal.

### Fixed

- **Progress-bar race on `processing_status.json`** — the folder watcher's
  `scanning` counter could stall (e.g. show "7/8") because the optimisation
  queue's concurrent, lock-free read-modify-write clobbered the watcher's
  update with a stale snapshot.  Both writers now go through a shared,
  lock-protected `merge_json()` in `shared/io.py`, so each phase update is
  merged atomically instead of being overwritten.

### Removed

- **ffmpeg-frame frontend video player** (`ffmpeg_player.py`) — removed the
  experimental `VideoPlayer` backend and its `"ffmpeg"` `player_backend`
  option.  The frontend now uses the VLC subprocess exclusively, enforcing
  the architecture rule that the frontend never runs ffmpeg/ffprobe.

## [1.1.10-beta.12]

### Added

- **Processing journal** — a single-writer, persisted per-file state store
  (`<cache_dir>/processing_state.json`) records each media file's lifecycle
  and outcome (`pending` / `processing` / `ready` / `failed` / `skipped`)
  with its `(mtime_ns, size)` fingerprint.  The folder watcher now never
  re-picks-up the same file twice within a run, and permanently-failed
  transcodes are remembered across restarts instead of being re-attempted
  forever.  All mutations funnel through one lock + debounced atomic write,
  so concurrent threads (watcher, optimisation queue, web API) can never
  interleave writes.
- **Failed/skipped media status area** — the dashboard's Background
  Processing card now shows a "Processing issues" list below the progress
  bars (mirroring the Sync Status card) with the file, reason and a **Retry**
  button per failed item.  Backed by `GET /api/health/processing-status`
  (`issues` + `journal_stats`) and `POST /api/processing/retry`.
- **"Scanning video" progress bar** — a new `inspecting_videos` phase
  separates video *scanning* from *transcoding*, so the "Transcoding" bar
  no longer over-counts optimal H.264 videos.

### Changed

- **Two-phase video pipeline** — the optimisation queue now processes
  videos in two passes: **Phase A (Scanning video)** probes, thumbnails and
  extracts first/last frames for **every** queued video (recording any scan
  error in the journal and excluding unreadable/frameless videos); videos
  that don't need transcoding are added to the playlist as soon as they
  finish scanning (streaming).  Once all scanning is done, **Phase B
  (Transcoding)** encodes only the videos that need it and adds them to the
  playlist.  `VideoProcessor` is split into `scan()` and `transcode()` so
  the scan result (probe info + frames) is reused by the encode.
- **Transcoding bar counts only real encodes** — a video whose transcode
  cache already exists and validates is reused without encoding and does
  **not** count toward the "Transcoding video" progress bar.  Only videos
  that actually run ffmpeg advance the bar, so it no longer fills up on
  every restart with already-cached videos.
- **Full-profile transcode classification** — a video is classified as
  needing transcoding using the *same* full profile check the encoder uses
  (target codec, resolution, fps, bitrate, H.264 level, HDR, colour depth),
  not the coarse source-codec-only check.  On an H.265-profile frame this
  correctly flags H.264 sources for transcoding — previously those encodes
  were hidden under the "Scanning video" bar and the "Transcoding" bar
  stayed empty while transcoding ran.
- **Failed videos are excluded from the playlist** — when a transcode fails
  (`TranscodeStatus.FAILED`), the video is **not** added to the slideshow
  and never falls back to playing the original at native resolution.
  `MediaItem.is_ready_to_play` now treats `FAILED` as unplayable, and the
  `OptimisationQueue` records the failure (with `failure_reason`) in the
  journal instead of adding it.  A file change or the new Retry action
  re-attempts it.
- **Folder watcher uses the journal as its source of truth** — the in-memory
  `_known_files` snapshot is replaced by the persisted journal.  Ready files
  are skipped on incremental scans (rebuilt once on startup so the tmpfs
  playlist is restored); failed/skipped files are never re-attempted while
  unchanged; deleted files are removed from playlist, queue, cache and
  journal.
- **Optimisation queue dedups by path** — enqueues and internal queues drop
  duplicates, so overlapping watch paths or racing scans can never process
  the same file twice.

### Fixed

- **HEIC/HEIF images no longer skipped as "unreadable"** — iPhone/HEIC
  originals (often delivered with a `.jpg` extension via Immich sync) failed
  metadata gathering because the watch/optimise pipeline never registered the
  optional `pillow_heif` decoder, so PIL raised `UnidentifiedImageError` and
  the file was marked skipped.  The pipeline now registers the HEIF opener
  (folder watcher, thumbnail generator, image processor worker) and HEIC
  sources are forced through optimisation so they're converted to a real
  JPEG cache the frontend can play.

## [1.1.10-beta.11]

### Added

- **Video cache-miss logging** — `VideoProcessor.process()` now logs
  `No cached video found for <name> — transcoding` when no cached `.mp4`
  exists for a content hash.  Combined with the existing corrupt-file
  (WARNING) and exceeds-profile (INFO) messages, every re-transcode is now
  attributable to exactly one cause instead of being a silent path.
  Covered by new `TestProcessCacheMissLogging` unit tests (no real ffmpeg).
- **CPU usage HA sensor** — the MQTT discovery payload adds a `cpu_usage`
  sensor (`value_template: {{ value_json.cpu_percent | default(0) }}`,
  unit `%`, mdi `cpu-64-bit`, diagnostic), populated from the existing
  periodic status publish.
- **Immediate display-power state sync** — a new `set_display_power(on,
  source)` choke-point in the backend daemon now funnels *every*
  display-power change (Web UI button, display scheduler, keyboard/CEC/IR
  remotes, and MQTT `power_on`/`power_off` commands) through one place that
  updates the daemon's flag, sends the `screen_on`/`screen_off` IPC command
  to the frontend, and publishes the new state to `metixel/screen`
  immediately — Home Assistant's switch now reflects reality regardless of
  which input changed it, with no waiting for the 30s periodic publish.

### Changed

- **Unique MQTT topics per frame — `topic_prefix` removed** — every frame's
  MQTT topics and Home Assistant device identity are now scoped by
  `mqtt.device_id` (raw topics become `metixel/<device_id>/…`).  When
  `device_id` is left empty (the default), it is auto-derived from a
  hardware-unique identifier (`resolve_unique_id()` in `shared/platform.py`):
  Raspberry Pi serial number → first non-loopback MAC → systemd machine-id →
  hostname.  Because the Pi serial is factory-burned per physical board, two
  frames on one broker are fully isolated with **zero configuration** — even
  with a cloned SD card.  The user-configurable `mqtt.topic_prefix` key is
  removed (config, web UI, example, docs), and existing frames need a
  one-time cleanup of the old HA device after upgrade (new entities are
  discovered with the same `unique_id` base + new device id).
- **Dual-beta release options** — `scripts/bump_version.py` adds
  `--beta-only` (increments only the beta number, leaving
  major.minor.patch untouched: `1.1.10-beta.10` → `1.1.10-beta.11`).
  `scripts/release.ps1` / `scripts/release.sh` expose two beta choices:
  `minor-beta` (the previous behaviour — bumps minor + beta together) and
  `beta` (beta number only).  A new `-Finalize <version>` (ps1) /
  `--finalize <version>` (sh) mode checks out `main`, tags `v<version>`,
  and pushes the tag.
- **Release PRs are no longer auto-merged** — the release scripts push a
  `release/<version>` branch, open the PR, wait for CI to pass, then stop
  and ask the maintainer to merge in GitHub.  Tagging happens afterwards
  via `-Finalize`.  `docs/RELEASING.md` updated with the manual steps.

### Fixed

- **Web UI button label corruption** — an action button whose icon is a
  Material Symbol (`<span class="material-symbols-outlined">…</span>`)
  would briefly show the raw HTML element name as text (e.g. "span") while
  busy on mobile, because the busy state replaced `innerHTML` with a
  `textContent`-style label.  A new `setButtonBusy()` helper in `core.js`
  captures the original markup (icon included), disables the button, swaps
  in the busy label, and restores everything on completion.  Applied
  consistently across the dashboard, network, sync, media, updates, and
  advanced pages.
- **MQTT screen switch out of sync** — display power was changed by
  multiple sources without notifying MQTT, so the HA switch could disagree
  with the real screen state until the next periodic publish.  All sources
  now route through the daemon's `set_display_power()` choke-point (see
  Added), which publishes immediately.

## [1.1.10-beta.10]

### Fixed

- **`cage_launch.sh` executable bit** — the cage systemd unit execs
  `scripts/cage_launch.sh` directly as its Wayland client, but the file was
  tracked as mode `100644` in git, so every OTA update (`git reset --hard` +
  checkout) recreated it non-executable. cage then failed with `Failed to
  spawn client: Permission denied`, crash-looping `metixel-cage` after an
  upgrade. The file is now `100755` in git.

### Changed

- **PR-based release workflow** — the `main` branch is now protected by a
  ruleset that requires a pull request before merging, so direct
  `git push origin main` is rejected. `scripts/release.ps1` and
  `scripts/release.sh` now push a `release/<version>` branch, open a PR to
  `main`, wait for CI checks to pass, merge the PR, then tag `main` and push
  the tag. Both require the GitHub CLI (`gh`) to be installed and
  authenticated. `docs/RELEASING.md` updated with the new manual steps.

## [1.1.9-beta.9]

### Added

- **Home Assistant MQTT Discovery** — when `mqtt.discovery_enabled` (default `true`),
  the MQTT client publishes retained HA discovery configs so Home Assistant
  auto-discovers the frame as a `Metixel Photo Frame` device with buttons
  (next / prev / pause-resume), a screen-power switch,
  and sensors (current media, playback state, uptime, CPU temperature, memory,
  swap). Configs publish on connect and re-publish every 30 minutes.
- **Immediate screen-power state publish** — toggling the screen-power switch
  (via `metixel/screen/set` or `metixel/cmd` with `power_on`/`power_off`) now
  publishes the new state to `metixel/screen` immediately, so Home Assistant
  registers the toggle without waiting for the next periodic (30s) state publish.
- **Diagnostic HA sensors** — all discovery sensors are registered as HA
  `entity_category: diagnostic`, and the `current_media` sensor (the raw file
  name) is `enabled_by_default: false` so it stays hidden unless enabled in HA.
  Adds a `disk_used` diagnostic sensor (root filesystem used, %), the
  `uptime` sensor now reports a human-readable value (e.g. `2d 3h 45m`)
  instead of raw seconds, and `memory_used` / `swap_used` report percentages
  instead of GB.
- **Web media upload** — the Media Library page now has an **Upload Media**
  button (opens the phone gallery on iOS/Android) and drag-and-drop on
  desktop. `POST /api/media/upload` streams files into `media/my_media/`,
  converts HEIC/HEIF (iPhone) photos to JPEG, auto-renames on name collision,
  sanitises filenames, and refuses uploads that would leave less than 5% of
  the disk free. New dependency: `pillow-heif`.
- **MQTT status indicator + restart** — the Advanced → MQTT card shows a live
  broker status pill (`Connected` / `Auth error` / `Connecting` / `Not
  responding` / `Disabled`, from the new `GET /api/system/mqtt-status`) and a
  **Restart Services** button next to Save so MQTT settings apply in one click.
- **MQTT media & screen state** — the client now publishes `metixel/current_media`
  (JSON with title/media_type/paused/state), `metixel/state` (playing/paused/off),
  and `metixel/screen` (ON/OFF), and subscribes to `metixel/screen/set` for
  screen-power control from the new HA switch.
- **`mqtt.discovery_prefix`** config key (default `"homeassistant"`) to override
  the HA discovery base topic.
- **Multi-frame support** — new `mqtt.device_id` config (default: hostname)
  scopes the HA device identifier, every entity `unique_id`, and the discovery
  object ID (`metixel_<device_id>_<entity>`), so multiple frames on one broker
  appear as separate HA devices with no entity collisions.
- **HDMI output auto-detection** — the display backend now queries
  `wlr-randr --json` to find the output with a real monitor (non-null
  EDID-derived make/model, native preferred mode, highest resolution)
  instead of hardcoding `HDMI-A-1`. The display-power toggle targets the
  correct port, and the Web UI's Display Settings card shows which port the
  frame is connected to (e.g. `Detected: 1920 × 1200 · connected via HDMI-A-2`).
- **Phantom HDMI output cleanup** — on a Pi with two HDMI ports, an empty port
  is still reported as an enabled output with a low-res fallback mode, widening
  the logical screen (e.g. 1920 + 1024 → 2944px) and distorting the slideshow
  aspect ratio. The backend now disables no-EDID outputs at startup
  (`Pi3dBackend._disable_empty_outputs`), and the new `scripts/cage_launch.sh`
  wrapper (used by `metixel-cage.service`) disables them *before* the frontend
  connects to XWayland so pi3d detects the real monitor's native resolution.
  Override with the `METIXEL_WLR_OUTPUT` env var to control a specific output.

## [1.1.8-beta.8]

### Added

- **GitHub Actions CI** — `.github/workflows/ci.yml` runs `ruff check`,
  `ruff format --check`, `mypy`, and `pytest` on Python 3.11 and 3.13 for
  every pull request and push to `main`/`dev`.
- **Dependabot** — `.github/dependabot.yml` opens weekly dependency-update PRs
  for `pip` and the `testing/web-tests/` npm packages.
- **CI status badge** — README now shows the workflow status (and license).
- **Widget base class** — `frontend/widgets/base.py` adds the documented
  `Widget` ABC (was missing, which left `clock.py` unimportable).

### Changed

- **Python 3.11 minimum** — `requires-python` raised to `>=3.11`; ruff and
  mypy targets bumped to 3.11; classifiers updated to 3.11–3.13.
- **Mypy now clean** — all pre-existing type errors fixed across the
  codebase (0 errors in 81 files, previously ~100).
- **Windows/local-dev fixes** — IPC client `AF_UNIX` guard, platform-aware
  watch-path and cache resolution, `nice`/`cpulimit` skipped on non-posix,
  cross-platform `shutil.disk_usage`, and Unix-only signal guards.
- **Video playback capability** — `DisplayBackend.supports_video` lets software
  renderers (TkBackend) opt out; the frontend filters videos out of the
  playlist with a single log instead of erroring every cycle.

## [1.1.6-beta.6]

### Added

- **Playwright web UI test suite** — `testing/web-tests/` runs headless Chromium from a
  workstation against a live frame's dashboard (nginx port 80 → Flask) to
  verify the routes, save buttons, controls, and fields; wired in as VS Code
  tasks. Destructive actions are opt-in (`npm run test:destructive`).
- **`CONTRIBUTING.md`** — contribution guide covering dev setup, the testing
  workflow (Python unit tests + Playwright web UI tests), code style, and the
  change-submission checklist; linked from the README.
- **GitHub issue templates** — `.github/ISSUE_TEMPLATE/` adds structured bug
  report and feature request forms (Pi model, install method, OS, affected
  area, repro steps, logs) plus an issues-page config linking to the
  contributing guide.

## [1.1.5-beta.5]

### Changed

- **Web dashboard JS modularised** — the 2,961-line `dashboard.js` monolith split into native ES6 modules (`main.js` entry + `core.js` + one module per page); no bundler/build step.
- **Frontend presentation decomposition** — `presentation/engine.py` and `presentation/video_player.py` split into facades + mixins (`base`, `queue`, `scheduler`, `rendering`, `preload`, `video_state`); VLC and ffmpeg players extracted (`vlc_player.py`, `ffmpeg_player.py`).
- **Backend processing decomposition** — `processing/video.py` reduced to a facade; probe logic, ffmpeg command building, and frame extraction moved to `probe.py`, `ffmpeg_cmds.py`, `frames.py`.
- **Web routes decomposition** — the catch-all `routes/config.py` split into sub-resource modules (`system`, `time`, `input`, `control`, `health`, `browse`) registered on the same `/api/config` prefix (URL contract unchanged).
- **Shared system/GPU stats dedup** — new `shared/system_stats.py` consolidates 7 `/proc/meminfo` parsers, the duplicated `_log_resources()` loggers, and the 4 GPU-log formatting sites.
- **Shared platform detection dedup** — new `shared/platform.py` consolidates Pi-model detection and `vcgencmd get_mem` calls across the probe helpers, display backends, and the system-info endpoint.
- **Web API URLs restructured (breaking)** — config sub-resource routes moved from the `/api/config/*` umbrella to self-describing prefixes: `/api/system/*` (restart/reboot/shutdown/quiet-boot/info), `/api/time/*`, `/api/input/keyboard/*`, `/api/control`, `/api/health/*`, `/api/browse`. The old `/api/config/...` paths for these now return 404; the dashboard JS, tests, and `docs/API.md` were updated to match.

### Added

- **Unit tests** for the new processing seams (`testing/unit_tests/backend/test_video_processing.py`), the shared system-stats module (`testing/unit_tests/shared/test_system_stats.py`), and the shared platform module (`testing/unit_tests/shared/test_platform.py`).

## [1.1.4-beta.4]

### Changed

- Source folder clean up

## [1.1.3-beta.3]

### Added

- **Parametrized config default tests** — all 79 keys in ``DEFAULT_CONFIG`` now
  verified via a single parametrized test (``test_all_config_defaults``).
- **``Config.timeout()`` tests** — known-key lookup, missing-key fallback,
  zero/negative/string-value guards, float truncation, section-fill behaviour,
  and resilience when the ``timeouts`` section is absent.
- **``resolve_watch_paths()`` tests** — object format (enabled/disabled),
  relative path resolution, legacy flat-list format, mixed formats, and
  default watch-paths sanity check.
- **``MediaItem`` model tests** — ``aspect_ratio`` (including ÷0 safety),
  ``is_ready_to_play`` for all 5 transcode states × frame presence
  combinations, and all dataclass field defaults.  ``Album`` defaults
  also covered.
- **IPC tests** — ``ControlMessage`` JSON roundtrip for all 8 command types;
  ``IPCServer`` lifecycle (start/stop/poll/no-op on Windows, Unix domain
  socket create-and-cleanup).
- **``StateManager`` tests** — initialisation, atomic config persistence,
  ``config.updated`` flag file, playlist add/dedup/remove/get, deep-copy
  safety, and nested-directory creation.
- **Web API config route tests** — full ``GET /api/config``, all 13 section
  endpoints verify 200 status and correct defaults, unknown section returns
  404, and ``/api/config/video/profiles`` structure.
- **Test suite:** 73 → 256 tests (+183, +251 %).

### Changed

- **``requirements-phase1.txt`` → ``requirements-pip.txt``** — renamed to be
  generic (not Phase‑1‑specific).  References updated in ``CLAUDE.md``,
  ``scripts/build_phase1.sh``, and ``scripts/setup_trixie_metixel.sh``.
- **Web UI mobile layout** — small inline buttons (browse, Fetch Albums, Set
  timezone, watch‑path add/remove) no longer stretch to 100 % width on narrow
  screens.  Fixed via ``.btn--sm`` / ``.btn-browse`` / ``.watch-path-row button``
  exceptions in the mobile media query.
- **Sync status display** — success state changed from green ``✅ Success`` to
  plain white ``Success``.  Cancelled and error states also stripped of emoji
  icons for a cleaner look.
- **Footer** — ``--`` placeholder removed; uptime dash only appears after JS
  populates the value.

### Fixed

- **Media Library folder filter always empty** — dropdown values stored the
  full config path (``media/sample_media/``) but the API returns
  ``item.folder`` as just the directory name (``sample_media``).  Filter
  used ``indexOf`` which never matched.  Fixed by populating the dropdown
  with folder names as values and filtering by direct ``===`` equality.
- **Flaky ``test_next_item_does_not_crash_with_video_in_queue``** —
  ``random.shuffle`` in ``set_queue()`` could reorder the queue so the
  video landed at index 1, triggering ``_video_launch()`` which called
  ``_advance()`` again when frame files didn't exist.  Test now disables
  shuffle for deterministic order.
- **Immich Sync page** — first card heading changed from ``Updates`` to
  ``Time`` (duplicate heading with the OTA Updates card).

## [1.1.0]

### Added

- **GPU memory introspection** — ``DisplayBackend.gpu_memory_info()`` and
  ``flush_gpu()`` methods.  ``Pi3dBackend`` reads ``vcgencmd get_mem`` and
  DRM ``bo_stats`` debugfs for V3D buffer object counts and heap usage.
  Periodic GPU memory logged every 30 s alongside CPU/memory stats.
  GPU state logged on texture allocation failure for diagnostics.
- **Guaranteed no‑black‑screen video architecture** — the last‑frame texture
  is fully loaded, uploaded to the GPU, and verified BEFORE VLC is launched.
  See `ARCHITECTURE.md` → "Video Playback Architecture" for the 8‑step
  state machine diagram.
- **VLC RC TCP playback detection** — VLC is launched with ``--extraintf rc
  --rc‑host localhost:<port>`` (LUA CLI).  ``is_playing`` now queries VLC's
  TCP interface for a real "is rendering" signal instead of guessing with
  timers.  Supports Pi 2's slow VLC startup without premature swap.
- **Centralised timeout configuration** — new ``timeouts`` section in
  ``config.json`` with ``Config.timeout(key, fallback)`` helper.  All
  critical timeouts (ffprobe, frame extraction, thumbnail generation,
  transcode, VLC start) now editable in one place.

### Changed

- **GPU memory raised to 128 MB for Pi 2/3** — setup script now detects Pi
  model and sets ``gpu_mem=128`` for Pi ≤3 (static GPU partition needs room
  for framebuffer ~8 MB + pi3d textures ~4 MB each).  Pi ≥4 stay at
  ``gpu_mem=16`` (CMA dynamic allocation).
- **Timeout increases across the board** for CPU‑starved Pi 2/3 hardware:
  ffprobe metadata probe 30→120 s, cached‑video validation 15→60 s,
  thumbnail extraction 120→300 s, first‑frame extract 60→180 s, HW codec
  detection 10→30 s, VLC start 5→30 s.
- **Last‑frame swap timer** now starts from VLC's confirmed playback time
  (via RC interface), not subprocess launch.  Eliminates the swap‑before‑
  VLC‑appears race on slow hardware.

### Fixed

- **Black last‑frame screen (root cause)** — pi3d ``Texture(file_path)`` does
  NOT eagerly create the GL texture (``opengl_loaded=False``).  You must
  call ``tex.load_opengl()`` followed by ``glFinish()`` (ctypes → libGLESv2)
  to drain the VideoCore IV DMA pipeline before pi3d's ``free_after_load``
  releases the CPU buffer.  Without the flush, DMA reads freed memory →
  black pixels.
- **``_load_texture_for_slot`` unload‑before‑load** — the old texture was
  destroyed before the new one was confirmed loaded.  If the new load
  failed (GPU memory full), the slot went permanently black.  Now loads
  first, only unloads old on success.
- **Cache hash mismatch** — ``_cleanup_cached_video`` used a path‑based
  hash to find frame files, but ``_extract_video_frames`` named them with
  a content‑based hash.  Frame files were never cleaned up on re‑transcode.
  Both now use the content hash (``file_hash``).
- **Orphaned frame files never deleted** — folder watcher's
  ``_cleanup_cached_for_deleted`` was missing the ``.jpg`` extension when
  looking for ``{hash}.1.frame`` files (should be ``{hash}.1.frame.jpg``).
- **Thumbnails deleted on cache invalidation** — folder watcher cleanup
  was deleting thumbnails alongside cached videos.  Thumbnails now survive
  cleanup; they're only ~50 KB and regenerating them on every re‑transcode
  wastes CPU.
- **``_validate_cached_video`` crash** — still decorated ``@staticmethod``
  after adding ``self._timeout()`` call, causing ``NameError`` on every
  invocation.  All three precached videos silently failed validation and
  never reached the playlist.
- **``free_after_load`` kwarg conflict** — ``load_texture()`` hardcoded
  ``free_after_load=True`` while the engine passed ``free_after_load=False``
  via ``**kwargs``, causing ``TypeError: multiple values``.  ``load_texture``
  now pops the kwarg to let callers override the default.
- **``gpu_mem=16`` on Pi 3** — the setup script was applying 16 MB GPU
  memory to Pi 3 (which uses a static partition), leaving only 8 MB for
  textures after the framebuffer.  Videos rendered as black because the
  GPU couldn't allocate texture memory.
- **Keyboard defaults** — KEY_UP / KEY_DOWN removed (redundant), KEY_RIGHT
  corrected from ``prev`` → ``next``, KEY_SPACE and KEY_POWER removed.
  Defaults now: KEY_LEFT → prev, KEY_RIGHT → next, KEY_ENTER → toggle.

### Changed (2026-08-10)

- **``gpu_mem=128`` for all Pi models** — setup script simplified: Pi 4/5
  ignore ``gpu_mem`` via CMA dynamic allocation, so a single value avoids
  model‑detection complexity and keeps the base image portable across all
  Pi generations.
- **``requirements-system.txt`` now complete** — lists all 24 apt packages
  from the setup script (grouped by purpose) so the OTA updater can
  install any missing system dependencies after an update.

### Added

- **Per‑profile CRF field** — ``crf`` is now a first‑class profile setting
  (Pi 2/3: ``28`` for software decode, Pi 4/5: ``23`` for hardware decode).
  Exposed in the API, Web UI profile fields (locked for built‑in profiles,
  editable in Custom mode), and config as ``transcode_crf``.
- **Diagnostic logging** in ``needs_optimisation()`` — every check that
  triggers a transcode now logs exactly which limit was exceeded (codec,
  width, height, fps, bitrate, color depth, HDR, H.264 level) at INFO
  level for easy troubleshooting.
- **Workstation precache script** — ``scripts/precache_videos.py``
  transcodes videos on a fast desktop using the exact same profile,
  hash, and encoding logic as the Pi, then pushes results via SSH.
  Supports ``--host`` to pull media, ``--push`` to deploy.
- **``_VIDEO_WAITING`` state** in the video state machine — the 50 %
  last‑frame swap timer now starts after VLC confirms it has begun
  rendering (``MediaPlayerPlaying`` event), not at launch.  Prevents
  black frames when VLC startup is delayed by CPU contention.

### Changed

- **CRF replaces bitrate‑targeted encoding** — Pi 2/3 profiles now use
  ``-crf 28`` (was ``-b:v 8M`` ABR).  CRF distributes bits intelligently
  across simple and complex scenes, producing more decode‑friendly output
  than constant‑bitrate ABR.
- **Pi 2/3 max bitrate** lowered from ``8 → 7`` Mbps for more headroom
  below the ~8 Mbps ARM software decode ceiling.
- **FPS always explicit** — ``-r`` is now always set to
  ``min(source_fps, max_fps)``, preventing ffmpeg from silently
  upscaling 23.98 fps → 29.97 fps.
- **B‑frames restored** — removed ``-bf 0`` from transcode command.
  B‑frames break the P‑frame dependency chain and are actually easier
  to decode in software than a chain of pure P‑frames.
- **Max bitrate capped to source quality** — ``-maxrate`` now uses
  ``min(source_bitrate, profile_max)`` so a 5.5 Mbps source never
  gets upscaled to the 7 Mbps profile cap.
- **Frame extraction downscaled** — thumbnails, first frames, and last
  frames are now downscaled to the display resolution (same as image
  optimisation) instead of being extracted at the source's native 4K
  resolution, saving ~20 MB GPU memory per texture on low‑RAM Pis.
- **Frame file extension** — ``.1.frame`` / ``.2.frame`` → ``.1.frame.jpg`` /
  ``.2.frame.jpg`` for consistency with JPEG content.
- **Last‑frame swap** at 50 % of video duration (was 20 %, then 80 %)
  — balances VLC startup time with completing before VLC exits.
- **Web UI quality slider removed** — replaced by the per‑profile CRF
  numeric field in the profile settings section.

### Fixed

- **H.264 level comparison** — ffprobe returns level as integer (``40``
  for Level 4.0) but the profile stored it as string ``"4.0"``, causing
  ``float(40) > float("4.0")`` to always be true.  Probe now normalises
  to float (``40 → 4.0``).
- **Folder watcher silently dropping videos** — ``ffprobe`` timeout was
  ``10`` s, too short for a CPU‑starved Pi 2; raised to ``120`` s.
  Failures now log at WARNING level instead of DEBUG.
- **Thumbnail cache deleted on re‑transcode** — ``_cleanup_cached_video``
  was deleting thumbnails alongside corrupt cached videos; thumbnails
  now survive cache invalidation.
- **Frame extraction throttling reverted** — single‑frame extraction
  (thumbnails, first/last frames) now uses ``nice`` only (no
  ``cpulimit``) to avoid 120 s timeouts on slow hardware.
- **Last‑frame texture load race** — the old GPU texture is now kept
  until the new one is confirmed loaded, preventing a black screen if
  the upload fails.
- **ffmpeg 8.x compatibility** — ``-vframes`` ordering (after ``-i``),
  ``-update 1`` as muxer option (after ``-f image2``), ``-f mjpeg``
  for single‑frame output.
- **Media route filter** — ``.frame.jpg`` extension recognised for
  exclusion from media listings.

## [1.0.11-beta.4]

### Changed

- **Software video decode strategy** — Pi 2/3 now use CPU software decode
  (libVLC) instead of GPU hardware decode.  ``gpu_mem`` returned to
  ``16`` MB (1.0.10-beta.3 briefly raised it to ``128``) so more RAM is
  available to the ARM cores.  Pi 4/5 are unaffected — they continue to
  use hardware decode via ``rpi-hevc-dec`` / ``drm_avcodec``.
- **Pi 3 transcode bitrate** — ``max_bitrate`` lowered from ``20`` →
  ``8`` Mbps, matching the ~8 Mbps software decode ceiling of the
  Cortex‑A53 cores (measured: 5.6 & 7.7 Mbps play smoothly, ≥10.9 Mbps
  drops frames).
- **Bitrate‑targeted encoding for Pi 2/3** — profiles with
  ``bitrate_target: true`` now use ``-b:v {max_bitrate}M`` (target
  average bitrate) instead of ``-crf``.  CRF with ``-maxrate`` only caps
  peaks — the average can still overshoot by 30–50 %, exceeding the
  software decode ceiling.  ``-b:v`` produces predictable output at the
  target rate.
- **Setup script** — ``gpu_mem=16`` for all Pi models, enforced on both
  fresh installs and existing configs regardless of prior value.

### Fixed

- **Pi 3 choppy video at 10–22 Mbps** — CRF‑encoded files for
  ``14947567`` (10.9 Mbps) and ``17815074`` (21.5 Mbps) regularly
  exceeded the ARM software decode ceiling (~8 Mbps), causing frame
  drops.  Bitrate‑targeted encoding reliably produces ≤8 Mbps output.
- **Inconsistent ``gpu_mem`` on upgraded installs** — the 1.0.10-beta.3
  setup script would upgrade ``gpu_mem`` to ``128`` on existing installs;
  now reverted to ``16``.

## [1.0.10-beta.3]

### Fixed

- **Pi 3 hardware video decode broken by low GPU memory** — the setup
  script was setting ``gpu_mem=16`` MB which prevented VideoCore IV from
  loading the H.264 codec firmware, forcing VLC into 100 % CPU software
  decode even with correctly‑transcoded Level 4.0 files.  Raised to
  ``gpu_mem=128`` MB for Pi 2/3 (Pi 4/5 use kernel‑managed CMA and don't
  need this).
- **Infinite re‑transcode loop on Pi 5** — CRF encoding produced files
  ~3 Mbps above the profile bitrate limit, triggering a re‑transcode on
  every reboot that produced the same overshoot.  ``needs_optimisation()``
  now allows 10 % tolerance on bitrate checks.
- **Frame‑extraction ffmpeg processes not throttled** — first‑frame,
  last‑frame, and thumbnail extraction ran under ``nice`` only, ignoring
  the CPU throttle setting.  Now uses ``_wrap_with_throttle()`` so they
  also get ``cpulimit`` when CPU throttling is enabled.
- **Missing ``gpu_mem`` on Pi 4/5 Trixie images** — some images ship
  without any ``gpu_mem`` line in ``config.txt``; the setup script now
  adds ``gpu_mem=128`` when the setting is absent.

### Changed

- **Setup script GPU memory** — ``gpu_mem=128`` (was ``16``) for new
  installs; existing installs are auto‑upgraded from ``<128`` or have
  the setting added if missing entirely

## [1.0.9-beta.2]

### Added

- **USB keyboard / wireless remote input handler** — evdev-based listener
  with learn mode for custom key mapping; supports ``next``, ``prev``,
  ``pause``, ``resume``, ``toggle_pause``, ``screen_on``, and
  ``screen_off`` commands; mappings persisted in ``config.json`` under
  ``input.keyboard_map``
- **Keyboard/Remote Control card** in Web UI Advanced page — per‑command
  learn and clear buttons with live key‑code display; learn mode polls
  for the next keypress and persists the mapping automatically
- **``toggle_pause`` IPC command** — single‑key pause/resume toggle for
  keyboard remotes and the Web UI control endpoint; frontend shows a
  brief "Paused" / "Resumed" feedback popup on the frame display
- **``_show_feedback()`` helper** in the frontend renderer — on‑screen
  popup messages for pause, resume, and toggle_pause actions using the
  existing message layer
- **OTA system package support** — new ``requirements-system.txt`` lists
  required system packages (``python3-evdev``); ``UpdateManager``
  installs any missing packages before the pip step during OTA updates
- **``input`` config section** — ``keyboard_enabled`` toggle and
  ``keyboard_map`` dictionary for storing learned key bindings

### Changed

- **Web UI polling** — ``dashboard.js`` switched from ``setInterval`` to
  ``setTimeout`` chains for dashboard refresh, sync status, log viewer,
  and processing progress; prevents request‑queue buildup when the
  browser tab is backgrounded on mobile
- **``screen_on`` / ``screen_off`` renamed** — display power commands
  renamed from legacy names across all input handlers (CEC, IR,
  keyboard, MQTT), IPC protocol, frontend renderer, and the Web UI
  control endpoint for consistent naming
- **Pi 3 H.264 Level lowered** — ``h264_level`` reduced from ``4.2`` to
  ``4.0`` in the Pi 3 transcoding profile to stay within VideoCore IV
  hardware decode limits (max Level 4.1)
- **Keyboard handler thread** — started by the backend daemon alongside
  other input handlers; uses ``selectors``‑based blocking I/O instead of
  busy‑polling so CPU usage is near‑zero when no keys are pressed

### Fixed

- **Pi 3 video stuttering / 100 % CPU** — videos transcoded at H.264
  Level 4.2 exceeded VideoCore IV hardware decoder capabilities, causing
  VLC to fall back to software decode on all 4 cores; re‑transcoding at
  Level 4.0 enables hardware decode (~5–10 % CPU)
- **Keyboard learn clear button** — clearing a key mapping via the Web UI
  now properly removes the defaults for that command instead of wiping
  all default key bindings; ``set_key_map()`` merges config overrides
  with defaults, treating an empty list as "clear this command"


## [1.0.8-beta.1]

### Added

- **Transcoding profiles** — four Pi‑model‑specific profiles (Pi 2, Pi 3,
  Pi 4, Pi 5) with optimal codec, resolution, framerate, bitrate, H.264
  profile/level, colour depth, and HDR support limits.  Profile is
  auto‑detected on first run from ``/proc/device-tree/model``.
- **Custom profile mode** — allows overriding every transcode parameter
  individually; all profile fields visible in the Web UI, editable only
  when Custom is selected
- **Keep Audio global setting** — preserves the audio track when enabled
  (stripped by default)
- **Profile‑based cached‑video re‑validation** — switching profiles
  re‑probes existing cached videos and re‑transcodes any that exceed the
  new limits
- **Extended video metadata extraction** — ffprobe now captures framerate,
  bitrate, colour depth, H.264 profile/level, and HDR colour info
- **Profile‑based optimisation gating** — ``needs_optimisation()`` checks
  all profile limits (codec, resolution, fps, bitrate, colour depth, HDR,
  H.264 level) instead of only H.264 + resolution
- **Web UI Video Optimisation card** — profile dropdown with auto‑detect,
  custom parameter fields, keep‑audio checkbox, and global quality/encoder/
  timeout/CPU‑limit controls

### Changed

- **Transcode encodes to profile target codec** — Pi 4/5 target H.265
  (HEVC) for hardware decode; Pi 2/3 target H.264
- **Transcode enforces H.264 level/profile** — adds ``-level``,
  ``-profile:v``, ``-refs 2``, ``-bf 0``, ``-g 30`` for smooth Pi
  playback
- **Transcode framerate cap** — ``-r`` only applied when source FPS
  exceeds the profile limit; never upscales 30 fps → 60 fps
- **Transcode colour depth cap** — output depth is ``min(src, profile)``;
  never upscales 8‑bit → 10‑bit
- **Transcode HDR → SDR downgrade** — forces BT.709 colour space on
  non‑HDR‑capable Pi models
- **Transcode max bitrate enforcement** — ``-maxrate`` + ``-bufsize``
  applied from profile limits
- **libx265 RAM optimisation** — uses ``ultrafast`` preset on ≤3 GB
  devices (Pi 4/5 with 2 GB) to avoid OOM; ``superfast`` on >3 GB
- **CPU throttle default** — reduced from 200 % to 100 % (1 core)
- **Playlist hot‑reload refreshes metadata** — frontend now updates
  ``width``, ``height``, ``first_frame_path``, ``last_frame_path``, and
  ``cached_path`` for existing items when the backend updates the
  playlist, fixing aspect‑ratio mismatches and black frame glitches after
  re‑transcode

### Fixed

- **Next‑item video playback** — pressing Next to a video now launches VLC
  immediately instead of sitting on the first frame until the slide timer
  expires
- **``config.example.json`` video defaults** — ``playback_enabled``
  corrected to ``true``, ``max_duration_seconds`` to ``0``, CPU throttle
  to ``100``

## [1.0.7]

### Fixed

- **Welcome messages not auto-dismissing** — the message layer timer was
  being reset every frame while a video played, preventing the 2‑minute
  auto-dismiss from ever firing; now tracks accumulated visible time with
  proper pause/resume during video playback
- **Web UI welcome dismiss not clearing on‑screen messages** — dismissing
  the welcome banner in the dashboard now sends ``dismiss_all_messages``
  IPC to the frontend so the frame display popups disappear immediately
- **``config.example.json`` video defaults** — ``playback_enabled``
  corrected from ``false`` to ``true`` and ``max_duration_seconds`` from
  ``120`` to ``0`` (unlimited), matching the Python defaults

### Added

- **User Guide** — new ``docs/USER_GUIDE.md`` covering first‑time setup,
  getting online, adding media, the dashboard, customisation, updates, and
  troubleshooting

## [1.0.5-beta.5]

### Added

- **Pi 2 / Ethernet-only support** — ``is_wifi_hardware_present()`` check
  prevents the controller from attempting AP activation on devices without
  WiFi hardware; the controller stays in ``CLIENT_CONNECTED`` or
  ``CLIENT_DISCONNECTED`` based on Ethernet state and never retries AP
- **Stale AP cleanup on boot** — the controller now kills any leftover
  hostapd instance on initialisation, preventing the captive portal from
  blocking the web dashboard after an unclean shutdown

### Changed

- **AP startup delay eliminated** — removed the daemon's forced
  ``ap_timeout_seconds`` wait on boot; the controller now owns all timing
  (immediate AP when no saved networks, 5‑minute grace period when saved
  WiFi exists)
- **Boot screen message timing** — 10 s delay after slideshow start ensures
  the boot screen fade-out completes before welcome or PIN messages appear
- **Setup script prompts before install** — channel and WiFi country
  questions are now asked before git is installed; answers flow through
  to Phase 1 via environment variables so the user is never re‑prompted
- **Beta channel pins to pre-release tags** — the setup script now checks
  out the latest ``v*-beta.*`` tag on ``main`` for beta channel installs
  instead of tracking the ``dev`` branch, matching the OTA updater's
  behaviour

### Fixed

- **Captive portal blocking dashboard after reboot** — hostapd left running
  from a previous AP session is now stopped at controller init

## [1.0.4-beta.4]

### Added

- **WiFi connection failed popup** — when the captive portal WiFi connection
  fails (wrong password, out of range, etc.), an error message now appears on
  the photo frame display with guidance to check the password or try a
  different network (30 s auto-dismiss)
- **WiFi connection profile fallback** — if the one-shot ``nmcli device wifi
  connect`` fails with a "key-mgmt property is missing" error (common on
  routers with mixed WPA2/WPA3 or certain TP-Link/ASUS models), the code
  now creates an explicit connection profile with WPA2-PSK settings and
  retries automatically
- **Setup script channel prompt** — asks for ``stable`` or ``beta`` channel
  before installing; stable pins to the latest non-prerelease ``v*`` tag,
  beta tracks the ``dev`` branch
- **Setup script WiFi country prompt** — asks for the regulatory domain
  (e.g. ``AU``, ``US``, ``GB``) upfront alongside the channel choice; both
  answers are written to ``config.json`` for the Web UI

### Changed

- **Boot welcome delay eliminated** — the network monitor no longer waits
  ``ap_timeout_seconds`` when a network is already connected at boot; the
  welcome message appears as soon as the slideshow is ready instead of
  60+ seconds later
- **Captive portal error messaging** — the WiFi failure popup on the frame
  display uses a single clean message instead of concatenating the raw
  nmcli error with boilerplate text

### Fixed

- **Setup script CRLF line endings** — ``.gitattributes`` now enforces
  ``eol=lf`` for ``*.sh`` files; the setup script was renormalized so it
  runs correctly when downloaded from GitHub raw on a Pi

## [1.0.3-beta.3]

### Changed

- **Network Controller rewritten** — `NetworkPhase` flag-based state machine
  replaced with `NetworkState` enum (``CLIENT_CONNECTED``,
  ``CLIENT_DISCONNECTED``, ``AP_ACTIVE``, ``AP_EXHAUSTED``); all transitions
  go through a single ``_transition_to()`` method under lock; monitor loop
  drains a pending-actions queue instead of comparing phase snapshots.
  Ethernet connectivity is checked independently from WiFi and is always
  safe (different radio) — nmcli is never queried for WiFi while the AP
  is active, preventing hostapd beacon disruption.
- **WiFi connection deferred to background thread** — the captive portal's
  ``/api/network/connect`` endpoint now returns a response immediately
  (before the AP is torn down) and spawns a background thread for the
  actual AP-stop + scan + nmcli-connect sequence.  The phone receives the
  HTTP response while still associated with the AP.
- **WiFi scan delay after AP stop** — ``connect_to_network()`` now performs a
  ``nmcli device wifi rescan`` and waits 5 s after stopping the AP before
  attempting the connection.  Without a fresh scan wlan0 has no visible
  SSID list and nmcli fails with "No network with SSID 'X' found."
- **Controller connection guard** — new ``begin_connection()`` /
  ``end_connection()`` methods prevent the monitor thread from treating an
  intentionally-stopped AP as "unexpectedly dead" during the scan gap
- **AP_EXHAUSTED sudo reduction** — ``_stop_ap()`` now guarded by
  ``is_ap_mode_active()`` check; no longer runs unnecessary sudo commands
  on every monitor tick when the AP is already down

### Fixed

- **WiFi connection failing after captive portal** — the AP was torn down
  during the HTTP request, severing the client's TCP connection before the
  response arrived; the phone showed a network error instead of success
- **"WiFi Offline" popup flashing during WiFi connection** — the monitor
  tick saw the AP was down during the scan delay and marked it as
  ``AP_EXHAUSTED``, triggering an on-screen warning that was dismissed
  seconds later when the connection succeeded
- **Captive portal error messages removed** — the password field no longer
  displays error text on failure; all feedback is shown on the photo frame
  display where it is always visible even after the phone disconnects from
  the AP

### Removed

- **Legacy PIN state** — ``_pin_state`` module-level dict and all legacy PIN
  functions (``generate_ap_pin``, ``clear_ap_pin``, ``validate_ap_pin``,
  ``is_pin_required``, ``get_active_pin``) removed from
  ``network_manager.py``; PIN management is now exclusively owned by
  ``NetworkController`` with proper thread safety
- **``SCAN_CACHE_TTL``** constant and ``force_live`` parameter — scan cache
  is now served indefinitely while the AP is active; live scan toggle no
  longer exposed to the web API
- **Legacy PIN fallbacks in web routes** — all ``is_pin_required()`` and
  ``validate_ap_pin()`` fallback paths removed; the controller is the sole
  source of truth

## [1.0.2-beta.2]

### Added

- **CPU temperature tile** — sparkline graph on the System Status
  dashboard card using ``vcgencmd measure_temp``; scaled 0–85°C in red
- **``libopenblas0``** added to setup script package list — resolves NumPy
  import failures on Pi 2 (32-bit) where the shared library was missing
- **Hardware documentation** — separated Models table from RAM Requirements
  table in README; added 64‑bit vs 32‑bit image availability per model;
  Pi 4 promoted to Phase 1 (untested); Pi Zero 2 W marked as untested

### Changed

- **Video transcode CPU limit default** — reduced from 300 % to 200 %
- **Pause button** — switched from Unicode characters (⏸/▶) to Material
  Symbols icons (``pause`` / ``play_arrow``) for consistent rendering
- **Progress bar colours** — optimising images and transcoding bars now
  use ``var(--primary)`` (theme red), matching the scanning bar
- **WiFi Country Code** — hint text repositioned below the input field
  using ``form-group--stack`` layout
- **Connected button** — vertically centered in network list rows via
  ``display:inline-flex;align-items:center``
- **Background processing bars** — hidden when their respective feature
  is disabled (image optimisation off → hide optimising bar; video
  transcoding off → hide transcoding bar)
- **README** — hardware section restructured with separate Supported
  Models and RAM Requirements tables; Pi 2 marked active (32-bit manual
  install); Pi 4 marked untested; Pi Zero 2 W marked untested

### Fixed

- **Pipeline reset on sync changes** — enabling/disabling local watch
  folders now triggers a full pipeline reset (``"sync"`` re‑added to the
  config route trigger list)
- **Hardware docs consistency** — ``CLAUDE.md``, ``HARDWARE.md``,
  ``ARCHITECTURE.md``, ``GETTING_STARTED.md``, ``INSTALLATION.md``, and
  ``FEATURES.md`` updated to match README hardware tables (Pi 4 in
  Phase 1, Pi Zero 2 W untested, 32‑bit vs 64‑bit, manual install notes)

## [1.0.1-beta.1]

### Added

- `first_frame_path` and `last_frame_path` fields on `MediaItem` — backend-generated
  video frame caches referenced directly by the presentation engine
- `VideoProcessor._extract_video_frames()` — extracts first frame (t=0) and last
  frame (sseof) during Phase 2 OPTIMISE; cached as `.1.frame` / `.2.frame` JPEGs
- **Image optimisation worker subprocess** (`worker.py`) — PIL operations (load,
  transpose, resize, save) run in an isolated process with `cpulimit -l 50` (hard
  50 % CPU cap) and `nice -n 19` (lowest priority); OS reclaims all memory on exit
- **Adaptive CPU throttling** — sleep between image optimisations scales with
  1‑minute load average (`load1 × 0.2`, capped at 1.0 s); folder watcher also
  yields between thumbnail generations when the optimiser is busy
- **Boot screen progress bar** — red fill bar below the spinner showing
  optimisation progress (1/6 → 6/6); uses `draw_image` with 1×1 pixel textures
  to avoid pi3d colour-space issues
- **Per‑phase progress bars** in the Web UI Background Processing card — separate
  persistent bars for scanning, image optimisation, and video transcoding;
  each retains its last position when the active phase switches
- **Frontend→backend slideshow‑started signal** — `POST /api/slideshow-started`
  defers the network monitor's AP‑fallback countdown until the first slideshow
  items are ready, preventing CPU/I/O contention during initial processing
- `/api/config/processing-status` endpoint — serves per‑phase progress data
- `FEATURES.md` — comprehensive feature list linked from README
- Per‑image processing time and per‑batch memory delta logging (DEBUG level)
- **Raspberry Pi 5 (2GB+) official Phase 1 support** — runs the same Trixie
  image via cage + XWayland; now the recommended platform over Pi 3
- **Immich network connectivity gate** — syncer checks `is_connected()` before
  attempting API calls, avoiding wasted time on doomed requests when offline
- **Network Controller** (`network_controller.py`) — single-owner state machine
  for WiFi/AP management; eliminates race conditions between network monitor
  thread and Flask request threads via ``threading.Lock``
- **WiFi AP grace period** — 5‑minute silent retry of saved WiFi before
  activating the captive portal; handles transient router reboots without
  user intervention
- **WiFi AP exhaustion** — AP auto‑stops after 10 minutes if no user connects;
  never reactivates until next reboot, preventing continuous AP cycling on
  permanent WiFi loss
- **WiFi AP crash detection** — controller detects when hostapd dies
  unexpectedly and transitions to exhausted state rather than lying about
  the AP being active
- **WiFi regulatory domain** — configurable country code in setup script and
  Web UI; persists via ``cfg80211.ieee80211_regdom`` module parameter
- **WiFi power management disabled** — setup script writes NetworkManager
  config (``wifi.powersave = 2``), fixing Pi 3 WiFi unreliability
- **Pipeline reset on config change** — changes to video, image, or display
  settings clear all queues and re‑scan; boot layer reactivates with spinner
  during rebuild instead of showing a black screen
- **Boot layer reactivation** — ``reactivate()`` method re‑shows logo + spinner
  on pipeline reset; reset mode skips 3 s minimum display and progress bar
- **Documentation overhaul** — new ``GETTING_STARTED.md``, ``WIFI_SETUP.md``,
  ``INSTALLATION.md``; README restructured with logo, showcase images, and
  two‑path quick‑start section
- **Contributing link** — README Contributing section links to dev setup guide
  in ``INSTALLATION.md#path-c-development-setup-remote-via-samba``
- **Cumulative progress tracking** — image and video optimisation progress bars
  now show total backlog across all batches instead of resetting every 6 items
- **Folder watcher scanning progress** — incremental scans (new files added to
  watch folders) now report progress to the Web UI bar, not just the initial scan

### Changed

- **Image processing moved to subprocess** — `ImageProcessor.process()` spawns
  `worker.py` for cache misses; cache hits remain in‑process (fast path)
- **Throttle formula 4× more aggressive** — `load1 × 0.05` → `load1 × 0.2`
- **Batch sizes reduced** — optimiser flush 12→6, folder watcher enqueue 24→6;
  items reach the slideshow ~4× faster after startup
- **Boot layer** fades based on `slideshow_ready` signal from renderer (not
  playlist.json on disk) and waits for active GPU texture before signalling
  readiness — eliminates fade‑to‑black and jump‑cut regressions
- `_write_progress` uses per‑phase format — scanning, optimising, and transcoding
  each track their own `total`/`processed` independently
- **Web UI** Background Processing card replaced with three persistent progress
  bars using Material Symbols icons
- `is_ready_to_play` now requires `first_frame_path` and `last_frame_path` for
  video items — videos without cached frames are excluded from the slideshow
- Dev setup script: removed `python3-pip` and `python3-pygame` (dead deps)
- **Pi 5 moved from Phase 2 to Phase 1** — `ARCHITECTURE.md`, `CLAUDE.md`,
  `README.md`, and `HARDWARE.md` updated; Pi 5 (2GB+) now the recommended platform
- **Boot progress bar auto‑hides** when slideshow queue reaches 6 items,
  preventing repeated 100 % cycling on cached restarts
- **Release scripts** (`release.ps1`, `release.sh`): merge strategy changed
  from `--ff-only` to `--no-ff` for cleaner release history
- **Web UI** scanning label updated to "Scanning folders and generating thumbnails"
- **WiFi AP state machine** — daemon's ``_network_monitor_loop`` now delegates
  to ``NetworkController`` with phase‑based transitions (``MONITORING``,
  ``GRACE_PERIOD``, ``AP_ACTIVE``, ``AP_EXHAUSTED``)
- **Video transcode CPU limit default** — increased from 50 % to 300 %
  (3 full cores on Pi 5/3)
- **VLC playback messages** — changed from ``INFO`` to ``DEBUG`` log level
- **Immich test connection** — saves server URL and API key on successful test
  so Fetch Albums works immediately without a separate save step
- **Quiet boot hint** — removed "Requires a reboot to take effect" from Web UI

### Fixed

- **AP fallback falsely activated under CPU load** — `is_connected()` now returns
  `True` on exception (nmcli timeout) instead of `False`
- **Worker JSON corrupted by cpulimit** — cpulimit prints `Process NNNN detected`
  to stdout; parser now takes the first JSON line only
- **Duplicate throttle line** — old `×0.05` formula overwrote new `×0.2` formula
- **Cache‑hit `AttributeError`** — removed `_build_item` call, inlined
  `MediaItem` construction with `_get_cached_dimensions()`
- **Boot screen jump cut** — `slideshow_ready` now requires non‑None active GPU
  texture before signalling, preventing fade timer expiry during sync texture load
- **Slideshow‑started sent on empty queue** — notification only fires when items
  are present; hot‑reload path also signals if initial load was empty
- **Progress bar jumping backward** — uses batch size (6) as total instead of
  shrinking `total_remaining`
- **Progress bar disappearing** — retains last‑known percentage when phase
  switches away from `optimising_images`
- **Boot layer duplicate docstring** — removed dead duplicate of
  `_read_progress_pct` that shadowed the real implementation
- **WiFi captive portal not appearing on first boot** — ``start_ap_mode()``
  return value now checked; ``ap_was_active`` only set on success; wlan0
  readiness polled (up to 30 s) before starting AP; hostapd no longer
  auto‑starts at boot
- **AP fallback retry deadlock** — retry guard now checks ``is_ap_mode_active()``
  as source of truth instead of a stale ``ap_was_active`` boolean
- **PIN validation race** — PIN validated against cleared state (passed any
  input); now owned by ``NetworkController`` with ``threading.Lock``; never
  passes when no PIN is active
- **Transparent PNG rendering** — RGBA/PA images composited onto black
  background before RGB conversion; fixes white artifacts in transparent areas
  for both thumbnails and optimised images
- **Display power button state** — Web UI button now reads actual display state
  from daemon via health endpoint instead of using a local toggle guess
- **Media library CPU spike** — removed on‑the‑fly thumbnail generation from
  ``/api/media/list``; relies on FolderWatcher‑generated thumbnails only
- **Log viewer follow mode** — auto‑follow now jumps to last page when new
  entries arrive; scroll target corrected to ``#log-viewer`` container
- **On‑screen message spacing** — Y‑position now accumulated from actual
  heights of preceding messages instead of ``index × current_height``,
  eliminating gaps and overlaps between differently‑sized popups

### Removed

- All ffmpeg/ffprobe calls from `PresentationEngine` (`engine.py`):
  `_extract_frame_array_cpu`, `_get_or_create_video_frame`,
  `_video_frame_cache_path`, `_video_frame_is_cached`
- `contextlib` import from frontend (no longer needed)
- `_count_playlist_items()`, `_PLAYLIST_PATH`, and `json` import from boot layer
- `_resize_to_screen`, `_extract_exif`, `_build_item` from `ImageProcessor`
- `ImageOps`, `UnidentifiedImageError` imports from `image.py`

## [0.2.2-beta.3] — 2026-08-01

### Added

- Version bump script (`scripts/bump_version.py`) with full semver + pre-release support
- Release documentation (`docs/RELEASING.md`) covering versioning, channels, and workflow

### Fixed

- Channel switch hanging on "Checking for updates…" — added polling loop so the
  UI refreshes when the background check completes instead of showing the spinner
  indefinitely

### Changed

- Setup script (`setup_trixie_metixel.sh`): standalone execution support,
  auto-detects git repository state, improved user feedback during setup
- README revised for clarity and setup script details

## [0.2.0-beta.1] — 2026-08-01

### Added

- **OTA self-update system** via git + GitHub Releases API
  - Three update channels: stable, beta, and dev
  - `UpdateManager` backend: periodic checks, git-based apply, service restart coordination
  - Web UI: channel selector, available version display, check/install buttons (Advanced → Updates)
  - `/api/updates/*` REST endpoints for status, check, apply, and channel switching
  - `update` section in configuration with channel, auto-check, and interval settings
- **WiFi Captive Portal** with PIN protection for headless network setup
  - `NetworkManager` handles AP fallback when no WiFi is configured
  - Captive portal web page served on port 8080 during AP mode
- **System Messages overlay** — popup notification system rendered on the display
  - Configurable default duration, max visible count, and persistent messages
  - Message layer pauses during video playback to avoid distraction
- **Boot screen** — custom splash screen with spinner (replaces pygame dependency)
  - `BootLayer` renders on startup until the first media item is ready
- **System status monitoring** in the Web UI dashboard
  - CPU utilisation, memory usage, disk space, and uptime
  - Scheduled sync status and next-sync countdown
- **NTP time synchronisation** with configurable NTP servers
- **Display sleep schedule** — configurable on/off times for screen power saving
- **Reboot and shutdown buttons** in the Web UI (Advanced → System)
- **CPU throttling for image optimisation** — `cpulimit`/`nice` integration prevents
  background processing from starving the render loop
- **Transcode status tags** visible in the media list view
- **New media pipeline v2** — improved queue management, better parallelism,
  and per-item state tracking through the watch→optimise→queue→sync phases
- Updated sample media set with new royalty-free images

### Changed

- **Web UI redesigned** — cleaner layout, dark theme, responsive cards
- **Removed pygame** from the dependency tree entirely (replaced by `BootLayer`)
- **Removed legacy Pi 3 boot messages** for cleaner startup on Trixie
- Slide transition timer now pauses during video playback
- Image optimisation defaults tuned for Pi Zero 2 W memory constraints
- Config schema: added `image`, `video`, `messages`, `network`, `system`, and `update` sections

### Fixed

- Clean install failures — missing cache/log directories now created automatically
- GitHub repository URL references throughout the codebase and NOTICE file
- System Status values reporting incorrect memory/disk figures
- Boot screen timing race with AP fallback on first boot
- Network connectivity check looping when DNS was unreachable
- Video setting changes not propagating to the active playback queue
- Hot-reload playlist corruption after rapid config changes
- Thumbnail generation failing for certain EXIF orientations
- Race conditions in the media pipeline when watcher and optimiser overlapped
- Parallel transcode processes exhausting CPU and memory on Pi Zero 2 W
- Video processing OOM (out of memory) during large-file optimisation
- GPU texture count warnings from unreleased textures on memory-constrained devices
- Lint errors and crash when no display monitor was attached

## [0.1.1] — 2025-07-30

### Initial Release

- Phase 1 hardware support: Raspberry Pi 2, 3, Zero 2 W
- Display backend abstraction (pi3d under cage + XWayland on Trixie)
- 4-phase media pipeline: watch → optimise → queue → sync
- Web dashboard (Flask + vanilla JS SPA) on port 8080
- Immich integration for photo sync
- Local folder watching with configurable paths
- Slideshow engine with crossfade transitions
- Video playback with ffmpeg transcoding
- MQTT client for Home Assistant
- HDMI-CEC input handling
- Systemd service management
- Network manager with AP fallback (captive portal)
- Image optimisation (resize, matte, EXIF rotation)
- Thumbnail generation by backend processors
