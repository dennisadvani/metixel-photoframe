// Shared helpers for the Metixel dashboard Playwright suite.
// Targets a LIVE frame — every page/field here is the real SPA served by
// the frame's backend (see playwright.config.js for METIXEL_URL).
const { expect } = require("@playwright/test");
const { waitForHealth, isHealthy, getFrameHealth } = require("../ssh-utils");

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * Wait until the backend is up AND has no restart still scheduled.
 *
 * Saving pipeline-affecting settings restarts the backend ~2 s AFTER the save's
 * own response has flushed (routes/config.py → schedule_sudo).  So a health
 * probe taken immediately after such a save answers "healthy" about the server
 * that is about to be replaced, and the restart lands inside whichever test
 * runs next — the single most confusing failure shape this suite has.
 *
 * The backend now publishes that schedule as `restart_pending`, so settling is a
 * check instead of a guessed sleep.  Older backends omit the field, which is
 * treated as "nothing pending": the requirement then degrades to two consecutive
 * successful probes (a restart in flight breaks the streak).
 */
async function waitForBackendSettled(timeoutMs = 45_000) {
    const deadline = Date.now() + timeoutMs;
    let streak = 0;
    while (Date.now() < deadline) {
        const health = getFrameHealth();
        if (!health) {
            streak = 0;
            await sleep(2000);
            continue;
        }
        if (health.restart_pending) {
            streak = 0;
            await sleep(2000);
            continue;
        }
        streak += 1;
        if (streak >= 2) return true;
        await sleep(500);
    }
    return false;
}

// Navigating can lose a race with the frame's server and fail with a raw
// transport error (`net::ERR_CONNECTION_REFUSED` / `_RESET`) instead of an HTTP
// status.  That is NOT an app fault: the suite's own action tests save
// pipeline-affecting settings, and the backend schedules a restart for those
// (see routes/config.py → `systemctl restart metixel-backend`), so the server is
// briefly down while later tests run.  That is why the failure lands on a
// different test each run — whichever one happens to navigate inside the
// restart window.
//
// So on one of these errors, wait for /api/health before retrying: re-attempting
// instantly cannot win a race against a ~6 s service restart.  A real 404/500 or
// a broken page is not matched here and still fails loudly below.
const _TRANSIENT_NAV_ERROR =
    /net::ERR_(CONNECTION_RESET|CONNECTION_REFUSED|CONNECTION_CLOSED|CONNECTION_ABORTED|EMPTY_RESPONSE|NETWORK_CHANGED|SOCKET_NOT_CONNECTED)/;

// Navigate to a hash-based SPA route and wait until the page section is
// active and the API connection overlay has cleared.
async function goToPage(page, pageName) {
    // Settle BEFORE navigating: the previous test may have saved a setting that
    // restarts the backend a couple of seconds after its own response.  The
    // retry loop below is the backstop for a race that slips through, not the
    // plan — every navigation eating a transport error and retrying is what made
    // failures move between tests run to run.
    await waitForBackendSettled();
    for (let attempt = 0; ; attempt++) {
        try {
            await page.goto("/#" + pageName);
            break;
        } catch (err) {
            const message = String((err && err.message) || err);
            if (attempt >= 2 || !_TRANSIENT_NAV_ERROR.test(message)) throw err;
            await waitForHealth(30_000);
        }
    }
    await expect(page.locator("#page-" + pageName)).toHaveClass(/active/);
    await expect(page.locator("#connection-overlay")).toBeHidden();
}

/**
 * Wait for the backend to bounce and come back.
 *
 * A pipeline-affecting config save schedules `systemctl restart metixel-backend`
 * via schedule_sudo() (see routes/config.py), which DELAYS ~2 s so the HTTP
 * response flushes first.  So at the moment a save resolves the OLD server is
 * still answering — calling waitForHealth() straight away would succeed against
 * the server that is about to die, and the restart would then land in whatever
 * test runs next.  Hence: wait for it to go DOWN, then for it to serve again.
 *
 * Only call this for a save that actually schedules a restart (routes/config.py
 * `needs_rebuild`): a save that does not bounce the service would just spin here
 * until the timeout.  The two failure messages say which case happened.
 */
async function waitForBackendRestart(timeoutMs = 30_000) {
    const deadline = Date.now() + timeoutMs;
    let wentDown = false;
    while (Date.now() < deadline) {
        if (await isHealthy()) {
            if (wentDown) return;
        } else {
            wentDown = true;
        }
        await sleep(250);
    }
    throw new Error(
        wentDown
            ? `Backend went down but was still not serving after ${timeoutMs} ms`
            : `Backend never restarted within ${timeoutMs} ms — did this save actually ` +
              "schedule a restart? (see routes/config.py needs_rebuild)"
    );
}

// Attach listeners that record console/page/network errors for a page.
function collectErrors(page) {
    const errors = [];
    page.on("console", (msg) => {
        if (msg.type() === "error") errors.push("console: " + msg.text());
    });
    page.on("pageerror", (err) => errors.push("pageerror: " + String(err)));
    page.on("requestfailed", (req) => {
        // Record WHY it failed.  A connection-level reason means the frame's
        // backend went away (see _TRANSIENT_REQUEST_FAILURE); a resource the
        // server actually answered badly arrives as an HTTP status instead, via
        // the response handler below.
        const failure = req.failure();
        const reason = (failure && failure.errorText) || "";
        errors.push("requestfailed: " + req.url() + (reason ? " (" + reason + ")" : ""));
    });
    // Browser console messages don't include the URL for failed requests —
    // capture the response too so a 404/500 shows exactly which resource it was.
    page.on("response", (res) => {
        if (res.status() >= 400) errors.push("network: HTTP " + res.status() + " " + res.url());
    });
    return errors;
}

// A current-media thumbnail that was regenerated (or whose cache was cleared)
// can 404 for one poll cycle while the frontend rewrites current_media.json.
// That is a transient, self-healing condition — not a page fault — so drop the
// thumbnail endpoint from the collected errors.  The backend also withholds the
// URL when the file is missing; this is belt-and-braces for the poll race.
const _IGNORED_ERROR = /\/api\/media\/thumbnail\//;

// A connection-level request failure is not a page fault either: the suite's own
// action tests save pipeline-affecting settings and the backend schedules a
// restart for those (routes/config.py → `systemctl restart metixel-backend`), so
// anything in flight while the server goes down legitimately fails with
// ERR_CONNECTION_*.  Deliberately narrow — it matches only the transport reason,
// so a 404/500 or any server-answered failure still fails the test.
const _TRANSIENT_REQUEST_FAILURE =
    /requestfailed: .*\(net::ERR_(CONNECTION_RESET|CONNECTION_REFUSED|CONNECTION_CLOSED|CONNECTION_ABORTED|EMPTY_RESPONSE|NETWORK_CHANGED|SOCKET_NOT_CONNECTED)\)/;

function relevantErrors(errors) {
    return errors.filter(
        (e) => !_IGNORED_ERROR.test(e) && !_TRANSIENT_REQUEST_FAILURE.test(e)
    );
}

function expectNoErrors(errors) {
    const relevant = relevantErrors(errors);
    expect(relevant, "console/page/network errors:\n" + relevant.join("\n")).toEqual([]);
}

// Set a field's value.  fill() requires the element to be visible and enabled;
// a field whose card toggle is off (image-opt / transcode settings) is
// display:none, yet its save handler still reads .value straight from the DOM.
// Setting it via evaluate in that case exercises the same code path, so the
// helper works whether or not the field happens to be shown.
async function setFieldValue(page, field, value) {
    const loc = page.locator(field);
    if (await loc.isVisible()) {
        await loc.fill(value);
    } else {
        await loc.evaluate((el, v) => {
            el.value = v;
        }, value);
    }
}

// Wait for the success toast THIS action produced.  Matching on content (the
// pattern security.spec.js uses for stale toasts) is stale-proof: a leftover
// toast from an earlier test has different text, and a failed save shows a
// "Failed to save …" toast that never matches — so a save that silently did
// nothing fails here instead of passing on a stale toast.
async function expectSaveToast(page, toastText) {
    await expect(page.locator(".toast", { hasText: toastText }).first()).toBeVisible();
}

// The local-sync save button offers to create each missing watch folder through
// a confirm dialog before it posts the config (sync-page.js
// _offerToCreateMissingFolders).  On a freshly-imaged frame those default
// folders do not exist yet, so the dialog appears and would otherwise block the
// save before the success toast ever renders.  Click through it (Yes — the
// watch folders are meant to exist); the success toast may then carry a
// " Created N folder(s)." suffix, which expectSaveToast's content match still
// hits.  No-op when nothing is missing (the dialog never appears).
// NOTE: named differently from the assertSaveRestores option so the destructured
// boolean does not shadow this function.
async function clickThroughFolderDialogs(page) {
    for (let i = 0; i < 15; i++) {
        try {
            await page.locator("#confirm-modal.open").waitFor({ state: "visible", timeout: 2500 });
        } catch {
            return; // no pending folder dialog — the save flow has moved on
        }
        await page.locator("#confirm-ok").click();
        await page.waitForTimeout(150);
    }
}

// Capture a field's value, change it to a sentinel, save, verify the sentinel
// PERSISTED after a reload, then restore the original value and verify THAT
// persisted too — so neither a broken save button nor a failed restore can
// pass silently, and the frame is never left holding test config.
//
// `toastText` is the success toast the save button shows (see expectSaveToast).
//
// Set `restartsBackend` for a field whose save button posts a section/key that
// makes the backend schedule a restart, so each of the two saves is followed by
// a wait for the service to come back.  Without it the scheduled restart lands
// in a LATER test and surfaces there as a random connection error.
//
// Set `acceptFolderDialogs` for a save button that offers to create missing
// watch folders through a confirm dialog first (local sync) — see
// clickThroughFolderDialogs.  Without it the dialog blocks the save and the
// success toast never appears.
async function assertSaveRestores(page, { field, saveBtn, value, toastText, restartsBackend = false, acceptFolderDialogs = false }) {
    const original = await page.locator(field).inputValue();
    // A sentinel equal to the current value would hide a broken save button:
    // the reload would re-read the same old value and the persistence
    // assertion would pass for the wrong reason.  Nudge numeric fields by one
    // so the save is always a REAL change.
    let sentinel = String(value);
    if (sentinel === original) {
        sentinel = String(Number(original) + 1);
        if (sentinel === original) {
            throw new Error(
                `assertSaveRestores: value ${JSON.stringify(value)} equals the field's current ` +
                    `value and cannot be auto-nudged (not numeric) — pass a distinct value`
            );
        }
    }
    // 1. Change → save → the frame must persist the NEW value.
    await setFieldValue(page, field, sentinel);
    await page.locator(saveBtn).click();
    if (acceptFolderDialogs) await clickThroughFolderDialogs(page);
    await expectSaveToast(page, toastText);
    if (restartsBackend) await waitForBackendRestart();
    // Reload → the saved value should have persisted on the frame.  Wait for
    // the network to settle first: the field is re-populated from config by
    // the page loader, and before that it still shows its HTML default — which
    // could coincidentally equal the expected value and pass for the wrong
    // reason.
    await page.reload();
    await page.waitForLoadState("networkidle");
    await expect(page.locator(field)).toHaveValue(sentinel);
    // 2. Restore → save → the ORIGINAL value must persist as well, so a failed
    //    restore can never silently leave the test config on the frame.
    await setFieldValue(page, field, original);
    await page.locator(saveBtn).click();
    if (acceptFolderDialogs) await clickThroughFolderDialogs(page);
    await expectSaveToast(page, toastText);
    if (restartsBackend) await waitForBackendRestart();
    await page.reload();
    await page.waitForLoadState("networkidle");
    await expect(page.locator(field)).toHaveValue(original);
}

module.exports = {
    goToPage,
    collectErrors,
    expectNoErrors,
    relevantErrors,
    assertSaveRestores,
    waitForBackendRestart,
    waitForBackendSettled,
};

