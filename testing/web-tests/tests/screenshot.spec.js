// Screenshot controls on the System card: screenshot-dir field, Take
// Screenshot POSTs /api/system/screenshot, Clear POSTs
// /api/system/screenshot/clear.  No real grim capture is required: the
// request is asserted, and a backend error (no compositor on the frame)
// must surface as a graceful error toast, not a hang or a success claim.
const { test, expect } = require("@playwright/test");
const { goToPage, collectErrors, expectNoErrors } = require("./helpers");

function postTo(page, path) {
    return page.waitForResponse(
        (r) => r.url().includes(path) && r.request().method() === "POST"
    );
}

test.describe("screenshot", () => {
    test("system card shows screenshot dir field and buttons", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "system");
        await expect(page.locator("#card-system #cfg-screenshot-dir")).toBeVisible();
        await expect(page.locator("#btn-take-screenshot")).toBeVisible();
        await expect(page.locator("#btn-clear-screenshots")).toBeVisible();
        expectNoErrors(errors);
    });

    test("take screenshot POSTs and reports success or a graceful error", async ({ page }) => {
        await goToPage(page, "system");
        const respPromise = postTo(page, "/api/system/screenshot");
        await page.locator("#btn-take-screenshot").click();
        const resp = await respPromise;
        // Accept either outcome: success ("Screenshot saved: …") or a
        // backend error surfaced as an error toast ("Screenshot failed: …").
        // Never assert success unconditionally — grim may be absent.
        if (resp.ok()) {
            await expect(
                page.locator(".toast", { hasText: "Screenshot saved:" }).first()
            ).toBeVisible();
        } else {
            await expect(
                page.locator(".toast", { hasText: "Screenshot failed:" }).first()
            ).toBeVisible();
        }
    });

    test("clear screenshots confirms and POSTs the clear endpoint", async ({ page }) => {
        await goToPage(page, "system");
        await page.locator("#btn-clear-screenshots").click();
        // Custom confirm modal (not a native dialog) — accept it explicitly.
        await expect(page.locator("#confirm-modal")).toHaveClass(/open/);
        const respPromise = postTo(page, "/api/system/screenshot/clear");
        await page.locator("#confirm-ok").click();
        const resp = await respPromise;
        expect(resp.ok()).toBeTruthy();
        // The UI toasts the backend's message (e.g. "Cleared N screenshot(s)
        // … (X MB freed)" or "No screenshots to clear"); a failed clear
        // toasts "Failed to clear screenshots" instead.
        await expect(
            page.locator(".toast", { hasText: "screenshot" }).first()
        ).toBeVisible();
    });
});