// Sources page (Immich + Google Photos): fields load, and the Google Photos
// card's interactive flows (Test Connection, Save, Sync Now, Cancel) are
// exercised against STUBBED /api/google-photos/* + /api/config/sync routes,
// so nothing here touches Google or the frame's real config.  The Immich
// Sync Now / Fetch Albums buttons remain deliberately unclicked — they would
// start a real download (which logs console errors on failure).
const { test, expect } = require("@playwright/test");
const { goToPage, collectErrors, expectNoErrors } = require("./helpers");

const GPHOTOS_TEST_URL = "https://photos.app.goo.gl/TestAlbum123";

// Fulfill a route with a JSON body (and optional status).
function fulfillJson(route, body, status = 200) {
    return route.fulfill({
        status,
        contentType: "application/json",
        body: JSON.stringify(body),
    });
}

test.describe("sync", () => {
    test("page loads with immich fields", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "sources");
        for (const id of [
            "cfg-immich-url",
            "cfg-immich-key",
            "btn-test-immich",
            "btn-save-immich",
            "btn-sync-now",
        ]) {
            await expect(page.locator("#" + id)).toBeVisible();
        }
        expectNoErrors(errors);
    });

    test("page loads with google photos fields", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "sources");
        for (const id of [
            "cfg-gphotos-album-url",
            "btn-test-gphotos",
            "cfg-gphotos-strict",
            "btn-save-gphotos",
            "btn-gphotos-sync-now",
        ]) {
            await expect(page.locator("#" + id)).toBeVisible();
        }
        // The retired Picker mode's controls are gone for good.
        for (const id of [
            "cfg-gphotos-mode",
            "cfg-gphotos-client-id",
            "cfg-gphotos-client-secret",
            "cfg-gphotos-refresh-token",
            "btn-gphotos-pick",
        ]) {
            await expect(page.locator("#" + id)).toHaveCount(0);
        }
        expectNoErrors(errors);
    });
});

// ---------------------------------------------------------------------------
// Google Photos card — interactive flows against stubbed API routes.
//
// The stubs are installed AFTER navigation, so the page's initial load
// (real /api/config, real /api/google-photos/status) is untouched; only the
// flows the tests drive themselves go through the mocks.
// ---------------------------------------------------------------------------

test.describe("google photos card (stubbed API)", () => {
    test("test connection shows the album and persists the proven link", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "sources");

        const saved = [];
        await page.route("**/api/google-photos/test-connection", (route) =>
            fulfillJson(route, {
                ok: true,
                message: "Read “Holiday” — 42 photo(s) on the first page",
                count: 42,
                title: "Holiday",
                has_more_pages: false,
            })
        );
        await page.route("**/api/config/sync", (route) => {
            saved.push(route.request().postDataJSON());
            return fulfillJson(route, { status: "ok" });
        });

        await page.locator("#cfg-gphotos-album-url").fill(GPHOTOS_TEST_URL);
        await page.locator("#btn-test-gphotos").click();

        await expect(page.locator("#gphotos-test-result")).toContainText("42 photo(s)");
        await expect(page.locator(".toast").filter({ hasText: "Shared album found!" })).toBeVisible();
        // A proven link is auto-saved so Sync Now works without a second step.
        expect(saved).toEqual([{ google_photos: { shared_album_url: GPHOTOS_TEST_URL } }]);
        expectNoErrors(errors);
    });

    test("test connection failure is shown and nothing is saved", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "sources");

        let configSaved = false;
        await page.route("**/api/google-photos/test-connection", (route) =>
            fulfillJson(route, { ok: false, error: "Album not found (HTTP 404)" })
        );
        await page.route("**/api/config/sync", (route) => {
            configSaved = true;
            return fulfillJson(route, { status: "ok" });
        });

        await page.locator("#cfg-gphotos-album-url").fill(GPHOTOS_TEST_URL);
        await page.locator("#btn-test-gphotos").click();

        await expect(page.locator("#gphotos-test-result")).toContainText("Album not found");
        await expect(page.locator(".toast--error")).toContainText("Connection failed");
        expect(configSaved).toBe(false);
        expectNoErrors(errors);
    });

    test("save sends the full google_photos payload", async ({ page }) => {
        await goToPage(page, "sources");

        const saved = [];
        await page.route("**/api/config/sync", (route) => {
            saved.push(route.request().postDataJSON());
            return fulfillJson(route, { status: "ok" });
        });

        await page.locator("#cfg-gphotos-enabled").check();
        await page.locator("#cfg-gphotos-album-url").fill(GPHOTOS_TEST_URL);
        await page.locator("#cfg-gphotos-sync-dir").fill("media/sync/google_photos/");
        await page.locator("#cfg-gphotos-interval").fill("2.5");
        await page.locator("#cfg-gphotos-strict").check();
        await page.locator("#btn-save-gphotos").click();

        await expect(page.locator(".toast").filter({ hasText: "settings saved" })).toBeVisible();
        expect(saved).toHaveLength(1);
        expect(saved[0].google_photos).toEqual({
            enabled: true,
            shared_album_url: GPHOTOS_TEST_URL,
            sync_dir: "media/sync/google_photos/",
            strict_sync: true,
            poll_interval_seconds: 9000, // 2.5 h
        });
    });

    test("sync now shows live progress, cancel stops it, result renders", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "sources");

        await page.route("**/api/google-photos/sync", (route) =>
            fulfillJson(route, { status: "started", message: "Sync started in background" })
        );

        // The stubbed status endpoint stays in "downloading" until a cancel
        // has been observed, then reports the finished (cancelled) cycle —
        // deterministic regardless of the 1.5 s poll timing.
        let cancelled = false;
        await page.route("**/api/google-photos/cancel", (route) => {
            cancelled = true;
            return fulfillJson(route, { status: "ok", message: "Cancellation requested" });
        });
        await page.route("**/api/google-photos/status", (route) => {
            const now = Date.now() / 1000;
            if (!cancelled) {
                return fulfillJson(route, {
                    status: "ok",
                    configured: true,
                    last_sync: null,
                    progress: {
                        phase: "downloading",
                        total: 10,
                        processed: 3,
                        current_file: "gphoto_abc123",
                        syncing: true,
                        timestamp: now,
                    },
                });
            }
            return fulfillJson(route, {
                status: "ok",
                configured: true,
                last_sync: {
                    started_at: now - 8,
                    finished_at: now,
                    duration_seconds: 8,
                    album_title: "Holiday",
                    album_pages: 1,
                    total_remote: 10,
                    downloaded: 3,
                    skipped: 7,
                    deleted: 0,
                    errors: ["Cancelled by user"],
                    success: false,
                },
                progress: { phase: "cancelled", total: 0, processed: 0, current_file: "", syncing: false, timestamp: now },
            });
        });

        await page.locator("#btn-gphotos-sync-now").click();
        await expect(page.locator(".toast").filter({ hasText: "Sync started" })).toBeVisible();

        // Live progress: phase, counter, current file, and the Cancel button.
        await expect(page.locator("#gphotos-progress")).toBeVisible();
        await expect(page.locator("#gphotos-progress-phase")).toHaveText("Downloading");
        await expect(page.locator("#gphotos-progress-count")).toHaveText("3 / 10");
        await expect(page.locator("#gphotos-current-file")).toHaveText("gphoto_abc123");
        await expect(page.locator("#btn-gphotos-cancel-sync")).toBeVisible();

        await page.locator("#btn-gphotos-cancel-sync").click();
        await expect(page.locator(".toast").filter({ hasText: "Cancelling sync" })).toBeVisible();

        // The next poll reports the finished cycle: status renders as
        // "Cancelled" and the progress UI goes away.
        await expect(page.locator("#gphotos-status-text")).toContainText("Cancelled");
        await expect(page.locator("#gphotos-status-detail")).toContainText("3 downloaded");
        await expect(page.locator("#gphotos-progress")).toBeHidden();
        await expect(page.locator("#btn-gphotos-cancel-sync")).toBeHidden();
        expectNoErrors(errors);
    });

    test("sync now without an album link surfaces the backend's error", async ({ page }) => {
        // The 400 is deliberate, so collectErrors would flag it as a network
        // error — no expectNoErrors here.
        await goToPage(page, "sources");

        await page.route("**/api/google-photos/sync", (route) =>
            fulfillJson(
                route,
                {
                    status: "error",
                    error: "No Google Photos shared album link is set",
                    hint: "Paste the album's share link, then test the connection",
                },
                400
            )
        );

        await page.locator("#btn-gphotos-sync-now").click();

        await expect(page.locator(".toast--error")).toContainText("Could not start sync");
        // The button is restored from its busy state after the failure.
        await expect(page.locator("#btn-gphotos-sync-now")).toBeEnabled();
    });

    test("enable toggle shows and hides the poll-interval row", async ({ page }) => {
        await goToPage(page, "sources");

        const intervalRow = page.locator("#gphotos-interval-group");
        await page.locator("#cfg-gphotos-enabled").uncheck();
        await expect(intervalRow).toBeHidden();
        await page.locator("#cfg-gphotos-enabled").check();
        await expect(intervalRow).toBeVisible();
    });

    test("remove album button follows the album URL field", async ({ page }) => {
        await goToPage(page, "sources");

        const removeBtn = page.locator("#btn-remove-gphotos-album");
        const urlField = page.locator("#cfg-gphotos-album-url");

        // No album URL set → the button stays out of the way.
        await urlField.fill("");
        await expect(removeBtn).toBeHidden();

        // A URL typed in reveals it.
        await urlField.fill(GPHOTOS_TEST_URL);
        await expect(removeBtn).toBeVisible();

        // Clearing the field hides it again.
        await urlField.fill("");
        await expect(removeBtn).toBeHidden();
    });

    test("remove album confirms, calls the endpoint and clears the field", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "sources");

        let removeCalled = 0;
        await page.route("**/api/google-photos/remove-album", (route) => {
            removeCalled++;
            return fulfillJson(route, { status: "ok", deleted_files: 7 });
        });

        const urlField = page.locator("#cfg-gphotos-album-url");
        await urlField.fill(GPHOTOS_TEST_URL);
        await page.locator("#btn-remove-gphotos-album").click();

        // The confirmation dialog gates the destructive call.
        const modal = page.locator("#confirm-modal");
        await expect(modal).toHaveClass(/open/);
        await expect(page.locator("#confirm-message")).toContainText("deletes all downloaded photos");
        await page.locator("#confirm-ok").click();

        await expect(page.locator(".toast").filter({ hasText: "deleted 7 files" })).toBeVisible();
        expect(removeCalled).toBe(1);
        await expect(urlField).toHaveValue("");
        await expect(page.locator("#btn-remove-gphotos-album")).toBeHidden();
        expectNoErrors(errors);
    });

    test("remove album cancel leaves everything untouched", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "sources");

        let removeCalled = 0;
        await page.route("**/api/google-photos/remove-album", (route) => {
            removeCalled++;
            return fulfillJson(route, { status: "ok", deleted_files: 0 });
        });

        const urlField = page.locator("#cfg-gphotos-album-url");
        await urlField.fill(GPHOTOS_TEST_URL);
        await page.locator("#btn-remove-gphotos-album").click();

        await page.locator("#confirm-cancel").click();

        expect(removeCalled).toBe(0);
        await expect(urlField).toHaveValue(GPHOTOS_TEST_URL);
        await expect(page.locator("#btn-remove-gphotos-album")).toBeVisible();
        expectNoErrors(errors);
    });
});
