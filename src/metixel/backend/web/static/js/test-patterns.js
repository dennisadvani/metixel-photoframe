// SPDX-License-Identifier: Apache-2.0
// SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors

/**
 * Test Patterns card module (shared widget module) for the Playback page.
 *
 * The card previews each pattern in CSS and, on click, asks the backend to
 * show it full-screen on the frame via the realtime control channel
 * (`POST /api/control`).  The pattern keys here must match
 * `metixel.shared.test_patterns` — the backend rejects anything else with
 * a 400 naming the valid keys, so a drift shows up as an error toast, not
 * as a button that silently does nothing.
 */

import { apiLastError, apiPost, setButtonBusy, showToast } from "./core.js";

var _bound = false;
var _activePattern = null;

function _setActive(pattern) {
    _activePattern = pattern;
    document.querySelectorAll(".test-pattern-tile").forEach(function (tile) {
        var isActive = tile.dataset.pattern === pattern;
        tile.classList.toggle("is-active", isActive);
        tile.setAttribute("aria-pressed", isActive ? "true" : "false");
    });
    var clearBtn = document.getElementById("btn-clear-test-pattern");
    if (clearBtn) clearBtn.disabled = !pattern;
}

function _labelFor(tile) {
    var label = tile.querySelector(".test-pattern-label");
    return label ? label.textContent.trim() : tile.dataset.pattern;
}

async function _showPattern(tile) {
    var pattern = tile.dataset.pattern;
    if (!pattern) return;
    var restore = setButtonBusy(tile, "Showing\u2026");
    var result = await apiPost("/control", {
        cmd: "show_test_pattern",
        args: { pattern: pattern },
    });
    restore();
    if (result && result.status === "ok") {
        _setActive(pattern);
        showToast("Showing " + _labelFor(tile) + " on the frame", "success");
    } else {
        showToast(apiLastError() || "Failed to show test pattern", "error");
    }
}

async function _clearPattern() {
    var btn = document.getElementById("btn-clear-test-pattern");
    var restore = setButtonBusy(btn, "Resuming\u2026");
    var result = await apiPost("/control", { cmd: "clear_test_pattern" });
    restore();
    if (result && result.status === "ok") {
        _setActive(null);
        showToast("Test pattern cleared — slideshow resumed", "success");
    } else {
        showToast(apiLastError() || "Failed to clear test pattern", "error");
    }
}

function bindTestPatterns() {
    if (_bound) return;
    _bound = true;

    document.querySelectorAll(".test-pattern-tile").forEach(function (tile) {
        tile.addEventListener("click", function () {
            _showPattern(tile);
        });
    });

    document.getElementById("btn-clear-test-pattern")?.addEventListener("click", function () {
        _clearPattern();
    });

    // No pattern is on screen when the page first loads.
    _setActive(null);
}

export { bindTestPatterns };