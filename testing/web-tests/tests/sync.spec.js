// Sources page (Immich + Google Photos): fields load, and the Google Photos
// card's interactive flows (row Save, row X / confirm / discard, bottom Save,
// Sync Now, Cancel) are exercised against STUBBED /api/google-photos/* +
// /api/config/sync routes, so nothing here touches Google or the frame's real
// config.  The Immich Sync Now / Fetch Albums buttons remain deliberately
// unclicked — they would start a real download (console errors on failure).
const { test, expect } = require("@playwright/test");
const { goToPage, collectErrors, expectNoErrors } = require("./helpers");

const GPHOTOS_TEST_URL = "https://photos.app.goo.gl/TestAlbum123";
const GPHOTOS_TEST_URL_2 = "https://photos.app.goo.gl/TestAlbum456";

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

    // "Test Connection reports a result": the button POSTs
    // /api/immich/test-connection, which ALWAYS answers 200 once the body is
    // valid — an unreachable server / bad key comes back as {ok:false, error}
    // in the body (routes/immich.py), so this test never requires a reachable
    // Immich server: a reported FAILURE still satisfies "reports a result".
    // The handler renders the verdict into #immich-test-result verbatim
    // (data.message on success, data.error on failure), so we assert that
    // element against the response body instead of a toast — a toast could be
    // stale, the result element is set fresh by THIS click ("Testing…" first,
    // then the verdict), making it the deterministic signal.
    test("test connection reports a result", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "sources");

        // Genuine environment gap: with empty credentials the route answers
        // 400 "Missing server_url or api_key" — there is nothing to probe.
        const serverUrl = await page.locator("#cfg-immich-url").inputValue();
        const apiKey = await page.locator("#cfg-immich-key").inputValue();
        test.skip(
            !serverUrl || !apiKey,
            "Immich is not configured on this frame (empty server URL or API key) — nothing to test"
        );

        // The probe can take up to ~25 s (requests timeout=(10, 15)) when the
        // server is unreachable, hence the generous response timeout.
        const responsePromise = page.waitForResponse(
            (res) => res.url().includes("/api/immich/test-connection"),
            { timeout: 45_000 }
        );
        await page.locator("#btn-test-immich").click();
        const response = await responsePromise;
        expect(response.status(), "test-connection answers 200 even on upstream failure").toBe(200);
        const data = await response.json();

        // The definitive result: #immich-test-result must show the backend's
        // verdict — success message or failure error — not the "Testing…"
        // placeholder the click set.
        const resultEl = page.locator("#immich-test-result");
        await expect(resultEl).toHaveText(
            data.ok ? data.message : data.error || "Unknown error",
            { timeout: 15_000 }
        );
        // User-visible feedback too (content-matched, so a stale toast from an
        // earlier test cannot satisfy it).
        if (data.ok) {
            await expect(page.locator(".toast", { hasText: "Connection successful!" }).first()).toBeVisible();
        } else {
            await expect(
                page.locator(".toast--error", { hasText: "Connection failed:" }).first()
            ).toBeVisible();
        }
        expectNoErrors(errors);
    });

    test("page loads with google photos fields", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "sources");
        for (const id of [
            "btn-add-gphotos-album",
            "cfg-gphotos-strict",
            "btn-save-gphotos",
            "btn-gphotos-sync-now",
        ]) {
            await expect(page.locator("#" + id)).toBeVisible();
        }
        // The album-row container is empty on a fresh frame — assert it is
        // present rather than visible (a zero-height div reads as hidden).
        await expect(page.locator("#gphotos-albums-list")).toBeAttached();
        // The retired Picker mode's controls are gone for good, as is the
        // single-album link field the row list replaced.
        for (const id of [
            "cfg-gphotos-mode",
            "cfg-gphotos-client-id",
            "cfg-gphotos-client-secret",
            "cfg-gphotos-refresh-token",
            "btn-gphotos-pick",
            "cfg-gphotos-album-url",
            "btn-test-gphotos",
            "btn-remove-gphotos-album",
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
    // The card renders the frame's SAVED album rows on load, so stub the
    // config READ too: the tests start from an empty list no matter what the
    // frame's real config holds.  ("**/api/config" does not match
    // "/api/config/sync" — the glob must cover the whole URL.)
    test.beforeEach(async ({ page }) => {
        await page.route("**/api/config", async (route) => {
            const response = await route.fetch();
            const body = await response.json();
            body.sync = body.sync || {};
            body.sync.google_photos = {
                ...(body.sync.google_photos || {}),
                albums: [],
            };
            await route.fulfill({ response, body: JSON.stringify(body) });
        });
    });

    test("add album shows an empty row with Save and a plain discard X", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "sources");

        await page.locator("#btn-add-gphotos-album").click();

        const row = page.locator("#gphotos-albums-list .gphotos-album-row");
        await expect(row).toHaveCount(1);
        await expect(row.locator("input[type=url]")).toBeVisible();
        await expect(row.locator(".gphotos-album-save")).toHaveText("Save");
        // Unsaved: the X is the plain discard variant, not the danger one.
        await expect(row.locator(".gphotos-album-remove")).toHaveClass(/btn--secondary/);
        expectNoErrors(errors);
    });

    test("row save tests the link and persists the row", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "sources");

        const saved = [];
        await page.route("**/api/google-photos/test-connection", (route) =>
            fulfillJson(route, {
                ok: true,
                message: "Read “Holiday” — 42 photo(s) on the first page",
                count: 42,
                title: "Holiday",
                album_key: "KEY1",
                has_more_pages: false,
            })
        );
        await page.route("**/api/config/sync", (route) => {
            saved.push(route.request().postDataJSON());
            return fulfillJson(route, { status: "ok" });
        });

        await page.locator("#btn-add-gphotos-album").click();
        const row = page.locator("#gphotos-albums-list .gphotos-album-row").first();
        await row.locator("input[type=url]").fill(GPHOTOS_TEST_URL);
        await row.locator(".gphotos-album-save").click();

        await expect(row.locator(".gphotos-album-status")).toContainText("42 photo(s)");
        await expect(page.locator(".toast").filter({ hasText: "Album saved!" })).toBeVisible();
        // The X turns into the danger variant once the row is saved.
        await expect(row.locator(".gphotos-album-remove")).toHaveClass(/btn--danger/);
        expect(saved).toHaveLength(1);
        expect(saved[0].google_photos.albums).toEqual([
            {
                url: GPHOTOS_TEST_URL,
                album_key: "KEY1",
                title: "Holiday",
            },
        ]);
        expectNoErrors(errors);
    });

    test("row save failure shows the error and saves nothing", async ({ page }) => {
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

        await page.locator("#btn-add-gphotos-album").click();
        const row = page.locator("#gphotos-albums-list .gphotos-album-row").first();
        await row.locator("input[type=url]").fill(GPHOTOS_TEST_URL);
        await row.locator(".gphotos-album-save").click();

        await expect(row.locator(".gphotos-album-status")).toContainText("Album not found");
        await expect(page.locator(".toast--error")).toContainText("Connection failed");
        expect(configSaved).toBe(false);
        expectNoErrors(errors);
    });

    test("row save refuses the same album under a second link", async ({ page }) => {
        await goToPage(page, "sources");

        const saved = [];
        // Both links resolve to the same album id.
        await page.route("**/api/google-photos/test-connection", (route) =>
            fulfillJson(route, {
                ok: true,
                message: "Read “Holiday”",
                count: 1,
                title: "Holiday",
                album_key: "KEY1",
            })
        );
        await page.route("**/api/config/sync", (route) => {
            saved.push(route.request().postDataJSON());
            return fulfillJson(route, { status: "ok" });
        });

        await page.locator("#btn-add-gphotos-album").click();
        const row1 = page.locator("#gphotos-albums-list .gphotos-album-row").first();
        await row1.locator("input[type=url]").fill(GPHOTOS_TEST_URL);
        await row1.locator(".gphotos-album-save").click();
        await expect(row1.locator(".gphotos-album-remove")).toHaveClass(/btn--danger/);

        await page.locator("#btn-add-gphotos-album").click();
        const row2 = page.locator("#gphotos-albums-list .gphotos-album-row").nth(1);
        await row2.locator("input[type=url]").fill(GPHOTOS_TEST_URL_2);
        await row2.locator(".gphotos-album-save").click();

        await expect(row2.locator(".gphotos-album-status")).toContainText("already in the list");
        expect(saved).toHaveLength(1); // only the first row was persisted
    });

    test("remove album confirms, calls the endpoint and drops the row", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "sources");

        await page.route("**/api/google-photos/test-connection", (route) =>
            fulfillJson(route, {
                ok: true,
                message: "Read “Holiday”",
                count: 1,
                title: "Holiday",
                album_key: "KEY1",
            })
        );
        await page.route("**/api/config/sync", (route) => fulfillJson(route, { status: "ok" }));

        let removeBody = null;
        await page.route("**/api/google-photos/remove-album", (route) => {
            removeBody = route.request().postDataJSON();
            return fulfillJson(route, { status: "ok", deleted_files: 7 });
        });

        await page.locator("#btn-add-gphotos-album").click();
        const row = page.locator("#gphotos-albums-list .gphotos-album-row").first();
        await row.locator("input[type=url]").fill(GPHOTOS_TEST_URL);
        await row.locator(".gphotos-album-save").click();
        await expect(row.locator(".gphotos-album-remove")).toHaveClass(/btn--danger/);

        await row.locator(".gphotos-album-remove").click();

        // The confirmation dialog gates the destructive call.
        const modal = page.locator("#confirm-modal");
        await expect(modal).toHaveClass(/open/);
        await expect(page.locator("#confirm-message")).toContainText("downloaded photos");
        await page.locator("#confirm-ok").click();

        await expect(page.locator(".toast").filter({ hasText: "7 file(s) deleted" })).toBeVisible();
        expect(removeBody).toEqual({ album_key: "KEY1" });
        await expect(page.locator("#gphotos-albums-list .gphotos-album-row")).toHaveCount(0);
        expectNoErrors(errors);
    });

    test("remove album cancel leaves the row untouched", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "sources");

        await page.route("**/api/google-photos/test-connection", (route) =>
            fulfillJson(route, {
                ok: true,
                message: "Read “Holiday”",
                count: 1,
                title: "Holiday",
                album_key: "KEY1",
            })
        );
        await page.route("**/api/config/sync", (route) => fulfillJson(route, { status: "ok" }));
        let removeCalled = 0;
        await page.route("**/api/google-photos/remove-album", (route) => {
            removeCalled++;
            return fulfillJson(route, { status: "ok", deleted_files: 0 });
        });

        await page.locator("#btn-add-gphotos-album").click();
        const row = page.locator("#gphotos-albums-list .gphotos-album-row").first();
        await row.locator("input[type=url]").fill(GPHOTOS_TEST_URL);
        await row.locator(".gphotos-album-save").click();

        await row.locator(".gphotos-album-remove").click();
        await page.locator("#confirm-cancel").click();

        expect(removeCalled).toBe(0);
        await expect(page.locator("#gphotos-albums-list .gphotos-album-row")).toHaveCount(1);
        expectNoErrors(errors);
    });

    test("unsaved row's X discards it without confirm or API call", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "sources");

        let removeCalled = 0;
        await page.route("**/api/google-photos/remove-album", (route) => {
            removeCalled++;
            return fulfillJson(route, { status: "ok", deleted_files: 0 });
        });

        await page.locator("#btn-add-gphotos-album").click();
        const row = page.locator("#gphotos-albums-list .gphotos-album-row").first();
        await row.locator("input[type=url]").fill(GPHOTOS_TEST_URL);

        await row.locator(".gphotos-album-remove").click();

        expect(removeCalled).toBe(0);
        await expect(page.locator("#confirm-modal")).not.toHaveClass(/open/);
        await expect(page.locator("#gphotos-albums-list .gphotos-album-row")).toHaveCount(0);
        expectNoErrors(errors);
    });

    test("bottom save sends the global settings", async ({ page }) => {
        await goToPage(page, "sources");

        const saved = [];
        await page.route("**/api/config/sync", (route) => {
            saved.push(route.request().postDataJSON());
            return fulfillJson(route, { status: "ok" });
        });
        await page.route("**/api/google-photos/test-connection", (route) =>
            fulfillJson(route, {
                ok: true,
                message: "Read “Holiday”",
                count: 1,
                title: "Holiday",
                album_key: "KEY1",
            })
        );

        // One saved row, re-sent unchanged by the bottom save.
        await page.locator("#btn-add-gphotos-album").click();
        const row = page.locator("#gphotos-albums-list .gphotos-album-row").first();
        await row.locator("input[type=url]").fill(GPHOTOS_TEST_URL);
        await row.locator(".gphotos-album-save").click();

        await page.locator("#cfg-gphotos-enabled").check();
        await page.locator("#cfg-gphotos-sync-dir").fill("media/sync/google_photos/");
        await page.locator("#cfg-gphotos-interval").fill("2.5");
        await page.locator("#cfg-gphotos-strict").check();
        await page.locator("#btn-save-gphotos").click();

        await expect(page.locator(".toast").filter({ hasText: "settings saved" })).toBeVisible();
        // Two PUTs: the row save above, then the bottom save.
        expect(saved).toHaveLength(2);
        const gp = saved[1].google_photos;
        expect(gp.enabled).toBe(true);
        expect(gp.sync_dir).toBe("media/sync/google_photos/");
        expect(gp.strict_sync).toBe(true);
        expect(gp.poll_interval_seconds).toBe(9000); // 2.5 h
        expect(gp.albums).toEqual([
            { url: GPHOTOS_TEST_URL, album_key: "KEY1", title: "Holiday" },
        ]);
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
                        album: "Holiday",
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
                    albums: [
                        {
                            album_key: "KEY1",
                            title: "Holiday",
                            album_pages: 1,
                            total_remote: 10,
                            downloaded: 3,
                            skipped: 7,
                            deleted: 0,
                            errors: [],
                            success: true,
                        },
                    ],
                    total_remote: 10,
                    downloaded: 3,
                    skipped: 7,
                    deleted: 0,
                    errors: ["Cancelled by user"],
                    success: false,
                },
                progress: {
                    phase: "cancelled",
                    total: 0,
                    processed: 0,
                    current_file: "",
                    album: "",
                    syncing: false,
                    timestamp: now,
                },
            });
        });

        await page.locator("#btn-gphotos-sync-now").click();
        await expect(page.locator(".toast").filter({ hasText: "Sync started" })).toBeVisible();

        // Live progress: phase (with the album), counter, current file, and
        // the Cancel button.
        await expect(page.locator("#gphotos-progress")).toBeVisible();
        await expect(page.locator("#gphotos-progress-phase")).toHaveText("Downloading — Holiday");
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

    test("sync now while a cycle is already running says so instead of failing", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "sources");

        // The backend's own poll cycle reached the album first.  The API used to answer
        // "started" regardless, and the card then waited for a result that was never going
        // to be written.
        await page.route("**/api/google-photos/sync", (route) =>
            fulfillJson(route, {
                status: "already_running",
                message:
                    "A sync cycle is already running — its progress and result are on " +
                    "GET /api/google-photos/status",
            })
        );
        await page.route("**/api/google-photos/status", (route) => {
            const now = Date.now() / 1000;
            return fulfillJson(route, {
                status: "ok",
                configured: true,
                syncing: false,
                last_sync: {
                    started_at: now - 4,
                    finished_at: now,
                    duration_seconds: 4,
                    albums: [
                        {
                            album_key: "KEY1",
                            title: "Holiday",
                            album_pages: 1,
                            total_remote: 3,
                            downloaded: 0,
                            skipped: 3,
                            deleted: 0,
                            deferred: 0,
                            errors: [],
                            success: true,
                        },
                    ],
                    total_remote: 3,
                    downloaded: 0,
                    skipped: 3,
                    deleted: 0,
                    deferred: 0,
                    errors: [],
                    success: true,
                },
                progress: null,
            });
        });

        await page.locator("#btn-gphotos-sync-now").click();

        await expect(page.locator(".toast--info")).toContainText("already running");
        await expect(page.locator(".toast--error")).toHaveCount(0);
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
                    hint: "Paste the album's share link, then save the row",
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
});