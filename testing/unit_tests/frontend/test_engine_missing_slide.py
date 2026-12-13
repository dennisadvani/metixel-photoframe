# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for what the slideshow does when the slide on screen is deleted.

Media leaves while it is still in the playlist: the Media page deletes it, someone deletes
it over Samba, a strict Google Photos sync prunes an album the frame no longer mirrors.
The backend drops it on its next scan, but the render loop only learns by looking — and on
a live frame it did not look.  It held a slide whose texture could never load, which meant
a black screen retried at render rate with a traceback per attempt: several hundred
tracebacks and a photo frame showing nothing, from a deletion the user asked for.
"""

from __future__ import annotations

import logging
from pathlib import Path
from unittest import mock

import pytest
from PIL import Image

from metixel.frontend.presentation.engine import PresentationEngine
from metixel.shared.config import Config
from metixel.shared.models import MediaItem, MediaType

SCHED = "metixel.frontend.presentation.scheduler"
PRELOAD = "metixel.frontend.presentation.preload"


def _jpeg(path: Path, size: tuple[int, int] = (16, 16)) -> Path:
    Image.new("RGB", size, color=(0, 128, 255)).save(path, "JPEG")
    return path


def _image(item_id: str, path: Path) -> MediaItem:
    _jpeg(path)
    return MediaItem(
        id=item_id,
        original_path=path,
        cached_path=path,
        media_type=MediaType.IMAGE,
        width=1920,
        height=1080,
    )


@pytest.fixture
def backend():
    b = mock.MagicMock()
    b.width = 1920
    b.height = 1080
    b.supports_video = True
    b.gpu_memory_info.return_value = None
    return b


@pytest.fixture
def config():
    cfg = Config()
    cfg.update("slideshow", {"shuffle": False, "transition_style": "none"})
    return cfg


@pytest.fixture
def engine(config, backend, tmp_path, monkeypatch):
    monkeypatch.setenv("METIXEL_RUN_DIR", str(tmp_path / "run"))
    return PresentationEngine(config, backend)


def _join_preload(eng: PresentationEngine) -> None:
    thread = eng._preload_thread
    if thread is not None:
        thread.join(timeout=5.0)


class TestRenderSkipsASlideThatIsGone:
    def test_the_slideshow_steps_past_a_deleted_slide(
        self, engine: PresentationEngine, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        shown = _image("shown", tmp_path / "shown.jpg")
        next_one = _image("next", tmp_path / "next.jpg")
        engine.set_queue([shown, next_one])
        _join_preload(engine)
        assert engine._queue[engine._current_idx].id == "shown"

        # The user deleted it, and its texture is therefore not on the GPU.
        shown.original_path.unlink()
        engine._tex[engine._active] = None

        with caplog.at_level(logging.DEBUG, logger=SCHED):
            engine.render()

        assert engine._queue[engine._current_idx].id == "next"
        assert any("no longer on disk" in r.getMessage() for r in caplog.records)
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_a_slide_that_is_only_slow_to_load_is_not_skipped(
        self, engine: PresentationEngine, tmp_path: Path
    ) -> None:
        """A missing *texture* is not a missing *file* — the preload may just be behind."""
        current = _image("current", tmp_path / "current.jpg")
        other = _image("other", tmp_path / "other.jpg")
        engine.set_queue([current, other])
        _join_preload(engine)
        engine._tex[engine._active] = None

        engine.render()

        assert engine._queue[engine._current_idx].id == "current"

    def test_a_single_deleted_slide_holds_instead_of_spinning(
        self, engine: PresentationEngine, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Advancing a one-item queue would re-enter the same slide at 30 Hz."""
        only = _image("only", tmp_path / "only.jpg")
        engine.set_queue([only])
        _join_preload(engine)
        only.original_path.unlink()
        engine._tex[engine._active] = None

        with caplog.at_level(logging.DEBUG, logger=SCHED):
            for _ in range(5):
                engine.render()

        assert engine._current_idx == 0
        said = [r for r in caplog.records if "no longer on disk" in r.getMessage()]
        assert len(said) == 1, (
            "holding is fine; announcing the same missing slide every frame is not"
        )

    def test_the_note_set_does_not_grow_with_the_process(
        self, engine: PresentationEngine, tmp_path: Path
    ) -> None:
        """Notes for files the playlist no longer carries are dropped."""
        gone = _image("gone", tmp_path / "gone.jpg")
        engine.set_queue([gone])
        gone.original_path.unlink()
        engine._tex[engine._active] = None
        engine.render()
        assert engine._off_disk_slides == {str(gone.cached_path)}

        survivor = _image("survivor", tmp_path / "survivor.jpg")
        engine.set_queue([survivor])

        assert engine._off_disk_slides == set()


class TestPreloadReportsAGoneFileQuietly:
    def test_preloading_a_deleted_file_is_not_an_error(
        self, engine: PresentationEngine, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        item = _image("deleted", tmp_path / "deleted.jpg")
        item.original_path.unlink()

        with caplog.at_level(logging.DEBUG, logger=PRELOAD):
            assert engine._load_texture_for_item(item) is None

        assert not [r for r in caplog.records if r.levelno >= logging.ERROR], (
            "a file the user deleted is not a renderer fault"
        )
        assert not [r for r in caplog.records if r.exc_info]
        assert any("the file is gone" in r.getMessage() for r in caplog.records)

    def test_a_corrupt_file_is_still_reported_as_one(
        self, engine: PresentationEngine, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        broken = tmp_path / "broken.jpg"
        broken.write_bytes(b"not a jpeg at all")
        item = MediaItem(
            id="broken",
            original_path=broken,
            cached_path=broken,
            media_type=MediaType.IMAGE,
            width=1920,
            height=1080,
        )

        with caplog.at_level(logging.DEBUG, logger=PRELOAD):
            assert engine._load_texture_for_item(item) is None

        assert any(r.exc_info for r in caplog.records), (
            "a genuinely unreadable file must keep its traceback"
        )

    def test_the_preload_worker_reports_it_quietly_too(
        self, engine: PresentationEngine, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The threaded preload worker is the path a live frame actually takes."""
        item = _image("worker", tmp_path / "worker.jpg")
        item.original_path.unlink()

        with caplog.at_level(logging.DEBUG, logger=PRELOAD):
            engine._preload_worker(item)

        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert not [r for r in caplog.records if r.exc_info]
        assert any("the file is gone" in r.getMessage() for r in caplog.records)
        assert engine._preload_array is None, (
            "the pending slot must still be cleared, or the render loop waits forever"
        )

    def test_the_worker_keeps_its_traceback_for_a_real_fault(
        self, engine: PresentationEngine, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        broken = tmp_path / "broken.jpg"
        broken.write_bytes(b"not a jpeg at all")
        item = MediaItem(
            id="broken",
            original_path=broken,
            cached_path=broken,
            media_type=MediaType.IMAGE,
            width=1920,
            height=1080,
        )

        with caplog.at_level(logging.DEBUG, logger=PRELOAD):
            engine._preload_worker(item)

        assert any(r.levelno >= logging.ERROR for r in caplog.records)
        assert engine._preload_array is None
