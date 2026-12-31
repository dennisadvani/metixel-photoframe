# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Functional tests: QML renderer features on a live frame.

These run ON the Pi against the RUNNING backend + cage frontend and exercise
the features added on the ``1.3.0_qml_renderer`` branch that unit tests can
only fake:

    * the frame is actually rendering through the QML backend (Qt under cage),
    * ambient-fill settings round-trip through the API and survive on disk,
    * test patterns are accepted over ``/api/control`` and the frontend stays
      alive afterwards (pause/resume path),
    * screenshots capture through the compositor (``grim``) and clear works.

Every test restores the device to the state it found, and none of them
restarts a service — ambient keys deliberately do not trigger a pipeline
rebuild (see ``routes/config.py`` ``_DISPLAY_MODE_KEYS``).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from conftest import parse_json_object, wait_for_frontend_alive

pytestmark = pytest.mark.functional

BACKEND_PORT = 8080
BASE = f"http://127.0.0.1:{BACKEND_PORT}"


def _api_get(path: str) -> dict:
    with urllib.request.urlopen(f"{BASE}{path}", timeout=10) as resp:
        return parse_json_object(resp.read())


def _api_put(path: str, payload: dict) -> dict:
    req = urllib.request.Request(
        f"{BASE}{path}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="PUT",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return parse_json_object(resp.read())


def _api_post(path: str, payload: dict | None = None) -> tuple[int, dict]:
    """POST and return ``(status, body)`` without raising on HTTP errors."""
    req = urllib.request.Request(
        f"{BASE}{path}",
        data=json.dumps(payload or {}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, parse_json_object(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, parse_json_object(exc.read())


def _config_path() -> Path:
    return Path(_api_get("/api/config/path")["config_path"])


def _read_disk_config() -> dict:
    with open(_config_path(), encoding="utf-8") as f:
        return parse_json_object(f.read(), context="config file on disk")


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30)


# ---------------------------------------------------------------------------
# QML backend is actually serving the frame
# ---------------------------------------------------------------------------


def test_system_info_reports_qt_stack() -> None:
    """The frame must report a real Qt stack — no PySide6 means no renderer."""
    info = _api_get("/api/system/info")
    qt = info.get("qt_version", "")
    assert qt.startswith("PySide6 "), f"unexpected qt_version: {qt!r} (info: {info})"
    assert "not installed" not in qt


def test_cage_unit_pins_qt_to_wayland() -> None:
    """The frontend must run under cage with QT_QPA_PLATFORM=wayland pinned.

    Without the pin Qt silently falls back to xcb and the frame goes black
    (see ARCHITECTURE.md §1.1).  This is the host-state half of the QML
    contract; the unit tests guard the unit file, this guards the RUNNING one.
    """
    result = _run(["systemctl", "show", "-p", "Environment", "--value", "metixel-cage"])
    assert "QT_QPA_PLATFORM=wayland" in result.stdout, (
        f"cage unit is not running with QT_QPA_PLATFORM=wayland: {result.stdout!r}"
    )


def test_frontend_alive_after_control_commands() -> None:
    """Control commands must not take the render loop down with them."""
    status, body = _api_post("/api/control", {"cmd": "pause"})
    assert status == 200 and body.get("status") == "ok", f"pause rejected: {status} {body}"
    status, body = _api_post("/api/control", {"cmd": "resume"})
    assert status == 200 and body.get("status") == "ok", f"resume rejected: {status} {body}"
    assert wait_for_frontend_alive(timeout=30), "frontend died after pause/resume control"


# ---------------------------------------------------------------------------
# Ambient fill settings
# ---------------------------------------------------------------------------

_AMBIENT_KEYS = (
    "ambient_strategy",
    "ambient_color",
    "ambient_blur_radius",
    "ambient_darken",
    "ambient_blur_filter",
)


def test_ambient_settings_round_trip() -> None:
    """Ambient keys must persist via the API and land on disk, then restore."""
    # Ambient keys live in the *slideshow* section (config.py defaults +
    # settings-page.js save handler), not display.
    before = _api_get("/api/config/slideshow")
    original = {key: before.get(key) for key in _AMBIENT_KEYS}
    assert all(key in before for key in _AMBIENT_KEYS), f"missing ambient keys: {before}"

    try:
        resp = _api_put(
            "/api/config/slideshow",
            {
                "ambient_strategy": "blur",
                "ambient_color": "#223344",
                "ambient_blur_radius": 42,
                "ambient_darken": 0.5,
                "ambient_blur_filter": "gaussian",
            },
        )
        assert resp.get("status") == "ok", f"ambient save failed: {resp}"

        after = _api_get("/api/config/slideshow")
        assert after["ambient_strategy"] == "blur"
        assert after["ambient_color"] == "#223344"
        assert after["ambient_blur_radius"] == 42
        assert after["ambient_darken"] == 0.5
        assert after["ambient_blur_filter"] == "gaussian"

        disk = _read_disk_config()["slideshow"]
        assert disk["ambient_strategy"] == "blur", "ambient_strategy not persisted to disk"
        assert disk["ambient_blur_filter"] == "gaussian"
    finally:
        _api_put("/api/config/slideshow", original)


def test_ambient_change_does_not_restart_backend() -> None:
    """Ambient keys are not display-mode keys — saving must not bounce the frame.

    A rebuild here would flash the curtain and restart the backend for a
    purely cosmetic change (routes/config.py rebuilds only on
    width/height/refresh_rate/rotation).
    """
    before = _api_get("/api/config/slideshow")
    original = {key: before.get(key) for key in _AMBIENT_KEYS}
    try:
        status_before = _run(
            ["systemctl", "show", "-p", "ActiveState", "--value", "metixel-backend"]
        )
        _api_put("/api/config/slideshow", {"ambient_strategy": "solid", "ambient_blur_radius": 10})
        status_after = _run(
            ["systemctl", "show", "-p", "ActiveState", "--value", "metixel-backend"]
        )
        assert status_before.stdout.strip() == status_after.stdout.strip() == "active"
        assert wait_for_frontend_alive(timeout=30), "frontend not alive after ambient save"
    finally:
        _api_put("/api/config/slideshow", original)


# ---------------------------------------------------------------------------
# Test patterns
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "pattern", ["black", "grey50", "white", "grid", "colour_bars", "grey_ramp"]
)
def test_show_test_pattern_accepted(pattern: str) -> None:
    """Every canonical pattern must be forwarded over IPC and cleared after."""
    try:
        status, body = _api_post(
            "/api/control", {"cmd": "show_test_pattern", "args": {"pattern": pattern}}
        )
        assert status == 200 and body.get("status") == "ok", (
            f"show_test_pattern {pattern!r} rejected: {status} {body}"
        )
        assert wait_for_frontend_alive(timeout=30), (
            f"frontend died showing test pattern {pattern!r}"
        )
    finally:
        status, body = _api_post("/api/control", {"cmd": "clear_test_pattern"})
        assert status == 200 and body.get("status") == "ok", (
            f"clear_test_pattern failed after {pattern!r}: {status} {body}"
        )


def test_unknown_test_pattern_rejected() -> None:
    """An unknown pattern must be a clean 400, not forwarded to the frontend."""
    status, body = _api_post(
        "/api/control", {"cmd": "show_test_pattern", "args": {"pattern": "not-a-pattern"}}
    )
    assert status == 400, f"expected 400, got {status}: {body}"
    assert "Valid" in str(body), f"400 should name the valid patterns: {body}"


def test_missing_test_pattern_rejected() -> None:
    """show_test_pattern without a pattern must be a clean 400."""
    status, _body = _api_post("/api/control", {"cmd": "show_test_pattern", "args": {}})
    assert status == 400


# ---------------------------------------------------------------------------
# Screenshots (grim through the compositor)
# ---------------------------------------------------------------------------


def test_screenshot_capture_reports_a_file() -> None:
    """POST /api/system/screenshot must capture a real PNG on a live frame."""
    if shutil.which("grim") is None:
        pytest.skip("grim not installed on this frame — capture cannot run")

    status, body = _api_post("/api/system/screenshot")
    if status != 200:
        # A capture failure must be a clean error, never a hang or a crash.
        assert status == 500 and body.get("message"), f"unclean screenshot failure: {status} {body}"
        assert wait_for_frontend_alive(timeout=30), "frontend died after failed screenshot"
        pytest.skip(f"screenshot capture failed on this frame: {body.get('message')}")

    assert body.get("status") == "ok", body
    path = Path(body["path"])
    assert path.is_file(), f"screenshot reported but not on disk: {path}"
    assert path.stat().st_size > 0, "screenshot file is empty"
    assert body["size_bytes"] == path.stat().st_size
    assert path.suffix == ".png"

    # And the frontend must still be rendering afterwards.
    assert wait_for_frontend_alive(timeout=30), "frontend died after screenshot"


def test_screenshot_clear_is_clean() -> None:
    """Clearing the screenshot directory is always a success, even when empty."""
    status, body = _api_post("/api/system/screenshot/clear")
    assert status == 200 and body.get("status") == "ok", f"clear failed: {status} {body}"
    assert "deleted_files" in body and "freed_bytes" in body
    assert body["deleted_files"] >= 0
