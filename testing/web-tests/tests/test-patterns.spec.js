// Test Patterns card on the Playback page: six tiles, clicking a tile POSTs
// /api/control show_test_pattern and marks it active, Clear POSTs
// clear_test_pattern.  Request assertions use page.waitForResponse, the same
// pattern as destructive.spec.js — the tile's request body is checked, not
// just that a request happened.
const { test, expect } = require("@playwright/test");
const { goToPage, collectErrors, expectNoErrors } = require("./helpers");

const PATTERNS = ["black", "grey50", "white", "grid", "colour_bars", "grey_ramp"];

function tile(page, pattern) {
    return page.locator(`#card-test-patterns .test-pattern-tile[data-pattern="${pattern}"]`);
}

async function waitForControl(page, cmd) {
    return page.waitForResponse(
        (r) =>
            r.url().includes("/api/control") &&
            r.request().method() === "POST" &&
            (() => {
                try {
                    return JSON.parse(r.request().postData() || "{}").cmd === cmd;
                } catch {
                    return false;
                }
            })()
    );
}

async function clearPattern(page) {
    const clearBtn = page.locator("#btn-clear-test-pattern");
    if (!(await clearBtn.isEnabled())) return;
    const respPromise = waitForControl(page, "clear_test_pattern");
    await clearBtn.click();
    await respPromise;
}

test.describe("test patterns", () => {
    test("card shows six pattern tiles, clear disabled initially", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "playback");
        await expect(page.locator("#card-test-patterns")).toBeVisible();
        expect(await page.locator("#card-test-patterns .test-pattern-tile").count()).toBe(6);
        for (const pattern of PATTERNS) {
            await expect(tile(page, pattern)).toBeVisible();
            await expect(tile(page, pattern)).toHaveAttribute("aria-pressed", "false");
        }
        await expect(page.locator("#btn-clear-test-pattern")).toBeDisabled();
        expectNoErrors(errors);
    });

    test("clicking a tile POSTs show_test_pattern and marks it active", async ({ page }) => {
        await goToPage(page, "playback");
        const respPromise = waitForControl(page, "show_test_pattern");
        await tile(page, "grid").click();
        const resp = await respPromise;
        const body = JSON.parse(resp.request().postData() || "{}");
        expect(body.args).toEqual({ pattern: "grid" });
        await expect(tile(page, "grid")).toHaveClass(/is-active/);
        await expect(tile(page, "grid")).toHaveAttribute("aria-pressed", "true");
        await expect(tile(page, "black")).not.toHaveClass(/is-active/);
        await expect(page.locator(".toast", { hasText: "Showing Grid on the frame" }).first()).toBeVisible();
        await expect(page.locator("#btn-clear-test-pattern")).toBeEnabled();
        await clearPattern(page);
    });

    test("switching tiles moves the active marker", async ({ page }) => {
        await goToPage(page, "playback");
        const first = waitForControl(page, "show_test_pattern");
        await tile(page, "black").click();
        await first;
        await expect(tile(page, "black")).toHaveClass(/is-active/);
        const second = waitForControl(page, "show_test_pattern");
        await tile(page, "colour_bars").click();
        const resp = await second;
        expect(JSON.parse(resp.request().postData() || "{}").args).toEqual({ pattern: "colour_bars" });
        await expect(tile(page, "colour_bars")).toHaveClass(/is-active/);
        await expect(tile(page, "black")).not.toHaveClass(/is-active/);
        await clearPattern(page);
    });

    test("clear POSTs clear_test_pattern and deactivates all tiles", async ({ page }) => {
        await goToPage(page, "playback");
        const show = waitForControl(page, "show_test_pattern");
        await tile(page, "white").click();
        await show;
        const clear = waitForControl(page, "clear_test_pattern");
        await page.locator("#btn-clear-test-pattern").click();
        await clear;
        for (const pattern of PATTERNS) {
            await expect(tile(page, pattern)).not.toHaveClass(/is-active/);
            await expect(tile(page, pattern)).toHaveAttribute("aria-pressed", "false");
        }
        await expect(page.locator("#btn-clear-test-pattern")).toBeDisabled();
        await expect(
            page.locator(".toast", { hasText: "Test pattern cleared" }).first()
        ).toBeVisible();
    });
});