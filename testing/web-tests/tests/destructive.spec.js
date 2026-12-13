// OPT-IN destructive tests.  These restart/reboot/shutdown the LIVE frame.
// Only run them deliberately:
//
//   npx playwright test tests/destructive.spec.js
//
// reboot/shutdown take the Pi fully down and are intentionally NOT
// automated — do those manually.
const { test, expect } = require("@playwright/test");
const { goToPage, waitForBackendRestart } = require("./helpers");

const runDestructive = process.env.RUN_DESTRUCTIVE === "1";

test.describe("destructive (opt-in)", () => {
    test.skip(!runDestructive, "opt-in — set RUN_DESTRUCTIVE=1 to run");
    test("restart services button works", async ({ page }) => {
        await goToPage(page, "system");
        await page.locator("#btn-restart-services").click();

        // The confirm is a CUSTOM modal (#confirm-modal / #confirm-ok), not a
        // native dialog — page.on("dialog") never fires for it (see the
        // samba.spec.js header for the same trap).  Accept it explicitly.
        await expect(page.locator("#confirm-modal")).toHaveClass(/open/);

        // Arm the response watch BEFORE confirming: the POST must actually be
        // issued.  The backend answers before its ~2 s delayed restart so the
        // response flushes first (routes/config.py schedule_sudo), so this
        // promise resolves rather than hanging on a dying server.
        const restartPost = page.waitForResponse(
            (r) => r.url().includes("/api/system/restart") && r.request().method() === "POST"
        );
        await page.locator("#confirm-ok").click();
        await restartPost;

        // Prove the service actually bounced: /api/health polled DOWN then UP.
        // Asserting only that #connection-overlay is hidden would pass
        // INSTANTLY if the restart never fired (the overlay would never have
        // been shown) — the down→up transition is the real observable.
        await waitForBackendRestart(60_000);

        // After the bounce the SPA reconnects and serves again.
        await expect(page.locator("#connection-overlay")).toBeHidden({ timeout: 30_000 });
        await goToPage(page, "dashboard");
    });
});
