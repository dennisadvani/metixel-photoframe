// SPDX-License-Identifier: Apache-2.0
// SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors

/**
 * Media Library page module. Grid rendering, filters, paging and load-more.
 */

import {
    apiGet,
    apiLastError,
    apiPost,
    apiPut,
    confirmDialog,
    escapeHtml,
    openFolderBrowser,
    setButtonBusy,
    showToast
} from "./core.js";

    // -- Media --------------------------------------------------------------

    var _mediaOffset = 0;
    var _mediaLimit = 20;
    var _mediaHasMore = false;
    var _mediaLoading = false;
    /** Guard so upload/drop bindings are attached once */
    var _mediaUploadBound = false;
    /** Guard so the upload-destination browse button is bound once. */
    var _mediaDestBound = false;
    /** Guard so the per-item "⋮" menu delegation is attached once. */
    var _mediaMenuBound = false;

    async function loadMedia() {
        _mediaOffset = 0;
        _mediaHasMore = false;
        _mediaLoading = false;

        var el = document.getElementById("media-list");
        el.innerHTML = '<p style="color:var(--text-muted)">Loading…</p>';

        var config = await apiGet("/config");

        _setupUploadDestination(config);

        // Populate folder filter dropdown from enabled watch paths only.
        // The media API only scans enabled paths, so a disabled folder
        // would always show 0 results and look broken to the user.
        if (config && config.sync && config.sync.local && config.sync.local.watch_paths) {
            var paths = config.sync.local.watch_paths;
            var sel = document.getElementById("media-filter-folder");
            if (sel) {
                // Keep the current choice across reloads (e.g. after an
                // upload) — it also decides where uploads go.
                var previous = sel.value;
                // Keep the "All folders" option
                sel.innerHTML = '<option value="">All folders</option>';
                paths.forEach(function (p) {
                    // Skip disabled watch paths (object format with enabled:false)
                    if (typeof p === "object" && p.enabled === false) return;
                    var pathVal = typeof p === "object" ? p.path : String(p);
                    if (pathVal) {
                        // Value = folder name (matches API's item.folder = root.name)
                        var folderName = pathVal.replace(/\/+$/, "").split("/").pop() || pathVal;
                        var opt = document.createElement("option");
                        opt.value = folderName;
                        opt.textContent = pathVal;
                        sel.appendChild(opt);
                    }
                });
                if (previous) sel.value = previous;
            }
        }

        await _fetchMediaPage(0);

        _bindUpload();
        _bindMediaMenus();
        _bindMediaPreview();
        _setupSambaHelp();
    }

    /** Read the current filter values from the toolbar. */
    function _currentFilters() {
        return {
            name: (document.getElementById("media-filter-name")?.value || "").trim(),
            folder: document.getElementById("media-filter-folder")?.value || "",
            type: document.getElementById("media-filter-type")?.value || ""
        };
    }

    /** Build the query string for the media list request from the filters. */
    function _mediaQueryString(offset) {
        var f = _currentFilters();
        var qs = "offset=" + offset + "&limit=" + _mediaLimit;
        if (f.name) qs += "&name=" + encodeURIComponent(f.name);
        if (f.folder) qs += "&folder=" + encodeURIComponent(f.folder);
        if (f.type) qs += "&type=" + encodeURIComponent(f.type);
        return qs;
    }

    /**
     * Trigger a server-side filtered query. Filtering happens on the backend
     * so the browser only downloads the page it displays — important on
     * low-power Pis. Resets to page 0 and re-fetches.
     */
    function _applyMediaFilters() {
        _mediaOffset = 0;
        _mediaHasMore = false;
        _fetchMediaPage(0);
    }

    /** Clear all filters and reload the full library. */
    function _clearMediaFilters() {
        var nameInput = document.getElementById("media-filter-name");
        var folderSel = document.getElementById("media-filter-folder");
        var typeSel = document.getElementById("media-filter-type");
        if (nameInput) nameInput.value = "";
        if (folderSel) folderSel.value = "";
        if (typeSel) typeSel.value = "";
        _applyMediaFilters();
    }

    /** Show a loading placeholder while a fresh (page 0) query is in flight. */
    function _showMediaLoading() {
        var el = document.getElementById("media-list");
        if (!el) return;
        el.innerHTML = '<p class="media-loading">'
            + '<span class="material-symbols-outlined upload-spin" style="font-size:1em;vertical-align:middle">sync</span>'
            + ' Loading…</p>';
    }

    async function _fetchMediaPage(offset) {
        if (_mediaLoading) return;
        _mediaLoading = true;

        var el = document.getElementById("media-list");
        // Show a visual indicator for fresh queries — filtering can take a
        // moment on the Pi (e.g. switching to Videos).
        if (offset === 0) _showMediaLoading();
        var data = await apiGet("/media/list?" + _mediaQueryString(offset));

        if (!data) {
            // API error (connection / backend down) — the connection overlay
            // shows the reconnecting banner; give a clear in-page message too.
            if (offset === 0) {
                el.innerHTML = '<p style="color:var(--danger)">Could not load the media library. Check that the backend is running and refresh the page.</p>';
            }
            _mediaLoading = false;
            return;
        }

        _mediaOffset = data.offset + data.items.length;
        _mediaHasMore = data.has_more;

        // Build summary + grid on first page
        var html = '';
        if (offset === 0) {
            var summaryParts = [];
            if (data.images) summaryParts.push(data.images + " images");
            if (data.videos) summaryParts.push(data.videos + " videos");
            html += '<p class="media-summary">'
                + (summaryParts.length ? summaryParts.join(", ") : data.total + " files") + '</p>'
                + '<div class="media-grid" id="media-grid"></div>';
            el.innerHTML = html;
        }

        var grid = document.getElementById("media-grid");
        if (!grid) {
            el.innerHTML = '<div class="media-grid" id="media-grid"></div>';
            grid = document.getElementById("media-grid");
        }

        if (!data.items || data.items.length === 0) {
            if (offset === 0) {
                var f = _currentFilters();
                var emptyMsg = "No media match the current filters.";
                if (f.folder) {
                    emptyMsg = 'No media in &quot;' + escapeHtml(f.folder)
                        + '&quot; — check the folder is enabled under Settings → Local Folders.';
                } else if (f.name || f.type) {
                    emptyMsg = "No media match the current filters — try clearing the search or type filter.";
                }
                el.innerHTML = '<p class="media-summary">0 files</p>'
                    + '<p style="color:var(--text-muted)">' + emptyMsg + '</p>'
                    + '<div class="media-grid" id="media-grid"></div>';
            }
            _mediaLoading = false;
            return;
        }

        // Render the returned page directly (already filtered server-side)
        _renderMediaBatch(grid, data.items, 0);

        // Show "Load more" button
        _updateLoadMoreButton(el);
        _mediaLoading = false;

        // Wire filter event listeners once
        _bindMediaFilters();
    }

    var _mediaFiltersBound = false;

    function _bindMediaFilters() {
        if (_mediaFiltersBound) return;
        _mediaFiltersBound = true;

        // Folder & type apply immediately on change (single discrete events).
        document.getElementById("media-filter-folder")?.addEventListener("change", function () {
            _applyMediaFilters();
        });
        document.getElementById("media-filter-type")?.addEventListener("change", function () {
            _applyMediaFilters();
        });

        // Name filter submits on Enter only — the Pi is low-power, so avoid
        // firing a request on every keystroke.
        document.getElementById("media-filter-name")?.addEventListener("keydown", function (e) {
            if (e.key === "Enter") {
                e.preventDefault();
                _applyMediaFilters();
            }
        });

        // Search button (mobile has no Enter key) and clear-filters button.
        document.getElementById("btn-media-search")?.addEventListener("click", function () {
            _applyMediaFilters();
        });
        document.getElementById("btn-media-clear")?.addEventListener("click", function () {
            _clearMediaFilters();
        });
    }

    /**
     * Keep a tile usable when its thumbnail disappears underneath it.
     *
     * The list is built with a thumbnail URL that the optimiser can delete afterwards (a cache
     * clear, a re-process).  The old handler hid the whole thumbnail box, which also removed the
     * element that hover-preview, opening the picture and rotate bind to — so the tile quietly
     * lost its interactions.  Swap in the same placeholder a media-with-no-thumbnail gets.
     */
    function _wireThumbFallback(tile) {
        var img = tile.querySelector(".media-thumb img");
        if (!img) return;
        img.addEventListener("error", function () {
            var thumb = img.parentElement;
            img.remove();
            thumb.classList.add("media-thumb--empty");
            thumb.setAttribute("title", "Thumbnail no longer available");
            thumb.innerHTML = '<span class="material-symbols-outlined">image</span>';
        });
    }

    function _renderMediaBatch(grid, items, startIdx) {
        var batchSize = 10;
        var end = Math.min(startIdx + batchSize, items.length);

        for (var i = startIdx; i < end; i++) {
            var item = items[i];
            var isVideo = item.media_type === "video";
            var thumbHtml = '';
            if (item.thumbnail_url) {
                thumbHtml = '<div class="media-thumb' + (item.preview_url ? ' media-thumb--previewable' : '') + '">'
                    + '<img src="' + escapeHtml(item.thumbnail_url) + '" alt="' + escapeHtml(item.name) + '" loading="lazy" />'
                    + '</div>';
            } else {
                // Media that exists but has no thumbnail yet — a file the pipeline has not
                // reached, or one whose thumbnail went with a cache clear.  Rendering no
                // thumbnail at all makes the grid re-flow when the picture appears, and the
                // thumbnail element is what hover-preview, opening the picture and the rotate
                // affordance hang off, so the tile silently gains and loses behaviour too.
                // Keep the geometry and say what the state is.
                thumbHtml = '<div class="media-thumb media-thumb--empty"'
                    + ' title="No thumbnail generated yet">'
                    + '<span class="material-symbols-outlined">image</span>'
                    + '</div>';
            }

            // Build type + status badges
            var badges = '';
            if (isVideo) {
                badges += ' <span class="media-badge media-badge--video">Video</span>';
            }
            if (item.transcode_status === "queued") {
                badges += ' <span class="media-badge media-badge--queued">Queued</span>';
            } else if (item.transcode_status === "transcoding") {
                badges += ' <span class="media-badge media-badge--transcoding">Transcoding</span>';
            }

            // Extract folder from relative path (e.g. "sub/folder/file.jpg" → "sub/folder/")
            // Prefer the API's `folder` field (watch folder name), then append subdirectory.
            var folderParts = [];
            if (item.folder) {
                folderParts.push(item.folder);
            }
            if (item.path) {
                var lastSlash = item.path.lastIndexOf('/');
                if (lastSlash > 0) {
                    folderParts.push(item.path.substring(0, lastSlash));
                }
            }
            var folderHtml = folderParts.length
                ? '<div class="media-folder">' + escapeHtml(folderParts.join(' › ')) + '</div>'
                : '';

            var infoText;
            if (isVideo) {
                infoText = (item.width && item.height)
                    ? item.width + '\u00d7' + item.height + ' \u00b7 ' + item.size_kb + ' KB'
                    : item.size_kb + ' KB';
            } else {
                infoText = item.width + '\u00d7' + item.height + ' \u00b7 ' + item.size_kb + ' KB';
            }
            // Per-item "⋮" menu.  Every item can be shown on the frame now;
            // images can be rotated (synced ones too — the syncers only check
            // whether a file exists, so the change sticks).  Files pulled in
            // by a sync (Immich, Google Photos) are owned by the syncer —
            // deleting one locally would be undone on the next sync — so
            // they get no Delete.
            var menuItems = '<button type="button" class="media-menu-item media-show" role="menuitem">'
                + '<span class="material-symbols-outlined">slideshow</span> Show now</button>';
            if (!isVideo) {
                menuItems += '<button type="button" class="media-menu-item media-rotate" data-direction="ccw" role="menuitem">'
                    + '<span class="material-symbols-outlined">rotate_left</span> Rotate left</button>'
                    + '<button type="button" class="media-menu-item media-rotate" data-direction="cw" role="menuitem">'
                    + '<span class="material-symbols-outlined">rotate_right</span> Rotate right</button>';
            }
            if (!item.synced) {
                menuItems += '<div class="media-menu-sep" role="separator"></div>'
                    + '<button type="button" class="media-menu-item media-menu-item--danger media-delete" role="menuitem">'
                    + '<span class="material-symbols-outlined">delete</span> Delete</button>';
            }
            var menuHtml = '<div class="media-menu">'
                + '<button type="button" class="media-menu-btn" aria-label="More actions for '
                + escapeHtml(item.name) + '" aria-haspopup="menu" aria-expanded="false" title="More actions">'
                + '<span class="media-menu-dots" aria-hidden="true"></span></button>'
                + '<div class="media-menu-dropdown" role="menu">' + menuItems + '</div></div>';

            var div = document.createElement("div");
            div.className = "media-item";
            div.setAttribute("data-name", item.name);
            div.setAttribute("data-folder", item.folder || "");
            div.setAttribute("data-path", item.path || item.name);
            div.setAttribute("data-type", item.media_type || "image");
            if (item.synced) div.setAttribute("data-synced", "1");
            if (item.preview_url) div.setAttribute("data-preview", item.preview_url);
            if (item.width && item.height) {
                div.setAttribute("data-w", item.width);
                div.setAttribute("data-h", item.height);
            }
            div.innerHTML = menuHtml
                + thumbHtml
                + '<div class="media-name">' + escapeHtml(item.name) + badges + '</div>'
                + folderHtml
                + '<div class="media-info">' + escapeHtml(infoText) + '</div>';
            grid.appendChild(div);
            _wireThumbFallback(div);
        }

        // Schedule next batch if there are more items
        if (end < items.length) {
            requestAnimationFrame(function () {
                _renderMediaBatch(grid, items, end);
            });
        }
    }

    /** Observer that auto-loads the next page when "Load more" scrolls into view. */
    var _loadMoreObserver = null;

    function _updateLoadMoreButton(el) {
        // Remove existing button (and the observer watching it)
        if (_loadMoreObserver) {
            _loadMoreObserver.disconnect();
            _loadMoreObserver = null;
        }
        var existing = document.getElementById("media-load-more");
        if (existing) existing.remove();

        if (_mediaHasMore) {
            var btn = document.createElement("button");
            btn.id = "media-load-more";
            btn.textContent = "Load more\u2026";
            btn.className = "btn--secondary";
            btn.style.marginTop = "1rem";
            var loadNext = function () {
                if (_mediaLoading) return;
                setButtonBusy(btn, "Loading\u2026");
                _fetchMediaPage(_mediaOffset);
            };
            btn.addEventListener("click", loadNext);
            el.appendChild(btn);

            // Infinite scroll: fetch the next page as the button nears the
            // viewport, so the user rarely has to tap it.  The button stays
            // as a visible fallback / progress indicator.  _fetchMediaPage's
            // own in-flight guard prevents double loads, and this observer is
            // torn down above whenever the button is re-rendered.
            if ("IntersectionObserver" in window) {
                _loadMoreObserver = new IntersectionObserver(function (entries) {
                    if (entries.some(function (e) { return e.isIntersecting; })) {
                        loadNext();
                    }
                }, { rootMargin: "0px 0px 300px 0px" });
                _loadMoreObserver.observe(btn);
            }
        }
    }

// -- Per-item "⋮" menu --------------------------------------------------

/** Close every open item menu (optionally all except ``keep``). */
function _closeMediaMenus(keep) {
    document.querySelectorAll(".media-menu.open").forEach(function (m) {
        if (m === keep) return;
        m.classList.remove("open");
        var b = m.querySelector(".media-menu-btn");
        if (b) b.setAttribute("aria-expanded", "false");
    });
}

/**
 * Wire the per-item "⋮" menus.  Delegated on #media-list so items rendered
 * by later pages ("Load more") and re-renders keep working without
 * re-binding.  Bound once per page lifetime.
 */
function _bindMediaMenus() {
    if (_mediaMenuBound) return;
    _mediaMenuBound = true;

    var list = document.getElementById("media-list");
    if (!list) return;

    list.addEventListener("click", function (e) {
        var toggle = e.target.closest ? e.target.closest(".media-menu-btn") : null;
        if (toggle) {
            e.preventDefault();
            e.stopPropagation();
            var menu = toggle.closest(".media-menu");
            var opening = !menu.classList.contains("open");
            _closeMediaMenus(menu);
            menu.classList.toggle("open", opening);
            toggle.setAttribute("aria-expanded", opening ? "true" : "false");
            return;
        }

        var show = e.target.closest ? e.target.closest(".media-show") : null;
        if (show) {
            e.preventDefault();
            e.stopPropagation();
            _closeMediaMenus();
            var showEl = show.closest(".media-item");
            if (showEl) _showMediaItem(showEl);
            return;
        }

        var rot = e.target.closest ? e.target.closest(".media-rotate") : null;
        if (rot) {
            e.preventDefault();
            e.stopPropagation();
            _closeMediaMenus();
            var rotEl = rot.closest(".media-item");
            if (rotEl) _rotateMediaItem(rotEl, rot.getAttribute("data-direction"));
            return;
        }

        var del = e.target.closest ? e.target.closest(".media-delete") : null;
        if (del) {
            e.preventDefault();
            e.stopPropagation();
            _closeMediaMenus();
            var itemEl = del.closest(".media-item");
            if (itemEl) _deleteMediaItem(itemEl);
        }
    });

    // Click anywhere else / Escape closes any open menu.
    document.addEventListener("click", function (e) {
        if (e.target.closest && e.target.closest(".media-menu")) return;
        _closeMediaMenus();
    });
    document.addEventListener("keydown", function (e) {
        if (e.key === "Escape") _closeMediaMenus();
    });
}

/**
 * Confirm and delete one library item.  On success the tile is removed
 * in place (no full reload — that would drop the user's scroll position
 * and any "Load more" pages) and the summary count is adjusted.
 */
async function _deleteMediaItem(itemEl) {
    var name = itemEl.getAttribute("data-name") || "this file";
    var folder = itemEl.getAttribute("data-folder") || "";
    var path = itemEl.getAttribute("data-path") || name;

    var ok = await confirmDialog("Delete " + name + "?", {
        title: "Delete media",
        okText: "Yes",
        danger: true
    });
    if (!ok) return;

    itemEl.classList.add("media-item--busy");
    var result = await apiPost("/media/delete", { folder: folder, path: path });
    if (result && result.status === "ok") {
        itemEl.remove();
        _mediaOffset = Math.max(0, _mediaOffset - 1);
        _adjustMediaSummary(itemEl.getAttribute("data-type"));
        showToast("Deleted " + name, "success");
    } else {
        itemEl.classList.remove("media-item--busy");
        var msg = (result && (result.message || result.error)) || apiLastError() || "Failed to delete " + name;
        showToast(msg, "error");
    }
}

/** Body for the per-item API calls: the item's folder + path as listed. */
function _itemTarget(itemEl) {
    var name = itemEl.getAttribute("data-name") || "";
    return {
        folder: itemEl.getAttribute("data-folder") || "",
        path: itemEl.getAttribute("data-path") || name
    };
}

/** Jump the frame's slideshow to this item. */
async function _showMediaItem(itemEl) {
    var name = itemEl.getAttribute("data-name") || "this item";
    var result = await apiPost("/media/show", _itemTarget(itemEl));
    if (result && result.status === "ok") {
        showToast("Showing " + name + " on Metixel", "success");
    } else {
        var msg = (result && (result.message || result.error)) || apiLastError() || "Could not show " + name;
        showToast(msg, "error");
    }
}

/**
 * Rotate one image 90° ("cw" or "ccw").  The tile is updated in place from
 * the fresh thumbnail the API returns; the frame picks the rotated file up
 * on the folder watcher's next scan.
 */
async function _rotateMediaItem(itemEl, direction) {
    var name = itemEl.getAttribute("data-name") || "this image";
    var body = _itemTarget(itemEl);
    body.direction = direction === "ccw" ? "ccw" : "cw";

    itemEl.classList.add("media-item--busy");
    var result = await apiPost("/media/rotate", body);
    itemEl.classList.remove("media-item--busy");
    if (!(result && result.status === "ok")) {
        var msg = (result && (result.message || result.error)) || apiLastError() || "Could not rotate " + name;
        showToast(msg, "error");
        return;
    }

    if (result.thumbnail_url) {
        var img = itemEl.querySelector(".media-thumb img");
        // Turning a photo back reuses its URL: force a fresh load.
        if (img) img.src = result.thumbnail_url + "?t=" + Date.now();
    }
    if (result.preview_url) itemEl.setAttribute("data-preview", result.preview_url);
    if (result.width && result.height) {
        itemEl.setAttribute("data-w", result.width);
        itemEl.setAttribute("data-h", result.height);
    }
    var info = itemEl.querySelector(".media-info");
    if (info && result.width && result.height) {
        info.textContent = info.textContent.replace(/^\d+×\d+/, result.width + "×" + result.height);
    }
    // Synced files: make clear that only the frame's copy was changed.
    var done = itemEl.hasAttribute("data-synced")
        ? "Rotated on Metixel only; the original in Google Photos/Immich is unchanged."
        : "Rotated " + name + ".";
    if (!result.ready) done += " Metixel will show the change after its next folder scan.";
    showToast(done, "success");
}

// -- Full-picture popup ---------------------------------------------------

/** True on devices with a real hovering pointer (mouse/trackpad). */
var _canHover = window.matchMedia
    && window.matchMedia("(hover: hover) and (pointer: fine)").matches;
var _mediaPreviewBound = false;
var _previewEl = null;
var _previewTimer = null;
var _previewToken = 0;
/** Hover popup size relative to the thumbnail (2.5 = 250%). */
var HOVER_PREVIEW_SCALE = 2.5;

/** Lazily create the single popup element shared by every tile. */
function _previewPopup() {
    if (_previewEl) return _previewEl;
    _previewEl = document.createElement("div");
    _previewEl.className = "media-preview";
    _previewEl.setAttribute("aria-hidden", "true");
    _previewEl.innerHTML = '<figure class="media-preview-frame">'
        + '<img class="media-preview-img" alt="">'
        + '<figcaption class="media-preview-caption"></figcaption></figure>';
    // Pinned (tap/click) popups close on any tap.
    _previewEl.addEventListener("click", _closeMediaPreview);
    document.body.appendChild(_previewEl);
    return _previewEl;
}

/**
 * Open the popup for a tile.  ``pinned`` popups (tap/click) are modal and
 * stay until dismissed; hover popups ignore the pointer and close when it
 * leaves the thumbnail.  The 320 px thumbnail is shown instantly, upscaled,
 * and swapped for the full picture once that has loaded.
 */
function _openMediaPreview(itemEl, pinned) {
    var src = itemEl.getAttribute("data-preview");
    if (!src) return;
    var pop = _previewPopup();
    var img = pop.querySelector(".media-preview-img");
    var cap = pop.querySelector(".media-preview-caption");
    var thumb = itemEl.querySelector(".media-thumb img");
    var token = ++_previewToken;

    img.alt = itemEl.getAttribute("data-name") || "";
    cap.textContent = itemEl.getAttribute("data-name") || "";
    pop.classList.add("media-preview--loading");
    if (thumb && thumb.src) img.src = thumb.src;
    _sizePreviewImage(img, itemEl, pinned);

    var full = new Image();
    full.onload = function () {
        if (token !== _previewToken) return;  // superseded by another tile
        img.src = full.src;
        pop.classList.remove("media-preview--loading");
    };
    full.onerror = function () {
        if (token === _previewToken) pop.classList.remove("media-preview--loading");
    };
    full.src = src;

    pop.classList.toggle("media-preview--pinned", !!pinned);
    pop.classList.add("open");
    pop.setAttribute("aria-hidden", "false");
    _placePreview(pop, itemEl, pinned);
}

/**
 * Pinned popups are centred by CSS.  Hover popups sit beside the thumbnail
 * (right, else left), kept fully inside the window.
 */
function _placePreview(pop, itemEl, pinned) {
    var frame = pop.querySelector(".media-preview-frame");
    frame.style.position = frame.style.left = frame.style.top = "";
    var thumb = itemEl.querySelector(".media-thumb");
    if (pinned || !thumb) return;

    var gap = 12;
    var t = thumb.getBoundingClientRect();
    frame.style.position = "fixed";
    frame.style.left = "0px";
    frame.style.top = "0px";
    var f = frame.getBoundingClientRect();
    var left = t.right + gap;
    if (left + f.width > window.innerWidth - gap) left = t.left - gap - f.width;
    left = Math.max(gap, Math.min(left, window.innerWidth - gap - f.width));
    var top = t.top + t.height / 2 - f.height / 2;
    top = Math.max(gap, Math.min(top, window.innerHeight - gap - f.height));
    frame.style.left = Math.round(left) + "px";
    frame.style.top = Math.round(top) + "px";
}

/**
 * Give the popup image its final on-screen size up front (from the item's
 * pixel size), so the upscaled thumbnail placeholder and the full picture
 * occupy the same box — no jump when the full picture arrives.
 */
function _sizePreviewImage(img, itemEl, pinned) {
    var w = parseInt(itemEl.getAttribute("data-w") || "0", 10);
    var h = parseInt(itemEl.getAttribute("data-h") || "0", 10);
    if (!w || !h) {
        img.style.width = "";
        img.style.height = "";
        return;
    }
    var maxW = Math.min(window.innerWidth * 0.9, 1600);
    var maxH = window.innerHeight * 0.9 - 40;  // room for the caption
    var scale = Math.min(maxW / w, maxH / h, 1);
    if (!pinned) {
        // Hover: longest edge is 250% of the thumbnail's on-screen width.
        var thumb = itemEl.querySelector(".media-thumb");
        var edge = (thumb ? thumb.getBoundingClientRect().width : 200) * HOVER_PREVIEW_SCALE;
        scale = Math.min(edge / Math.max(w, h), maxW / w, maxH / h);
    }
    img.style.width = Math.round(w * scale) + "px";
    img.style.height = Math.round(h * scale) + "px";
}

function _closeMediaPreview() {
    if (_previewTimer) {
        clearTimeout(_previewTimer);
        _previewTimer = null;
    }
    _previewToken++;
    if (!_previewEl) return;
    _previewEl.classList.remove("open", "media-preview--pinned", "media-preview--loading");
    _previewEl.setAttribute("aria-hidden", "true");
}

/**
 * Hover a thumbnail (mouse) to preview the whole picture; tap/click it to
 * open the preview pinned (the only way on phones and tablets).  Delegated
 * on #media-list like the menus, bound once.
 */
function _bindMediaPreview() {
    if (_mediaPreviewBound) return;
    _mediaPreviewBound = true;

    var list = document.getElementById("media-list");
    if (!list) return;

    list.addEventListener("click", function (e) {
        var thumb = e.target.closest ? e.target.closest(".media-thumb--previewable") : null;
        if (!thumb) return;
        var itemEl = thumb.closest(".media-item");
        if (!itemEl) return;
        e.preventDefault();
        _closeMediaPreview();
        _closeMediaMenus();
        _openMediaPreview(itemEl, true);
    });

    if (_canHover) {
        list.addEventListener("mouseover", function (e) {
            var thumb = e.target.closest ? e.target.closest(".media-thumb--previewable") : null;
            if (!thumb || (e.relatedTarget && thumb.contains(e.relatedTarget))) return;
            if (_previewEl && _previewEl.classList.contains("media-preview--pinned")) return;
            if (document.querySelector(".media-menu.open")) return;
            var itemEl = thumb.closest(".media-item");
            if (_previewTimer) clearTimeout(_previewTimer);
            // Short delay so sweeping the mouse across the grid doesn't
            // fire a preview (and a full-size fetch) for every tile.
            _previewTimer = setTimeout(function () {
                _previewTimer = null;
                if (itemEl) _openMediaPreview(itemEl, false);
            }, 350);
        });
        list.addEventListener("mouseout", function (e) {
            var thumb = e.target.closest ? e.target.closest(".media-thumb--previewable") : null;
            if (!thumb || (e.relatedTarget && thumb.contains(e.relatedTarget))) return;
            if (_previewEl && _previewEl.classList.contains("media-preview--pinned")) return;
            _closeMediaPreview();
        });
    }

    document.addEventListener("keydown", function (e) {
        if (e.key === "Escape") _closeMediaPreview();
    });
}

/**
 * Adjust the "N images, M videos" summary after an in-place removal so it
 * stays honest without a refetch.  ``mediaType`` is "image" or "video".
 */
function _adjustMediaSummary(mediaType) {
    var summary = document.querySelector("#media-list .media-summary");
    if (!summary) return;
    var word = mediaType === "video" ? "video" : "image";
    var re = new RegExp("(\\d+)\\s+" + word + "s?");
    var text = summary.textContent;
    var m = text.match(re);
    if (m) {
        var n = Math.max(0, parseInt(m[1], 10) - 1);
        text = text.replace(re, n + " " + word + (n === 1 ? "" : "s"));
    } else {
        // Fallback shape: "T files"
        text = text.replace(/(\d+)\s+files?/, function (_, t) {
            var n = Math.max(0, parseInt(t, 10) - 1);
            return n + " file" + (n === 1 ? "" : "s");
        });
    }
    summary.textContent = text;
}

// -- Upload target ------------------------------------------------------

/**
 * Initialise the "where uploads are copied" control in the media toolbar.
 *
 * Reads the persisted ``system.upload_dir`` config value (relative paths are
 * resolved under the persistent data dir) and lets the user browse for a new
 * destination via the shared folder browser.  The chosen folder is saved to
 * config immediately on Select.
 */
async function _setupUploadDestination(config) {
    var btn = document.getElementById("btn-upload-destination");
    var label = document.getElementById("media-upload-destination");

    // Nothing to wire up if the toolbar control isn't present.
    if (!btn && !label) return;

    var configured = (config && config.system && config.system.upload_dir) || "";
    var value = String(configured || "").trim();

    if (label) {
        // Fall back to the legacy default when nothing is persisted yet.
        label.textContent = value || "media/my_media/";
        label.title = value || "Default destination (media/my_media/) \u2014 uploads must land in an enabled folder to reach the slideshow";
    }

    if (!_mediaDestBound) {
        _mediaDestBound = true;
        if (btn) {
            btn.addEventListener("click", function () {
                // Start at the currently shown destination (fresh each click —
                // the label is updated on every loadMedia and after each save).
                var curLabel = document.getElementById("media-upload-destination");
                openFolderBrowser(null, {
                    initialPath: curLabel ? curLabel.textContent.trim() : "",
                    onSelect: function (absPath, browseData) {
                        var relPath = relativeForConfig(absPath, browseData && browseData.base_path);
                        _saveUploadDestination(relPath);
                    }
                });
            });
        }
    }
}

/** Persist the chosen upload destination (data-dir-relative) to config. */
async function _saveUploadDestination(relPath) {
    var result = await apiPut("/config/system", { upload_dir: relPath });
    if (result) {
        var label = document.getElementById("media-upload-destination");
        if (label) {
            label.textContent = relPath;
            label.title = relPath + " \u2014 uploads must land in an enabled folder to reach the slideshow";
        }
        showToast("Upload destination set to " + relPath, "success");
    } else {
        showToast("Failed to save the upload destination", "error");
    }
}

/**
 * Convert an absolute data-dir path to the relative form config stores
 * (relative paths resolve under the persistent data dir on the backend).
 * Separators are normalised to forward slashes so values stay portable
 * across OSes (Windows dev runs produce backslash paths otherwise).
 * Falls back to the absolute path when the folder isn't under the data dir.
 */
function relativeForConfig(absPath, basePath) {
    var base = String(basePath || "/opt/metixel/data").replace(/\\/g, "/");
    var p = String(absPath || "").replace(/\\/g, "/");
    if (p.indexOf(base) === 0) {
        var rel = p.substring(base.length).replace(/^\/+/, "");
        if (rel && rel[rel.length - 1] !== "/") rel += "/";
        return rel;
    }
    return p;
}

// -- Upload -------------------------------------------------------------

function _bindUpload() {
    if (_mediaUploadBound) return;
    _mediaUploadBound = true;

    var btn = document.getElementById("btn-upload-media");
    var input = document.getElementById("file-upload");
    var list = document.getElementById("media-list");

    if (btn && input) {
        btn.addEventListener("click", function () {
            input.click();
        });
        input.addEventListener("change", function () {
            if (input.files && input.files.length) {
                _uploadFiles(input.files);
            }
            input.value = "";
        });
    }

    // Drag & drop onto the media list / grid (desktop).
    if (list) {
        var depth = 0;
        list.addEventListener("dragenter", function (e) {
            e.preventDefault();
            depth++;
            list.classList.add("drop-active");
        });
        list.addEventListener("dragover", function (e) {
            e.preventDefault();
        });
        list.addEventListener("dragleave", function (e) {
            e.preventDefault();
            depth = Math.max(0, depth - 1);
            if (depth === 0) list.classList.remove("drop-active");
        });
        list.addEventListener("drop", function (e) {
            e.preventDefault();
            depth = 0;
            list.classList.remove("drop-active");
            if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
                _uploadFiles(e.dataTransfer.files);
            }
        });
    }
}

function _uploadFiles(files) {
    var list = Array.prototype.slice.call(files);
    if (!list.length) return;

    var form = new FormData();
    list.forEach(function (f) {
        form.append("files", f, f.name);
    });

    var prog = document.getElementById("upload-progress");
    if (prog) {
        prog.style.display = "block";
        prog.innerHTML = '<div class="upload-row">'
            + '<span class="material-symbols-outlined upload-spin" style="font-size:1em">sync</span>'
            + ' <span>Uploading ' + list.length + ' file' + (list.length === 1 ? "" : "s") + '…</span>'
            + '<div class="progress-track"><div class="progress-fill" id="upload-fill" style="width:0%"></div></div>'
            + '</div>';
    }

    var xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/media/upload");
    xhr.upload.onprogress = function (e) {
        if (e.lengthComputable) {
            var pct = Math.round((e.loaded / e.total) * 100);
            var fill = document.getElementById("upload-fill");
            if (fill) fill.style.width = pct + "%";
        }
    };
    xhr.onload = function () {
        var resp = null;
        try {
            resp = JSON.parse(xhr.responseText || "{}");
        } catch (err) {
            /* ignore */
        }
        _renderUploadResults(resp);
    };
    xhr.onerror = function () {
        if (prog) prog.style.display = "none";
        showToast("Upload failed — is the frame reachable?", "error");
    };
    xhr.send(form);
}

function _renderUploadResults(resp) {
    var prog = document.getElementById("upload-progress");
    if (!prog) return;

    var saved = (resp && resp.saved) ? resp.saved : [];
    var errors = (resp && resp.errors) ? resp.errors : [];

    if (saved.length === 0 && errors.length === 0) {
        prog.style.display = "none";
        showToast((resp && (resp.message || resp.error)) || "Upload failed", "error");
        return;
    }

    var html = '<div class="upload-results">';
    if (saved.length) {
        html += '<div class="upload-result upload-result--ok">'
            + '<span class="material-symbols-outlined" style="font-size:1em;vertical-align:middle;color:var(--success)">check_circle</span> '
            + 'Saved ' + saved.length + ' file' + (saved.length === 1 ? "" : "s")
            + ' — they\u2019ll appear in the slideshow shortly.</div>';
    }
    if (errors.length) {
        html += '<div class="upload-result upload-result--err">'
            + '<span class="material-symbols-outlined" style="font-size:1em;vertical-align:middle;color:var(--danger)">error</span> '
            + errors.length + ' failed:</div><ul class="upload-errors">';
        errors.forEach(function (er) {
            html += '<li>' + escapeHtml(er.name || "file") + ' \u2014 ' + escapeHtml(er.error || "unknown error") + '</li>';
        });
        html += '</ul>';
    }
    html += '</div>';

    prog.innerHTML = html;
    prog.style.display = "block";

    if (saved.length) {
        showToast("Uploaded " + saved.length + " file" + (saved.length === 1 ? "" : "s"), "success");
        loadMedia();
        setTimeout(function () { prog.style.display = "none"; }, 8000);
    }
}

// -- SMB media share helper -----------------------------------------------

var _sambaBound = false;

async function _setupSambaHelp() {
    var box = document.getElementById("media-smb");
    if (!box) return;

    // Bind the copy buttons once (delegated, so any future rows keep working).
    if (!_sambaBound) {
        _sambaBound = true;
        box.addEventListener("click", function (e) {
            var btn = e.target.closest ? e.target.closest(".media-smb-copy") : null;
            if (!btn) return;
            var code = btn.parentElement && btn.parentElement.querySelector("code");
            if (!code) return;
            var text = code.textContent.trim();
            if (!text || text === "\u2014") {
                showToast("No network IP yet — connect the frame to Wi-Fi or Ethernet first", "info");
                return;
            }
            _copyText(text);
        });
    }

    // Fill in the current-IP share addresses (the metixel.local rows are static).
    var ip = "";
    var status = await apiGet("/network/status");
    if (status && status.ip) ip = String(status.ip).trim();

    // The AP-fallback range (192.168.42.x) means there is no real network.
    // If the user reached the dashboard by IP, reuse that host for the share.
    if (!ip || ip.indexOf("192.168.42.") === 0 || ip === "127.0.0.1") {
        var host = window.location.hostname || "";
        ip = (host && host !== "localhost" && host.indexOf("metixel.local") !== 0) ? host : "";
    }

    var winIp = document.getElementById("media-smb-win-ip");
    var macIp = document.getElementById("media-smb-mac-ip");
    var curIp = document.getElementById("media-smb-ip");
    if (ip) {
        if (winIp) winIp.textContent = "\\\\" + ip + "\\metixel-media";
        if (macIp) macIp.textContent = "smb://" + ip + "/metixel-media";
        if (curIp) curIp.textContent = ip;
    } else {
        var dash = "\u2014";
        if (winIp) winIp.textContent = dash;
        if (macIp) macIp.textContent = dash;
        if (curIp) curIp.textContent = dash;
    }
}

/** Copy text to the clipboard (works on plain-http LAN pages too). */
function _copyText(text) {
    function _done() {
        showToast("Address copied — paste it into File Explorer or Finder", "success");
    }
    function _legacyCopy() {
        var ta = document.createElement("textarea");
        ta.value = text;
        ta.style.cssText = "position:fixed;top:0;left:0;width:1px;height:1px;opacity:0";
        document.body.appendChild(ta);
        ta.focus();
        ta.select();
        var ok = false;
        try {
            ok = document.execCommand("copy");
        } catch (_) {
            ok = false;
        }
        document.body.removeChild(ta);
        if (ok) _done();
        else showToast("Copy blocked by the browser — select the address and copy it manually", "info");
    }
    if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(text).then(_done, _legacyCopy);
    } else {
        _legacyCopy();
    }
}

export { loadMedia };
