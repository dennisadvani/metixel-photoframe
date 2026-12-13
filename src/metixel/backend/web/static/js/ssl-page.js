// SPDX-License-Identifier: Apache-2.0
// SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors

/**
 * HTTPS & Certificates card module (System page).
 *
 * Owns the dashboard's inbound TLS (nginx reverse proxy: enable/disable,
 * HTTP→HTTPS redirect, server certificate upload/generation) and the
 * outbound trust store (uploaded CA certificates that the Immich / Google
 * Photos sources can select).  Host-side effects are applied by the backend
 * (scripts/nginx_apply.sh) — this module only talks to /api/ssl/*.
 *
 * The CA list is also read by the source cards (sync-page.js,
 * google-photos-page.js) via loadCaOptions(), which they call when their
 * own pages load, and via whenCaOptionsReady(), which their Save/Test
 * handlers await so a transient empty dropdown can never wipe the saved
 * CA selection.
 */

import {
    apiGet,
    apiPost,
    confirmDialog,
    escapeHtml,
    setButtonBusy,
    setChecked,
    showToast
} from "./core.js";

    // -- State ---------------------------------------------------------------

    /** @type {boolean} */
    var _bound = false;

    // -- Rendering ------------------------------------------------------------

    /** Render the server-certificate info block. */
    function _renderCertInfo(cert, httpsEnabled) {
        var el = document.getElementById("https-cert-info");
        if (!el) return;
        if (!cert) {
            el.innerHTML =
                '<span class="text-text-muted">No certificate installed' +
                (httpsEnabled ? "" : " — one is generated automatically when HTTPS is enabled") +
                ".</span>";
            return;
        }
        if (cert.error) {
            el.innerHTML =
                '<span style="color:var(--danger)">' + escapeHtml(cert.error) + "</span>";
            return;
        }
        var expires = cert.not_after ? cert.not_after.slice(0, 10) : "?";
        var rows = [];
        rows.push("<strong>" + escapeHtml(cert.common_name || "(no CN)") + "</strong>");
        if (cert.issuer && cert.issuer !== cert.subject) {
            rows.push('<span class="text-text-muted">Issued by ' + escapeHtml(cert.issuer) + "</span>");
        }
        rows.push(
            '<span class="text-text-muted">Valid until ' +
                escapeHtml(expires) +
                (cert.days_left != null ? " (" + cert.days_left + " days)" : "") +
                "</span>"
        );
        if (cert.self_signed) {
            rows.push(
                '<span style="color:#f0a030">Self-signed — browsers will show a security warning</span>'
            );
        }
        if (cert.expired) {
            rows.push('<span style="color:var(--danger)">EXPIRED</span>');
        }
        el.innerHTML = rows.join("<br>");
    }

    /** Render the nginx/HTTPS state line + toggle availability. */
    function _renderStatus(status) {
        var enabled = !!(status && status.https_enabled);
        setChecked("cfg-https-enabled", enabled);
        setChecked("cfg-https-redirect", !!(status && status.redirect_http_to_https));

        var redirectRow = document.getElementById("https-redirect-row");
        if (redirectRow) redirectRow.style.display = enabled ? "" : "none";

        var info = document.getElementById("https-status");
        if (info) {
            if (!enabled) {
                info.textContent = "HTTPS is off — the dashboard is served over plain HTTP on port 80.";
            } else {
                var nginx = status.nginx || {};
                var parts = ["HTTPS is on — https://&lt;frame&gt;/ (port 443)"];
                if (status.redirect_http_to_https) {
                    parts.push("port 80 redirects to HTTPS");
                } else {
                    parts.push("port 80 also serves HTTP");
                }
                if (!nginx.installed) {
                    parts.push('<span style="color:#f0a030">nginx is not installed yet</span>');
                } else if (!nginx.active) {
                    parts.push('<span style="color:var(--danger)">nginx is not running</span>');
                }
                info.innerHTML = parts.join(" · ");
            }
        }
        _renderCertInfo(status && status.cert, enabled);
    }

    /** Render the uploaded-CA list. */
    function _renderCaList(caCerts) {
        var el = document.getElementById("https-ca-list");
        if (!el) return;
        if (!caCerts || !caCerts.length) {
            el.innerHTML =
                '<span class="text-text-muted text-[0.8rem]">None uploaded.</span>';
            return;
        }
        var html = caCerts
            .map(function (ca) {
                var detail = ca.error
                    ? escapeHtml(ca.error)
                    : escapeHtml(ca.subject || ca.name) +
                      (ca.not_after ? " · until " + escapeHtml(ca.not_after.slice(0, 10)) : "");
                return (
                    '<div class="flex items-center justify-between gap-2 py-1" style="border-bottom:1px solid var(--border)">' +
                    '<div class="min-w-0">' +
                    '<div class="text-[0.82rem] text-text-secondary">' + escapeHtml(ca.name) + "</div>" +
                    '<div class="text-[0.72rem] text-text-muted truncate">' + detail + "</div>" +
                    "</div>" +
                    '<button class="btn--danger btn--sm https-ca-delete" data-name="' +
                    escapeHtml(ca.name) +
                    '" type="button">Remove</button>' +
                    "</div>"
                );
            })
            .join("");
        el.innerHTML = html;
    }

    /** Fetch + render the CA list (also used to refresh after uploads). */
    async function _refreshCaList() {
        var data = await apiGet("/ssl/ca-list");
        if (data && Array.isArray(data.ca_certs)) {
            _renderCaList(data.ca_certs);
        }
    }

    /** Fetch + render the full status. */
    async function _refreshStatus() {
        var status = await apiGet("/ssl/status");
        if (status) _renderStatus(status);
    }

    /**
     * Re-poll the status card while an async host-state apply converges.
     *
     * The /ssl/* toggles answer BEFORE nginx/iptables move (answering over the
     * connection they reconfigure would lose the response), so the card the
     * toggle just rendered can be a few seconds stale.  A short re-poll ladder
     * converges it visibly without the user touching anything.
     */
    function _repollStatus() {
        [1500, 4000, 8000].forEach(function (delay) {
            setTimeout(function () {
                _refreshStatus();
            }, delay);
        });
    }

    // -- Public helper: populate a source's CA <select> ------------------------

    /** In-flight (or completed) CA-list loads, keyed by select id. */
    var _caLoads = {};

    /**
     * Populate a CA-certificate <select> with the uploaded CAs and select
     * *currentName*.  Callers may ignore the promise (fire-and-forget at
     * render time), but it is recorded so :func:`whenCaOptionsReady` can
     * gate Save/Test buttons — reading the select before this resolves
     * collects "" and would wipe the saved selection.
     */
    function loadCaOptions(selectId, currentName) {
        var promise = _loadCaOptions(selectId, currentName);
        _caLoads[selectId] = promise;
        return promise;
    }

    /**
     * Resolves once the CA options for *selectId* have been populated (or
     * immediately if none were ever requested).  apiGet never rejects, so
     * awaiting this is always safe.
     */
    function whenCaOptionsReady(selectId) {
        return _caLoads[selectId] || Promise.resolve();
    }

    async function _loadCaOptions(selectId, currentName) {
        var select = document.getElementById(selectId);
        if (!select) return;
        var data = await apiGet("/ssl/ca-list");
        var certs = (data && data.ca_certs) || [];
        var html = '<option value="">System default</option>';
        certs.forEach(function (ca) {
            html +=
                '<option value="' +
                escapeHtml(ca.name) +
                '">' +
                escapeHtml(ca.name) +
                "</option>";
        });
        select.innerHTML = html;
        // Preserve the saved selection even if the file went missing.
        if (currentName) {
            var found = certs.some(function (ca) { return ca.name === currentName; });
            if (!found) {
                select.innerHTML +=
                    '<option value="' + escapeHtml(currentName) + '">' +
                    escapeHtml(currentName) + " (missing)</option>";
            }
            select.value = currentName;
        }
    }

    // -- Actions ---------------------------------------------------------------

    async function _enableHttps(checkbox) {
        // setButtonBusy replaces innerHTML — wrong for a checkbox, so just
        // disable it for the duration of the apply.
        checkbox.disabled = true;
        var redirect = !!document.getElementById("cfg-https-redirect").checked;
        var result = await apiPost("/ssl/enable", { redirect_http_to_https: redirect });
        checkbox.disabled = false;
        if (result && result.status === "ok") {
            showToast(
                "HTTPS enabled — nginx is converging (port 443 in a moment)",
                "success",
                6000
            );
        } else {
            showToast("Failed to enable HTTPS", "error");
        }
        await _refreshStatus();
        _repollStatus();
    }

    async function _disableHttps() {
        var result = await apiPost("/ssl/disable", {});
        if (result && result.status === "ok") {
            showToast("HTTPS disabled — back to plain HTTP on port 80", "success");
        } else {
            showToast("Failed to disable HTTPS", "error");
        }
        await _refreshStatus();
        _repollStatus();
    }

    async function _setRedirect(enabled) {
        var result = await apiPost("/ssl/redirect", { enabled: enabled });
        if (result && result.status === "ok") {
            showToast(
                enabled ? "Port 80 now redirects to HTTPS" : "Port 80 serves plain HTTP again",
                "success"
            );
        } else {
            showToast("Failed to update the redirect", "error");
        }
        await _refreshStatus();
        _repollStatus();
    }

    async function _generateCert() {
        var yes = await confirmDialog(
            "Replace the current server certificate with a new self-signed one? " +
                "Browsers that accepted the old certificate will warn again.",
            { title: "Generate self-signed certificate", okText: "Generate" }
        );
        if (!yes) return;
        var btn = document.getElementById("btn-https-generate");
        var restore = setButtonBusy(btn, "Generating…");
        var result = await apiPost("/ssl/generate", {});
        restore();
        if (result && result.status === "ok") {
            showToast("New self-signed certificate generated", "success");
            await _refreshStatus();
            _repollStatus();
        } else {
            showToast("Failed to generate certificate", "error");
        }
    }

    /** POST a cert/key pair (FormData or JSON) and report the outcome. */
    async function _uploadCert(body, isForm) {
        var res;
        try {
            res = await fetch("/api/ssl/upload-cert", {
                method: "POST",
                credentials: "same-origin",
                body: isForm ? body : JSON.stringify(body),
                headers: isForm ? undefined : { "Content-Type": "application/json" }
            });
        } catch (err) {
            showToast("Upload failed — backend unreachable", "error");
            return;
        }
        var data = null;
        try { data = await res.json(); } catch (e) { /* non-JSON error */ }
        if (res.ok && data && data.status === "ok") {
            var warnings = (data.warnings || []).join(" · ");
            showToast(
                "Certificate installed" + (warnings ? " — " + warnings : ""),
                warnings ? "info" : "success",
                warnings ? 8000 : 4000
            );
            await _refreshStatus();
            _repollStatus();
        } else {
            showToast(
                (data && (data.error || data.message)) || "Certificate rejected by the server",
                "error",
                8000
            );
        }
    }

    // -- File pickers -------------------------------------------------------
    //
    // Native file inputs render an OS-styled "Choose File …" button that
    // clashes with the dashboard's design language.  Each picker is instead a
    // readonly text field (showing the chosen file name) plus a small button
    // that opens the hidden native input — the same field+button shape as the
    // Cache Dir row in the System card.  Pairs: [hidden file input, text field].

    var FILE_PICK_PAIRS = [
        ["file-https-cert", "file-https-cert-name"],
        ["file-https-key", "file-https-key-name"],
        ["file-https-ca", "file-https-ca-name"],
    ];

    /** Re-sync every file-name display from its hidden file input. */
    function _syncFileLabels() {
        FILE_PICK_PAIRS.forEach(function (pair) {
            var input = document.getElementById(pair[0]);
            var label = document.getElementById(pair[1]);
            if (input && label) label.value = input.files.length ? input.files[0].name : "";
        });
    }

    async function _uploadCertFiles() {
        var certInput = document.getElementById("file-https-cert");
        var keyInput = document.getElementById("file-https-key");
        if (!certInput.files.length || !keyInput.files.length) {
            showToast("Choose both the certificate and the private key file", "error");
            return;
        }
        var btn = document.getElementById("btn-https-upload");
        var restore = setButtonBusy(btn, "Installing…");
        var form = new FormData();
        form.append("cert", certInput.files[0]);
        form.append("key", keyInput.files[0]);
        await _uploadCert(form, true);
        restore();
        certInput.value = "";
        keyInput.value = "";
        _syncFileLabels();
    }

    async function _uploadCertPem() {
        var certPem = document.getElementById("https-cert-pem").value.trim();
        var keyPem = document.getElementById("https-key-pem").value.trim();
        if (!certPem || !keyPem) {
            showToast("Paste both the certificate and the private key PEM", "error");
            return;
        }
        var btn = document.getElementById("btn-https-upload-pem");
        var restore = setButtonBusy(btn, "Installing…");
        await _uploadCert({ cert_pem: certPem, key_pem: keyPem }, false);
        restore();
    }

    async function _uploadCaFile() {
        var input = document.getElementById("file-https-ca");
        if (!input.files.length) {
            showToast("Choose a CA certificate file (.pem/.crt)", "error");
            return;
        }
        var btn = document.getElementById("btn-https-ca-upload");
        var restore = setButtonBusy(btn, "Uploading…");
        var form = new FormData();
        form.append("file", input.files[0]);
        await _postCa(form, true);
        restore();
        input.value = "";
        _syncFileLabels();
    }

    async function _uploadCaPem() {
        var name = document.getElementById("https-ca-name").value.trim();
        var pem = document.getElementById("https-ca-pem").value.trim();
        if (!name || !pem) {
            showToast("Provide both a name and the PEM text", "error");
            return;
        }
        var btn = document.getElementById("btn-https-ca-upload-pem");
        var restore = setButtonBusy(btn, "Uploading…");
        await _postCa({ name: name, pem: pem }, false);
        restore();
    }

    async function _postCa(body, isForm) {
        var res;
        try {
            res = await fetch("/api/ssl/ca-upload", {
                method: "POST",
                credentials: "same-origin",
                body: isForm ? body : JSON.stringify(body),
                headers: isForm ? undefined : { "Content-Type": "application/json" }
            });
        } catch (err) {
            showToast("Upload failed — backend unreachable", "error");
            return;
        }
        var data = null;
        try { data = await res.json(); } catch (e) { /* non-JSON error */ }
        if (res.ok && data && data.status === "ok") {
            showToast("CA certificate uploaded — select it in the source's settings", "success", 6000);
            document.getElementById("https-ca-name").value = "";
            document.getElementById("https-ca-pem").value = "";
            await _refreshCaList();
        } else {
            showToast(
                (data && (data.error || data.message)) || "CA certificate rejected",
                "error",
                8000
            );
        }
    }

    async function _deleteCa(name) {
        var yes = await confirmDialog(
            'Remove the CA certificate "' + name +
                '"? Sources selecting it fall back to system verification.',
            { title: "Remove CA certificate", okText: "Remove" }
        );
        if (!yes) return;
        var res;
        try {
            res = await fetch("/api/ssl/ca/" + encodeURIComponent(name), {
                method: "DELETE",
                credentials: "same-origin"
            });
        } catch (err) {
            showToast("Failed to remove CA certificate", "error");
            return;
        }
        var data = null;
        try { data = await res.json(); } catch (e) { /* non-JSON */ }
        if (res.ok && data && data.status === "ok") {
            var cleared = (data.cleared_references || []).join(", ");
            showToast(
                cleared
                    ? "Removed — reset the CA selection in: " + cleared
                    : "CA certificate removed",
                "success"
            );
            await _refreshCaList();
        } else {
            showToast("Failed to remove CA certificate", "error");
        }
    }

    // -- Entry point -------------------------------------------------------------

    /** Load the HTTPS card: status, certificate info and CA list; bind once. */
    async function loadHttpsCard() {
        await _refreshStatus();
        await _refreshCaList();

        if (_bound) return;
        _bound = true;

        document.getElementById("cfg-https-enabled")?.addEventListener("change", async function () {
            if (this.checked) {
                await _enableHttps(this);
            } else {
                var yes = await confirmDialog(
                    "Disable HTTPS? The dashboard goes back to plain HTTP on port 80 and nginx is stopped.",
                    { title: "Disable HTTPS", okText: "Disable" }
                );
                if (!yes) {
                    this.checked = true;
                    return;
                }
                await _disableHttps();
            }
        });

        document.getElementById("cfg-https-redirect")?.addEventListener("change", async function () {
            await _setRedirect(this.checked);
        });

        document.getElementById("btn-https-generate")?.addEventListener("click", _generateCert);
        document.getElementById("btn-https-upload")?.addEventListener("click", _uploadCertFiles);
        document.getElementById("btn-https-upload-pem")?.addEventListener("click", _uploadCertPem);
        document.getElementById("btn-https-ca-upload")?.addEventListener("click", _uploadCaFile);
        document.getElementById("btn-https-ca-upload-pem")?.addEventListener("click", _uploadCaPem);

        // File pickers: the button opens the hidden native input; the text
        // field mirrors the chosen file name.
        FILE_PICK_PAIRS.forEach(function (pair) {
            var input = document.getElementById(pair[0]);
            if (!input) return;
            document.querySelector('.btn-file-pick[data-target="' + pair[0] + '"]')
                ?.addEventListener("click", function () { input.click(); });
            input.addEventListener("change", _syncFileLabels);
        });

        document.getElementById("https-ca-list")?.addEventListener("click", async function (e) {
            var btn = e.target.closest(".https-ca-delete");
            if (btn && btn.dataset.name) await _deleteCa(btn.dataset.name);
        });
    }

    export { loadHttpsCard, loadCaOptions, whenCaOptionsReady };