# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Headless tests for ``metixel.display.tk_backend.TkBackend``.

``TkBackend.__init__`` creates no window — the ``tk.Tk()`` root is only built
in ``create()`` — so the backend can be constructed and most of its surface
exercised without a display server.  Window-dependent paths (``create``,
``schedule``'s event pump, ``_artwork``'s ``ImageTk.PhotoImage``) are skipped
explicitly rather than faked.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image

pytest.importorskip("tkinter", reason="tkinter not installed (headless Pi)")

from metixel.display.backend import DisplayBackend  # noqa: E402
from metixel.display.overlay_element import OverlayElement  # noqa: E402
from metixel.display.tk_backend import TkBackend  # noqa: E402
from metixel.framing.layout import RenderPlan  # noqa: E402


class _FakeCanvas:
    """Records canvas calls instead of painting; stands in for ``tk.Canvas``."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def delete(self, tag: str) -> None:
        self.calls.append(("delete", tag))

    def configure(self, **kwargs: Any) -> None:
        self.calls.append(("configure", kwargs))

    def create_rectangle(self, *args: Any, **kwargs: Any) -> int:
        self.calls.append(("create_rectangle", (args, kwargs)))
        return len(self.calls)

    def create_text(self, *args: Any, **kwargs: Any) -> int:
        self.calls.append(("create_text", (args, kwargs)))
        return len(self.calls)

    def create_image(self, *args: Any, **kwargs: Any) -> int:
        self.calls.append(("create_image", (args, kwargs)))
        return len(self.calls)


def _plan() -> RenderPlan:
    return RenderPlan(
        screen=(0.0, 0.0, 1280.0, 720.0),
        ambient=(0.0, 0.0, 1280.0, 720.0),
        artwork_dst=(100.0, 50.0, 400.0, 300.0),
        artwork_src=(0.0, 0.0, 400.0, 300.0),
        whitespace=((0.0, 0.0, 1280.0, 50.0),),
        matte=((0.0, 350.0, 1280.0, 50.0),),
        moulding=((0.0, 700.0, 1280.0, 20.0),),
        matte_colour="#14141a",
        whitespace_colour="#ffffff",
        ambient_colour="#101010",
        style="test",
        branch="test",
        overflow="contain",
    )


@pytest.fixture
def backend() -> TkBackend:
    return TkBackend()


class TestConformance:
    def test_is_concrete_display_backend(self) -> None:
        assert issubclass(TkBackend, DisplayBackend)
        assert not TkBackend.__abstractmethods__

    def test_supports_video_is_false(self, backend: TkBackend) -> None:
        assert backend.supports_video is False

    def test_defaults(self, backend: TkBackend) -> None:
        assert backend.width == 1280
        assert backend.height == 720
        assert backend.is_running is False


class TestLifecycleWithoutDisplay:
    def test_destroy_is_safe_before_create(self, backend: TkBackend) -> None:
        backend.destroy()  # must not raise
        assert backend.is_running is False

    def test_destroy_is_idempotent(self, backend: TkBackend) -> None:
        backend.destroy()
        backend.destroy()
        assert backend.is_running is False

    def test_loop_running_is_false_when_not_running(self, backend: TkBackend) -> None:
        assert backend.loop_running() is False

    def test_quit_clears_running_flag(self, backend: TkBackend) -> None:
        backend._running = True
        backend.quit()
        assert backend.is_running is False

    def test_create_requires_a_real_display(self) -> None:
        pytest.skip("create() opens a real tk.Tk root; not testable headlessly")

    def test_schedule_returns_immediately_when_not_running(self, backend: TkBackend) -> None:
        ticks: list[bool] = []

        def _tick() -> bool:
            ticks.append(True)
            return True

        backend.schedule(_tick)
        assert ticks == []


class TestBackgroundAndClear:
    def test_set_background_converts_rgba_to_hex(self, backend: TkBackend) -> None:
        backend.set_background((1.0, 0.0, 0.0, 1.0))
        assert backend._bg_color == "#ff0000"

    def test_set_background_clamps_via_int_conversion(self, backend: TkBackend) -> None:
        backend.set_background((0.5, 0.5, 0.5, 1.0))
        assert backend._bg_color == "#7f7f7f"

    def test_clear_is_no_op_without_canvas(self, backend: TkBackend) -> None:
        backend.clear()  # must not raise

    def test_clear_deletes_frame_and_applies_background(self, backend: TkBackend) -> None:
        canvas = _FakeCanvas()
        backend._canvas = canvas  # type: ignore[assignment]
        backend._bg_color = "#112233"

        backend.clear()

        assert ("delete", "frame") in canvas.calls
        assert ("configure", {"bg": "#112233"}) in canvas.calls
        assert backend._photo_cache == {}


class TestNoOps:
    def test_display_power_is_a_no_op(self, backend: TkBackend) -> None:
        backend.display_power(True)
        backend.display_power(False)

    def test_swap_buffers_is_a_no_op(self, backend: TkBackend) -> None:
        backend.swap_buffers()


class TestPresentWithoutCanvas:
    def test_present_is_no_op_without_canvas(self, backend: TkBackend) -> None:
        backend.present(_plan(), image=None)  # must not raise

    def test_present_overlay_is_no_op_without_canvas(self, backend: TkBackend) -> None:
        backend.present_overlay([])  # must not raise
        backend.present_overlay([OverlayElement.rect_element((0, 0, 10, 10), "#ff0000")])


class TestPresentWithFakeCanvas:
    def test_present_paints_rings_without_artwork(self, backend: TkBackend) -> None:
        canvas = _FakeCanvas()
        backend._canvas = canvas  # type: ignore[assignment]

        backend.present(_plan(), image=None)

        assert ("delete", "frame") in canvas.calls
        rects = [c for c in canvas.calls if c[0] == "create_rectangle"]
        # ambient + whitespace + matte + moulding (no artwork image)
        assert len(rects) == 4
        assert all(c[1][1].get("tags") == "frame" for c in rects)

    def test_present_overlay_paints_rect_and_text(self, backend: TkBackend) -> None:
        canvas = _FakeCanvas()
        backend._canvas = canvas  # type: ignore[assignment]

        backend.present_overlay(
            [
                OverlayElement.rect_element((10, 20, 30, 40), "#ff0000"),
                OverlayElement.text_element("hello", (5, 5), size=18, colour="#00ff00"),
                OverlayElement(kind="image", rect=(0, 0, 10, 10), image="handle"),
            ]
        )

        assert ("delete", "overlay") in canvas.calls
        rects = [c for c in canvas.calls if c[0] == "create_rectangle"]
        texts = [c for c in canvas.calls if c[0] == "create_text"]
        assert len(rects) == 1
        assert len(texts) == 1
        assert rects[0][1][0] == (10, 20, 40, 60)
        assert texts[0][1][1]["text"] == "hello"

    def test_present_overlay_empty_list_clears_overlay(self, backend: TkBackend) -> None:
        canvas = _FakeCanvas()
        backend._canvas = canvas  # type: ignore[assignment]

        backend.present_overlay([])

        assert canvas.calls == [("delete", "overlay")]

    def test_rect_skips_zero_size(self, backend: TkBackend) -> None:
        canvas = _FakeCanvas()
        backend._canvas = canvas  # type: ignore[assignment]

        backend._rect((0.0, 0.0, 0.0, 10.0), "#ffffff")
        backend._rect((0.0, 0.0, 10.0, 10.0), "#ffffff")

        assert len([c for c in canvas.calls if c[0] == "create_rectangle"]) == 1


class TestLoadAndUnloadImage:
    def test_load_image_from_path(self, tmp_path: Path, backend: TkBackend) -> None:
        path = tmp_path / "photo.png"
        Image.new("RGB", (8, 6), (200, 100, 50)).save(path)

        handle = backend.load_image(path)

        assert isinstance(handle, int)
        assert backend._images[handle].size == (8, 6)

    def test_load_image_from_bytes(self, backend: TkBackend) -> None:
        import io

        buffer = io.BytesIO()
        Image.new("RGB", (4, 4), (1, 2, 3)).save(buffer, format="PNG")

        handle = backend.load_image(buffer.getvalue())

        assert isinstance(handle, int)

    def test_load_image_from_ndarray(self, backend: TkBackend) -> None:
        handle = backend.load_image(np.zeros((5, 7, 3), dtype=np.uint8))
        assert isinstance(handle, int)
        assert backend._images[handle].size == (7, 5)

    def test_load_image_from_bad_ndarray_returns_none(self, backend: TkBackend) -> None:
        assert backend.load_image(np.zeros((5, 7, 2), dtype=np.uint8)) is None

    def test_load_missing_file_returns_none(self, tmp_path: Path, backend: TkBackend) -> None:
        assert backend.load_image(tmp_path / "missing.png") is None

    def test_load_corrupt_file_returns_none(self, tmp_path: Path, backend: TkBackend) -> None:
        bad = tmp_path / "bad.png"
        bad.write_bytes(b"not an image")
        assert backend.load_image(bad) is None

    def test_unload_image_removes_handle(self, tmp_path: Path, backend: TkBackend) -> None:
        path = tmp_path / "photo.png"
        Image.new("RGB", (8, 6)).save(path)
        handle = backend.load_image(path)

        backend.unload_image(handle)

        assert handle not in backend._images

    def test_unload_unknown_handle_is_safe(self, backend: TkBackend) -> None:
        backend.unload_image(9999)
        backend.unload_image("not-an-int")
        backend.unload_image(None)


class TestPauseFlag:
    def test_pending_pause_is_false_before_create(self, backend: TkBackend) -> None:
        # The flag used to be set only in create(), so reading it beforehand
        # raised AttributeError.  It must default to False.
        assert backend.pending_pause is False

    def test_toggle_pause_then_pending_pause_consumes_it(self, backend: TkBackend) -> None:
        backend._toggle_pause()
        assert backend.pending_pause is True
        assert backend.pending_pause is False

    def test_stop_clears_running(self, backend: TkBackend) -> None:
        backend._running = True
        backend._stop()
        assert backend.is_running is False
