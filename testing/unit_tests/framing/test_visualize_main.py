# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for the pure scenario builders in :mod:`metixel.framing.visualize_framing`
and the ``__main__`` entry-point guard.

Rendering (matplotlib) is deliberately not exercised here: only the pure
functions that build scenario specs are tested, plus the laziness of the
optional matplotlib dependency.
"""

from __future__ import annotations

import ast
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from metixel.framing import visualize_framing as viz
from metixel.framing.framing_engine import FramingRequest

# Every factory in the module, keyed by the figure letter it builds.
FACTORIES = {
    "P-A": viz.physical_ring_sweep,
    "P-B": viz.physical_window_shapes,
    "P-C": viz.physical_artwork_aspects,
    "P-D": viz.physical_overflows,
    "V-A": viz.virtual_style_sweep,
    "V-B": viz.virtual_artwork_aspects,
    "V-C": viz.virtual_overflows,
}

# Grid shapes the factories declare, in (ncols, nrows) order.
EXPECTED_GRIDS = {
    "P-A": (3, 2),
    "P-B": (3, 3),
    "P-C": (4, 2),
    "P-D": (2, 3),
    "V-A": (4, 2),
    "V-B": (3, 2),
    "V-C": (4, 3),
}


def build_all(orientation: str) -> dict[str, tuple[list[viz.Scenario], int, int]]:
    return {key: factory(orientation) for key, factory in FACTORIES.items()}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class TestHelpers:
    def test_screen_for_returns_the_orientation_preset(self) -> None:
        from metixel.framing import framing_templates as templates

        assert viz.screen_for("landscape") is templates.METIXEL_16_10_1920x1200
        assert viz.screen_for("portrait") is templates.METIXEL_16_10_PORTRAIT

    def test_screen_for_unknown_orientation_raises(self) -> None:
        with pytest.raises(KeyError):
            viz.screen_for("diagonal")

    @pytest.mark.parametrize(
        ("orientation", "expected"),
        [("landscape", 3 / 2), ("portrait", 2 / 3)],
    )
    def test_media_for_orientation(self, orientation: str, expected: float) -> None:
        assert viz.media_for_orientation(orientation) == pytest.approx(expected)

    def test_media_for_preserves_the_aspect(self) -> None:
        for aspect in (21 / 9, 16 / 9, 1.0, 9 / 16):
            descriptor = viz.media_for(aspect)
            assert descriptor.width / descriptor.height == pytest.approx(aspect)

    def test_wrap_splits_long_text(self) -> None:
        lines = viz._wrap("word " * 20)
        assert all(len(line) <= viz.TITLE_CHARS for line in lines)
        assert "".join(lines).replace(" ", "") == "word" * 20

    def test_wrap_empty_text(self) -> None:
        assert viz._wrap("") == [""]

    def test_aspects_are_ordered_wide_to_narrow(self) -> None:
        values = list(viz.ASPECTS.values())
        assert values == sorted(values, reverse=True)
        assert viz.ASPECTS["1:1"] == 1.0

    def test_uniform_detects_equal_insets(self) -> None:
        from metixel.framing.framing_engine import Insets

        assert viz._uniform(Insets.uniform(10.0))
        assert not viz._uniform(Insets(10, 10, 10, 11))


class TestMaxWindow:
    def test_largest_centred_window_of_its_aspect(self) -> None:
        screen = viz.screen_for("landscape")
        available = screen.inset(2.0)
        for aspect in (21 / 9, 1.0, 9 / 16):
            window = viz._max_window(screen, aspect)
            assert window.width / window.height == pytest.approx(aspect)
            # Maximal: one side fills the inset active area, the other is
            # centred (the window is as large as the aspect allows).
            assert window.width == pytest.approx(available.width) or window.height == pytest.approx(
                available.height
            )
            assert window.x == pytest.approx((screen.width_mm - window.width) / 2.0)
            assert window.y == pytest.approx((screen.height_mm - window.height) / 2.0)


# ---------------------------------------------------------------------------
# Scenario.build
# ---------------------------------------------------------------------------


class TestScenarioBuild:
    def test_defaults_build_a_virtual_gallery_request(self) -> None:
        req = viz.Scenario(label="x", media=viz.media_for(3 / 2)).build()
        assert isinstance(req, FramingRequest)
        assert req.screen is viz.SCREEN
        assert req.mat_window is None

    def test_style_and_physical_flags_reach_the_request(self) -> None:
        req = viz.Scenario(
            label="x", media=viz.media_for(1.0), style="museum", physical=True
        ).build()
        assert req.mat_window is not None

    def test_preset_routes_through_the_preset_builder(self) -> None:
        req = viz.Scenario(label="x", media=viz.media_for(16 / 9), preset="immersive_fill").build()
        assert req.overflow == "fill"
        assert req.ambient.strategy == "blur"

    def test_overflow_and_ambient_overrides_reach_the_request(self) -> None:
        req = viz.Scenario(
            label="x",
            media=viz.media_for(1.0),
            overflow="crop",
            ambient_strategy="bars",
        ).build()
        assert req.overflow == "crop"
        assert req.ambient.strategy == "bars"

    def test_whitespace_override_reaches_the_request(self) -> None:
        req = viz.Scenario(
            label="x", media=viz.media_for(1.0), whitespace=True, whitespace_gap=10.0
        ).build()
        assert req.whitespace.enabled
        assert req.whitespace.gap == pytest.approx(10.0)

    def test_explicit_screen_is_used(self) -> None:
        screen = viz.screen_for("portrait")
        req = viz.Scenario(label="x", media=viz.media_for(2 / 3), screen=screen).build()
        assert req.screen is screen


# ---------------------------------------------------------------------------
# Factories
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("orientation", list(viz.ORIENTATIONS))
class TestFactories:
    def test_every_factory_fills_its_declared_grid(self, orientation: str) -> None:
        for key, (scenarios, ncols, nrows) in build_all(orientation).items():
            assert (ncols, nrows) == EXPECTED_GRIDS[key]
            assert 0 < len(scenarios) <= ncols * nrows

    def test_every_scenario_builds_a_request(self, orientation: str) -> None:
        for scenarios, _, _ in build_all(orientation).values():
            for scenario in scenarios:
                assert scenario.screen is viz.screen_for(orientation)
                assert isinstance(scenario.build(), FramingRequest)

    def test_ring_sweep_uses_every_style_in_one_window(self, orientation: str) -> None:
        scenarios, _, _ = viz.physical_ring_sweep(orientation)
        assert [s.style for s in scenarios] == viz.STYLE_NAMES
        assert all(s.physical for s in scenarios)
        windows = {s.mat_window for s in scenarios}
        assert len(windows) == 1
        assert windows.pop() == viz.screen_for(orientation).inset(2.0)

    def test_window_shapes_cover_three_shapes_times_three_arts(self, orientation: str) -> None:
        scenarios, _, _ = viz.physical_window_shapes(orientation)
        assert len(scenarios) == 9
        shapes = {s.label.rsplit(" / ", 1)[0] for s in scenarios}
        assert shapes == {"panel-shape window", "square window", "rotated window"}
        assert all(s.style == "custom" and s.physical for s in scenarios)

    def test_artwork_aspects_pairs_crop_and_whitespace_rows(self, orientation: str) -> None:
        scenarios, _, _ = viz.physical_artwork_aspects(orientation)
        assert len(scenarios) == 8
        assert all(s.physical for s in scenarios)
        assert sum(1 for s in scenarios if s.whitespace is False) == 4
        assert sum(1 for s in scenarios if s.whitespace is True) == 4

    def test_virtual_style_sweep_includes_borderless_and_museum_whitespace(
        self, orientation: str
    ) -> None:
        scenarios, _, _ = viz.virtual_style_sweep(orientation)
        styles = [s.style for s in scenarios]
        assert styles[: len(viz.STYLE_NAMES)] == viz.STYLE_NAMES
        assert "borderless" in styles
        museum_ws = [s for s in scenarios if s.style == "museum" and s.whitespace is True]
        assert len(museum_ws) == 1

    def test_virtual_artwork_aspects_cover_all_aspects(self, orientation: str) -> None:
        scenarios, _, _ = viz.virtual_artwork_aspects(orientation)
        assert len(scenarios) == len(viz.ASPECTS)
        assert all(s.style == "gallery" for s in scenarios)

    def test_virtual_overflows_pair_crop_and_fill(self, orientation: str) -> None:
        scenarios, _, _ = viz.virtual_overflows(orientation)
        assert len(scenarios) == 2 * len(viz.ASPECTS)
        for scenario in scenarios:
            if scenario.overflow == "crop":
                assert scenario.ambient_strategy == "bars"
            elif scenario.overflow == "fill":
                assert scenario.ambient_strategy == "blur"

    def test_physical_overflows_pair_crop_and_fill(self, orientation: str) -> None:
        scenarios, _, _ = viz.physical_overflows(orientation)
        assert {s.overflow for s in scenarios} == {"crop", "fill"}
        assert all(s.physical and s.mat_window is not None for s in scenarios)


# ---------------------------------------------------------------------------
# Figure registry
# ---------------------------------------------------------------------------


class TestFigureRegistry:
    def test_registry_has_every_factory_in_both_orientations(self) -> None:
        assert len(viz.FIGURES) == len(FACTORIES) * len(viz.ORIENTATIONS)
        for key in FACTORIES:
            for suffix in ("L", "P"):
                assert f"{key}-{suffix}" in viz.FIGURES

    def test_registry_entries_build_the_matching_factory(self) -> None:
        for key, (title, factory, family, orientation) in viz.FIGURES.items():
            scenarios, ncols, nrows = factory()
            assert isinstance(title, str) and title
            assert family == ("physical" if key.startswith("P") else "virtual")
            assert orientation == ("landscape" if key.endswith("-L") else "portrait")
            assert (ncols, nrows) == EXPECTED_GRIDS[key[:-2]]
            assert all(s.screen is viz.screen_for(orientation) for s in scenarios)


# ---------------------------------------------------------------------------
# Entry-point guard and matplotlib laziness
# ---------------------------------------------------------------------------


def _framing_dir() -> Path:
    import metixel.framing as framing_pkg

    return Path(framing_pkg.__file__).parent


class TestEntryPointGuard:
    def test_main_module_only_calls_main_under_the_guard(self) -> None:
        tree = ast.parse((_framing_dir() / "__main__.py").read_text(encoding="utf-8"))
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "main"
        ]
        assert len(calls) == 1
        guarded = any(
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Compare)
            and any(
                isinstance(c, ast.Constant) and c.value == "__main__" for c in node.test.comparators
            )
            and any(isinstance(stmt, ast.Expr) and stmt.value is calls[0] for stmt in node.body)
            for node in ast.walk(tree)
        )
        assert guarded, "__main__.py must call main() only under `if __name__ == '__main__'`"

    def test_importing_main_module_does_not_run_main(self) -> None:
        # Import in a subprocess: if importing ran main(), argparse would
        # consume this process's argv (or render figures) instead of exiting.
        result = subprocess.run(
            [sys.executable, "-c", "import metixel.framing.__main__; print('imported')"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert "imported" in result.stdout


@pytest.mark.skipif(
    importlib.util.find_spec("matplotlib") is not None,
    reason="matplotlib is installed; laziness cannot be observed",
)
class TestMatplotlibLaziness:
    def test_importing_visualize_framing_needs_no_matplotlib(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; import metixel.framing.visualize_framing as v; "
                "assert 'matplotlib' not in sys.modules, 'matplotlib imported eagerly'; "
                "print('lazy-ok')",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert "lazy-ok" in result.stdout

    def test_require_matplotlib_fails_actionably_without_the_extra(self) -> None:
        with pytest.raises(SystemExit, match="optional extra"):
            viz._require_matplotlib()

    def test_no_module_level_matplotlib_import(self) -> None:
        # Same AST check as test_layout.py:585, scoped to the visualiser.
        tree = ast.parse((_framing_dir() / "visualize_framing.py").read_text(encoding="utf-8"))

        def _is_matplotlib(node: ast.stmt) -> bool:
            if isinstance(node, ast.Import):
                return any(a.name.split(".")[0] == "matplotlib" for a in node.names)
            if isinstance(node, ast.ImportFrom):
                return (node.module or "").split(".")[0] == "matplotlib"
            return False

        assert not [n for n in tree.body if _is_matplotlib(n)]
