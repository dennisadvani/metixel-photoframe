# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Renderer playlist hot-reload and IPC control dispatch.

Constructed via ``__new__`` with fakes injected, so no real backend, Qt,
IPC socket, or config file is needed. Playlist files live in ``tmp_path``
and the run dir is redirected via ``METIXEL_RUN_DIR``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest import mock

import pytest

from metixel.frontend.overlay.manager import OverlayManager
from metixel.frontend.overlay.message_layer import MessageLayer
from metixel.frontend.overlay.test_pattern_layer import TestPatternLayer
from metixel.frontend.presentation.presenter import Presenter
from metixel.frontend.renderer import FrontendRenderer
from metixel.shared.config import Config
from metixel.shared.ipc import ControlMessage

from .test_presenter import FakeBackend


def _bare_renderer() -> FrontendRenderer:
    return object.__new__(FrontendRenderer)


def _entry(item_id: str, tmp_path: Path, *, media_type: str = "image") -> dict:
    return {
        "id": item_id,
        "original_path": str(tmp_path / f"{item_id}.jpg"),
        "cached_path": str(tmp_path / f"{item_id}.jpg"),
        "media_type": media_type,
        "width": 1920,
        "height": 1080,
    }


def _write_playlist(path: Path, entries: list) -> None:
    path.write_text(json.dumps(entries), encoding="utf-8")


def _renderer_with_presenter(tmp_path, monkeypatch, config=None) -> FrontendRenderer:
    monkeypatch.setenv("METIXEL_RUN_DIR", str(tmp_path / "run"))
    renderer = _bare_renderer()
    renderer._config = config or Config()
    renderer._backend = FakeBackend()  # type: ignore[assignment]
    renderer._presentation = Presenter(renderer._config, renderer._backend)  # type: ignore[arg-type]
    renderer._playlist_path = tmp_path / "playlist.json"
    renderer._playlist_mtime = 0.0
    renderer._overlay = None
    renderer._curtain = mock.MagicMock()
    renderer._boot_layer = mock.MagicMock()
    renderer._boot_was_active = False
    renderer._test_pattern_layer = TestPatternLayer()
    renderer._test_pattern_paused_slideshow = False
    renderer._curtain_callback = None
    return renderer


@pytest.fixture(autouse=True)
def _no_notify(monkeypatch):
    monkeypatch.setattr(
        FrontendRenderer,
        "_notify_slideshow_started",
        lambda self: None,
    )


# ---------------------------------------------------------------------------
# _load_backend_playlist (static, reads run_path("playlist.json"))
# ---------------------------------------------------------------------------


class TestLoadBackendPlaylist:
    def test_missing_file_returns_empty(self, tmp_path, monkeypatch):
        monkeypatch.setenv("METIXEL_RUN_DIR", str(tmp_path / "run"))
        assert FrontendRenderer._load_backend_playlist() == []

    def test_invalid_json_returns_empty(self, tmp_path, monkeypatch):
        monkeypatch.setenv("METIXEL_RUN_DIR", str(tmp_path / "run"))
        (tmp_path / "run").mkdir()
        (tmp_path / "run" / "playlist.json").write_text("{bad", encoding="utf-8")
        assert FrontendRenderer._load_backend_playlist() == []

    def test_skips_not_ready_cached_and_malformed(self, tmp_path, monkeypatch):
        run = tmp_path / "run"
        run.mkdir()
        ready = tmp_path / "ready.jpg"
        ready.write_bytes(b"x" * 2048)
        not_ready = tmp_path / "pending.jpg"  # never written -> not ready
        entries = [
            _entry("good", tmp_path),  # cached == original: always passes
            {
                "id": "pending",
                "original_path": str(tmp_path / "src.jpg"),
                "cached_path": str(not_ready),
                "media_type": "image",
            },
            {"id": "broken"},  # malformed: missing paths
        ]
        _write_playlist(run / "playlist.json", entries)
        monkeypatch.setenv("METIXEL_RUN_DIR", str(run))
        items = FrontendRenderer._load_backend_playlist()
        assert [i.id for i in items] == ["good"]

    def test_small_cached_file_is_not_ready(self, tmp_path, monkeypatch):
        run = tmp_path / "run"
        run.mkdir()
        tiny = tmp_path / "tiny.jpg"
        tiny.write_bytes(b"x" * 100)  # < 1024 bytes
        _write_playlist(
            run / "playlist.json",
            [
                {
                    "id": "tiny",
                    "original_path": str(tmp_path / "orig.jpg"),
                    "cached_path": str(tiny),
                    "media_type": "image",
                }
            ],
        )
        monkeypatch.setenv("METIXEL_RUN_DIR", str(run))
        assert FrontendRenderer._load_backend_playlist() == []


# ---------------------------------------------------------------------------
# _check_playlist_changed
# ---------------------------------------------------------------------------


class TestPlaylistChanged:
    def test_initial_load_populates_empty_queue(self, tmp_path, monkeypatch):
        renderer = _renderer_with_presenter(tmp_path, monkeypatch)
        _write_playlist(renderer._playlist_path, [_entry("a", tmp_path), _entry("b", tmp_path)])
        renderer._check_playlist_changed()
        # Shuffle is on by default, so order is intentionally random — assert
        # membership, not sequence.
        assert {i.id for i in renderer._presentation.queue} == {"a", "b"}

    def test_no_change_when_mtime_unchanged(self, tmp_path, monkeypatch):
        renderer = _renderer_with_presenter(tmp_path, monkeypatch)
        _write_playlist(renderer._playlist_path, [_entry("a", tmp_path)])
        renderer._check_playlist_changed()
        assert len(renderer._presentation.queue) == 1
        renderer._check_playlist_changed()  # same mtime -> no-op
        assert len(renderer._presentation.queue) == 1

    def test_add_and_remove_entries(self, tmp_path, monkeypatch):
        renderer = _renderer_with_presenter(tmp_path, monkeypatch)
        _write_playlist(renderer._playlist_path, [_entry("a", tmp_path), _entry("b", tmp_path)])
        renderer._check_playlist_changed()
        assert {i.id for i in renderer._presentation.queue} == {"a", "b"}
        _write_playlist(renderer._playlist_path, [_entry("b", tmp_path), _entry("c", tmp_path)])
        bumped = os.stat(renderer._playlist_path).st_mtime_ns + 1_000_000
        os.utime(renderer._playlist_path, ns=(bumped, bumped))
        renderer._check_playlist_changed()
        assert {i.id for i in renderer._presentation.queue} == {"b", "c"}

    def test_malformed_entries_skipped_in_hot_reload(self, tmp_path, monkeypatch):
        renderer = _renderer_with_presenter(tmp_path, monkeypatch)
        _write_playlist(
            renderer._playlist_path,
            [
                _entry("ok", tmp_path),
                {"id": "broken"},  # KeyError
                _entry("badtype", tmp_path, media_type="hologram"),  # ValueError
            ],
        )
        renderer._check_playlist_changed()
        assert [i.id for i in renderer._presentation.queue] == ["ok"]

    def test_empty_playlist_resets_queue_and_reactivates_boot(self, tmp_path, monkeypatch):
        renderer = _renderer_with_presenter(tmp_path, monkeypatch)
        _write_playlist(renderer._playlist_path, [_entry("a", tmp_path)])
        renderer._check_playlist_changed()
        assert len(renderer._presentation.queue) == 1
        _write_playlist(renderer._playlist_path, [])
        bumped = os.stat(renderer._playlist_path).st_mtime_ns + 1_000_000
        os.utime(renderer._playlist_path, ns=(bumped, bumped))
        renderer._check_playlist_changed()
        assert renderer._presentation.queue == []
        renderer._boot_layer.reactivate.assert_called_once()
        renderer._curtain.hold_black_now.assert_called_once()

    def test_missing_playlist_file_is_noop(self, tmp_path, monkeypatch):
        renderer = _renderer_with_presenter(tmp_path, monkeypatch)
        renderer._check_playlist_changed()  # file does not exist
        assert renderer._presentation.queue == []


# ---------------------------------------------------------------------------
# _handle_control_message
# ---------------------------------------------------------------------------


class _RecordingPresentation:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []
        self._paused = False

    @property
    def paused(self) -> bool:
        return self._paused

    def next_item(self):
        self.calls.append(("next", None))

    def prev_item(self):
        self.calls.append(("prev", None))

    def pause(self):
        self._paused = True
        self.calls.append(("pause", None))

    def resume(self):
        self._paused = False
        self.calls.append(("resume", None))

    def show_item(self, item_id, path=""):
        self.calls.append(("show_item", (item_id, path)))
        return item_id == "known"

    def switch_album(self, album_id):
        self.calls.append(("switch_album", album_id))


def _ipc_renderer(tmp_path, monkeypatch) -> FrontendRenderer:
    renderer = _bare_renderer()
    renderer._presentation = _RecordingPresentation()  # type: ignore[assignment]
    renderer._overlay = OverlayManager()
    msgs = MessageLayer()
    msgs.ensure_ready(mock.MagicMock(width=1920))
    renderer._overlay.add_layer(msgs)
    renderer._backend = mock.MagicMock()
    renderer._test_pattern_layer = TestPatternLayer()
    renderer._test_pattern_paused_slideshow = False
    renderer._curtain = mock.MagicMock()
    renderer._curtain.is_held = False
    renderer._playlist_path = tmp_path / "playlist.json"
    renderer._playlist_mtime = 0.0
    return renderer


class TestHandleControlMessage:
    def test_no_presentation_is_noop(self):
        renderer = _bare_renderer()
        renderer._presentation = None
        renderer._handle_control_message(ControlMessage("next"))  # must not raise

    def test_next_and_prev_dispatch(self, tmp_path, monkeypatch):
        renderer = _ipc_renderer(tmp_path, monkeypatch)
        renderer._handle_control_message(ControlMessage("next"))
        renderer._handle_control_message(ControlMessage("prev"))
        assert renderer._presentation.calls == [("next", None), ("prev", None)]

    def test_pause_and_resume_dispatch_with_feedback(self, tmp_path, monkeypatch):
        renderer = _ipc_renderer(tmp_path, monkeypatch)
        renderer._handle_control_message(ControlMessage("pause"))
        renderer._handle_control_message(ControlMessage("resume"))
        assert renderer._presentation.calls == [("pause", None), ("resume", None)]
        layer = renderer._overlay.get_layer("messages")
        assert len(layer._msgs) == 2  # feedback popups
        assert all(m.duration == 3.0 for m in layer._msgs)

    def test_toggle_pause_resumes_when_paused(self, tmp_path, monkeypatch):
        renderer = _ipc_renderer(tmp_path, monkeypatch)
        renderer._presentation._paused = True
        renderer._handle_control_message(ControlMessage("toggle_pause"))
        assert renderer._presentation.calls == [("resume", None)]
        assert not renderer._presentation._paused

    def test_toggle_pause_pauses_when_playing(self, tmp_path, monkeypatch):
        renderer = _ipc_renderer(tmp_path, monkeypatch)
        renderer._handle_control_message(ControlMessage("toggle_pause"))
        assert renderer._presentation.calls == [("pause", None)]

    def test_screen_off_on_dispatch_to_backend(self, tmp_path, monkeypatch):
        renderer = _ipc_renderer(tmp_path, monkeypatch)
        renderer._handle_control_message(ControlMessage("screen_off"))
        renderer._handle_control_message(ControlMessage("screen_on"))
        assert renderer._backend.display_power.call_args_list == [mock.call(False), mock.call(True)]

    def test_show_test_pattern_pauses_slideshow(self, tmp_path, monkeypatch):
        renderer = _ipc_renderer(tmp_path, monkeypatch)
        renderer._handle_control_message(ControlMessage("show_test_pattern", {"pattern": "black"}))
        assert renderer._test_pattern_layer.active
        assert renderer._presentation.calls == [("pause", None)]
        assert renderer._test_pattern_paused_slideshow is True

    def test_clear_test_pattern_resumes_only_if_we_paused(self, tmp_path, monkeypatch):
        renderer = _ipc_renderer(tmp_path, monkeypatch)
        renderer._handle_control_message(ControlMessage("show_test_pattern", {"pattern": "black"}))
        renderer._handle_control_message(ControlMessage("clear_test_pattern"))
        assert not renderer._test_pattern_layer.active
        assert renderer._presentation.calls == [("pause", None), ("resume", None)]
        assert renderer._test_pattern_paused_slideshow is False

    def test_unknown_test_pattern_does_not_pause(self, tmp_path, monkeypatch):
        renderer = _ipc_renderer(tmp_path, monkeypatch)
        renderer._handle_control_message(ControlMessage("show_test_pattern", {"pattern": "nope"}))
        assert not renderer._test_pattern_layer.active
        assert renderer._presentation.calls == []

    def test_switch_album_dispatch(self, tmp_path, monkeypatch):
        renderer = _ipc_renderer(tmp_path, monkeypatch)
        renderer._handle_control_message(ControlMessage("switch_album", {"album_id": "alb-1"}))
        assert renderer._presentation.calls == [("switch_album", "alb-1")]

    def test_show_and_dismiss_message(self, tmp_path, monkeypatch):
        renderer = _ipc_renderer(tmp_path, monkeypatch)
        renderer._handle_control_message(
            ControlMessage(
                "show_message",
                {"title": "Hi", "body": "There", "severity": "warning", "duration": 2.0},
            )
        )
        layer = renderer._overlay.get_layer("messages")
        assert len(layer._msgs) == 1
        assert layer._msgs[0].severity == "warning"
        assert layer._msgs[0].duration == 2.0
        layer.update({})  # hidden -> sliding_in (active)
        msg_id = layer._msgs[0].id
        renderer._handle_control_message(ControlMessage("dismiss_message", {"message_id": msg_id}))
        assert layer._msgs[0].state == "sliding_out"

    def test_dismiss_all_messages(self, tmp_path, monkeypatch):
        renderer = _ipc_renderer(tmp_path, monkeypatch)
        renderer._handle_control_message(ControlMessage("show_message", {"title": "A"}))
        renderer._handle_control_message(ControlMessage("show_message", {"title": "B"}))
        renderer._overlay.get_layer("messages").update({})  # make them active
        renderer._handle_control_message(ControlMessage("dismiss_all_messages"))
        layer = renderer._overlay.get_layer("messages")
        assert all(m.state == "sliding_out" for m in layer._msgs)

    def test_curtain_command_requests_curtain(self, tmp_path, monkeypatch):
        renderer = _ipc_renderer(tmp_path, monkeypatch)
        renderer._handle_control_message(ControlMessage("curtain", {"reason": "service restart"}))
        renderer._curtain.begin.assert_called_once_with("service restart")

    def test_unknown_command_is_ignored(self, tmp_path, monkeypatch):
        renderer = _ipc_renderer(tmp_path, monkeypatch)
        renderer._handle_control_message(ControlMessage("bogus"))
        assert renderer._presentation.calls == []


# ---------------------------------------------------------------------------
# _show_persistent_messages
# ---------------------------------------------------------------------------


class TestPersistentMessages:
    def _renderer_with_overlay(self, config: Config) -> FrontendRenderer:
        renderer = _bare_renderer()
        renderer._config = config
        renderer._overlay = OverlayManager()
        msgs = MessageLayer()
        msgs.ensure_ready(mock.MagicMock(width=1920))
        renderer._overlay.add_layer(msgs)
        return renderer

    def test_persistent_entries_shown_with_duration_zero(self):
        config = Config()
        config.update(
            "messages",
            {
                "enabled": True,
                "persistent": [
                    {"title": "Wi-Fi", "body": "Connect me", "severity": "info"},
                    {"title": "Two", "body": "B", "severity": "warning", "icon": "*"},
                ],
            },
        )
        renderer = self._renderer_with_overlay(config)
        renderer._show_persistent_messages()
        layer = renderer._overlay.get_layer("messages")
        assert len(layer._msgs) == 2
        assert all(m.duration == 0 for m in layer._msgs)
        assert layer._msgs[0].title == "Wi-Fi"
        assert layer._msgs[1].icon == "*"

    def test_disabled_shows_nothing(self):
        config = Config()
        config.update(
            "messages",
            {"enabled": False, "persistent": [{"title": "No", "body": ""}]},
        )
        renderer = self._renderer_with_overlay(config)
        renderer._show_persistent_messages()
        assert renderer._overlay.get_layer("messages")._msgs == []

    def test_empty_persistent_list_shows_nothing(self):
        renderer = self._renderer_with_overlay(Config())
        renderer._show_persistent_messages()
        assert renderer._overlay.get_layer("messages")._msgs == []

    def test_no_overlay_is_safe(self):
        renderer = _bare_renderer()
        renderer._config = Config()
        renderer._overlay = None
        renderer._show_persistent_messages()  # must not raise


# ---------------------------------------------------------------------------
# request_curtain (pure-ish, fake overlay/backend)
# ---------------------------------------------------------------------------


class TestRequestCurtain:
    def test_no_overlay_runs_callback_immediately(self):
        renderer = _bare_renderer()
        renderer._overlay = None
        renderer._backend = None
        called: list[str] = []
        renderer.request_curtain("restart", then=lambda: called.append("ran"))
        assert called == ["ran"]

    def test_already_held_runs_callback_immediately(self):
        renderer = _bare_renderer()
        renderer._overlay = mock.MagicMock()
        renderer._backend = mock.MagicMock()
        renderer._curtain = mock.MagicMock(is_held=True)
        called: list[str] = []
        renderer.request_curtain("restart", then=lambda: called.append("ran"))
        assert called == ["ran"]
        renderer._curtain.begin.assert_not_called()

    def test_fading_curtain_defers_callback(self):
        renderer = _bare_renderer()
        renderer._overlay = mock.MagicMock()
        renderer._backend = mock.MagicMock()
        renderer._curtain = mock.MagicMock(is_held=False)
        renderer.request_curtain("restart", then=lambda: None)
        renderer._curtain.begin.assert_called_once_with("restart")
        assert renderer._curtain_callback is not None
