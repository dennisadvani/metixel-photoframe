# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for BootLayer and MessageLayer state machines.

Fakes only: a hand-driven monotonic clock patched into each module and a
MagicMock backend. No hardware, Qt, or network.
"""

from __future__ import annotations

import json
from unittest import mock

import pytest

from metixel.frontend.overlay import boot_layer, message_layer
from metixel.frontend.overlay.boot_layer import BootLayer
from metixel.frontend.overlay.message_layer import (
    MAX_VISIBLE,
    SEVERITY_ICONS,
    MessageLayer,
    _wrap_text,
)


class _Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


@pytest.fixture
def boot_clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(boot_layer, "time", mock.MagicMock(monotonic=fake))
    return fake


@pytest.fixture
def msg_clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(message_layer, "time", mock.MagicMock(monotonic=fake))
    return fake


def _backend(width: int = 1920, height: int = 1080):
    backend = mock.MagicMock()
    backend.width = width
    backend.height = height
    backend.load_image.return_value = "tex"
    return backend


def _ready_boot(boot_clock, monkeypatch, tmp_path) -> BootLayer:
    """A BootLayer whose textures/layout are loaded and clock started."""
    monkeypatch.setattr(boot_layer, "_PROCESSING_STATUS_PATH", tmp_path / "processing_status.json")
    layer = BootLayer()
    layer.ensure_ready(_backend())
    return layer


# ---------------------------------------------------------------------------
# BootLayer: progress reading
# ---------------------------------------------------------------------------


class TestBootProgress:
    def test_missing_status_file_retains_last_value(self, boot_clock, tmp_path, monkeypatch):
        layer = _ready_boot(boot_clock, monkeypatch, tmp_path)
        layer._progress_pct = 42.0
        assert layer._read_progress_pct() == 42.0

    def test_reads_optimising_images_phase(self, boot_clock, tmp_path, monkeypatch):
        status = tmp_path / "processing_status.json"
        status.write_text(
            json.dumps({"phases": {"optimising_images": {"total": 10, "processed": 3}}}),
            encoding="utf-8",
        )
        layer = _ready_boot(boot_clock, monkeypatch, tmp_path)
        assert layer._read_progress_pct() == pytest.approx(30.0)

    def test_clamps_to_100(self, boot_clock, tmp_path, monkeypatch):
        status = tmp_path / "processing_status.json"
        status.write_text(
            json.dumps({"phases": {"optimising_images": {"total": 10, "processed": 25}}}),
            encoding="utf-8",
        )
        layer = _ready_boot(boot_clock, monkeypatch, tmp_path)
        assert layer._read_progress_pct() == 100.0

    def test_zero_total_retains_last_value(self, boot_clock, tmp_path, monkeypatch):
        status = tmp_path / "processing_status.json"
        status.write_text(
            json.dumps({"phases": {"optimising_images": {"total": 0, "processed": 5}}}),
            encoding="utf-8",
        )
        layer = _ready_boot(boot_clock, monkeypatch, tmp_path)
        layer._progress_pct = 17.0
        assert layer._read_progress_pct() == 17.0

    def test_invalid_json_retains_last_value(self, boot_clock, tmp_path, monkeypatch):
        status = tmp_path / "processing_status.json"
        status.write_text("{not json", encoding="utf-8")
        layer = _ready_boot(boot_clock, monkeypatch, tmp_path)
        layer._progress_pct = 9.0
        assert layer._read_progress_pct() == 9.0

    def test_update_picks_up_progress(self, boot_clock, tmp_path, monkeypatch):
        status = tmp_path / "processing_status.json"
        status.write_text(
            json.dumps({"phases": {"optimising_images": {"total": 4, "processed": 1}}}),
            encoding="utf-8",
        )
        layer = _ready_boot(boot_clock, monkeypatch, tmp_path)
        layer.update({"slideshow_ready": False, "queue_size": 0})
        assert layer._progress_pct == pytest.approx(25.0)

    def test_progress_hidden_once_queue_has_enough_items(self, boot_clock, tmp_path, monkeypatch):
        layer = _ready_boot(boot_clock, monkeypatch, tmp_path)
        layer.update({"slideshow_ready": False, "queue_size": 5})
        assert not layer._progress_hidden
        layer.update({"slideshow_ready": False, "queue_size": 6})
        assert layer._progress_hidden

    def test_progress_not_rendered_when_hidden(self, boot_clock, tmp_path, monkeypatch):
        layer = _ready_boot(boot_clock, monkeypatch, tmp_path)
        layer._progress_pct = 50.0
        layer._progress_hidden = True
        # Background + logo + spinner only (no progress rects).
        assert len(layer.render()) == 3


# ---------------------------------------------------------------------------
# BootLayer: fade-out timing, minimum display, dismiss, reactivate
# ---------------------------------------------------------------------------


class TestBootFade:
    def test_minimum_display_blocks_fade(self, boot_clock, tmp_path, monkeypatch):
        layer = _ready_boot(boot_clock, monkeypatch, tmp_path)
        # ensure_ready set _start_time to now; slideshow ready but < 3s elapsed.
        layer.update({"slideshow_ready": True, "queue_size": 0})
        assert layer._state == "active"
        assert not layer.is_fading

    def test_fades_after_minimum_display_and_ready(self, boot_clock, tmp_path, monkeypatch):
        layer = _ready_boot(boot_clock, monkeypatch, tmp_path)
        boot_clock.advance(3.0)
        layer.update({"slideshow_ready": True, "queue_size": 0})
        assert layer.is_fading
        assert layer._state == "fading"

    def test_no_fade_when_not_ready(self, boot_clock, tmp_path, monkeypatch):
        layer = _ready_boot(boot_clock, monkeypatch, tmp_path)
        boot_clock.advance(10.0)
        layer.update({"slideshow_ready": False, "queue_size": 0})
        assert layer._state == "active"

    def test_fade_alpha_decays_then_finishes(self, boot_clock, tmp_path, monkeypatch):
        layer = _ready_boot(boot_clock, monkeypatch, tmp_path)
        boot_clock.advance(3.0)
        layer.update({"slideshow_ready": True})
        assert layer.is_fading
        boot_clock.advance(0.4)
        layer.update({})
        assert 0.0 < layer._alpha < 1.0
        boot_clock.advance(0.5)  # past _FADE_DURATION (0.8s)
        layer.update({})
        assert layer.is_done
        assert not layer.visible
        assert layer._alpha == 0.0
        assert layer.needs_repaint is False

    def test_video_playing_dismisses_immediately(self, boot_clock, tmp_path, monkeypatch):
        layer = _ready_boot(boot_clock, monkeypatch, tmp_path)
        layer.update({"video_playing": True})
        assert layer.is_done
        assert not layer.visible

    def test_dismiss_immediate_is_idempotent(self):
        layer = BootLayer()
        layer.dismiss_immediate()
        layer.dismiss_immediate()
        assert layer.is_done
        assert layer._alpha == 0.0

    def test_update_is_noop_when_done(self, boot_clock):
        layer = BootLayer()
        layer.dismiss_immediate()
        layer.update({"video_playing": False, "slideshow_ready": True})
        assert layer.is_done

    def test_render_empty_when_done(self, boot_clock, tmp_path, monkeypatch):
        layer = _ready_boot(boot_clock, monkeypatch, tmp_path)
        layer.dismiss_immediate()
        assert layer.render() == []

    def test_render_empty_before_layout(self):
        assert BootLayer().render() == []


class TestBootReactivate:
    def test_reactivate_after_done_restores_active(self, boot_clock, tmp_path, monkeypatch):
        layer = _ready_boot(boot_clock, monkeypatch, tmp_path)
        layer.dismiss_immediate()
        layer.reactivate()
        assert layer._state == "active"
        assert layer.visible
        assert layer._alpha == 1.0
        assert layer._tex_loaded is False
        assert layer._progress_hidden is False
        assert layer._progress_pct == 0.0
        assert layer._reset_mode is True

    def test_reactivate_is_noop_when_already_active(self, boot_clock, tmp_path, monkeypatch):
        layer = _ready_boot(boot_clock, monkeypatch, tmp_path)
        assert layer._reset_mode is False
        layer.reactivate()
        assert layer._reset_mode is False
        assert layer._state == "active"

    def test_reset_mode_skips_minimum_display(self, boot_clock, tmp_path, monkeypatch):
        layer = _ready_boot(boot_clock, monkeypatch, tmp_path)
        layer.dismiss_immediate()
        layer.reactivate()
        layer._start_time = boot_clock()  # just started, well under 3s
        layer.update({"slideshow_ready": True, "queue_size": 0})
        assert layer.is_fading

    def test_reset_mode_hides_progress_bar(self, boot_clock, tmp_path, monkeypatch):
        layer = _ready_boot(boot_clock, monkeypatch, tmp_path)
        layer.dismiss_immediate()
        layer.reactivate()
        layer._start_time = boot_clock()  # first draw would set this
        layer.update({"slideshow_ready": False, "queue_size": 0})
        assert layer._progress_hidden is True


# ---------------------------------------------------------------------------
# MessageLayer
# ---------------------------------------------------------------------------


def _visible_layer(msg_clock) -> MessageLayer:
    layer = MessageLayer()
    layer.ensure_ready(_backend())
    layer.show("Hello", duration=30.0)
    layer.update({})
    layer.render()
    msg_clock.advance(0.5)  # past SLIDE_IN_MS
    layer.update({})
    layer.render()
    return layer


class TestMessageQueueing:
    def test_show_returns_unique_ids(self, msg_clock):
        layer = MessageLayer()
        assert layer.show("One") != layer.show("Two")

    def test_default_icon_from_severity(self, msg_clock):
        layer = MessageLayer()
        layer.show("Hi", severity="warning")
        layer.show("Hi", severity="error")
        layer.show("Hi", severity="unknown-severity")
        icons = [m.icon for m in layer._msgs]
        assert icons[0] == SEVERITY_ICONS["warning"]
        assert icons[1] == SEVERITY_ICONS["error"]
        assert icons[2] == SEVERITY_ICONS["info"]  # unknown falls back to info

    def test_explicit_icon_wins(self, msg_clock):
        layer = MessageLayer()
        layer.show("Hi", severity="error", icon="custom")
        assert layer._msgs[0].icon == "custom"

    def test_exceeding_max_visible_slides_out_oldest(self, msg_clock):
        layer = MessageLayer()
        layer.ensure_ready(_backend())
        for i in range(MAX_VISIBLE):
            layer.show(f"m{i}", duration=60.0)
        layer.update({})
        layer.show("overflow", duration=60.0)
        assert layer._msgs[0].state == "sliding_out"
        assert len(layer._msgs) == MAX_VISIBLE + 1


class TestMessageExpiry:
    def test_auto_expires_after_duration(self, msg_clock):
        layer = MessageLayer()
        layer.ensure_ready(_backend())
        layer.show("Short", duration=5.0)
        layer.update({})
        msg_clock.advance(0.5)
        layer.update({})  # becomes visible
        msg_clock.advance(6.0)
        layer.update({})
        assert layer._msgs[0].state == "sliding_out"

    def test_not_expired_before_duration(self, msg_clock):
        layer = MessageLayer()
        layer.ensure_ready(_backend())
        layer.show("Short", duration=30.0)
        layer.update({})
        msg_clock.advance(0.5)
        layer.update({})
        msg_clock.advance(2.0)
        layer.update({})
        assert layer._msgs[0].state == "visible"

    def test_duration_zero_is_persistent(self, msg_clock):
        layer = MessageLayer()
        layer.ensure_ready(_backend())
        layer.show("Stay", duration=0)
        layer.update({})
        msg_clock.advance(0.5)
        layer.update({})
        msg_clock.advance(3600.0)
        layer.update({})
        assert layer._msgs[0].state == "visible"

    def test_sliding_out_completes_to_done_and_cleanup(self, msg_clock):
        layer = _visible_layer(msg_clock)
        layer.dismiss(layer._msgs[0].id)
        msg_clock.advance(0.4)  # past SLIDE_OUT_MS
        layer.update({})
        assert layer._msgs[0].state == "done"
        msg_clock.advance(2.5)  # past CLEANUP_INTERVAL
        layer.update({})
        assert layer._msgs == []


class TestMessageDismiss:
    def test_dismiss_active_returns_true(self, msg_clock):
        layer = _visible_layer(msg_clock)
        assert layer.dismiss(layer._msgs[0].id) is True
        assert layer._msgs[0].state == "sliding_out"

    def test_dismiss_unknown_returns_false(self, msg_clock):
        layer = MessageLayer()
        assert layer.dismiss("nope") is False

    def test_dismiss_all_counts_active_only(self, msg_clock):
        layer = MessageLayer()
        layer.ensure_ready(_backend())
        layer.show("A", duration=60.0)
        layer.show("B", duration=60.0)
        layer.update({})  # hidden -> sliding_in (active)
        assert layer.dismiss_all() == 2
        assert all(m.state == "sliding_out" for m in layer._msgs)

    def test_dismiss_all_empty(self, msg_clock):
        assert MessageLayer().dismiss_all() == 0


class TestMessageStackingAndWrap:
    def test_stacking_offsets_y_by_height(self, msg_clock):
        layer = MessageLayer()
        layer.ensure_ready(_backend())
        layer.show("First", body="short", duration=60.0)
        layer.show("Second", body="short", duration=60.0)
        layer.update({})
        msg_clock.advance(0.5)
        layer.update({})
        layer.render()
        assert layer._msgs[0]._y < layer._msgs[1]._y
        assert layer._msgs[1]._y > 24  # MSG_MARGIN + first height + gap

    def test_render_empty_without_screen_width(self, msg_clock):
        layer = MessageLayer()
        layer.show("Hi")
        assert layer.render() == []

    def test_wrap_text_splits_at_word_boundaries(self):
        lines = _wrap_text("alpha beta gamma delta", 10)
        assert all(len(line) <= 10 for line in lines)
        assert " ".join(lines).split() == ["alpha", "beta", "gamma", "delta"]

    def test_wrap_text_truncates_long_word(self):
        lines = _wrap_text("supercalifragilistic", 5)
        assert lines[0] == "super"

    def test_wrap_text_empty_returns_single_line(self):
        assert _wrap_text("", 10) == [""]

    def test_render_wraps_long_body_into_multiple_text_elements(self, msg_clock):
        layer = MessageLayer()
        layer.ensure_ready(_backend())
        layer.show("T", body=" ".join(["word"] * 40), duration=60.0)
        layer.update({})
        msg_clock.advance(0.5)
        layer.update({})
        elements = layer.render()
        texts = [e for e in elements if getattr(e, "text", None)]
        # Title + at least 2 wrapped body lines.
        assert len(texts) >= 3

    def test_msg_height_grows_with_body(self):
        from metixel.frontend.overlay.message_layer import _Message

        short = _Message("m1", "i", "T", "one", "info", 5.0)
        long = _Message("m2", "i", "T", " ".join(["word"] * 30), "info", 5.0)
        assert MessageLayer._msg_height(long) > MessageLayer._msg_height(short)
