// SPDX-License-Identifier: Apache-2.0
// SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors

/**
 * Google Photos sync module (Sources page).
 *
 * Mirrors every configured shared album.  The card lists one row per album —
 * share-link input, Save, X — like the Local Folders watch paths: paste a
 * link, press Save (which tests it against Google and persists the row), and
 * the X removes an album plus its downloaded photos after a confirmation.
 * The bottom Save button owns the global settings (master enable, strict
 * sync, interval, sync directory).
 */

import {
    apiGet,
    apiLastError,
    apiPost,
    apiPut,
    confirmDialog,
    escapeHtml,
    setButtonBusy,
    setChecked,
    setValue,
    showToast,
    timeAgo
} from "./core.js";

import { loadMedia } from "./media-page.js";
import { loadCaOptions, whenCaOptionsReady } from "./ssl-page.js";

    var _bound = false;
    var _syncPollTimer = null;
    var _syncWasActive = false;
    var _syncRestoreBtn = null;   // setButtonBusy restore fn for Sync Now
    var _lastStatus = null;       // most recent /google-photos/status payload
    // A manual sync is "running" from the click until either a poll has seen
    // it in progress or last_sync advances past what it was at the click — the
    // backend runs a network check before it writes its first progress file,
    // so the first poll can land before there is anything to see.
    var _syncSeen = false;
    var _syncStartedAt = 0;        // Date.now() at the click
    var _syncBaselineFinished = 0; // last_sync.finished_at at the click
    var SYNC_START_GRACE_MS = 30000;
    // Saved album rows, as the backend stores them:
    // {url, album_key, title}.  Rows the user added but never saved live
    // only in the DOM and are not part of this model.
    var _savedAlbums = [];

    // -- Polling --------------------------------------------------------------

    function startSyncPolling() {
        if (_syncPollTimer) return;
        function _poll() {
            _syncPollTimer = setTimeout(async function () {
                await refreshStatus();
                _poll();
            }, 1500);
        }
        _poll();
    }

    function stopSyncPolling() {
        if (_syncPollTimer) {
            clearTimeout(_syncPollTimer);
            _syncPollTimer = null;
        }
        var cancelBtn = document.getElementById("btn-gphotos-cancel-sync");
        if (cancelBtn) cancelBtn.classList.add("hidden");
        var progressDiv = document.getElementById("gphotos-progress");
        if (progressDiv) progressDiv.classList.add("hidden");
    }

    // -- Rendering ------------------------------------------------------------

    function _toggleInterval(enabled) {
        var el = document.getElementById("gphotos-interval-group");
        if (el) el.style.display = enabled ? "" : "none";
    }

    /** Refresh the status card (last sync + live progress); returns the payload. */

    async function refreshStatus() {
        var statusEl = document.getElementById("gphotos-sync-status");
        var textEl = document.getElementById("gphotos-status-text");
        var detailEl = document.getElementById("gphotos-status-detail");
        var errorsEl = document.getElementById("gphotos-errors");
        var progressDiv = document.getElementById("gphotos-progress");
        var cancelBtn = document.getElementById("btn-gphotos-cancel-sync");
        if (!statusEl || !textEl || !detailEl) return;

        var data = await apiGet("/google-photos/status");
        if (!data) return null;
        _lastStatus = data;

        // ── Live progress ──────────────────────────────────────────
        var prog = data.progress;
        if (prog && prog.syncing) {
            _syncSeen = true;
            if (progressDiv) progressDiv.classList.remove("hidden");
            if (cancelBtn) cancelBtn.classList.remove("hidden");

            var phaseText = {
                "starting": "Starting…",
                "fetching_album": "Reading the shared album…",
                "downloading": "Downloading",
                "cleaning": "Cleaning up…",
                "cancelled": "Cancelled",
                "error": "Error",
            }[prog.phase || ""] || (prog.phase || "");
            if (prog.album) phaseText += " — " + prog.album;

            var phaseEl = document.getElementById("gphotos-progress-phase");
            if (phaseEl) phaseEl.textContent = phaseText;

            var countEl = document.getElementById("gphotos-progress-count");
            if (countEl) countEl.textContent = prog.total > 0 ? prog.processed + " / " + prog.total : "";

            var barEl = document.getElementById("gphotos-progress-bar");
            if (barEl) {
                barEl.style.width = prog.total > 0
                    ? Math.round(prog.processed / prog.total * 100) + "%"
                    : "0%";
            }

            var fileEl = document.getElementById("gphotos-current-file");
            if (fileEl) fileEl.textContent = prog.current_file || "";

            _syncWasActive = true;
        } else {
            if (progressDiv) progressDiv.classList.add("hidden");
            if (cancelBtn) cancelBtn.classList.add("hidden");

            if (_syncWasActive && _syncIsOver(data)) {
                _syncWasActive = false;
                stopSyncPolling();
                if (_syncRestoreBtn) { _syncRestoreBtn(); _syncRestoreBtn = null; }
                // New files mean new media — refresh the library view.
                if (typeof loadMedia === "function") loadMedia();
            }
        }

        // ── Last result ───────────────────────────────────────────
        statusEl.classList.remove("hidden");

        if (data.status === "never_run" || !data.last_sync) {
            textEl.textContent = "Never run";
            textEl.style.color = "var(--text-muted)";
            detailEl.textContent = "";
            if (errorsEl) { errorsEl.classList.add("hidden"); errorsEl.innerHTML = ""; }
            return data;
        }

        var s = data.last_sync;
        var ago = timeAgo(s.finished_at) || "just now";

        var hasCancel = s.errors && s.errors.some(function (e) { return e.indexOf("Cancelled") >= 0; });

        if (s.success) {
            textEl.textContent = ago + " — Success";
            textEl.style.color = "var(--text)";
        } else if (hasCancel) {
            textEl.textContent = ago + " — Cancelled";
            textEl.style.color = "var(--text-muted)";
        } else {
            textEl.textContent = ago + " — Completed with errors";
            textEl.style.color = "#f0a030";
        }

        var albums = s.albums || [];
        var parts = [];
        if (albums.length === 1 && albums[0].title) parts.push("“" + albums[0].title + "”");
        if (albums.length > 1) parts.push(albums.length + " albums");
        if (s.total_remote > 0) parts.push(s.total_remote + " in albums");
        if (s.downloaded > 0) parts.push(s.downloaded + " downloaded");
        if (s.skipped > 0) parts.push(s.skipped + " already here");
        if (s.deleted > 0) parts.push(s.deleted + " deleted");
        if (s.deferred > 0) parts.push(s.deferred + " deferred");
        if (s.duration_seconds) parts.push("took " + s.duration_seconds + "s");
        detailEl.textContent = parts.join(" · ");

        if (errorsEl) {
            var realErrors = (s.errors || []).filter(function (e) { return e.indexOf("Cancelled") < 0; });
            if (realErrors.length > 0) {
                errorsEl.classList.remove("hidden");
                errorsEl.innerHTML = realErrors.map(function (e) { return "<li>" + escapeHtml(e) + "</li>"; }).join("");
            } else {
                errorsEl.classList.add("hidden");
                errorsEl.innerHTML = "";
            }
        }
        return data;
    }

    /** True once a sync started by this page has demonstrably finished. */

    function _syncIsOver(data) {
        if (_syncSeen) return true;
        var finished = (data && data.last_sync && data.last_sync.finished_at) || 0;
        if (finished > _syncBaselineFinished) return true;
        // Never saw it start and nothing new was recorded: give it a while,
        // then assume the thread died before writing anything.
        return Date.now() - _syncStartedAt > SYNC_START_GRACE_MS;
    }

    // -- Actions --------------------------------------------------------------

    /** Kick off a background sync of every configured album. */

    async function _startSync(opts) {
        var btn = document.getElementById("btn-gphotos-sync-now");

        // The route refuses an unconfigured sync with a 400 whose message
        // apiLastError() carries, so no pre-flight status request is needed.
        _syncRestoreBtn = setButtonBusy(btn, "Syncing…");
        _syncBaselineFinished =
            (_lastStatus && _lastStatus.last_sync && _lastStatus.last_sync.finished_at) || 0;
        _syncSeen = false;
        _syncStartedAt = Date.now();

        var result = await apiPost("/google-photos/sync", {});
        if (result && result.status === "started") {
            if (!opts || !opts.silent) showToast("Sync started — check status below", "info");
            _syncWasActive = true;  // sync may finish before the first poll
            startSyncPolling();
            return true;
        }
        if (result && result.status === "already_running") {
            // Not a failure: the backend's own poll cycle got there first, and its result is
            // about to land.  Saying so beats both a red error toast and waiting for a sync
            // that was never started.
            if (!opts || !opts.silent) showToast("A sync is already running", "info");
            _syncWasActive = true;
            startSyncPolling();
            return true;
        }
        showToast(
            "Could not start sync: " +
                ((result && (result.error || result.message)) || apiLastError() || "unknown error"),
            "error",
            5000
        );
        if (_syncRestoreBtn) { _syncRestoreBtn(); _syncRestoreBtn = null; }
        return false;
    }

    // -- Album rows -------------------------------------------------------------

    /** Re-render the saved-album rows from the model. */

    function renderAlbums() {
        var list = document.getElementById("gphotos-albums-list");
        if (!list) return;
        list.innerHTML = "";
        _savedAlbums.forEach(function (entry) {
            addAlbumRow(entry);
        });
    }

    /**
     * Append one album row to the list.
     * @param {object|null} entry - saved row {url, album_key, title},
     *   or null for a fresh unsaved row.
     * @param {boolean} [focus] - focus the link input (for new rows).
     */

    function _styleRemoveButton(btn, saved) {
        btn.className = saved
            ? "btn--danger btn--sm gphotos-album-remove"
            : "btn--secondary btn--sm gphotos-album-remove";
        btn.title = saved
            ? "Remove this album and its downloaded photos"
            : "Discard this unsaved album";
    }

    function addAlbumRow(entry, focus) {
        var list = document.getElementById("gphotos-albums-list");
        if (!list) return;

        var row = document.createElement("div");
        row.className = "gphotos-album-row";
        row.style.cssText = "display:flex;gap:0.35rem;align-items:center;margin-bottom:0.35rem";

        // Share-link input
        var input = document.createElement("input");
        input.type = "url";
        input.value = entry ? entry.url || "" : "";
        input.placeholder = "https://photos.app.goo.gl/…";
        input.style.cssText = "flex:1;min-width:140px;padding:0.3rem 0.5rem;border:1px solid var(--border);border-radius:4px;background:var(--bg);color:var(--text);font-size:0.82rem";

        // Save (test + persist this row)
        var saveBtn = document.createElement("button");
        saveBtn.type = "button";
        saveBtn.className = "btn--secondary btn--sm gphotos-album-save";
        saveBtn.textContent = "Save";
        saveBtn.title = "Test this share link and save the album";

        // Remove — always present, but two different animals: an UNSAVED row
        // gets a plain discard X (drops the row, no confirm, nothing on disk),
        // a SAVED row gets the danger X that confirms and deletes the album's
        // folder through the API.
        var removeBtn = document.createElement("button");
        removeBtn.type = "button";
        removeBtn.innerHTML = '<span class="material-symbols-outlined" style="font-size:0.9rem;vertical-align:middle">close</span>';
        removeBtn.className = "btn--secondary btn--sm gphotos-album-remove";
        _styleRemoveButton(removeBtn, Boolean(entry && entry.album_key));

        // Inline result / error text
        var status = document.createElement("span");
        status.className = "gphotos-album-status text-[0.72rem] text-text-muted";
        status.style.cssText = "flex-shrink:1;min-width:0";
        if (entry && entry.title) {
            status.textContent = "“" + entry.title + "”";
        }

        row.appendChild(input);
        row.appendChild(saveBtn);
        row.appendChild(removeBtn);
        row.appendChild(status);
        list.appendChild(row);

        // Remember the saved model entry so the X knows whether this row is
        // saved (danger variant) and the bottom Save can re-send it.
        row._albumEntry = entry || null;

        saveBtn.addEventListener("click", function () {
            _saveAlbumRow(row);
        });
        removeBtn.addEventListener("click", function () {
            // Read the entry at CLICK time: saving the row upgrades it in
            // place (row._albumEntry), and the handler must see that.
            _removeAlbumRow(row, row._albumEntry);
        });
        if (focus) input.focus();
    }

    /** Test a row's share link and, on success, persist it as a saved row. */

    async function _saveAlbumRow(row) {
        var input = row.querySelector("input[type=url]");
        var statusEl = row.querySelector(".gphotos-album-status");
        var saveBtn = row.querySelector(".gphotos-album-save");
        var url = (input && input.value ? input.value : "").trim();
        if (!url) {
            if (statusEl) {
                statusEl.textContent = "Paste the album's share link first";
                statusEl.style.color = "var(--danger)";
            }
            return;
        }

        var restore = setButtonBusy(saveBtn, "Saving…");
        if (statusEl) {
            statusEl.textContent = "Testing…";
            statusEl.style.color = "";
        }
        // The route always answers 200 once the body is valid: an upstream
        // failure comes back as {ok:false, error} rather than a 502 the
        // API layer would mistake for OUR backend being down.
        // Let the CA dropdown finish populating so the probe uses the
        // selected CA instead of a transient empty value.
        await whenCaOptionsReady("cfg-gphotos-ca-cert");
        var data = await apiPost("/google-photos/test-connection", {
            shared_album_url: url,
            ssl_ca_cert: document.getElementById("cfg-gphotos-ca-cert")?.value || "",
            ssl_relaxed: document.getElementById("cfg-gphotos-ssl-relaxed")?.checked || false,
        });
        restore();
        if (!data || !data.ok) {
            var msg = (data && data.error) || apiLastError() || "Request failed";
            if (statusEl) {
                statusEl.textContent = msg;
                statusEl.style.color = "var(--danger)";
            }
            showToast("Connection failed: " + msg, "error", 6000);
            return;
        }

        var entry = {
            url: url,
            album_key: data.album_key || "",
            title: data.title || "",
        };

        // The same album pasted under a second link form would mirror twice
        // into one folder — refuse it.
        var duplicate = _savedAlbums.find(function (a) {
            return a.url !== url && entry.album_key && a.album_key === entry.album_key;
        });
        if (duplicate) {
            if (statusEl) {
                statusEl.textContent = "This album is already in the list";
                statusEl.style.color = "var(--danger)";
            }
            showToast("That album is already saved", "error", 5000);
            return;
        }

        var replaced = false;
        _savedAlbums = _savedAlbums.map(function (a) {
            if (a.url !== url) return a;
            replaced = true;
            return entry;
        });
        if (!replaced) _savedAlbums.push(entry);

        var saved = await apiPut("/config/sync", { google_photos: { albums: _savedAlbums } });
        if (!saved) {
            if (statusEl) {
                statusEl.textContent = apiLastError() || "Failed to save";
                statusEl.style.color = "var(--danger)";
            }
            return;
        }

        // From here on the row is saved: the X becomes the danger variant.
        row._albumEntry = entry;
        _styleRemoveButton(row.querySelector(".gphotos-album-remove"), true);
        if (statusEl) {
            statusEl.textContent = data.message || "Saved";
            statusEl.style.color = "var(--text)";
        }
        showToast("Album saved!", "success");
    }

    /** Remove a row: confirm for saved albums, plain drop for unsaved ones. */

    async function _removeAlbumRow(row, entry) {
        if (!entry || !entry.album_key) {
            // Never saved: nothing on disk, nothing to confirm.
            row.remove();
            return;
        }
        var ok = await confirmDialog(
            "Remove “" + (entry.title || entry.url) + "”?\n\n" +
                "This deletes the album's downloaded photos from the frame " +
                "and removes the row. The photos stay in Google Photos.",
            { title: "Remove album?", okText: "Remove", danger: true }
        );
        if (!ok) return;

        var result = await apiPost("/google-photos/remove-album", { album_key: entry.album_key });
        if (result && result.status === "ok") {
            _savedAlbums = _savedAlbums.filter(function (a) {
                return a.album_key !== entry.album_key;
            });
            row.remove();
            showToast(
                "Album removed — " + (result.deleted_files || 0) + " file(s) deleted",
                "info"
            );
        } else {
            showToast(
                "Could not remove album: " +
                    ((result && (result.error || result.message)) || apiLastError() || "unknown error"),
                "error",
                6000
            );
        }
    }

    async function loadGooglePhotos() {
        var config = await apiGet("/config");
        if (!config) return;

        var cfg = (config.sync && config.sync.google_photos) || {};
        setChecked("cfg-gphotos-enabled", cfg.enabled || false);
        setValue("cfg-gphotos-sync-dir", cfg.sync_dir || "media/sync/google_photos/");
        setValue("cfg-gphotos-interval", ((cfg.poll_interval_seconds || 21600) / 3600).toFixed(1));
        setChecked("cfg-gphotos-strict", cfg.strict_sync !== false);
        // CA certificate dropdown (uploaded under System → Security → HTTPS).
        loadCaOptions("cfg-gphotos-ca-cert", cfg.ssl_ca_cert || "");
        setChecked("cfg-gphotos-ssl-relaxed", cfg.ssl_relaxed === true);
        _toggleInterval(cfg.enabled || false);
        _savedAlbums = Array.isArray(cfg.albums)
            ? cfg.albums.filter(function (a) { return a && a.url; })
            : [];
        renderAlbums();

        // Resume polling if a sync is already running.
        var statusData = await refreshStatus();
        if (statusData && statusData.progress && statusData.progress.syncing) {
            _syncWasActive = true;
            startSyncPolling();
        }

        if (_bound) return;
        _bound = true;

        document.getElementById("cfg-gphotos-enabled")?.addEventListener("change", function () {
            _toggleInterval(this.checked);
        });

        document.getElementById("btn-add-gphotos-album")?.addEventListener("click", function () {
            addAlbumRow(null, true);
        });

        // -- Save Settings --
        document.getElementById("btn-save-gphotos")?.addEventListener("click", async function () {
            var restore = setButtonBusy(this, "Saving…");
            // Wait for the CA dropdown to populate — saving before it
            // resolves would collect "" and wipe the saved selection.
            await whenCaOptionsReady("cfg-gphotos-ca-cert");
            var result = await apiPut("/config/sync", {
                google_photos: {
                    enabled: document.getElementById("cfg-gphotos-enabled").checked,
                    sync_dir: document.getElementById("cfg-gphotos-sync-dir").value,
                    strict_sync: document.getElementById("cfg-gphotos-strict").checked,
                    poll_interval_seconds:
                        Math.round(parseFloat(document.getElementById("cfg-gphotos-interval").value) * 3600) || 21600,
                    albums: _savedAlbums,
                    ssl_ca_cert: document.getElementById("cfg-gphotos-ca-cert")?.value || "",
                    ssl_relaxed: document.getElementById("cfg-gphotos-ssl-relaxed")?.checked || false,
                },
            });
            restore();
            showToast(
                result ? "Google Photos settings saved!" : "Failed to save Google Photos settings",
                result ? "success" : "error"
            );
        });

        // -- Sync Now --
        document.getElementById("btn-gphotos-sync-now")?.addEventListener("click", async function () {
            await _startSync({ silent: false });
        });

        // -- Cancel Sync --
        document.getElementById("btn-gphotos-cancel-sync")?.addEventListener("click", async function () {
            var result = await apiPost("/google-photos/cancel", {});
            if (result && result.status === "ok") {
                showToast("Cancelling sync…", "info");
            }
        });
    }

export { loadGooglePhotos };