// Ambient Fill group on the Playback page: strategy select offers
// solid/bars/blur, blur controls appear only in blur mode, the group is
// shown in contain and in cover when Smart Cover is on, and saving
// persists via the slideshow config PUT.
// Save/restore discipline follows settings.spec.js: the original fit and
// strategy are read back from the API and restored at the end.
const { test, expect } = require("@playwright/test");
const { goToPage, collectErrors, expectNoErrors } = require("./helpers");

const BLUR_ROWS = ["#ambient-blur-row", "#ambient-blur-filter-row", "#ambient-darken-row"];

async function slideshowConfig(page) {
    const resp = await page.request.get("/api/config/slideshow");
    expect(resp.ok()).toBeTruthy();
    return resp.json();
}

async function saveSlideshow(page) {
    const putPromise = page.waitForResponse(
        (r) => r.url().includes("/api/config/slideshow") && r.request().method() === "PUT"
    );
    await page.locator("#btn-save-slideshow").click();
    const resp = await putPromise;
    expect(resp.ok()).toBeTruthy();
    await expect(page.locator(".toast", { hasText: "Slideshow settings saved!" }).first()).toBeVisible();
}

test.describe("ambient fill", () => {
    test("strategy select offers solid, bars and blur", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "playback");
        await page.locator("#cfg-fit").selectOption("contain");
        const values = await page.locator("#cfg-ambient-strategy option").evaluateAll((opts) =>
            opts.map((o) => o.value)
        );
        expect(values).toEqual(["solid", "bars", "blur"]);
        expectNoErrors(errors);
    });

    test("blur controls appear only in blur mode", async ({ page }) => {
        await goToPage(page, "playback");
        await page.locator("#cfg-fit").selectOption("contain");
        // Blur mode: blur rows + blur filter visible, colour row hidden.
        await page.locator("#cfg-ambient-strategy").selectOption("blur");
        for (const row of BLUR_ROWS) await expect(page.locator(row)).toBeVisible();
        await expect(page.locator("#ambient-colour-row")).toBeHidden();
        // Solid mode: colour row visible, blur rows hidden.
        await page.locator("#cfg-ambient-strategy").selectOption("solid");
        await expect(page.locator("#ambient-colour-row")).toBeVisible();
        for (const row of BLUR_ROWS) await expect(page.locator(row)).toBeHidden();
        // Bars mode: neither.
        await page.locator("#cfg-ambient-strategy").selectOption("bars");
        await expect(page.locator("#ambient-colour-row")).toBeHidden();
        for (const row of BLUR_ROWS) await expect(page.locator(row)).toBeHidden();
    });

    test("ambient group follows fit mode and smart cover", async ({ page }) => {
        await goToPage(page, "playback");
        // Contain always letterboxes, so the group is always shown.
        await page.locator("#cfg-fit").selectOption("contain");
        await expect(page.locator("#ambient-group")).toBeVisible();
        // Cover + Smart Cover: opposite-orientation images are letterboxed,
        // so the fill they show is configurable.
        await page.locator("#cfg-fit").selectOption("cover");
        await page.locator("#cfg-smart-cover").check();
        await expect(page.locator("#ambient-group")).toBeVisible();
        // Cover without Smart Cover: everything is cropped full-bleed.
        await page.locator("#cfg-smart-cover").uncheck();
        await expect(page.locator("#ambient-group")).toBeHidden();
        // Turning Smart Cover back on in Cover mode re-exposes the group.
        await page.locator("#cfg-smart-cover").check();
        await expect(page.locator("#ambient-group")).toBeVisible();
    });

    test("saving blur strategy persists and restores", async ({ page }) => {
        const original = await slideshowConfig(page);
        const origFit = original.fit_mode || "contain";
        const origStrategy = original.ambient_strategy || "solid";
        try {
            await goToPage(page, "playback");
            await page.locator("#cfg-fit").selectOption("contain");
            await page.locator("#cfg-ambient-strategy").selectOption("blur");
            await saveSlideshow(page);
            await page.reload();
            await page.waitForLoadState("networkidle");
            await expect(page.locator("#cfg-ambient-strategy")).toHaveValue("blur");
            const saved = await slideshowConfig(page);
            expect(saved.ambient_strategy).toBe("blur");
            expect(saved.fit_mode).toBe("contain");
        } finally {
            // Restore the original fit + strategy, whatever the test left.
            await goToPage(page, "playback");
            await page.locator("#cfg-fit").selectOption(origFit);
            // The strategy is editable in contain, and in cover when Smart
            // Cover is on — restore it whenever the group is on screen.
            if (await page.locator("#ambient-group").isVisible()) {
                await page.locator("#cfg-ambient-strategy").selectOption(origStrategy);
            }
            await saveSlideshow(page);
            const restored = await slideshowConfig(page);
            expect(restored.fit_mode).toBe(origFit);
            if (await page.locator("#ambient-group").isVisible()) {
                expect(restored.ambient_strategy).toBe(origStrategy);
            }
        }
    });
});