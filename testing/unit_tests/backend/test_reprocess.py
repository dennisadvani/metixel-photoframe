# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for the on-demand single-image preparation used by "rotate".

``reprocess`` is what makes a rotated photo appear without waiting for the
next folder scan: it decides the play path (``image_play_path`` — the same
decision the folder watcher makes), renders the screen-sized copy through
the worker subprocess (``_render_cached``), and builds the playlist item
(``prepare_image``).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from PIL import Image

import metixel.backend.processing.reprocess as reprocess
from metixel.backend.processing.reprocess import image_play_path, prepare_image
from metixel.shared.config import Config
from metixel.shared.media import content_hash
from metixel.shared.models import MediaItem, MediaType


def _config(tmp_path: Path, **image_overrides: Any) -> Config:
    cfg = Config()
    cfg.update("display", {"width": 1920, "height": 1080})
    cfg.update(
        "image",
        {
            "optimisation_enabled": True,
            "optimise_max_width": 1920,
            "optimise_max_height": 1080,
            **image_overrides,
        },
    )
    cfg.update("system", {"cache_dir": str(tmp_path / "cache")})
    return cfg


def _item(
    path: Path, width: int, height: int, fmt: str = "JPEG", item_id: str = "test-id"
) -> MediaItem:
    """A playlist item; ``item_id`` is opaque here (the file need not exist)."""
    return MediaItem(
        id=item_id,
        original_path=path,
        cached_path=path,
        media_type=MediaType.IMAGE,
        width=width,
        height=height,
        exif_data={"format": fmt},
    )


class TestImagePlayPath:
    def test_small_image_plays_the_original(self, tmp_path):
        item = _item(tmp_path / "p.jpg", 800, 600)
        assert image_play_path(_config(tmp_path), item) == item.original_path

    def test_oversized_image_plays_the_cache_copy(self, tmp_path):
        item = _item(tmp_path / "p.jpg", 4000, 3000)
        expected = tmp_path / "cache" / "images" / f"{item.id}.jpg"
        assert image_play_path(_config(tmp_path), item) == expected

    def test_optimisation_disabled_plays_the_original(self, tmp_path):
        item = _item(tmp_path / "p.jpg", 4000, 3000)
        cfg = _config(tmp_path, optimisation_enabled=False)
        assert image_play_path(cfg, item) == item.original_path

    def test_zero_thresholds_fall_back_to_screen_size(self, tmp_path):
        """0 means "use the screen", not "no limit"."""
        cfg = _config(tmp_path, optimise_max_width=0, optimise_max_height=0)
        big = _item(tmp_path / "big.jpg", 4000, 3000)
        small = _item(tmp_path / "small.jpg", 800, 600)
        assert image_play_path(cfg, big) != big.original_path
        assert image_play_path(cfg, small) == small.original_path

    def test_heic_is_always_cached_even_when_small(self, tmp_path):
        """The frontend cannot display HEIC, so it is converted regardless."""
        item = _item(tmp_path / "p.heic", 800, 600, fmt="HEIC")
        expected = tmp_path / "cache" / "images" / f"{item.id}.jpg"
        assert image_play_path(_config(tmp_path), item) == expected


class TestPrepareImage:
    def test_unreadable_path_returns_none(self, tmp_path):
        assert prepare_image(_config(tmp_path), tmp_path / "missing.jpg") is None

    def test_small_image_gets_item_and_thumbnail(self, tmp_path):
        photo = tmp_path / "p.jpg"
        Image.new("RGB", (60, 40), "red").save(photo, "JPEG")
        cfg = _config(tmp_path, optimisation_enabled=False)

        item = prepare_image(cfg, photo)

        assert item is not None
        assert item.original_path == photo
        assert item.cached_path == photo  # nothing to render
        assert (item.width, item.height) == (60, 40)
        assert item.thumbnail_path is not None
        assert item.thumbnail_path.exists()

    def test_cached_render_failure_returns_none(self, tmp_path, monkeypatch):
        photo = tmp_path / "big.jpg"
        Image.new("RGB", (4000, 3000), "red").save(photo, "JPEG")
        monkeypatch.setattr(reprocess, "_render_cached", lambda config, item: False)

        assert prepare_image(_config(tmp_path), photo) is None

    def test_source_is_kept(self, tmp_path):
        """Pressing Rotate must never delete the user's photo."""
        photo = tmp_path / "p.jpg"
        Image.new("RGB", (60, 40), "red").save(photo, "JPEG")

        prepare_image(_config(tmp_path, optimisation_enabled=False), photo)
        assert photo.exists()


class TestRenderCached:
    """The worker-subprocess render, with the subprocess faked out."""

    def _big_item(self, tmp_path: Path) -> MediaItem:
        photo = tmp_path / "big.jpg"
        Image.new("RGB", (4000, 3000), "red").save(photo, "JPEG")
        # The id must be the real content hash: _render_cached refuses a
        # worker result whose id does not match the item's.
        item = _item(photo, 4000, 3000, item_id=content_hash(photo))
        item.cached_path = tmp_path / "cache" / "images" / f"{item.id}.jpg"
        item.cached_path.parent.mkdir(parents=True)
        return item

    @staticmethod
    def _fake_run(payload: dict):
        def run(cmd, **kwargs):
            cache = Path(cmd[cmd.index("--cache") + 1])
            Image.new("RGB", (1920, 1440), "blue").save(cache, "JPEG")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

        return run

    def test_writes_the_cache_copy_atomically(self, tmp_path, monkeypatch):
        item = self._big_item(tmp_path)
        monkeypatch.setattr(
            reprocess,
            "run_in_session",
            self._fake_run({"status": "ok", "id": item.id, "width": 1920, "height": 1440}),
        )

        assert reprocess._render_cached(_config(tmp_path), item) is True
        assert item.cached_path.exists()
        assert (item.width, item.height) == (1920, 1440)
        # Temp files are renamed away and never left behind.
        assert not [p for p in item.cached_path.parent.iterdir() if p.name.startswith(".")]

    def test_id_mismatch_is_refused(self, tmp_path, monkeypatch):
        """The file changed underneath us mid-render: do not adopt the result."""
        item = self._big_item(tmp_path)
        monkeypatch.setattr(
            reprocess,
            "run_in_session",
            self._fake_run({"status": "ok", "id": "someone-elses-hash", "width": 1, "height": 1}),
        )

        assert reprocess._render_cached(_config(tmp_path), item) is False
        assert not item.cached_path.exists()

    def test_worker_error_is_refused(self, tmp_path, monkeypatch):
        item = self._big_item(tmp_path)
        monkeypatch.setattr(
            reprocess,
            "run_in_session",
            self._fake_run({"status": "corrupt", "id": item.id}),
        )

        assert reprocess._render_cached(_config(tmp_path), item) is False
        assert not item.cached_path.exists()
