# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for ImageCache: LRU eviction, release, and the preload worker.

Decode tests use real Pillow images in ``tmp_path``; the release callback is
a recording fake. No hardware, Qt, or network.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from PIL import Image

from metixel.frontend.presentation.image_cache import ImageCache


def _make_image(path: Path, size: tuple[int, int] = (100, 50)) -> Path:
    Image.new("RGB", size, (200, 30, 30)).save(path, format="JPEG")
    return path


def _wait_ready(cache: ImageCache, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ready = cache.take_ready()
        if ready is not None:
            return ready
        time.sleep(0.01)
    return None


class TestLRU:
    def test_put_get_roundtrip(self):
        cache = ImageCache()
        cache.put("a", "handle-a")
        assert cache.get("a") == "handle-a"
        assert cache.get("missing") is None

    def test_get_marks_most_recently_used(self):
        released: list[object] = []
        cache = ImageCache(max_entries=2, release=released.append)
        cache.put("a", "ha")
        cache.put("b", "hb")
        assert cache.get("a") == "ha"  # touch a -> b is now LRU
        cache.put("c", "hc")
        assert released == ["hb"]
        assert cache.get("a") == "ha"
        assert cache.get("c") == "hc"
        assert cache.get("b") is None

    def test_eviction_releases_lru_handle(self):
        released: list[object] = []
        cache = ImageCache(max_entries=2, release=released.append)
        cache.put("a", "ha")
        cache.put("b", "hb")
        cache.put("c", "hc")
        assert released == ["ha"]
        assert cache.size == 2

    def test_reput_existing_key_keeps_original_handle(self):
        released: list[object] = []
        cache = ImageCache(max_entries=2, release=released.append)
        cache.put("a", "first")
        cache.put("a", "second")
        assert cache.get("a") == "first"
        assert released == []
        assert cache.size == 1

    def test_reput_refreshes_lru_position(self):
        released: list[object] = []
        cache = ImageCache(max_entries=2, release=released.append)
        cache.put("a", "ha")
        cache.put("b", "hb")
        cache.put("a", "ha-new")  # refresh a, keep original handle
        cache.put("c", "hc")
        assert released == ["hb"]
        assert cache.get("a") == "ha"

    def test_put_none_is_ignored(self):
        cache = ImageCache()
        cache.put("a", None)
        assert cache.size == 0
        assert cache.get("a") is None

    def test_clear_releases_all(self):
        released: list[object] = []
        cache = ImageCache(release=released.append)
        cache.put("a", "ha")
        cache.put("b", "hb")
        cache.clear()
        assert released == ["ha", "hb"]
        assert cache.size == 0

    def test_clear_on_empty_cache_is_safe(self):
        cache = ImageCache()
        cache.clear()
        assert cache.size == 0

    def test_release_failures_swallowed_on_eviction(self):
        def boom(_handle):
            raise RuntimeError("backend gone")

        cache = ImageCache(max_entries=1, release=boom)
        cache.put("a", "ha")
        cache.put("b", "hb")  # eviction calls the failing release
        assert cache.size == 1
        assert cache.get("b") == "hb"

    def test_release_failures_swallowed_on_clear(self):
        def boom(_handle):
            raise RuntimeError("backend gone")

        cache = ImageCache(release=boom)
        cache.put("a", "ha")
        cache.clear()  # must not raise
        assert cache.size == 0

    def test_no_release_callback_is_safe(self):
        cache = ImageCache(max_entries=1)
        cache.put("a", "ha")
        cache.put("b", "hb")
        cache.clear()


class TestPreloadWorker:
    def test_decode_returns_ready_with_requested_key(self, tmp_path):
        path = _make_image(tmp_path / "photo.jpg")
        cache = ImageCache()
        cache.start_preload("media-1", path, 1920, 1200)
        ready = _wait_ready(cache)
        assert ready is not None
        assert ready.key == "media-1"  # re-keyed to the media id, not the path
        assert ready.width == 100
        assert ready.height == 50
        assert ready.data[:2] == b"\xff\xd8"  # JPEG magic
        assert cache.take_ready() is None  # consumed once

    def test_missing_file_never_becomes_ready(self, tmp_path):
        cache = ImageCache()
        cache.start_preload("ghost", tmp_path / "nope.jpg", 1920, 1200)
        assert _wait_ready(cache, timeout=1.0) is None

    def test_duplicate_key_while_pending_is_noop(self, tmp_path):
        path = _make_image(tmp_path / "photo.jpg")
        cache = ImageCache()
        cache.start_preload("k", path, 1920, 1200)
        first_thread = cache._thread
        cache.start_preload("k", path, 1920, 1200)
        assert cache._thread is first_thread
        assert _wait_ready(cache) is not None

    def test_downscale_to_max_dimensions(self, tmp_path):
        path = _make_image(tmp_path / "big.jpg", size=(800, 600))
        cache = ImageCache()
        cache.start_preload("big", path, 200, 150)
        ready = _wait_ready(cache)
        assert ready is not None
        assert ready.width <= 200
        assert ready.height <= 150

    def test_no_downscale_when_within_limits(self, tmp_path):
        path = _make_image(tmp_path / "small.jpg", size=(80, 40))
        cache = ImageCache()
        cache.start_preload("small", path, 1920, 1200)
        ready = _wait_ready(cache)
        assert ready is not None
        assert (ready.width, ready.height) == (80, 40)

    def test_corrupt_file_never_becomes_ready(self, tmp_path):
        bad = tmp_path / "bad.jpg"
        bad.write_bytes(b"not an image at all")
        cache = ImageCache()
        cache.start_preload("bad", bad, 1920, 1200)
        assert _wait_ready(cache, timeout=1.0) is None

    def test_rgba_flattened_and_decoded(self, tmp_path):
        path = tmp_path / "rgba.png"
        Image.new("RGBA", (40, 20), (10, 20, 30, 128)).save(path)
        cache = ImageCache()
        cache.start_preload("rgba", path, 1920, 1200)
        ready = _wait_ready(cache)
        assert ready is not None
        assert (ready.width, ready.height) == (40, 20)

    def test_take_ready_empty_returns_none(self):
        assert ImageCache().take_ready() is None

    @pytest.mark.parametrize("max_w,max_h", [(0, 0), (0, 100), (100, 0)])
    def test_zero_limits_skip_downscale(self, tmp_path, max_w, max_h):
        path = _make_image(tmp_path / "photo.jpg", size=(300, 200))
        cache = ImageCache()
        cache.start_preload("k", path, max_w, max_h)
        ready = _wait_ready(cache)
        assert ready is not None
        assert (ready.width, ready.height) == (300, 200)
