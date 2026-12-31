# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for the Phase 2 stub ``WaylandBackend``.

The regression these guard: the class predated the surface ABC and was left
abstract, so ``detect_backend()`` raised ``Can't instantiate abstract class``
on any non-Pi Wayland machine.  Instantiating it is the only way to catch
that, so the first test does exactly that.
"""

from __future__ import annotations

import pytest

from metixel.display.backend import DisplayBackend
from metixel.display.wayland_backend import WaylandBackend


@pytest.fixture
def backend() -> WaylandBackend:
    return WaylandBackend()


class TestInstantiable:
    def test_instantiable(self) -> None:
        # Regression: abstract-class bug — instantiation must not raise.
        backend = WaylandBackend()
        assert isinstance(backend, DisplayBackend)

    def test_no_abstract_methods_left(self) -> None:
        assert not WaylandBackend.__abstractmethods__

    def test_defaults(self, backend: WaylandBackend) -> None:
        assert backend.width == 1920
        assert backend.height == 1080
        assert backend.is_running is False

    def test_loop_running_reflects_running_flag(self, backend: WaylandBackend) -> None:
        assert backend.loop_running() is False
        backend._running = True
        assert backend.loop_running() is True


class TestUnimplementedSurface:
    def test_create_raises_not_implemented(self, backend: WaylandBackend) -> None:
        with pytest.raises(NotImplementedError):
            backend.create()

    def test_present_raises_not_implemented(self, backend: WaylandBackend) -> None:
        with pytest.raises(NotImplementedError):
            backend.present(None)  # type: ignore[arg-type]

    def test_load_image_raises_not_implemented(self, backend: WaylandBackend) -> None:
        with pytest.raises(NotImplementedError):
            backend.load_image("anything")  # type: ignore[arg-type]

    def test_unload_image_raises_not_implemented(self, backend: WaylandBackend) -> None:
        with pytest.raises(NotImplementedError):
            backend.unload_image("handle")

    def test_schedule_raises_not_implemented(self, backend: WaylandBackend) -> None:
        with pytest.raises(NotImplementedError):
            backend.schedule(lambda: True)

    def test_display_power_raises_not_implemented(self, backend: WaylandBackend) -> None:
        with pytest.raises(NotImplementedError):
            backend.display_power(True)


class TestFunctionalParts:
    def test_destroy_clears_running(self, backend: WaylandBackend) -> None:
        backend._running = True
        backend.destroy()
        assert backend.is_running is False

    def test_destroy_is_idempotent(self, backend: WaylandBackend) -> None:
        backend.destroy()
        backend.destroy()
        assert backend.is_running is False

    def test_set_background_stores_colour(self, backend: WaylandBackend) -> None:
        backend.set_background((0.25, 0.5, 0.75, 1.0))
        assert backend._bg_color == (0.25, 0.5, 0.75, 1.0)

    def test_clear_is_a_no_op(self, backend: WaylandBackend) -> None:
        backend.clear()  # must not raise

    def test_swap_buffers_is_a_no_op(self, backend: WaylandBackend) -> None:
        backend.swap_buffers()  # must not raise
