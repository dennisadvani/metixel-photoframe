# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Test Pattern layer — a full-screen diagnostic pattern above the slideshow.

Requested from the Playback page's Test Patterns card, a pattern covers the
whole panel so brightness, contrast, geometry and colour can be checked on
the physical display.  It is an overlay layer, not a slideshow item: no
media file is created, nothing enters the optimisation queue, and the
pattern leaves the moment it is cleared.

Like the curtain, it is *static* once shown — a solid field does not move —
so :attr:`needs_repaint` is ``True`` only on the tick that changes the
pattern (show, switch or clear), and the manager idles afterwards instead
of re-compositing a field that cannot have moved.

The layer stays ``visible`` even with no pattern active.  That is
load-bearing: ``OverlayManager.needs_repaint`` only consults visible
layers, so hiding the layer on clear would skip the repaint that presents
the empty element list — and an empty list is how the backend learns to
drop the previous pattern.  ``render()`` returning ``[]`` is the clear.
"""

from __future__ import annotations

import logging
import math
from typing import Any

from metixel.display.backend import DisplayBackend
from metixel.display.overlay_element import OverlayElement
from metixel.frontend.overlay.layer import OverlayLayer
from metixel.shared.test_patterns import is_test_pattern

logger = logging.getLogger(__name__)

#: Solid fields, as ``#rrggbb``.  ``grey50`` is 128 — the conventional
#: "50% grey" (128/255) rather than a nominal 127.5.
_SOLID: dict[str, str] = {
    "black": "#000000",
    "grey50": "#808080",
    "white": "#ffffff",
}

#: Colour bars: seven full-height bands, grey first (the SMPTE order).
_COLOUR_BARS: tuple[str, ...] = (
    "#808080",
    "#ffff00",
    "#00ffff",
    "#00ff00",
    "#ff00ff",
    "#ff0000",
    "#0000ff",
)

#: Grid divisions — the target count along the shorter axis, so the lines
#: land on roughly the tenths a user measures against.
_GRID_DIVISIONS = 10

#: Cap on divisions per axis: a panel whose GCD is tiny (e.g. 1921×1081)
#: would otherwise get thousands of lines.
_MAX_GRID_DIVISIONS = 24


def _square_divisions(width: float, height: float) -> tuple[int, int]:
    """Division counts ``(n_x, n_y)`` that make the grid cells square.

    ``width / n_x == height / n_y`` exactly when the counts are the panel
    dimensions divided by their GCD — 1920×1200 → 16×10, 1920×1080 →
    16×9, both 120 px squares.  When the GCD would exceed
    ``_MAX_GRID_DIVISIONS`` on either axis, fall back to rounding each
    axis against a target cell of ``min(w, h) / _GRID_DIVISIONS`` — the
    cells are then square to within half a cell instead of exactly.
    """
    w, h = int(width), int(height)
    if w <= 0 or h <= 0:
        return (_GRID_DIVISIONS, _GRID_DIVISIONS)
    g = math.gcd(w, h)
    n_x, n_y = w // g, h // g
    if n_x <= _MAX_GRID_DIVISIONS and n_y <= _MAX_GRID_DIVISIONS:
        return (n_x, n_y)
    cell = min(w, h) / _GRID_DIVISIONS
    return (max(1, round(w / cell)), max(1, round(h / cell)))


def _grey(value: int) -> str:
    return f"#{value:02x}{value:02x}{value:02x}"


class TestPatternLayer(OverlayLayer):
    """A full-screen test pattern, shown on request and cleared on request."""

    def __init__(self) -> None:
        super().__init__("test_patterns", OverlayLayer.Z_TEST_PATTERNS)
        self._pattern: str | None = None
        # Captured by ensure_ready(); render() has no backend argument.
        self._screen_w: int = 0
        self._screen_h: int = 0
        # True until the first render, so the first frame always paints.
        self._dirty: bool = True

    @property
    def needs_repaint(self) -> bool:
        """True only when the pattern has just changed."""
        return self._dirty

    @property
    def active(self) -> bool:
        """Whether a pattern is currently on screen."""
        return self._pattern is not None

    @property
    def pattern(self) -> str | None:
        """The active pattern key, or ``None``."""
        return self._pattern

    # -- Public API ----------------------------------------------------------

    def show_pattern(self, name: str) -> bool:
        """Show *name* full-screen.  Returns ``False`` for an unknown key.

        Switching to the pattern already on screen is a no-op: re-marking it
        dirty would repaint an identical field for nothing.
        """
        if not is_test_pattern(name):
            logger.warning("Unknown test pattern %r — ignoring", name)
            return False
        if self._pattern == name:
            return True
        self._pattern = name
        self._dirty = True
        logger.info("Test pattern shown: %s", name)
        return True

    def clear(self) -> bool:
        """Drop the pattern and return to the slideshow.  ``False`` if none."""
        if self._pattern is None:
            return False
        logger.info("Test pattern cleared: %s", self._pattern)
        self._pattern = None
        self._dirty = True
        return True

    # -- OverlayLayer interface ----------------------------------------------

    def update(self, shared_state: dict[str, Any] | None = None) -> None:
        """No animation: a pattern is either on screen or it is not."""

    def draw(self, backend: DisplayBackend) -> None:
        """Deprecated — the overlay manager composites via :meth:`render`."""

    def ensure_ready(self, backend: DisplayBackend) -> None:
        """Capture the surface size the pattern geometry is computed from."""
        self._screen_w = int(backend.width)
        self._screen_h = int(backend.height)

    def render(self) -> list[OverlayElement]:
        if self._pattern is None or self._screen_w <= 0 or self._screen_h <= 0:
            self._dirty = False
            return []

        self.reset_z()
        elements: list[OverlayElement] = []
        if self._pattern in _SOLID:
            elements.append(
                OverlayElement.rect_element(
                    (0.0, 0.0, float(self._screen_w), float(self._screen_h)),
                    _SOLID[self._pattern],
                    z=self.next_z(),
                )
            )
        elif self._pattern == "grid":
            elements.extend(self._render_grid())
        elif self._pattern == "colour_bars":
            elements.extend(self._render_bars(_COLOUR_BARS))
        elif self._pattern == "grey_ramp":
            # Ten bands, black to white in equal steps.
            elements.extend(
                self._render_bars(
                    tuple(
                        _grey(round(i * 255 / (_GRID_DIVISIONS - 1)))
                        for i in range(_GRID_DIVISIONS)
                    )
                )
            )
        self._dirty = False
        return elements

    # -- Geometry --------------------------------------------------------------

    def _render_bars(self, colours: tuple[str, ...]) -> list[OverlayElement]:
        """Equal-width vertical bands covering the panel."""
        width = self._screen_w / len(colours)
        return [
            OverlayElement.rect_element(
                (i * width, 0.0, width, float(self._screen_h)),
                colour,
                z=self.next_z(),
            )
            for i, colour in enumerate(colours)
        ]

    def _render_grid(self) -> list[OverlayElement]:
        """Black field, white lines, SQUARE cells, centre lines doubled.

        The cells are square so a stretched or sheared panel is obvious at
        a glance — the whole point of the pattern.  Dividing both axes by
        the same count would make rectangles on any non-square panel, so
        the division counts are chosen per axis (see
        :func:`_square_divisions`).

        Lines are thin (2 px on a 1080p panel) so the field stays mostly
        black — the point is geometry, not a white screen with gaps.
        """
        w, h = float(self._screen_w), float(self._screen_h)
        n_x, n_y = _square_divisions(w, h)
        thickness = max(1.0, round(min(w, h) / 540.0))
        centre = thickness * 2.0

        def line_thickness(index: int, divisions: int) -> float:
            return centre if index == divisions // 2 else thickness

        elements = [OverlayElement.rect_element((0.0, 0.0, w, h), "#000000", z=self.next_z())]
        # Border, so the panel edges are part of the grid too.
        elements.append(
            OverlayElement.rect_element((0.0, 0.0, w, thickness), "#ffffff", z=self.next_z())
        )
        elements.append(
            OverlayElement.rect_element(
                (0.0, h - thickness, w, thickness), "#ffffff", z=self.next_z()
            )
        )
        elements.append(
            OverlayElement.rect_element((0.0, 0.0, thickness, h), "#ffffff", z=self.next_z())
        )
        elements.append(
            OverlayElement.rect_element(
                (w - thickness, 0.0, thickness, h), "#ffffff", z=self.next_z()
            )
        )
        for i in range(1, n_x):
            t = line_thickness(i, n_x)
            elements.append(
                OverlayElement.rect_element(
                    (i * w / n_x - t / 2.0, 0.0, t, h), "#ffffff", z=self.next_z()
                )
            )
        for i in range(1, n_y):
            t = line_thickness(i, n_y)
            elements.append(
                OverlayElement.rect_element(
                    (0.0, i * h / n_y - t / 2.0, w, t), "#ffffff", z=self.next_z()
                )
            )
        return elements
