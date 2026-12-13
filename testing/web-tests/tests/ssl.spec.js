// HTTPS & Certificates card (System page) + the per-source CA dropdowns
// (Sources page).  Targets a LIVE frame: the enable-cycle test really starts
// and stops nginx on the device and really flips the iptables redirect — so
// every test restores the device state it touched (best-effort `finally`
// blocks; the cycle test force-disables HTTPS even when it fails midway).
//
// Conventions match the rest of the suite: goToPage for navigation,
// collectErrors/expectNoErrors for page faults, .toast for action feedback,
// #confirm-modal/#confirm-ok for the custom confirm dialog.
const { test, expect } = require("@playwright/test");
const { goToPage, collectErrors, expectNoErrors } = require("./helpers");
const { execFileSync } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

/**
 * Generate a throwaway self-signed certificate with openssl at runtime —
 * used as a CA stand-in.  Generated per run, never committed (it is a
 * private key, worthless as it is), and deleted with its temp dir.
 */
function makeTestCertPem(cn) {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "metixel-ssl-spec-"));
    const keyFile = path.join(dir, "key.pem");
    const crtFile = path.join(dir, "cert.pem");
    execFileSync(
        "openssl",
        [
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            keyFile,
            "-out",
            crtFile,
            "-days",
            "30",
            "-subj",
            `/CN=${cn}`,
        ],
        { stdio: "ignore" }
    );
    const pem = fs.readFileSync(crtFile, "utf8");
    fs.rmSync(dir, { recursive: true, force: true });
    return pem;
}

// The device's Flask port, bypassing port 80 entirely — the safety-net
// disables must work even when the redirect is on (port 80 then answers
// 308/https, which an untrusted browser session cannot follow).
function directBase() {
    const u = new URL(process.env.METIXEL_URL || "http://192.168.222.122");
    if (!u.port) u.port = "8080";
    return u.origin;
}

// Poll the status via the DIRECT :8080 origin, never port 80: a cycle test
// tears port 80 down (nginx start/stop + the iptables flip), and for the
// ~2-4 s of that window nothing answers :80 — polling it would race the
// teardown.  Flask on :8080 is never reconfigured by any of this.
async function apiStatus(page) {
    const resp = await page.request.get(`${directBase()}/api/ssl/status`);
    expect(resp.ok()).toBeTruthy();
    return resp.json();
}

// The toggling routes answer BEFORE the host-state flip runs (answering over
// the connection being reconfigured would lose the response), so assertions
// about nginx/iptables need to poll the status endpoint until it converges.
//
// The poll must tolerate transient request failures: the enable/disable cycle
// deliberately tears port 80 down twice (nginx start/stop + the iptables flip),
// and during those windows a status fetch can be reset or aborted mid-flight —
// the Werkzeug backend answers with ``connection: close``, and a request whose
// connection drops while the body is read surfaces as ``aborted``.  That is the
// behaviour under test, not a page fault, so a failed poll is treated as "not
// converged yet" and retried until the deadline.  A genuine failure (the
// predicate never holds) still fails with a timeout + the last status/error.
async function waitApi(page, predicate, what, timeoutMs = 30_000) {
    const deadline = Date.now() + timeoutMs;
    let lastStatus = null;
    let lastErr = null;
    while (Date.now() <= deadline) {
        try {
            lastStatus = await apiStatus(page);
            lastErr = null;
            if (predicate(lastStatus)) return lastStatus;
        } catch (err) {
            lastErr = err;
        }
        await page.waitForTimeout(500);
    }
    const detail = lastStatus
        ? JSON.stringify(lastStatus.nginx)
        : lastErr
          ? String(lastErr.message || lastErr)
          : "no successful poll";
    throw new Error(`Timed out waiting for ${what}; last: ${detail}`);
}

// The nginx systemd unit can report `active` before its worker has finished
// binding :443, so a single-shot TLS GET right after waitApi can hit
// ECONNREFUSED mid-startup.  Poll the TLS health endpoint until it answers ok
// (or the deadline passes), absorbing that startup window.  If TLS never comes
// up the loop still fails after the timeout with the last concrete error.
async function waitTlsHealth(page, url, timeoutMs = 30_000) {
    const deadline = Date.now() + timeoutMs;
    let lastErr = null;
    while (Date.now() <= deadline) {
        try {
            const resp = await page.request.get(url);
            if (resp.ok()) return resp;
            lastErr = new Error(`TLS health returned HTTP ${resp.status()}`);
        } catch (err) {
            lastErr = err;
        }
        await page.waitForTimeout(500);
    }
    throw new Error(`TLS :443 never became ready: ${lastErr ? lastErr.message : "unknown error"}`);
}

async function apiDeleteCa(page, name) {
    await page.request.delete(`/api/ssl/ca/${encodeURIComponent(name)}`);
}

async function apiUploadCa(page, name, pem) {
    const resp = await page.request.post("/api/ssl/ca-upload", {
        data: { name, pem },
    });
    expect(resp.ok(), `CA upload failed: ${resp.status()}`).toBeTruthy();
}

// The paste-PEM fields live inside <details>; open the one holding *fieldId*.
async function openPasteSection(page, fieldId) {
    const details = page.locator("details", { has: page.locator(`#${fieldId}`) });
    const summary = details.locator("summary");
    if ((await details.getAttribute("open")) === null) {
        await summary.click();
    }
    await expect(page.locator(`#${fieldId}`)).toBeVisible();
}

test.describe("https card (System page)", () => {
    test("card and controls render", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "system");
        await expect(page.locator("#page-system #card-https")).toBeVisible();
        await expect(page.locator("#cfg-https-enabled")).toBeVisible();
        await expect(page.locator("#btn-https-generate")).toBeVisible();
        await expect(page.locator("#btn-https-upload")).toBeVisible();
        await expect(page.locator("#btn-https-ca-upload")).toBeVisible();
        await expect(page.locator("#https-ca-list")).toBeVisible();
        // The redirect row is only meaningful while HTTPS is on.
        const status = await apiStatus(page);
        if (!status.https_enabled) {
            await expect(page.locator("#https-redirect-row")).toBeHidden();
        }
        expectNoErrors(errors);
    });

    test("status line and certificate info reflect the API", async ({ page }) => {
        const errors = collectErrors(page);
        await goToPage(page, "system");
        const status = await apiStatus(page);
        const line = page.locator("#https-status");
        if (status.https_enabled) {
            await expect(line).toContainText("HTTPS is on");
        } else {
            await expect(line).toContainText("HTTPS is off");
        }
        const info = page.locator("#https-cert-info");
        if (status.cert) {
            await expect(info).toContainText(status.cert.common_name);
            await expect(info).toContainText(/Valid until/);
        } else {
            await expect(info).toContainText("No certificate installed");
        }
        expectNoErrors(errors);
    });

    test("generate flow replaces the certificate (confirm dialog + cert info)", async ({
        page,
    }) => {
        const errors = collectErrors(page);
        await goToPage(page, "system");
        await page.locator("#btn-https-generate").click();
        await expect(page.locator("#confirm-modal")).toHaveClass(/open/);
        await page.locator("#confirm-ok").click();
        await expect(page.locator(".toast").first()).toContainText(/generated/i, {
            timeout: 30_000,
        });
        const status = await apiStatus(page);
        expect(status.cert, "certificate should exist after generate").toBeTruthy();
        expect(status.cert.self_signed).toBe(true);
        await expect(page.locator("#https-cert-info")).toContainText(
            status.cert.common_name
        );
        await expect(page.locator("#https-cert-info")).toContainText(/Self-signed/);
        expectNoErrors(errors);
    });
});

test.describe("CA trust store (upload in one place, select per source)", () => {
    test("paste-PEM upload lands in the card's CA list", async ({ page }) => {
        const errors = collectErrors(page);
        const caName = `spec-ca-${Date.now()}`;
        const pem = makeTestCertPem(caName);
        try {
            await goToPage(page, "system");
            await openPasteSection(page, "https-ca-pem");
            await page.locator("#https-ca-name").fill(caName);
            await page.locator("#https-ca-pem").fill(pem);
            await page.locator("#btn-https-ca-upload-pem").click();
            await expect(page.locator(".toast").first()).toContainText(
                /CA certificate uploaded/i
            );
            await expect(
                page.locator(`#https-ca-list .https-ca-delete[data-name="${caName}"]`)
            ).toBeVisible();
            // The name field was cleared for the next upload.
            await expect(page.locator("#https-ca-name")).toHaveValue("");
        } finally {
            await apiDeleteCa(page, caName).catch(() => {});
        }
        expectNoErrors(errors);
    });

    test("UI delete removes the CA (confirm dialog)", async ({ page }) => {
        const errors = collectErrors(page);
        const caName = `spec-ca-${Date.now()}`;
        await apiUploadCa(page, caName, makeTestCertPem(caName));
        try {
            await goToPage(page, "system");
            const removeBtn = page.locator(
                `#https-ca-list .https-ca-delete[data-name="${caName}"]`
            );
            await expect(removeBtn).toBeVisible();
            await removeBtn.click();
            await expect(page.locator("#confirm-modal")).toHaveClass(/open/);
            await page.locator("#confirm-ok").click();
            await expect(page.locator(".toast").first()).toContainText(/removed/i);
            await expect(removeBtn).toBeHidden();
            const listing = await (await page.request.get("/api/ssl/ca-list")).json();
            expect(listing.ca_certs.map((c) => c.name)).not.toContain(caName);
        } finally {
            await apiDeleteCa(page, caName).catch(() => {});
        }
        expectNoErrors(errors);
    });

    test("uploaded CA appears in the Immich + Google Photos dropdowns", async ({
        page,
    }) => {
        const errors = collectErrors(page);
        const caName = `spec-ca-${Date.now()}`;
        await apiUploadCa(page, caName, makeTestCertPem(caName));
        try {
            await goToPage(page, "sources");
            // The dropdowns populate asynchronously (loadCaOptions) — expect
            // the option to attach rather than assuming it is already there.
            const immich = page.locator("#cfg-immich-ca-cert");
            await expect(immich.locator(`option[value="${caName}"]`)).toBeAttached({
                timeout: 20_000,
            });
            await immich.selectOption(caName);
            await expect(immich).toHaveValue(caName);
            await expect(
                page.locator(`#cfg-gphotos-ca-cert option[value="${caName}"]`)
            ).toBeAttached({ timeout: 20_000 });
            // Nothing was saved — the config is untouched; leaving the page
            // without saving discards the transient selection.
        } finally {
            await apiDeleteCa(page, caName).catch(() => {});
        }
        expectNoErrors(errors);
    });

    test("rejecting garbage: pasting a non-certificate shows an error toast", async ({
        page,
    }) => {
        await goToPage(page, "system");
        await openPasteSection(page, "https-ca-pem");
        await page.locator("#https-ca-name").fill(`spec-bad-${Date.now()}`);
        await page.locator("#https-ca-pem").fill("this is not a certificate");
        await page.locator("#btn-https-ca-upload-pem").click();
        // The server rejects it; the card shows the backend's message as an
        // error toast ("Could not parse the CA certificate PEM: …").
        await expect(page.locator(".toast--error").first()).toContainText(
            /CA certificate/i,
            { timeout: 20_000 }
        );
    });
});

test.describe("enable cycle (real nginx + iptables hand-off)", () => {
    // With the redirect ON, port 80 answers 301 → https:// with the
    // self-signed cert, and the page's own fetches follow it.  Accepting
    // self-signed certs in THIS context keeps those transitions quiet —
    // without it every redirected fetch logs a cert error.
    test.use({ ignoreHTTPSErrors: true });

    test.afterAll(async ({ request }) => {
        // Belt-and-braces: whatever happened above, the device must be left
        // with HTTPS off (its shipped default) and nginx stopped.  Uses the
        // direct :8080 origin — port 80 may be mid-redirect/https when this
        // runs and an untrusted session cannot follow it.
        try {
            const resp = await request.get(`${directBase()}/api/ssl/status`);
            if (resp.ok()) {
                const status = await resp.json();
                if (status.https_enabled) {
                    await request.post(`${directBase()}/api/ssl/disable`, { data: {} });
                }
            }
        } catch {
            // Best effort only — nothing more we can do from here.
        }
    });

    test("toggle on → HTTPS live on :443 → toggle off → plain HTTP restored", async ({
        page,
    }) => {
        const before = await apiStatus(page);
        test.skip(before.https_enabled, "device already has HTTPS enabled — not fighting the user");
        // NOTE: no expectNoErrors() here — this test deliberately tears
        // port 80 down twice (nginx start/stop + the iptables flip), so
        // transient connection failures on the page's own fetches during the
        // ~2-4 s windows ARE the tested behaviour, not page faults.  Every
        // other test in the suite keeps the strict console/network check.
        try {
            await goToPage(page, "system");

            // Determinism: the enable POST carries whatever #cfg-https-redirect
            // shows, so a device with a persisted redirect_http_to_https=true
            // would flip port 80 into a 308→https redirect mid-cycle and block
            // the rest of the test with the connection overlay (see the note
            // below).  #https-status is rendered AFTER both checkboxes are set
            // (ssl-page.js _renderStatus), so waiting for it rules out the
            // load race; setting .checked programmatically fires no change
            // event, so no stray /ssl/redirect call is made and the enable
            // carries redirect=false regardless of the persisted preference.
            await expect(page.locator("#https-status")).toContainText(/HTTPS is off/, {
                timeout: 20_000,
            });
            await page.locator("#cfg-https-redirect").evaluate((el) => {
                el.checked = false;
            });

            // -- Enable via the checkbox (auto-generates a cert if needed) ----
            await page.locator("#cfg-https-enabled").check();
            await expect(page.locator(".toast").first()).toContainText(/HTTPS enabled/i, {
                timeout: 60_000,
            });
            await expect(page.locator("#https-status")).toContainText("HTTPS is on");
            await expect(page.locator("#https-redirect-row")).toBeVisible();

            const status = await waitApi(
                page,
                (s) => s.https_enabled === true && s.nginx.active === true && s.nginx.site_enabled === true,
                "nginx active + site enabled after enable"
            );
            expect(status.nginx.installed, "nginx-light must be installed").toBe(true);

            // The dashboard is still served — now through nginx on port 80.
            const health = await page.request.get("/api/health");
            expect(health.ok()).toBeTruthy();
            // ...and over TLS on 443 (self-signed accepted by this context).
            // Polled: the nginx unit can report active before :443 is bound.
            const httpsBase = page.url().replace(/^http:/, "https:");
            const tlsHealth = await waitTlsHealth(page, new URL("/api/health", httpsBase).href);
            expect(tlsHealth.ok(), "dashboard must be served over TLS :443").toBeTruthy();

            // NOTE: the HTTP→HTTPS redirect is deliberately NOT toggled here.
            // With the redirect on, this page's own fetches follow 301s into
            // https:// — and a browser that has not accepted the self-signed
            // cert rejects them, which raises the SPA's connection overlay and
            // blocks further clicks (correct behaviour, wrong venue: a real
            // user accepts the cert once).  The redirect's 301 behaviour is
            // covered end-to-end by testing/functional/test_ssl.py instead.

            // -- Disable via the checkbox (confirm dialog) --------------------
            await page.locator("#cfg-https-enabled").uncheck();
            await expect(page.locator("#confirm-modal")).toHaveClass(/open/, {
                timeout: 20_000,
            });
            await page.locator("#confirm-ok").click();
            await expect(page.locator(".toast").first()).toContainText(/HTTPS disabled/i, {
                timeout: 60_000,
            });
            await expect(page.locator("#https-status")).toContainText("HTTPS is off");
            await expect(page.locator("#https-redirect-row")).toBeHidden();

            const after = await waitApi(
                page,
                (s) => s.https_enabled === false && s.nginx.active === false,
                "nginx stopped after disable"
            );
            expect(after.https_enabled).toBe(false);
        } finally {
            // Guarantee restoration even when the test failed midway — via
            // the direct :8080 origin (port 80 may be mid-redirect/https).
            const now = await page.request
                .get(`${directBase()}/api/ssl/status`)
                .then((r) => (r.ok() ? r.json() : null))
                .catch(() => null);
            if (now && now.https_enabled) {
                await page.request
                    .post(`${directBase()}/api/ssl/disable`, { data: {} })
                    .catch(() => {});
            }
        }
    });
});