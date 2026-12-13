// Regression net: walk every top-level SPA route and assert there are no
// console errors, page errors, or failed network requests.  This is the
// highest-value test — it catches broken imports, wrong API paths (like a
// URL restructure), and page modules that fail to load.
const { test } = require("@playwright/test");
const { goToPage, collectErrors, expectNoErrors } = require("./helpers");

// The 7 top-level SPA routes (logs + updates are embedded in System).
const PAGES = ["dashboard", "media", "sources", "playback", "optimisation", "network", "system"];

for (const name of PAGES) {
    test(`navigates to ${name} with no console/network errors`, async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, name);
        // Deterministic settle: wait for the network to go QUIET instead of a
        // fixed sleep — a fixed timeout both wastes time on fast loads and can
        // cut off slow ones (a late 404 would slip past expectNoErrors).  The
        // SPA's steady-state pollers tick at multi-second intervals (logs 3 s,
        // MQTT status 5 s, clock 10 s), so quiet windows always exist between
        // them and this settles on every route.
        await page.waitForLoadState("networkidle");
        expectNoErrors(errors);
    });
}
