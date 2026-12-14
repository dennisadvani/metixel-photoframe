// SSH helpers for the Metixel dashboard Playwright suite.
//
// The web API is locked when a web password is set, so the only way to
// recover/clear it is out-of-band over SSH (the same path a user would use
// with `python -m metixel --clear-web-password`).  These helpers let the
// test suite guarantee a clean frame before running.
const { execSync } = require("child_process");
const http = require("http");

const HOST = process.env.METIXEL_HOST || "192.168.222.122";
const SSH_USER = process.env.METIXEL_SSH_USER || "pi";
const BASE = process.env.METIXEL_URL || `http://${HOST}`;

function ssh(cmd) {
    return execSync(
        `ssh -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new ${SSH_USER}@${HOST} "${cmd}"`,
        { stdio: "pipe", timeout: 60000, encoding: "utf-8" }
    );
}

// Is the backend answering /api/health with 200 right now?  Single shot with a
// short timeout: during a restart the port is closed, so connect fails
// immediately rather than hanging.
function isHealthy(timeoutMs = 3000) {
    return new Promise((resolve) => {
        const req = http.get(new URL("/api/health", BASE), (res) => {
            res.resume();
            resolve(res.statusCode === 200);
        });
        req.on("error", () => resolve(false));
        req.setTimeout(timeoutMs, () => {
            req.destroy();
            resolve(false);
        });
    });
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// Is the frame's backend answering on its DIRECT :8080 origin (checked from
// the frame itself, over SSH)?  Unlike BASE (port 80), this origin is immune
// to nginx / the 80→8080 iptables redirect / a leftover HTTPS setup, so it
// can be used to probe the backend even while port 80 is in a bad state.
function isDirectHealthy() {
    try {
        ssh("curl -fsS --max-time 3 http://127.0.0.1:8080/api/health >/dev/null");
        return true;
    } catch {
        return false;
    }
}

// Poll the direct :8080 origin until the backend is healthy or the timeout
// elapses.  Used instead of waitForHealth() right after a backend restart,
// when port 80 may still be mid-HTTPS-redirect.
async function waitForDirectHealth(timeoutMs = 60000) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
        if (isDirectHealthy()) return true;
        await sleep(2000);
    }
    return false;
}

// The frame's /api/health payload, read from the direct :8080 origin (see
// isDirectHealthy for why port 80 cannot be trusted for this).  Returns null
// when the backend is not answering.
//
// Reading the payload rather than just "is it up?" matters for settling: a
// config save can schedule a restart ~2s AFTER its own response has flushed, so
// a plain health probe answers "yes" about a server that is about to die.  The
// backend reports that schedule as `restart_pending` (see
// metixel.shared.subprocess.pending_service_restart); older backends omit the
// field, and callers must treat that as "nothing pending".
function getFrameHealth() {
    try {
        return JSON.parse(ssh("curl -fsS --max-time 5 http://127.0.0.1:8080/api/health"));
    } catch {
        return null;
    }
}

// Poll until no Google Photos cycle is in flight.
//
// A cycle in flight guarantees the media pipeline cannot stay idle: every download is queued
// for the optimiser the moment the watcher sees it.  The functional suites restart the backend
// and the syncer syncs on startup, so a web suite that starts mid-cycle spends its whole
// timeout chasing a pipeline that is being fed from behind.
async function waitForSyncIdle(timeoutMs = 180000) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
        let syncing = false;
        try {
            const d = JSON.parse(
                ssh("curl -fsS --max-time 5 http://127.0.0.1:8080/api/google-photos/status")
            );
            syncing = Boolean(d.syncing);
        } catch {
            syncing = false;
        }
        if (!syncing) return true;
        await sleep(5000);
    }
    return false;
}

// Poll the frame until its media pipeline is genuinely idle — nothing queued and no file
// open — rather than until the progress bar last said "complete".
//
// global-setup restarts the backend (clearing the web password needs a restart), and a
// restarted syncer/scanner re-reads the library, so the suite would otherwise start against
// a frame that is still re-optimising.  That is what made the media block's fixtures appear
// late: tiles without thumbnails, a smaller-than-seeded list, a "Load more" that was never
// rendered.  The answer has to hold twice, because the folder watcher polls every 30s and a
// single idle reading can sit right before a scan queues more media.
//
// Returns false on timeout.  A busy frame is worth reporting, not a reason to refuse to run
// the whole suite.
async function waitForPipelineIdle(timeoutMs = 420000) {
    const deadline = Date.now() + timeoutMs;
    let steady = 0;
    while (Date.now() < deadline) {
        let d = null;
        try {
            d = JSON.parse(
                ssh("curl -fsS --max-time 5 http://127.0.0.1:8080/api/health/processing-status")
            );
        } catch {
            steady = 0;
            await sleep(5000);
            continue;
        }
        const barIdle = !d.active || d.active === "complete";
        const live = d.pipeline;
        const idle =
            live === undefined || live === null
                ? barIdle
                : barIdle &&
                  !live.busy &&
                  (live.pending ?? 0) === 0 &&
                  (!live.processing || live.processing.length === 0);
        if (idle) {
            steady += 1;
            if (steady >= 2) return true;
        } else {
            steady = 0;
        }
        await sleep(5000);
    }
    return false;
}

// The frame's SSL status straight from the backend on :8080 (port 80 may be
// 308-redirecting to a self-signed HTTPS while the state is being
// normalised, which would make an HTTP check lie).  Throws when the backend
// is not answering or the endpoint demands auth.
function getFrameSslStatus() {
    const out = ssh("curl -fsS --max-time 5 http://127.0.0.1:8080/api/ssl/status");
    return JSON.parse(out);
}

// Leave the frame serving plain HTTP.  Plain HTTP means BOTH halves: the config
// says https_enabled=false AND nginx is not running.  Checking only the first
// half is how a Dec-2026 rig run aborted its whole suite on a fresh image: nginx
// had been started underneath the app (Debian's nginx.postinst starts the
// service whenever nothing listens on :80), so the frame served nginx's stock
// placeholder on port 80 while its config still said plain HTTP.
//
// POST /api/ssl/disable is used for both halves — it is not merely a config
// write, it schedules the same host-state convergence scripts/reconcile.sh runs
// (stop + disable nginx, drop the stock default site, restore the 80→8080
// redirect), so re-sending it with HTTPS already off is the supported way to
// re-converge a host state that drifted.  Every page in the suite navigates over
// plain http://BASE, so an enabled HTTPS makes port 80 308-redirect to a
// self-signed cert and fails the whole run with ERR_CERT_AUTHORITY_INVALID.
// Returns the final status object; the caller decides whether it is clean enough.
async function ensureHttpsDisabled(waitMs = 90000) {
    let status = getFrameSslStatus();
    if (!status.https_enabled && !(status.nginx && status.nginx.active)) return status;
    if (status.https_enabled) {
        console.log("[ssh-utils] HTTPS is enabled on the frame — disabling to restore plain HTTP…");
    } else {
        console.log(
            "[ssh-utils] HTTPS is off but nginx is active — re-applying the frame's host state…"
        );
    }
    ssh(
        "curl -fsS --max-time 60 -X POST -H 'Content-Type: application/json' " +
            "-d '{}' http://127.0.0.1:8080/api/ssl/disable"
    );
    const deadline = Date.now() + waitMs;
    while (Date.now() < deadline) {
        await sleep(2000);
        try {
            status = getFrameSslStatus();
            if (!status.https_enabled && !(status.nginx && status.nginx.active)) return status;
        } catch {
            // The backend may be briefly busy applying host state — keep polling.
        }
    }
    return status;
}

// Poll GET /api/health until it returns 200 or the timeout elapses.
function waitForHealth(timeoutMs) {
    return new Promise((resolve) => {
        const deadline = Date.now() + timeoutMs;
        const url = new URL("/api/health", BASE);
        function poll() {
            if (Date.now() > deadline) return resolve(false);
            const req = http.get(url, (res) => {
                res.resume();
                if (res.statusCode === 200) return resolve(true);
                setTimeout(poll, 2000);
            });
            req.on("error", () => setTimeout(poll, 2000));
            req.setTimeout(5000, () => {
                req.destroy();
                setTimeout(poll, 2000);
            });
        }
        poll();
    });
}

// Clear the web password on the frame (via SSH) and restart the backend so
// the in-memory config reloads immediately.  Health is waited for on the
// DIRECT :8080 origin — port 80 may still be mid-HTTPS-redirect at this
// point (see ensureHttpsDisabled), which would make a BASE-based wait spin
// until timeout even though the backend is perfectly up.  Returns true if
// the backend becomes healthy afterwards.
async function clearWebPasswordAndRestart() {
    try {
        // The backend service runs with PYTHONPATH=/opt/metixel/live/src (see
        // metixel-backend.service).  We must match that so we hit the live
        // release's --clear-web-password flag, not a stale editable install.
        // --clear-web-password uses data_dir()/config.json by default.
        ssh("sudo PYTHONPATH=/opt/metixel/live/src python3 -m metixel --clear-web-password");
        console.log("[ssh-utils] Web password cleared.");
    } catch (err) {
        console.warn("[ssh-utils] Could not clear web password (continuing):", err.message);
        return false;
    }
    try {
        ssh("sudo systemctl restart metixel-backend");
        console.log("[ssh-utils] Backend restarted.");
    } catch (err) {
        console.warn("[ssh-utils] Could not restart backend (continuing):", err.message);
    }
    return await waitForDirectHealth(60000);
}

/**
 * Remove every test fixture under *dir* whose name starts with *prefix*.
 *
 * Destructive specs create real files in the frame's media library, so they
 * must clean up even when an assertion fails — `finally` runs this on every
 * path.  It is deliberately a **name-prefixed glob** rather than a list of
 * paths the test remembers: if a run dies between creating a file and
 * recording it, the next `beforeAll` sweep still catches it.
 *
 * Best-effort: a frame that is unreachable or mid-restart would otherwise
 * turn cleanup into a second failure that masks the real one, so errors are
 * reported to the console instead of thrown.
 *
 * @param {string} dir - Absolute directory to sweep.
 * @param {string} prefix - Fixture name prefix (e.g. "webtest-").
 */
function removeTestFiles(dir, prefix) {
    try {
        ssh(`rm -rf ${dir}/${prefix}* 2>/dev/null; true`);
    } catch (err) {
        console.warn(`[ssh-utils] Could not sweep ${prefix}* from ${dir}:`, err.message);
    }
}

module.exports = {
    clearWebPasswordAndRestart,
    waitForHealth,
    waitForDirectHealth,
    waitForPipelineIdle,
    waitForSyncIdle,
    isHealthy,
    isDirectHealthy,
    getFrameSslStatus,
    getFrameHealth,
    ensureHttpsDisabled,
    ssh,
    removeTestFiles,
    HOST,
    SSH_USER,
    BASE,
};