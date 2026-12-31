# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Canonical test-pattern names — the one definition shared across processes.

The dashboard (``test-patterns.js``) previews each pattern and asks the
backend to show it; the backend validates the request in the control route
and forwards it over IPC; the frontend renders it with
:class:`~metixel.frontend.overlay.test_pattern_layer.TestPatternLayer`.
The pattern *keys* therefore have to agree on both sides of that chain, so
they are defined here — Qt-free and importable from the backend — rather than
restated in each process, where a rename on one side would silently make a
button do nothing.

The web UI keeps its own label/preview data (it renders previews in CSS, not
from this module), but its ``data-pattern`` values must be exactly these keys;
``testing/unit_tests/backend/web/test_test_patterns.py`` pins that.
"""

from __future__ import annotations

#: Pattern keys, in the order the Playback card presents them.
TEST_PATTERN_NAMES: tuple[str, ...] = (
    "black",
    "grey50",
    "white",
    "grid",
    "colour_bars",
    "grey_ramp",
)

#: Human-readable label for each key, for toasts and logs.
TEST_PATTERN_LABELS: dict[str, str] = {
    "black": "Black",
    "grey50": "50% Grey",
    "white": "White",
    "grid": "Grid",
    "colour_bars": "Colour Bars",
    "grey_ramp": "Grey Ramp",
}


def is_test_pattern(name: str) -> bool:
    """Whether *name* is a test-pattern key this release can show."""
    return name in TEST_PATTERN_LABELS
