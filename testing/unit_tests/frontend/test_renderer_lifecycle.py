# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for FrontendRenderer shutdown and playlist hot-reload robustness."""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest

from metixel.frontend.renderer import FrontendRenderer


@pytest.fixture
def renderer(tmp_path: Path, monkeypatch) -> FrontendRenderer:
    from metixel.shared.config import Config

    monkeypatch.setenv("METIXEL_RUN_DIR", str(tmp_path / "run"))
    config_path = tmp_path / "config.json"
    Config().save(config_path)
    r = FrontendRenderer(config_path=config_path)
    r._ipc_server = mock.MagicMock()
    return r


class TestShutdown:
    def test_stops_running_video_before_destroying_backend(self, renderer):
        """A VLC subprocess is not owned by the display backend — it must be
        killed explicitly or it outlives the frontend restart."""
        calls: list[str] = []
        presentation = mock.MagicMock()
        presentation._video_stop.side_effect = lambda: calls.append("video_stop")
        backend = mock.MagicMock()
        backend.destroy.side_effect = lambda: calls.append("destroy")
        renderer._presentation = presentation
        renderer._backend = backend

        renderer._shutdown()

        assert calls == ["video_stop", "destroy"]
        assert renderer._backend is None

    def test_video_stop_failure_does_not_abort_shutdown(self, renderer):
        presentation = mock.MagicMock()
        presentation._video_stop.side_effect = RuntimeError("boom")
        backend = mock.MagicMock()
        renderer._presentation = presentation
        renderer._backend = backend

        renderer._shutdown()  # must not raise

        backend.destroy.assert_called_once()

    def test_shutdown_without_presentation(self, renderer):
        renderer._presentation = None
        renderer._backend = mock.MagicMock()
        renderer._shutdown()
        assert renderer._backend is None


class TestPlaylistHotReload:
    def _write_playlist(self, renderer: FrontendRenderer, entries: list[dict]) -> None:
        renderer._playlist_path.parent.mkdir(parents=True, exist_ok=True)
        renderer._playlist_path.write_text(json.dumps(entries), encoding="utf-8")
        renderer._playlist_mtime = 0.0

    def test_malformed_entry_with_wrong_type_is_skipped(self, renderer, tmp_path):
        """A ``TypeError`` from a bad field type must not take down the loop
        (``_load_backend_playlist`` already tolerated it; the hot-reload path
        did not)."""
        good = {
            "id": "a",
            "original_path": str(tmp_path / "a.jpg"),
            "cached_path": str(tmp_path / "a.jpg"),
            "media_type": "image",
            "width": 100,
            "height": 100,
        }
        bad = dict(good, id="b", thumbnail_path=12345)  # Path(12345) → TypeError
        self._write_playlist(renderer, [bad, good])
        presentation = mock.MagicMock()
        presentation._queue = []
        renderer._presentation = presentation

        renderer._check_playlist_changed()

        presentation.set_queue.assert_called_once()
        items = presentation.set_queue.call_args[0][0]
        assert [i.id for i in items] == ["a"]

    def test_bad_enum_value_is_skipped(self, renderer, tmp_path):
        good = {
            "id": "a",
            "original_path": str(tmp_path / "a.jpg"),
            "cached_path": str(tmp_path / "a.jpg"),
            "media_type": "image",
        }
        bad = dict(good, id="b", media_type="hologram")  # ValueError
        self._write_playlist(renderer, [bad, good])
        presentation = mock.MagicMock()
        presentation._queue = []
        renderer._presentation = presentation

        renderer._check_playlist_changed()

        items = presentation.set_queue.call_args[0][0]
        assert [i.id for i in items] == ["a"]

    def test_load_backend_playlist_skips_wrong_types(self, renderer, tmp_path, monkeypatch):
        good = {
            "id": "a",
            "original_path": str(tmp_path / "a.jpg"),
            "cached_path": str(tmp_path / "a.jpg"),
            "media_type": "image",
        }
        bad = dict(good, id="b", transcode_status="nonsense")  # ValueError
        self._write_playlist(renderer, [bad, good])

        items = FrontendRenderer._load_backend_playlist()

        assert [i.id for i in items] == ["a"]


class TestShowItemRefreshesPlaylist:
    def test_shows_rotated_photo_not_the_stale_one(self, renderer, tmp_path, monkeypatch):
        """Same path, new id: without the refresh the path fallback would
        find the old item and show the photo un-rotated."""
        from PIL import Image

        from metixel.frontend.presentation.engine import PresentationEngine
        from metixel.shared.config import Config
        from metixel.shared.ipc import ControlMessage
        from metixel.shared.models import MediaItem, MediaType

        paths = [tmp_path / f"{n}.jpg" for n in ("a", "b")]
        for p in paths:
            Image.new("RGB", (16, 16)).save(p)
        backend = mock.MagicMock(width=1920, height=1080, supports_video=True)
        backend.gpu_memory_info.return_value = None
        engine = PresentationEngine(Config(), backend)
        engine.set_queue(
            [
                MediaItem(
                    id=f"{p.stem}-old", original_path=p, cached_path=p, media_type=MediaType.IMAGE
                )
                for p in paths
            ]
        )
        renderer._presentation = engine
        renderer._playlist_path.parent.mkdir(parents=True, exist_ok=True)
        renderer._playlist_path.write_text(
            json.dumps(
                [
                    {"id": i, "original_path": str(p), "cached_path": str(p), "media_type": "image"}
                    for i, p in zip(("a-old", "b-new"), paths, strict=True)
                ]
            )
        )
        renderer._handle_control_message(
            ControlMessage(cmd="show_item", args={"id": "b-new", "path": str(paths[1])})
        )
        assert engine._queue[engine._current_idx].id == "b-new"
        assert "b-old" not in [i.id for i in engine._queue]


class TestShowItemFailureFeedback:
    def test_tells_the_user_when_the_item_cannot_be_shown(self, renderer, monkeypatch) -> None:
        """A show for an item that is not in the (refreshed) queue must
        surface on-screen feedback instead of failing silently."""
        import metixel.frontend.renderer as renderer_mod
        from metixel.shared.ipc import ControlMessage

        engine = mock.MagicMock()
        engine.show_item.return_value = False
        renderer._presentation = engine

        feedback: list[tuple[str, str, float]] = []
        monkeypatch.setattr(
            renderer_mod,
            "_show_feedback",
            lambda overlay, title, body, duration: feedback.append((title, body, duration)),
        )

        renderer._handle_control_message(
            ControlMessage(cmd="show_item", args={"id": "gone", "path": "/gone.jpg"})
        )

        assert feedback == [("Show now", "That item can't be shown right now", 3.0)]
        engine.show_item.assert_called_once_with("gone", "/gone.jpg")
