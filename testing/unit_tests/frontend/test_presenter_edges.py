# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Presenter edge cases not covered by test_presenter.py.

Reuses FakeBackend / item builders from test_presenter.py. Fakes only:
no hardware, Qt, or network.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from metixel.frontend.presentation.presenter import Presenter
from metixel.shared.config import Config

from .test_presenter import FakeBackend, _image_item, _video_item


@pytest.fixture
def config() -> Config:
    cfg = Config()
    cfg.update("slideshow", {"shuffle": False, "image_duration_seconds": 30})
    # Holds off: these cases assert immediate playback / instant end.
    cfg.update("video", {"first_frame_hold_ms": 0, "last_frame_hold_ms": 0})
    return cfg


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend()


@pytest.fixture
def presenter(config: Config, backend: FakeBackend, tmp_path: Path, monkeypatch) -> Presenter:
    monkeypatch.setenv("METIXEL_RUN_DIR", str(tmp_path / "run"))
    return Presenter(config, backend)  # type: ignore[arg-type]


class FileCheckingBackend(FakeBackend):
    """load_image raises for paths that do not exist on disk."""

    def load_image(self, path: object) -> object:
        if not Path(str(path)).is_file():
            raise FileNotFoundError(str(path))
        return super().load_image(path)


class TestWrapAround:
    def test_next_wraps_from_last_to_first(self, presenter, tmp_path):
        presenter.set_queue(
            [_image_item("a", tmp_path / "a.jpg"), _image_item("b", tmp_path / "b.jpg")]
        )
        presenter.next_item()
        assert presenter.current_index == 1
        presenter.next_item()
        assert presenter.current_index == 0
        assert presenter.current_item.id == "a"

    def test_prev_wraps_from_first_to_last(self, presenter, tmp_path):
        presenter.set_queue(
            [_image_item("a", tmp_path / "a.jpg"), _image_item("b", tmp_path / "b.jpg")]
        )
        presenter.prev_item()
        assert presenter.current_index == 1
        assert presenter.current_item.id == "b"

    def test_next_on_empty_queue_is_noop(self, presenter):
        presenter.next_item()
        presenter.prev_item()
        assert presenter.current_index == -1
        assert presenter.current_item is None

    def test_single_item_next_stays_put(self, presenter, tmp_path):
        presenter.set_queue([_image_item("only", tmp_path / "only.jpg")])
        presenter.next_item()
        assert presenter.current_index == 0
        presenter.prev_item()
        assert presenter.current_index == 0

    def test_next_unpauses(self, presenter, tmp_path):
        presenter.set_queue(
            [_image_item("a", tmp_path / "a.jpg"), _image_item("b", tmp_path / "b.jpg")]
        )
        presenter.pause()
        assert presenter.paused
        presenter.next_item()
        assert not presenter.paused


class TestSwitchAlbum:
    def test_switch_album_does_not_disturb_queue(self, presenter, tmp_path):
        presenter.set_queue([_image_item("a", tmp_path / "a.jpg")])
        presenter.switch_album("album-42")
        assert presenter.current_index == 0
        assert presenter.current_item.id == "a"
        assert len(presenter.queue) == 1

    def test_switch_album_on_empty_queue_is_safe(self, presenter):
        presenter.switch_album("anything")  # must not raise


class TestEndVideoDistinction:
    def test_end_video_marks_ended_and_rewinds_clock(self, presenter, tmp_path):
        presenter.set_queue([_video_item("v", tmp_path / "v.mp4", duration=10.0)])
        assert presenter.video_active
        presenter._item_start_time = time.monotonic() - 99.0
        presenter._end_video(presenter.current_item)
        assert not presenter.video_active
        assert presenter._video_ended_id == "v"
        # Clock rewound to now - duration, so the out-transition takes over.
        elapsed = time.monotonic() - presenter._item_start_time
        assert 9.0 <= elapsed <= 11.0

    def test_expiry_path_ends_video_without_eof(self, presenter, backend, tmp_path):
        """elapsed >= duration (not video_finished) also ends the video."""
        presenter.set_queue([_video_item("v", tmp_path / "v.mp4", duration=10.0)])
        assert presenter.video_active
        assert not backend.video_finished()
        presenter._item_start_time = time.monotonic() - 11.0  # window expired
        presenter.render()
        assert not presenter.video_active
        assert backend.stopped >= 1
        assert presenter._video_ended_id == "v"

    def test_eof_path_ends_video_and_marks_ended(self, presenter, backend, tmp_path):
        presenter.set_queue([_video_item("v", tmp_path / "v.mp4", duration=10.0)])
        backend.finish_video()
        presenter.render()
        assert not presenter.video_active
        assert presenter._video_ended_id == "v"


class TestVideoMissingFrames:
    def test_video_without_poster_file_still_queues(self, config, tmp_path, monkeypatch):
        monkeypatch.setenv("METIXEL_RUN_DIR", str(tmp_path / "run"))
        backend = FileCheckingBackend()
        presenter = Presenter(config, backend)  # type: ignore[arg-type]
        video = _video_item("v", tmp_path / "missing.mp4")
        video.first_frame_path = tmp_path / "missing.1.frame"
        video.last_frame_path = tmp_path / "missing.2.frame"
        presenter.set_queue([video])
        assert len(presenter.queue) == 1
        # Poster load failed -> nothing presented, but no crash and no video.
        assert not presenter.video_active
        assert not presenter.has_visible_frame

    def test_image_for_missing_poster_returns_none(self, config, tmp_path, monkeypatch):
        monkeypatch.setenv("METIXEL_RUN_DIR", str(tmp_path / "run"))
        backend = FileCheckingBackend()
        presenter = Presenter(config, backend)  # type: ignore[arg-type]
        cached = tmp_path / "v.mp4"
        cached.write_bytes(b"x")
        video = _video_item("v", cached)
        video.first_frame_path = tmp_path / "absent.1.frame"  # missing poster
        # _load_uncached tries first_frame_path first and gets None.
        assert presenter._image_for(video) is None

    def test_preload_last_frame_missing_file_is_latched(self, presenter, tmp_path):
        video = _video_item("v", tmp_path / "v.mp4", duration=10.0)
        presenter.set_queue([video])
        # Missing last-frame file: _load_uncached returns None via FakeBackend?
        # FakeBackend always succeeds, so force failure by patching load.
        presenter._backend.load_image = lambda _p: (_ for _ in ()).throw(OSError("no"))
        presenter._preload_last_frame(video, elapsed=5.0)
        assert presenter._video_last_frame_ready is True
        assert presenter._preloaded_last_frame is None


class TestVisibleFrameStates:
    def test_has_visible_frame_false_before_queue(self, presenter):
        assert not presenter.has_visible_frame
        assert presenter.current_item is None
        assert presenter.video_active is False

    def test_has_visible_frame_true_after_first_present(self, presenter, tmp_path):
        presenter.set_queue([_image_item("a", tmp_path / "a.jpg")])
        assert presenter.has_visible_frame
        assert presenter.current_item.id == "a"

    def test_video_active_only_for_playing_video(self, presenter, tmp_path):
        presenter.set_queue([_image_item("a", tmp_path / "a.jpg")])
        assert not presenter.video_active
        presenter.set_queue([_video_item("v", tmp_path / "v.mp4")])
        assert presenter.video_active

    def test_current_item_none_when_index_out_of_range(self, presenter):
        presenter._current_idx = 5
        assert presenter.current_item is None
