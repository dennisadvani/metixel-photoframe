# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""The Test Patterns overlay layer.

A pattern is a static full-screen field, so the tests pin the two things
that make it safe on a device: it covers the whole panel (nothing of the
slideshow leaks through the edges), and it idles once painted — a layer
that kept asking for repaints would composite the same field every tick
for as long as it stayed up.
"""

from __future__ import annotations

from unittest import mock

import pytest

from metixel.frontend.overlay.layer import OverlayLayer

# Aliased so pytest does not collect the layer class as a test class.
from metixel.frontend.overlay.test_pattern_layer import TestPatternLayer as PatternLayer
from metixel.frontend.overlay.test_pattern_layer import _square_divisions
from metixel.shared.test_patterns import TEST_PATTERN_NAMES


@pytest.fixture
def layer() -> PatternLayer:
    backend = mock.MagicMock()
    backend.width = 1920
    backend.height = 1080
    test_layer = PatternLayer()
    test_layer.ensure_ready(backend)
    return test_layer


def _render(layer: PatternLayer):
    return layer.render()


class TestShowAndClear:
    def test_unknown_pattern_is_refused(self, layer: PatternLayer) -> None:
        assert layer.show_pattern("plaid") is False
        assert layer.active is False
        assert _render(layer) == []

    def test_every_canonical_pattern_shows(self, layer: PatternLayer) -> None:
        for name in TEST_PATTERN_NAMES:
            assert layer.show_pattern(name) is True, name
            assert layer.pattern == name
            assert _render(layer), name

    def test_clear_returns_to_no_pattern(self, layer: PatternLayer) -> None:
        layer.show_pattern("black")
        _render(layer)

        assert layer.clear() is True
        assert layer.active is False
        # An empty list is the clear: the backend drops the old pattern.
        assert _render(layer) == []

    def test_clear_with_nothing_shown_is_a_noop(self, layer: PatternLayer) -> None:
        assert layer.clear() is False

    def test_showing_the_same_pattern_twice_does_not_repaint(self, layer: PatternLayer) -> None:
        layer.show_pattern("white")
        _render(layer)
        assert layer.needs_repaint is False

        assert layer.show_pattern("white") is True
        assert layer.needs_repaint is False


class TestItIdlesOncePainted:
    def test_static_pattern_needs_no_repaint_after_render(self, layer: PatternLayer) -> None:
        layer.show_pattern("grey50")
        _render(layer)
        assert layer.needs_repaint is False

    def test_switching_pattern_repaints_once(self, layer: PatternLayer) -> None:
        layer.show_pattern("black")
        _render(layer)
        layer.show_pattern("white")
        assert layer.needs_repaint is True
        _render(layer)
        assert layer.needs_repaint is False

    def test_it_stays_visible_with_no_pattern(self, layer: PatternLayer) -> None:
        """OverlayManager only consults visible layers for needs_repaint.

        Hiding the layer on clear would skip the repaint that presents the
        empty list, leaving the pattern painted for good.
        """
        assert layer.visible is True
        layer.show_pattern("black")
        layer.clear()
        assert layer.visible is True
        assert layer.needs_repaint is True

    def test_it_sits_above_the_slideshow_but_below_the_curtain(self) -> None:
        assert OverlayLayer.Z_TEST_PATTERNS < OverlayLayer.Z_BOOT
        assert OverlayLayer.Z_TEST_PATTERNS > -1.0  # curtain z-base


class TestGeometry:
    def test_solid_patterns_cover_the_whole_panel(self, layer: PatternLayer) -> None:
        for name, colour in (("black", "#000000"), ("grey50", "#808080"), ("white", "#ffffff")):
            layer.show_pattern(name)
            elements = _render(layer)
            assert len(elements) == 1, name
            assert elements[0].rect == (0.0, 0.0, 1920.0, 1080.0)
            assert elements[0].colour == colour

    def test_grid_has_a_black_field_and_square_cells(self, layer: PatternLayer) -> None:
        layer.show_pattern("grid")
        elements = _render(layer)
        # 1920×1080 → 16×9 divisions (gcd 120): field + 4 border lines
        # + 15 vertical + 8 horizontal.
        assert len(elements) == 28
        assert elements[0].colour == "#000000"
        assert all(e.colour == "#ffffff" for e in elements[1:])
        assert elements[0].rect == (0.0, 0.0, 1920.0, 1080.0)
        # Cells must be square: the first interior vertical line sits at
        # w/16 and the first interior horizontal line at h/9, both 120 px.
        # Layout: field, 4 borders, 15 vertical, then 8 horizontal.
        vertical = elements[5]
        horizontal = elements[5 + 15]
        assert vertical.rect[0] + vertical.rect[2] / 2 == pytest.approx(1920.0 / 16)
        assert horizontal.rect[1] + horizontal.rect[3] / 2 == pytest.approx(1080.0 / 9)
        assert pytest.approx(1080.0 / 9) == 1920.0 / 16

    def test_colour_bars_are_seven_full_height_bands(self, layer: PatternLayer) -> None:
        layer.show_pattern("colour_bars")
        elements = _render(layer)
        assert len(elements) == 7
        assert all(e.rect[3] == 1080.0 for e in elements)
        assert elements[0].rect[0] == 0.0
        assert elements[-1].rect[0] + elements[-1].rect[2] == pytest.approx(1920.0)

    def test_grey_ramp_runs_black_to_white(self, layer: PatternLayer) -> None:
        layer.show_pattern("grey_ramp")
        elements = _render(layer)
        assert len(elements) == 10
        assert elements[0].colour == "#000000"
        assert elements[-1].colour == "#ffffff"
        values = [int(e.colour[1:3], 16) for e in elements]
        assert values == sorted(values)

    def test_no_backend_size_paints_nothing(self) -> None:
        layer = PatternLayer()
        assert layer.show_pattern("black") is True
        assert layer.render() == []


class TestSquareDivisions:
    @pytest.mark.parametrize(
        "width,height,expected",
        [
            (1920, 1200, (8, 5)),  # 16:10, 240 px squares (gcd 240)
            (1920, 1080, (16, 9)),  # 16:9, 120 px squares
            (1280, 720, (16, 9)),
            (1024, 768, (4, 3)),  # gcd 256 → 4×3 squares
            (800, 600, (4, 3)),
        ],
    )
    def test_gcd_gives_exact_squares(self, width, height, expected) -> None:
        n_x, n_y = _square_divisions(width, height)
        assert (n_x, n_y) == expected
        assert width / n_x == pytest.approx(height / n_y)

    def test_tiny_gcd_falls_back_to_rounded_counts(self) -> None:
        # gcd(1921, 1081) == 1 → 1921 divisions is absurd; fall back to
        # rounding against a target cell of min(w, h) / 10.
        n_x, n_y = _square_divisions(1921, 1081)
        assert n_x <= 24 and n_y <= 24
        assert n_x == round(1921 / (1081 / 10))
        assert n_y == 10

    def test_degenerate_sizes_use_the_default(self) -> None:
        assert _square_divisions(0, 1080) == (10, 10)
        assert _square_divisions(1920, 0) == (10, 10)
