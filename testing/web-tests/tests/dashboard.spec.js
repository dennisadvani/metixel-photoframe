// Dashboard page: live stats, current media, and the prev/next/pause
// controls that drive the real frame over IPC.
const { test, expect } = require("@playwright/test");
const { goToPage, collectErrors, expectNoErrors } = require("./helpers");

test.describe("dashboard", () => {
    test("loads live system stats", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "dashboard");
        // Stats are polled by the SPA and can take a few seconds to arrive on
        // a busy frame, so poll the assertion (expect's timeout) and retry the
        // whole navigation — the first paint after a backend restart is the
        // slowest case.
        await expect(async () => {
            await expect(page.locator("#stat-uptime-val")).not.toHaveText("--", { timeout: 5_000 });
            await expect(page.locator("#stat-mem-val")).not.toHaveText("--", { timeout: 5_000 });
            await expect(page.locator("#stat-temp-val")).not.toHaveText("--", { timeout: 5_000 });
        }).toPass({ timeout: 30_000 });
        expectNoErrors(errors);
    });

    test("shows current media and playlist count", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "dashboard");
        await expect(page.locator("#current-media")).toBeVisible();
        // Polled by the SPA — can take a few seconds to populate after a
        // backend restart, so retry rather than assert once.
        await expect(async () => {
            await expect(page.locator("#current-media")).not.toHaveText("", { timeout: 5_000 });
            await expect(page.locator("#stat-playlist-val")).not.toHaveText("--", { timeout: 5_000 });
        }).toPass({ timeout: 30_000 });
        expectNoErrors(errors);
    });

    test("prev / next / pause controls fire without errors", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "dashboard");
        const pause = page.locator("#btn-pause-toggle");
        await page.locator("#btn-next").click();
        await page.locator("#btn-prev").click();
        await pause.click(); // pause the live slideshow...
        await pause.click(); // ...then resume so the frame is left running
        expectNoErrors(errors);
    });

    // The Google Photos sync-status row is stubbed (route installed BEFORE
    // navigation, since the dashboard polls /api/google-photos/status from
    // its first paint) so the widget's rendering is deterministic whatever
    // the frame's real Google Photos state is.
    test("google photos row shows the last sync result", async ({ page }) => {
        const errors = collectErrors(page);
        const now = Date.now() / 1000;
        await page.route("**/api/google-photos/status", (route) =>
            route.fulfill({
                contentType: "application/json",
                body: JSON.stringify({
                    status: "ok",
                    configured: true,
                    last_sync: {
                        started_at: now - 12,
                        finished_at: now,
                        duration_seconds: 12,
                        album_title: "Holiday",
                        album_pages: 1,
                        total_remote: 42,
                        downloaded: 42,
                        skipped: 0,
                        deleted: 0,
                        errors: [],
                        success: true,
                    },
                    progress: null,
                }),
            })
        );
        await goToPage(page, "dashboard");
        await expect(page.locator("#dash-gphotos-status")).toBeVisible();
        await expect(page.locator("#dash-gphotos-text")).toContainText("Success");
        await expect(page.locator("#dash-gphotos-detail")).toContainText("42 in album");
        expectNoErrors(errors);
    });

    test("google photos row stays hidden when not in use", async ({ page }) => {
        await page.route("**/api/google-photos/status", (route) =>
            route.fulfill({
                contentType: "application/json",
                body: JSON.stringify({
                    status: "never_run",
                    configured: false,
                    last_sync: null,
                    progress: null,
                }),
            })
        );
        await goToPage(page, "dashboard");
        await expect(page.locator("#dash-gphotos-status")).toBeHidden();
    });
});
