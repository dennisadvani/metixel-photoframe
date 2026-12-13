// Global setup for the Metixel dashboard Playwright suite.
//
// Verifies — and normalises — the frame into the state the suite assumes, so
// a leftover state from a previous interrupted run can never masquerade as
// dozens of product failures (one run 308-redirected everything to a stale
// self-signed HTTPS and failed 47/66 tests with ERR_CERT_AUTHORITY_INVALID):
//
//   1. NO web password set (auth disabled) — cleared out-of-band over SSH and
//      the backend restarted so the in-memory config reloads.
//   2. Backend healthy on its DIRECT :8080 origin (immune to port-80 state).
//   3. HTTPS DISABLED + nginx stopped — the suite navigates over plain
//      http://BASE; an enabled HTTPS makes port 80 redirect to a self-signed
//      cert and every page.goto fails.  Leftover HTTPS is turned off through
//      the backend's own API.
//   4. BASE (port 80 from THIS workstation) answers plain-HTTP 200 — this is
//      the suite's actual premise, and it also catches a missing/broken
//      80→8080 iptables redirect.
//
// If the expected state cannot be reached, setup THROWS and the suite does
// not run: a red global-setup with a precise message is far more actionable
// than a wall of misleading test failures.
const {
    clearWebPasswordAndRestart,
    ensureHttpsDisabled,
    waitForHealth,
    waitForPipelineIdle,
    waitForSyncIdle,
    BASE,
} = require("./ssh-utils");

module.exports = async function globalSetup() {
    console.log("[global-setup] Ensuring the frame is in the expected pre-suite state…");

    // 1 + 2: no web password; backend healthy on :8080.
    const ok = await clearWebPasswordAndRestart();
    if (!ok) {
        throw new Error(
            "[global-setup] The backend did not become healthy on its :8080 origin after " +
                "clearing the web password. The frame is unreachable or broken — fix it " +
                "before running the suite (see the [ssh-utils] warnings above)."
        );
    }

    // 3: plain-HTTP host state (HTTPS off, nginx stopped).
    let status;
    try {
        status = await ensureHttpsDisabled();
    } catch (err) {
        throw new Error(
            "[global-setup] Could not read or normalise the frame's SSL state: " + err.message
        );
    }
    if (status.https_enabled || (status.nginx && status.nginx.active)) {
        throw new Error(
            "[global-setup] HTTPS could not be disabled (https_enabled=" +
                status.https_enabled +
                ", nginx.active=" +
                (status.nginx && status.nginx.active) +
                "). The suite needs plain HTTP on port 80."
        );
    }

    // 4: the workstation's view — BASE must serve plain HTTP (a 3xx redirect
    // to HTTPS means the host state is still wrong despite the config saying
    // otherwise).
    const healthy = await waitForHealth(30000);
    if (!healthy) {
        throw new Error(
            "[global-setup] " +
                BASE +
                " did not serve a plain-HTTP /api/health 200 from this workstation " +
                "within 30s. Check the frame's port-80 state (nginx stopped, 80→8080 " +
                "iptables redirect present — scripts/nginx_apply.sh owns both)."
        );
    }

    // 5: settle the pipeline.  Steps 1-3 restart the backend, and a restarted backend
    // re-scans and re-optimises the library.  Starting the suite against that backlog is how
    // the media block ends up judging a frame that is still building itself: fixtures listed
    // late, tiles without thumbnails, a filtered list smaller than the set a test seeded.
    // 5: settle the frame.  Steps 1-3 restart the backend, and a restarted backend runs its
    // startup sync cycle and re-reads the library.  Starting the suite against that backlog is
    // how the media block ends up judging a frame that is still building itself: fixtures
    // listed late, tiles with no thumbnail, a filtered list smaller than the set a test seeded.
    // A sync cycle in flight guarantees the pipeline cannot stay idle, so it is settled first.
    const synced = await waitForSyncIdle();
    const settled = synced && (await waitForPipelineIdle());
    if (!settled) {
        console.warn(
            "[global-setup] WARNING: the frame was still " +
                (synced ? "working through media" : "downloading a sync cycle") +
                " when the suite started. Media tests wait for idle themselves, but expect " +
                "this run to be slower — and a frame that never settles is a defect worth " +
                "chasing."
        );
    }

    console.log(
        "[global-setup] Frame state OK: no web password, HTTPS off, nginx stopped, " +
            BASE +
            " serving plain HTTP" +
            (settled ? ", pipeline idle." : ".")
    );
};