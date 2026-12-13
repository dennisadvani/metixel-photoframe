// Reconnect-reload cooldown (core.js `_apiUpdateConnectionStatus`): under
// sustained API failure the connection monitor must stay ACTIVE (the overlay
// shows) while the reconnect reload stays bounded — at most one per 20 s
// window, stamped in sessionStorage so the stamp survives the reload itself.
//
// Simulates a flaky link — or a browser-side rewrite of requests (cached
// redirect, extension rule) — by aborting every other /api/ request and
// counting main-frame navigations over 30 s.  Without the cooldown this is
// ~180 navigations; with it, ~4.  The cooldown-stamp assertion guards the
// other direction: a silently-disabled monitor would also produce few
// navigations, but would never write the stamp.
const { test, expect } = require("@playwright/test");

const BASE = process.env.METIXEL_URL || "http://192.168.222.122";

test("reconnect-reload stays cooldown-limited while the monitor fires", async ({ page, context }) => {
    test.setTimeout(90000);

    let navigations = 0;
    page.on("framenavigated", (f) => {
        if (f === page.mainFrame()) navigations++;
    });

    let counter = 0;
    await context.route(`${BASE}/**`, async (route) => {
        const url = route.request().url();
        if (url.includes("/api/") && !url.includes("/api/health")) {
            counter++;
            if (counter % 2 === 0) {
                await route.abort("connectionrefused");
                return;
            }
        }
        await route.continue();
    });

    await page.goto(`${BASE}/`, { waitUntil: "domcontentloaded" });
    await page.waitForTimeout(30000);

    // "The monitor is active" is proven by the cooldown stamp itself: it is
    // written only by a reconnect-reload, and with every-other-request
    // failing a reconnect-reload is guaranteed within the window.  (Sampling
    // the overlay's computed display instead is flaky: concurrent pollers can
    // fail-then-succeed inside one sample interval, and the first reconnect
    // reloads away the page mid-sample.)  evaluate() returns null while a
    // reload destroys the execution context; retry until it answers.
    let seen = "ABSENT";
    for (let i = 0; i < 12; i++) {
        const v = await page
            .evaluate(() => ({ raw: sessionStorage.getItem("metixel-last-reconnect-reload") }))
            .catch(() => null);
        if (v !== null) {
            seen = v.raw;
            break;
        }
        await page.waitForTimeout(500);
    }

    // Initial load + SPA hash navigation + at most one reload per 20 s
    // window (~1 in 30 s) => small bound.  A missing cooldown yields ~180.
    expect(navigations).toBeLessThanOrEqual(6);
    expect(seen).not.toBe("ABSENT");
    expect(Number(seen)).toBeGreaterThan(0);
});