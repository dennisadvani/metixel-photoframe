# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Functional tests: in-place rotate, "show now", and the preview endpoint.

These run ON the Pi against the RUNNING backend and verify the web UI's
per-image actions end to end: a rotated photo is swapped into the playlist
with its new dimensions, "show now" actually moves the slideshow, and the
full-picture preview endpoint serves a real JPEG.

Like ``test_media.py`` they use the HTTP API (urllib, no extra deps) and
read the runtime state files directly; the fixture image is a tiny embedded
JPEG (4×2) so rotation is observable as a 4×2 → 2×4 dimension swap.
"""

from __future__ import annotations

import base64
import json
import time
import urllib.parse
import urllib.request
from pathlib import Path

import pytest
from conftest import parse_json_object, wait_for_pipeline_idle

pytestmark = pytest.mark.functional

BACKEND_PORT = 8080
BASE = f"http://127.0.0.1:{BACKEND_PORT}"

#: How long to wait for a media file to be scanned + processed into the
#: playlist (the folder watcher polls every 30s by default).
_SCAN_WAIT = 180
#: How long to wait for the frontend to act on a control command.
_FRONTEND_WAIT = 60

#: A tiny 4×2 JPEG (base64) — no Pillow dependency needed.  Deliberately
#: non-square so a 90° rotation shows up as a width/height swap.
_SMALL_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAMCAgMCAgMDAwMEAwMEBQgFBQQEBQoHBwYIDAoMDAsK"
    "CwsNDhIQDQ4RDgsLEBYQERMUFRUVDA8XGBYUGBIUFRT/2wBDAQMEBAUEBQkFBQkUDQsNFBQUFBQU"
    "FBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBT/wAARCAACAAQDASIA"
    "AhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQA"
    "AAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3"
    "ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWm"
    "p6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEA"
    "AwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSEx"
    "BhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElK"
    "U1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3"
    "uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwCT4ReC/"
    "D3/AAg1j/xItM7/APLnH6D2ooor8zx/+9VfV/mf2twp/wAiHBf9e4f+ko//2Q=="
)


def _api_get(path: str) -> dict:
    with urllib.request.urlopen(f"{BASE}{path}", timeout=10) as resp:
        return parse_json_object(resp.read())


def _api_post(path: str, payload: dict) -> dict:
    req = urllib.request.Request(
        f"{BASE}{path}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return parse_json_object(resp.read())


def _read_json(path: str) -> dict | list | None:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, (dict, list)) else None
    except (OSError, ValueError):
        return None


def _playlist() -> list[dict]:
    data = _read_json("/run/metixel/playlist.json")
    return data if isinstance(data, list) else []


def _current_media() -> dict | None:
    data = _read_json("/run/metixel/current_media.json")
    return data if isinstance(data, dict) else None


def _playlist_entry(name: str) -> dict | None:
    return next(
        (item for item in _playlist() if str(item.get("original_path", "")).endswith(name)),
        None,
    )


def _wait_for_in_playlist(name: str, timeout: int = _SCAN_WAIT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _playlist_entry(name) is not None:
            return True
        time.sleep(3)
    return False


def _find_watch_dir() -> Path:
    """Resolve the first enabled watch path from the running config."""
    config = _api_get("/api/config")
    watch_paths = config.get("sync", {}).get("local", {}).get("watch_paths", [])
    for entry in watch_paths:
        if isinstance(entry, dict) and entry.get("enabled", True):
            p = Path(entry["path"])
            if not p.is_absolute():
                p = Path("/opt/metixel/data") / p
            return p
    return Path("/opt/metixel/data/media")


def test_rotate_updates_library_image_end_to_end() -> None:
    """Drop → scan → rotate → the playlist must carry the new dimensions.

    The rotate endpoint swaps the playlist entry in place (the frontend
    polls it every 3 s), so after a successful rotate the entry for the
    file must show the rotated (transposed) displayed size.
    """
    watch_dir = _find_watch_dir()
    assert watch_dir.exists(), f"watch dir {watch_dir} does not exist"
    assert wait_for_pipeline_idle(), "media pipeline did not become idle within timeout"

    test_file = watch_dir / "functional-rotate-me.jpg"
    test_file.write_bytes(_SMALL_JPEG)

    try:
        assert _wait_for_in_playlist(test_file.name), (
            "test image did not appear in playlist within timeout"
        )

        resp = _api_post(
            "/api/media/rotate",
            {"folder": watch_dir.name, "path": test_file.name, "direction": "cw"},
        )
        assert resp.get("status") == "ok", resp
        # 4×2 rotated 90° displays as 2×4.
        assert (resp.get("width"), resp.get("height")) == (2, 4), resp

        # The playlist entry is swapped in place with the new dimensions.
        deadline = time.monotonic() + 30
        entry = _playlist_entry(test_file.name)
        while time.monotonic() < deadline and (
            entry is None or (entry.get("width"), entry.get("height")) != (2, 4)
        ):
            time.sleep(2)
            entry = _playlist_entry(test_file.name)
        assert entry is not None, "rotated image vanished from the playlist"
        assert (entry.get("width"), entry.get("height")) == (2, 4), (
            f"playlist entry not updated after rotate: {entry}"
        )
    finally:
        test_file.unlink(missing_ok=True)


def test_show_now_switches_the_slideshow() -> None:
    """ "Show now" must move the running slideshow to the chosen item."""
    watch_dir = _find_watch_dir()
    assert watch_dir.exists(), f"watch dir {watch_dir} does not exist"
    assert wait_for_pipeline_idle(), "media pipeline did not become idle within timeout"

    test_file = watch_dir / "functional-show-me.jpg"
    test_file.write_bytes(_SMALL_JPEG)

    try:
        assert _wait_for_in_playlist(test_file.name), (
            "test image did not appear in playlist within timeout"
        )

        resp = _api_post("/api/media/show", {"folder": watch_dir.name, "path": test_file.name})
        assert resp.get("status") == "ok", resp

        # The frontend polls the playlist every 3 s and writes the item it
        # is displaying to current_media.json.
        deadline = time.monotonic() + _FRONTEND_WAIT
        while time.monotonic() < deadline:
            current = _current_media()
            if current and current.get("file") == test_file.name:
                return
            time.sleep(2)
        pytest.fail(
            f"slideshow did not switch to {test_file.name} after 'show now'; "
            f"current media: {_current_media()}"
        )
    finally:
        test_file.unlink(missing_ok=True)


def test_preview_endpoint_serves_a_jpeg() -> None:
    """The full-picture popup's endpoint must serve a real JPEG.

    No playlist wait needed: the preview renders on the fly from the file
    on disk as soon as it exists under a watch path.
    """
    watch_dir = _find_watch_dir()
    assert watch_dir.exists(), f"watch dir {watch_dir} does not exist"

    test_file = watch_dir / "functional-preview.jpg"
    test_file.write_bytes(_SMALL_JPEG)

    try:
        query = urllib.parse.urlencode({"folder": watch_dir.name, "path": test_file.name})
        with urllib.request.urlopen(f"{BASE}/api/media/preview?{query}", timeout=15) as resp:
            assert resp.status == 200
            assert resp.headers.get("Content-Type") == "image/jpeg"
            assert "max-age" in resp.headers.get("Cache-Control", "")
            data = resp.read()
        # JPEG magic — the preview is rendered, not a pass-through stub.
        assert data[:2] == b"\xff\xd8", "preview response is not a JPEG"
    finally:
        test_file.unlink(missing_ok=True)
