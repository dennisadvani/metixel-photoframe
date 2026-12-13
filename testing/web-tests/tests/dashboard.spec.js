// Dashboard page: live stats, current media, and the prev/next/pause
// controls that drive the real frame over IPC.
const { test, expect } = require("@playwright/test");
const { goToPage, collectErrors, expectNoErrors } = require("./helpers");

// Parse the leading number out of a stat tile's text (e.g. "42%" or
// "42%  (1.2 / 3.4 GB)").  Returns NaN when the tile is unpopulated or the
// text is not a number — callers assert on the parsed value, so "--" or
// garbage fails instead of passing a "not '--'" check.
function statNumber(text) {
    const m = String(text).trim().match(/^(\d+(?:\.\d+)?)/);
    return m ? parseFloat(m[1]) : NaN;
}

test.describe("dashboard", () => {
    test("loads live system stats", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "dashboard");
        // Stats are polled by the SPA and can take a few seconds to arrive on
        // a busy frame, so poll the assertion (expect's timeout) and retry the
        // whole navigation — the first paint after a backend restart is the
        // slowest case.  Plausibility, not just populated: the numbers must
        // parse and sit in their real ranges (dashboard-page.js renders
        // cpu_percent / memory_percent as "N%", uptime as "Xh Ym").
        await expect(async () => {
            const cpu = statNumber(await page.locator("#stat-cpu-val").innerText());
            expect(cpu, "CPU stat should be a number 0-100").toBeGreaterThanOrEqual(0);
            expect(cpu).toBeLessThanOrEqual(100);
            const mem = statNumber(await page.locator("#stat-mem-val").innerText());
            expect(mem, "memory stat should be a number 0-100").toBeGreaterThanOrEqual(0);
            expect(mem).toBeLessThanOrEqual(100);
            const temp = statNumber(await page.locator("#stat-temp-val").innerText());
            expect(temp, "temperature stat should be a plausible °C reading").toBeGreaterThan(-40);
            expect(temp).toBeLessThan(120);
            const uptime = await page.locator("#stat-uptime-val").innerText();
            const um = uptime.trim().match(/^(\d+)h\s+(\d+)m$/);
            expect(um, `uptime should read "Xh Ym", got ${JSON.stringify(uptime)}`).not.toBeNull();
            // The frame has been up longer than a minute between test runs.
            expect(Number(um[1]) * 60 + Number(um[2]), "uptime should be > 0").toBeGreaterThan(0);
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
            // Cross-check the playlist tile against the SAME endpoint the page
            // polls: dashboard-page.js renders
            // `${health.playlist_image_count} photos, ${health.playlist_video_count} videos`
            // from GET /api/health.  The UI tile lags the API by up to one
            // 3 s poll, and the playlist can genuinely change mid-test (a
            // sync adding files), so the pair is re-read inside toPass until
            // they agree.
            const text = (await page.locator("#stat-playlist-val").innerText()).trim();
            const m = text.match(/^(\d+) photos, (\d+) videos$/);
            expect(m, `playlist tile should read "N photos, M videos", got ${JSON.stringify(text)}`).not.toBeNull();
            const health = await (await page.request.get("/api/health")).json();
            expect(Number(m[1])).toBe(health.playlist_image_count || 0);
            expect(Number(m[2])).toBe(health.playlist_video_count || 0);
        }).toPass({ timeout: 30_000 });
        expectNoErrors(errors);
    });

    test("prev / next / pause controls drive the backend", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "dashboard");
        // Mechanism (documented): each control POSTs /api/control with a cmd
        // (dashboard-page.js).  Asserting waitForResponse on that endpoint —
        // with the cmd in the request body — proves the click actually fired
        // the IPC call AND the backend answered it; a dead button, a wrong
        // endpoint, or a 5xx fails here, which "no console errors" cannot
        // distinguish.  For pause we go further and observe real state:
        // /api/health reports current_media.paused, so after pausing we poll
        // until the backend confirms the slideshow is paused, then resume and
        // poll until it is running again (leaving the frame playing).  The
        // state poll is guarded on media actually playing — with an empty
        // playlist there is nothing to pause, and the endpoint assertion
        // above still verifies the control wiring.
        const controlResponse = (cmd) =>
            page.waitForResponse(
                (res) =>
                    res.url().includes("/api/control") &&
                    (res.request().postData() || "").includes(`"${cmd}"`),
                { timeout: 15_000 }
            );
        const healthCurrentMedia = async () => {
            const res = await page.request.get("/api/health");
            return (await res.json()).current_media || null;
        };

        const nextRes = controlResponse("next");
        await page.locator("#btn-next").click();
        expect((await nextRes).ok()).toBe(true);

        const prevRes = controlResponse("prev");
        await page.locator("#btn-prev").click();
        expect((await prevRes).ok()).toBe(true);

        // The pause button decides pause-vs-resume by reading LIVE state from
        // /api/health at click time (dashboard-page.js) — its second click
        // only sends "resume" once the backend actually reports
        // current_media.paused.  A backend restart (the fps-limit test above
        // schedules two) can leave the playlist still converging when this
        // test starts: with no media playing there is nothing to pause, the
        // state never flips, and a second click re-sends "pause" — failing a
        // waitForResponse("resume") as a race, not a product fault.  Wait
        // (bounded) for the playlist to converge first; a frame with a
        // genuinely empty library times out here and skips the pause/resume
        // phase — the next/prev assertions above still verify the wiring.
        let playing = false;
        const convergeDeadline = Date.now() + 45_000;
        while (Date.now() < convergeDeadline) {
            const cm = await healthCurrentMedia().catch(() => null);
            if (cm && cm.file) {
                playing = true;
                break;
            }
            await page.waitForTimeout(1000);
        }
        if (!playing) {
            console.warn(
                "[dashboard] no media playing within 45s — skipping pause/resume state assertions"
            );
        }

        const pauseRes = controlResponse("pause");
        await page.locator("#btn-pause-toggle").click();
        expect((await pauseRes).ok()).toBe(true);
        if (playing) {
            await expect
                .poll(async () => Boolean((await healthCurrentMedia())?.paused), {
                    timeout: 20_000,
                    message: "backend should report current_media.paused after pause",
                })
                .toBe(true);

            const resumeRes = controlResponse("resume");
            await page.locator("#btn-pause-toggle").click();
            expect((await resumeRes).ok()).toBe(true);
            await expect
                .poll(async () => !(await healthCurrentMedia())?.paused, {
                    timeout: 20_000,
                    message: "backend should report current_media running again after resume",
                })
                .toBe(true);
        }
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
