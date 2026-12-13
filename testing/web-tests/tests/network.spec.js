// Network page: live status cross-checked against the API + the Wi-Fi country
// field.  Scan-for-networks and AP-mode toggles are NOT clicked (real
// radio/AP side effects).
const { test, expect } = require("@playwright/test");
const { goToPage, collectErrors, expectNoErrors } = require("./helpers");

test.describe("network", () => {
    test("page loads with live status", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "network");

        // Cross-check the rendered blurb against the SAME endpoint the page
        // consumes, so the assertion reflects the frame's ACTUAL connectivity
        // instead of merely "something populated".  A populated-only check
        // (not.toHaveText(/Loading/)) would pass even if the status never
        // carried real data — e.g. a broken endpoint leaving a placeholder.
        const status = await page.evaluate(() =>
            fetch("/api/network/status")
                .then((r) => (r.ok ? r.json() : null))
                .catch(() => null)
        );
        expect(status, "/api/network/status must answer").not.toBeNull();

        const blurb = page.locator("#network-status");
        await expect(blurb).not.toHaveText(/Loading/);
        // The API-failure fallback must never render while the API is up.
        await expect(blurb).not.toHaveText("Unable to get network status");

        // Mirror network-page.js's render branches: the blurb must AGREE with
        // the payload, in whichever connectivity state the frame is in.
        if (status.connected && status.interface_type === "ethernet") {
            await expect(blurb).toContainText("Connected via Ethernet");
        } else if (status.connected) {
            await expect(blurb).toContainText(status.ssid || "Unknown");
        } else {
            await expect(blurb).toContainText(
                /Not connected|No WiFi networks configured|WiFi is disabled/
            );
        }

        await expect(page.locator("#btn-network-scan")).toBeVisible();
        await expect(page.locator("#cfg-wifi-country")).toBeVisible();
        await expect(page.locator("#btn-save-wifi-country")).toBeVisible();
        expectNoErrors(errors);
    });
});
