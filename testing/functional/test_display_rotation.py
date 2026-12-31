# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Functional tests: display (panel) rotation on a live frame.

These run ON the Pi against the RUNNING backend + cage frontend and verify
the *panel* rotation path end to end — distinct from
``test_rotate_show.py``, which rotates individual *photos* via
``/api/media/rotate``.

A rotation save is a display-mode change: the backend requests a curtain,
clears the processed-media cache, and restarts itself, and the frontend
re-creates its backend with the new rotation.  The assertions therefore
check the *result* of that restart, not just the save:

    * the config persists on disk,
    * the frontend comes back alive (strict health gate),
    * ``/api/health/display/info`` — written by the frontend from the live
      backend — reports the requested rotation and the QML backend, and
    * for quarter turns the effective width/height are swapped (``create()``
      swaps the canvas axes for 90/270), while a half turn keeps them.

Every test restores the original rotation and waits for the frontend to
come back, so the frame is left exactly as it was found.
"""

from __future__ import annotations

import json
import time
import urllib.request
from pathlib import Path

import pytest
from conftest import parse_json_object, wait_for_frontend_alive

pytestmark = pytest.mark.functional

BACKEND_PORT = 8080
BASE = f"http://127.0.0.1:{BACKEND_PORT}"

#: A display-mode save restarts the backend (after the curtain settle delay)
#: and the frontend re-creates its backend — allow generous time for that.
_RESTART_WAIT = 120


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
    with urllib.request.urlopen(req, timeout=15) as resp:
        return parse_json_object(resp.read())


def _display_info(expected_rotation: int | None = None, timeout: int = _RESTART_WAIT) -> dict:
    """Poll display/info until the frontend reports the expected rotation.

    A rotation save restarts the backend on a schedule (after the curtain
    settle delay), and the strict health gate can pass on the *old* frontend
    before that restart lands — so a single read after "alive" can still be
    the pre-restart reading.  Poll until ``rotation`` matches *expected*
    (or, with no expectation, until a reading exists at all) and return the
    last reading seen.
    """
    deadline = time.monotonic() + timeout
    info: dict = {}
    while time.monotonic() < deadline:
        try:
            info = _api_get("/api/health/display/info")
        except Exception:
            time.sleep(2)
            continue
        if expected_rotation is None:
            if info.get("rotation") is not None:
                return info
        elif info.get("rotation") == expected_rotation:
            return info
        time.sleep(2)
    return info


def _set_rotation(rotation: int) -> None:
    resp = _api_put("/api/config/display", {"rotation": rotation})
    assert resp.get("status") == "ok", f"rotation save failed: {resp}"


@pytest.mark.parametrize(
    "rotation,axes_swap",
    [
        (90, True),  # quarter turn: canvas axes swap
        (180, False),  # half turn: axes stay
    ],
)
def test_display_rotation_applies_after_restart(rotation: int, axes_swap: bool) -> None:
    """Setting a rotation must take effect in the live frontend, not just persist."""
    display_cfg = _api_get("/api/config/display")
    original = display_cfg.get("rotation", 0)
    baseline = _display_info()
    assert baseline.get("backend") == "QmlBackend", f"unexpected backend: {baseline}"

    try:
        _set_rotation(rotation)
        assert wait_for_frontend_alive(timeout=_RESTART_WAIT), (
            f"frontend did not come back after rotation={rotation} save"
        )

        info = _display_info(expected_rotation=rotation)
        assert info.get("rotation") == rotation, (
            f"frontend still reports rotation={info.get('rotation')!r}, "
            f"expected {rotation} (info: {info})"
        )
        assert info.get("backend") == "QmlBackend", f"backend changed: {info}"

        if axes_swap:
            assert (info["width"], info["height"]) == (
                baseline["height"],
                baseline["width"],
            ), f"quarter turn did not swap canvas axes: {baseline} -> {info}"
        else:
            assert (info["width"], info["height"]) == (
                baseline["width"],
                baseline["height"],
            ), f"half turn must not swap canvas axes: {baseline} -> {info}"

        # The value must also be persisted on disk, not just in memory.
        config_path = Path(_api_get("/api/config/path")["config_path"])
        with open(config_path, encoding="utf-8") as f:
            disk = parse_json_object(f.read(), context="config file on disk")
        assert disk["display"].get("rotation") == rotation, (
            f"rotation not persisted to disk: {disk['display'].get('rotation')!r}"
        )
    finally:
        if rotation != original:
            _set_rotation(original)
            assert wait_for_frontend_alive(timeout=_RESTART_WAIT), (
                "frontend did not come back after restoring rotation"
            )
            restored = _display_info(expected_rotation=original)
            assert restored.get("rotation") == original, f"restore did not take effect: {restored}"
