# Metixel Web UI Tests (Playwright)

End-to-end tests for the **web dashboard**, run from this workstation against a
**live frame** over the LAN. The browser runs locally (headless Chromium) and
talks to the frame's Flask backend — no Pi-side tooling required.

## Quick start

```powershell
# 1. One-time setup
npm install
npx playwright install chromium

# 2. Run the suite against a frame
$env:METIXEL_URL = "http://192.168.222.122"      # or set in the VS Code task (port 80 is an iptables REDIRECT to Flask on 8080)
npx playwright test
```

Or from VS Code (**Terminal → Run Task**):

- **[Local] Install Playwright (Web UI Test)** — one-time dependency install.
- **[Local] Run Web UI Tests (Web UI Test)** — runs the suite against the Pi you
  pick (reuses the `piHost` picker from the other tasks).

## What it covers

| Spec | Verifies |
|---|---|
| `walk.spec.js` | Every top-level route loads with **no console/page/network errors** (the regression net — catches wrong API paths, broken imports, page-module failures). Settles deterministically with `waitForLoadState("networkidle")` instead of a fixed sleep, so slow loads are never cut off and a late 404 can't slip past |
| `dashboard.spec.js` | Live stats populate, current media + playlist shown, prev/next/pause controls fire over IPC |
| `settings.spec.js` | Playback + optimisation routes: slideshow/video/display save buttons; slideshow/video/local-sync fields **save → verified success toast → reload proves persistence → restore** (the restore leg is verified by reloading, so a save that never persisted can't pass) |
| `sync.spec.js` | Immich fields load; Test Connection **awaits the API response** and asserts the verdict rendered into `#immich-test-result` (Sync Now / Fetch Albums are not auto-triggered). Google Photos card: album add/remove with confirm, unsaved-row discard without an API call, global-settings save, progress/cancel flow — all against **stubbed** `/api/google-photos/*` routes, never the live Google API |
| `network.spec.js` | Live network status **cross-checked against `/api/network/status`** — the rendered blurb must agree with the payload in whichever connectivity state the frame is in (ethernet / wifi / not-connected / radio-off), and the API-failure fallback must never render while the API is up; Wi-Fi country field present (no scan / AP toggle) |
| `media.spec.js` | Media library loads; filters; delete (with confirm) and cancel; folder browser create/delete; infinite scroll; upload destination; kebab actions — Show now switches the running slideshow, Rotate updates the file on disk and the tile; full-picture hover preview (dwell-open, click-away close, pin, Escape) |
| `advanced.spec.js` | Split across new routes: **system** page (system info, updates + keyboard sections) and **playback** page (server clock, timezone list, display save+restore) |
| `security.spec.js` | Web-password login gate (set → gate → wrong/correct → clear) + device-password validation (mismatch/empty rejected). Screen-PIN controls are hidden in the VLC-flavoured UI, so they are not web-tested |
| `samba.spec.js` | Device-password & SMB share: precondition gate first (the share must list with the assumed original password — set `METIXEL_DEVICE_PW` if it differs), then set a throwaway password, verify the Samba share is reachable with it, and **always** restore — a restore failure fails the run loudly (with `{ cause }`) instead of leaving the frame locked out |
| `destructive.spec.js` | **Opt-in only** (`npm run test:destructive` or `RUN_DESTRUCTIVE=1`) — restart-services button: accepts the custom confirm modal, arms a `waitForResponse` on the restart POST before confirming, then proves the bounce with a down→up `/api/health` transition (asserting only overlay-hidden would pass instantly if the restart never fired) |

## Auth / SSH requirement

The suite's **global setup** (`global-setup.js`) guarantees the frame starts
with **no web password set** (auth disabled). If a password is already set
(e.g. from a previous interrupted run), it is cleared **out-of-band over SSH**
and the backend is restarted, so the dashboard is reachable without a login.

This requires **passwordless SSH** from this workstation to the frame:

```powershell
$env:METIXEL_HOST = "192.168.222.122"   # SSH host (defaults to the METIXEL_URL host)
$env:METIXEL_SSH_USER = "pi"            # SSH user (default "pi")
```

The `security.spec.js` tests are destructive — they set and clear the web
password and device password — and restore the frame to a clean state
afterwards.  (The screen-PIN controls are not exposed in the VLC-flavoured
UI, so there are no screen-PIN web tests.)

> **Login field vs. repeated 401/403 (fixed 2026-09-05):** at boot the SPA
> fires many `apiGet()` calls while the login gate is up, and each returns
> `401/403`, which re-invokes `showLogin()`. `showLogin()` used to
> unconditionally clear `#login-password`, so the field kept wiping itself
> while you typed. It now only clears the field on the hidden → visible
> transition (first show / after a successful login); repeat calls while the
> overlay is already visible preserve the typed value (they still re-focus).
> The `security.spec.js` login-gate tests remain valid — they `.fill()` the
> field explicitly, independent of this focus/clear behaviour.

## Safety notes

- Tests run **sequentially** (`workers: 1`) because they hit one real frame.
- Save tests **restore the original value** after verifying persistence, so
  the frame's config is left unchanged (a pipeline re-scan may briefly run for
  `sync`/`video`/`display` sections).
- `restart`/`reboot`/`shutdown`/`clear-cache` are **not** in the default suite.
  `destructive.spec.js` covers restart; reboot/shutdown take the Pi down and
  are best done manually.
- **Windows host required for two specs.** `samba.spec.js` shells out to the
  Windows-only `net use` / `cmdkey` commands to mount the SMB share, and the
  `test:destructive` script in `package.json` uses cmd.exe syntax
  (`set RUN_DESTRUCTIVE=1 && …`). `cross-env` is not a dependency, so on
  Linux/macOS run the destructive spec as
  `RUN_DESTRUCTIVE=1 npx playwright test tests/destructive.spec.js` and skip
  `samba.spec.js`.

## Options

- `METIXEL_URL` — the frame's dashboard URL (default `http://192.168.222.122` — by default an iptables `REDIRECT` rule forwards port 80 to Flask on 8080; if the frame has HTTPS enabled, nginx proxies 80/443 to the same backend).
- `METIXEL_HOST` — the frame's SSH host for the auth global setup (defaults to the `METIXEL_URL` host).
- `METIXEL_SSH_USER` — SSH user for the auth global setup (default `pi`).
- `npx playwright test tests/walk.spec.js` — just the regression net.
- `npx playwright test --headed` — watch the browser.
