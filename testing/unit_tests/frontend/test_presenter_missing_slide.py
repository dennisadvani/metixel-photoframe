# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for what the slideshow does when a queued slide's file is deleted.

Ported from the pi3d engine's ``test_engine_missing_slide``: the behaviour
survives the QML rewrite, the texture slots it was written against do not.
Media leaves while it is still in the playlist (the Media page deletes it,
someone deletes it over Samba, a strict sync prunes it).  The backend drops
it on its next scan, but the render loop only learns by looking — so
``_advance``/``_jump_to`` walk past a slide whose file is gone instead of
landing on it and drawing a black frame at the boundary.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from metixel.framing.layout import RenderPlan
from metixel.frontend.presentation.presenter import Presenter
from metixel.shared.models import MediaItem, MediaType


class FakeBackend:
    """Minimal stand-in for a DisplayBackend (see test_presenter.py).

    Kept local rather than imported from there: importing a test module from
    another test module makes mypy see it under two module names.
    """

    def __init__(self, *, width: int = 1920, height: int = 1200, video: bool = True) -> None:
        self.width = width
        self.height = height
        self._supports_video = video
        self.presented: list[tuple[RenderPlan, object, float]] = []
        self.played: list[Path] = []
        self.stopped = 0
        self.paused: list[bool] = []
        self.loaded: list[object] = []
        self.unloaded: list[object] = []
        self._running = True
        self._video_playing = False
        self._video_finished = False

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def supports_video(self) -> bool:
        return self._supports_video

    def present(
        self,
        plan: RenderPlan,
        image: object = None,
        alpha: float = 1.0,
        backdrop_source: object = None,
    ) -> None:
        self.presented.append((plan, image, alpha))

    def load_image(self, path: object) -> object:
        self.loaded.append(path)
        return f"image:{path}"

    def unload_image(self, handle: object) -> None:
        self.unloaded.append(handle)

    def play_video(self, path: Path, plan: RenderPlan) -> bool:
        if not self._supports_video:
            return False
        self.played.append(path)
        self._video_playing = True
        self._video_finished = False
        return True

    def stop_video(self) -> None:
        self.stopped += 1
        self._video_playing = False

    def pause_video(self, paused: bool = True) -> None:
        self.paused.append(paused)

    def video_playing(self) -> bool:
        return self._video_playing

    def video_finished(self) -> bool:
        return self._video_finished

    def set_background(self, color: tuple[float, float, float, float]) -> None:
        pass

    def clear(self) -> None:
        pass

    def display_power(self, on: bool) -> None:
        pass

    # Ambient backdrop (ABC defaults).
    def backdrop_ready(self, plan: object, source: object) -> bool:
        return True

    def warm_backdrop(self, plan: object, source: object, handle: object = None) -> None:
        pass

    def collect_warm_backdrop(self) -> bool:
        return False


def _on_disk(item_id: str, path: Path) -> MediaItem:
    """An image item whose file actually exists on disk."""
    path.touch()
    return MediaItem(
        id=item_id,
        original_path=path,
        cached_path=path,
        media_type=MediaType.IMAGE,
        width=1920,
        height=1080,
    )


@pytest.fixture
def presenter(config, backend, tmp_path, monkeypatch) -> Presenter:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("METIXEL_RUN_DIR", str(tmp_path / "run"))
    return Presenter(config, backend)  # type: ignore[arg-type]


@pytest.fixture
def config():  # type: ignore[no-untyped-def]
    from metixel.shared.config import Config

    cfg = Config()
    cfg.update("slideshow", {"shuffle": False, "image_duration_seconds": 30})
    return cfg


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend()


class TestAdvanceSkipsDeletedSlides:
    def test_next_item_walks_past_a_deleted_slide(
        self, presenter: Presenter, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        a = _on_disk("a", tmp_path / "a.jpg")
        gone = _on_disk("gone", tmp_path / "gone.jpg")
        c = _on_disk("c", tmp_path / "c.jpg")
        presenter.set_queue([a, gone, c])
        assert presenter.current_index == 0

        gone.original_path.unlink()
        with caplog.at_level(logging.INFO, logger="metixel.frontend.presentation.presenter"):
            presenter.next_item()

        assert presenter.current_item is not None
        assert presenter.current_item.id == "c"
        assert any("no longer on disk" in r.getMessage() for r in caplog.records)

    def test_timed_advance_walks_past_a_deleted_slide(
        self, presenter: Presenter, tmp_path: Path
    ) -> None:
        a = _on_disk("a", tmp_path / "a.jpg")
        gone = _on_disk("gone", tmp_path / "gone.jpg")
        c = _on_disk("c", tmp_path / "c.jpg")
        presenter.set_queue([a, gone, c])
        gone.original_path.unlink()

        presenter._advance()

        assert presenter.current_item is not None
        assert presenter.current_item.id == "c"

    def test_entirely_stale_playlist_does_not_spin(
        self, presenter: Presenter, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        a = _on_disk("a", tmp_path / "a.jpg")
        b = _on_disk("b", tmp_path / "b.jpg")
        presenter.set_queue([a, b])
        a.original_path.unlink()
        b.original_path.unlink()

        with caplog.at_level(logging.INFO, logger="metixel.frontend.presentation.presenter"):
            for _ in range(20):
                presenter.next_item()

        assert 0 <= presenter.current_index < len(presenter.queue)
        said = [r for r in caplog.records if "no longer on disk" in r.getMessage()]
        assert len(said) <= 2, "at most one line per missing file, not one per advance"
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_off_disk_report_is_pruned_when_queue_is_replaced(
        self, presenter: Presenter, tmp_path: Path
    ) -> None:
        gone = _on_disk("gone", tmp_path / "gone.jpg")
        presenter.set_queue([gone])
        gone.original_path.unlink()
        presenter.next_item()
        assert presenter._off_disk_slides == {str(gone.cached_path)}

        presenter.set_queue([_on_disk("survivor", tmp_path / "survivor.jpg")])
        assert presenter._off_disk_slides == set()


class TestShowItem:
    def test_show_item_by_id(self, presenter: Presenter, tmp_path: Path) -> None:
        presenter.set_queue(
            [
                _on_disk("a", tmp_path / "a.jpg"),
                _on_disk("b", tmp_path / "b.jpg"),
                _on_disk("c", tmp_path / "c.jpg"),
            ]
        )
        assert presenter.show_item("c") is True
        assert presenter.current_item is not None
        assert presenter.current_item.id == "c"

    def test_show_item_by_path(self, presenter: Presenter, tmp_path: Path) -> None:
        b_path = tmp_path / "b.jpg"
        presenter.set_queue([_on_disk("a", tmp_path / "a.jpg"), _on_disk("b", b_path)])
        assert presenter.show_item("", str(b_path)) is True
        assert presenter.current_item is not None
        assert presenter.current_item.id == "b"

    def test_show_item_unknown_returns_false(self, presenter: Presenter, tmp_path: Path) -> None:
        presenter.set_queue([_on_disk("a", tmp_path / "a.jpg")])
        assert presenter.show_item("nope") is False
        assert presenter.current_index == 0

    def test_show_item_lifts_pause(self, presenter: Presenter, tmp_path: Path) -> None:
        presenter.set_queue([_on_disk("a", tmp_path / "a.jpg"), _on_disk("b", tmp_path / "b.jpg")])
        presenter.pause()
        assert presenter.paused
        assert presenter.show_item("b") is True
        assert not presenter.paused
