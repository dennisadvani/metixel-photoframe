// File log level: the System card's #cfg-log-level select (saved via
// btn-save-system, which PUTs /api/config/system and POSTs /api/logs/level).
// The persistence shape follows testing/functional/test_config.py:214:
// POST /api/logs/level {"level": …} then GET /api/config/system must report
// the new log_level.  Non-destructive: the original level is restored.
const { test, expect } = require("@playwright/test");
const { goToPage, collectErrors, expectNoErrors } = require("./helpers");

async function currentLogLevel(page) {
    const resp = await page.request.get("/api/config/system");
    expect(resp.ok()).toBeTruthy();
    return (await resp.json()).log_level || "NONE";
}

async function postLogLevel(page, level) {
    const resp = await page.request.post("/api/logs/level", { data: { level } });
    expect(resp.ok()).toBeTruthy();
    const body = await resp.json();
    expect(body.status).toBe("ok");
    expect(body.level).toBe(level);
    return body;
}

test.describe("log level", () => {
    test("system card offers the documented log levels", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "system");
        const values = await page.locator("#cfg-log-level option").evaluateAll((opts) =>
            opts.map((o) => o.value)
        );
        expect(values).toEqual(["DEBUG", "INFO", "WARNING", "ERROR", "NONE"]);
        expectNoErrors(errors);
    });

    test("changing the level via the API persists to config", async ({ page }) => {
        const original = await currentLogLevel(page);
        const sentinel = original === "INFO" ? "WARNING" : "INFO";
        try {
            await postLogLevel(page, sentinel);
            expect(await currentLogLevel(page)).toBe(sentinel);
        } finally {
            await postLogLevel(page, original);
            expect(await currentLogLevel(page)).toBe(original);
        }
    });

    test("invalid level is rejected and the config is untouched", async ({ page }) => {
        const original = await currentLogLevel(page);
        const resp = await page.request.post("/api/logs/level", { data: { level: "CHATTY" } });
        expect(resp.ok()).toBeFalsy();
        expect(await currentLogLevel(page)).toBe(original);
    });

    test("changing the select and saving persists the level", async ({ page }) => {
        const original = await currentLogLevel(page);
        const sentinel = original === "INFO" ? "WARNING" : "INFO";
        try {
            await goToPage(page, "system");
            await expect(page.locator("#cfg-log-level")).toHaveValue(original);
            await page.locator("#cfg-log-level").selectOption(sentinel);
            // The save handler PUTs /api/config/system first, then POSTs
            // /api/logs/level — wait for both before judging persistence.
            const configPut = page.waitForResponse(
                (r) => r.url().includes("/api/config/system") && r.request().method() === "PUT"
            );
            const levelPost = page.waitForResponse(
                (r) => r.url().includes("/api/logs/level") && r.request().method() === "POST"
            );
            await page.locator("#btn-save-system").click();
            expect((await configPut).ok()).toBeTruthy();
            expect((await levelPost).ok()).toBeTruthy();
            expect(await currentLogLevel(page)).toBe(sentinel);
        } finally {
            // Restore through the API path and confirm via the API first,
            // then reload fully so the select is re-read from config rather
            // than left holding the sentinel from the previous interaction.
            await postLogLevel(page, original);
            expect(await currentLogLevel(page)).toBe(original);
            await page.reload();
            await expect(page.locator("#cfg-log-level")).toHaveValue(original);
        }
    });
});