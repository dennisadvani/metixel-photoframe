# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for :mod:`metixel.framing.framing_templates` — style/screen presets,
overflow presets, ``build_request`` and ``resolve_whitespace``.

Assertions are grounded in the module's own constants (``STYLES``,
``SCREENS``, ``OVERFLOW_PRESETS``) rather than incidental values, so a
deliberate retune of a ring fraction does not break the suite — only a
structural regression does.
"""

from __future__ import annotations

import math

import pytest

from metixel.framing import framing_templates as templates
from metixel.framing.framing_engine import (
    Insets,
    MediaDescriptor,
    Rect,
    ring_target_mm,
)

SCREEN = templates.METIXEL_16_10_1920x1200
PORTRAIT = templates.METIXEL_16_10_PORTRAIT


def media(aspect: float = 3 / 2) -> MediaDescriptor:
    if aspect >= 1.0:
        return MediaDescriptor(width=float(aspect), height=1.0)
    return MediaDescriptor(width=1.0, height=1.0 / aspect)


def close(a: float, b: float, tol: float = 1e-6) -> bool:
    return math.isclose(a, b, abs_tol=tol)


def _ring_xy(ring: float | Insets | tuple[float, float, float, float]) -> tuple[float, float]:
    """Normalise a SideInput ring to ``(horizontal, vertical)``."""
    if isinstance(ring, Insets):
        return ((ring.left + ring.right) / 2, (ring.top + ring.bottom) / 2)
    if isinstance(ring, tuple):
        # (left, right, top, bottom) — horizontal is the left/right pair.
        return ((ring[0] + ring[1]) / 2, (ring[2] + ring[3]) / 2)
    return (ring, ring)


# ---------------------------------------------------------------------------
# SCREENS
# ---------------------------------------------------------------------------


class TestScreens:
    def test_documented_screen_keys_exist(self) -> None:
        assert set(templates.SCREENS) == {
            "metixel_16_10_1920x1200",
            "metixel_16_10_1200x1920",
            "metixel_landscape",
            "metixel_portrait",
        }

    def test_aliases_share_the_same_preset_objects(self) -> None:
        assert templates.SCREENS["metixel_16_10_1920x1200"] is SCREEN
        assert templates.SCREENS["metixel_landscape"] is SCREEN
        assert templates.SCREENS["metixel_16_10_1200x1920"] is PORTRAIT
        assert templates.SCREENS["metixel_portrait"] is PORTRAIT

    def test_metixel_screens_keyed_by_orientation(self) -> None:
        assert set(templates.METIXEL_SCREENS) == {"landscape", "portrait"}
        assert templates.METIXEL_SCREENS["landscape"] is SCREEN
        assert templates.METIXEL_SCREENS["portrait"] is PORTRAIT

    def test_portrait_swaps_active_area_and_pixels(self) -> None:
        assert (PORTRAIT.width_mm, PORTRAIT.height_mm) == (SCREEN.height_mm, SCREEN.width_mm)
        assert (PORTRAIT.width_px, PORTRAIT.height_px) == (SCREEN.height_px, SCREEN.width_px)
        assert (PORTRAIT.housing_width_mm, PORTRAIT.housing_height_mm) == (
            SCREEN.housing_height_mm,
            SCREEN.housing_width_mm,
        )

    def test_housing_encloses_active_area_and_is_the_same_panel(self) -> None:
        for screen in templates.SCREENS.values():
            assert screen.housing_width_mm is not None
            assert screen.housing_height_mm is not None
            assert screen.housing_width_mm >= screen.width_mm
            assert screen.housing_height_mm >= screen.height_mm
        assert SCREEN.area == pytest.approx(PORTRAIT.area)
        assert SCREEN.panel_size == tuple(reversed(PORTRAIT.panel_size))

    def test_reference_dimension_is_orientation_independent(self) -> None:
        # The shorter side is the reference either way up, so a style keeps
        # the same ring width whichever mounting is used.
        assert SCREEN.reference_dimension(2.0) == pytest.approx(PORTRAIT.reference_dimension(2.0))

    def test_minimum_rebate_is_the_bezel_fit_check(self) -> None:
        assert SCREEN.minimum_rebate == templates.METIXEL_MINIMUM_REBATE
        assert SCREEN.minimum_rebate == SCREEN.bezel
        assert SCREEN.has_bezel


# ---------------------------------------------------------------------------
# STYLES
# ---------------------------------------------------------------------------

#: The documented progression from no mat to the most substantial presentation.
PROGRESSION = ("borderless", "modern", "classic", "gallery", "museum")


class TestStyles:
    def test_every_documented_style_exists(self) -> None:
        assert set(templates.STYLES) == {
            "borderless",
            "modern",
            "classic",
            "gallery",
            "museum",
            "floating",
            "polaroid",
            "custom",
        }

    def test_style_names_match_their_keys(self) -> None:
        for key, style in templates.STYLES.items():
            assert style.name == key

    def test_rings_are_valid_fractions(self) -> None:
        for style in templates.STYLES.values():
            assert 0.0 <= style.ring < 0.5
            if style.bottom_ring is not None:
                assert 0.0 <= style.bottom_ring < 0.5

    def test_progression_rings_increase_monotonically(self) -> None:
        rings = [templates.STYLES[name].ring for name in PROGRESSION]
        assert rings == sorted(rings)
        assert len(set(rings)) == len(rings)

    def test_only_polaroid_is_bottom_heavy(self) -> None:
        bottom_heavy = {n for n, s in templates.STYLES.items() if s.bottom_ring is not None}
        assert bottom_heavy == {"polaroid"}
        polaroid = templates.STYLES["polaroid"]
        assert polaroid.bottom_ring is not None
        assert polaroid.bottom_ring > polaroid.ring

    def test_borderless_detection(self) -> None:
        assert templates.STYLES["borderless"].is_borderless
        for style in templates.STYLES.values():
            if style.ring == 0.0 and not style.bottom_ring:
                assert style.is_borderless
            else:
                assert not style.is_borderless

    def test_every_style_has_guideline_and_mental_model(self) -> None:
        for style in templates.STYLES.values():
            assert style.guideline
            assert style.mental_model

    def test_whitespace_suggestion_is_only_museum(self) -> None:
        suggested = {n for n, s in templates.STYLES.items() if s.whitespace_enabled}
        assert suggested == {"museum"}


# ---------------------------------------------------------------------------
# OVERFLOW_PRESETS / PRESENTATION_STYLES
# ---------------------------------------------------------------------------


class TestOverflowPresets:
    def test_every_documented_preset_exists(self) -> None:
        assert set(templates.OVERFLOW_PRESETS) == {"immersive", "immersive_fill"}

    @pytest.mark.parametrize("preset", list(templates.OVERFLOW_PRESETS))
    def test_preset_shape(self, preset: str) -> None:
        entry = templates.OVERFLOW_PRESETS[preset]
        assert entry.name == preset
        assert entry.style in templates.STYLES
        assert entry.overflow in ("crop", "fill")
        assert entry.ambient_strategy in ("solid", "blur", "bars")
        assert entry.description

    def test_presets_are_borderless_overflow_behaviours(self) -> None:
        # Presets are overflow, not styles: both pair with borderless and
        # differ only in overflow/ambient look.
        assert {p.style for p in templates.OVERFLOW_PRESETS.values()} == {"borderless"}
        assert {p.overflow for p in templates.OVERFLOW_PRESETS.values()} == {"crop", "fill"}
        assert templates.OVERFLOW_PRESETS["immersive"].overflow == "crop"
        assert templates.OVERFLOW_PRESETS["immersive_fill"].overflow == "fill"


class TestPresentationStyles:
    def test_documented_presentation_styles(self) -> None:
        assert templates.PRESENTATION_STYLES == ("virtual", "print", "matte")


# ---------------------------------------------------------------------------
# physical_ring_factor
# ---------------------------------------------------------------------------


class TestPhysicalRingFactor:
    def test_zero_ring_needs_no_scaling(self) -> None:
        assert templates.physical_ring_factor(0.0) == pytest.approx(1.0)

    @pytest.mark.parametrize("f", [0.06, 0.11, 0.175, 0.25, 0.49])
    def test_matches_the_derived_formula(self, f: float) -> None:
        assert templates.physical_ring_factor(f) == pytest.approx(1.0 / (1.0 - 2.0 * f))

    def test_factor_is_monotonic_and_at_least_one(self) -> None:
        factors = [templates.physical_ring_factor(f) for f in (0.0, 0.1, 0.2, 0.3, 0.4)]
        assert factors == sorted(factors)
        assert all(f >= 1.0 for f in factors)

    @pytest.mark.parametrize("bad", [-0.1, 0.5, 0.75, 1.0])
    def test_out_of_range_fractions_raise(self, bad: float) -> None:
        with pytest.raises(ValueError, match="ring fraction"):
            templates.physical_ring_factor(bad)


# ---------------------------------------------------------------------------
# resolve_whitespace
# ---------------------------------------------------------------------------


class TestResolveWhitespace:
    def test_override_wins_over_every_default(self) -> None:
        for style in templates.STYLES:
            assert templates.resolve_whitespace(style, override=True).enabled
            assert templates.resolve_whitespace(style, override=False).source == "override"
            assert not templates.resolve_whitespace(style, override=False).enabled

    def test_print_is_on_for_every_style(self) -> None:
        for style in templates.STYLES:
            choice = templates.resolve_whitespace(style, presentation="print")
            assert choice.enabled and choice.source == "casing"
            assert choice.colour == "#ffffff"

    def test_physical_mat_defaults_off(self) -> None:
        for style in templates.STYLES:
            choice = templates.resolve_whitespace(style, has_physical_mat=True)
            assert not choice.enabled and choice.source == "casing"

    def test_virtual_follows_the_style_suggestion(self) -> None:
        for name, style in templates.STYLES.items():
            choice = templates.resolve_whitespace(name)
            assert choice.enabled == style.whitespace_enabled
            assert choice.source == "style"

    def test_disabled_choice_has_no_gap(self) -> None:
        choice = templates.resolve_whitespace("gallery")
        assert not choice.enabled and choice.gap == 0.0

    def test_enabled_choice_carries_the_style_gap_and_colour(self) -> None:
        spec = templates.STYLES["museum"]
        choice = templates.resolve_whitespace("museum")
        assert choice.enabled
        assert choice.gap == pytest.approx(spec.whitespace_gap or 12.0)
        assert choice.colour == spec.whitespace_colour

    def test_accepts_a_style_object(self) -> None:
        assert templates.resolve_whitespace(templates.STYLES["museum"]).enabled

    def test_unknown_style_raises(self) -> None:
        with pytest.raises(KeyError):
            templates.resolve_whitespace("no-such-style")


# ---------------------------------------------------------------------------
# build_request
# ---------------------------------------------------------------------------


class TestBuildRequest:
    def test_default_is_gallery_virtual_fill_solid(self) -> None:
        req = templates.build_request(SCREEN, media())
        assert req.overflow == "fill"
        assert req.ambient.strategy == "solid"
        assert req.mat_window is None  # virtual branch
        assert req.screen is SCREEN

    def test_unknown_style_raises(self) -> None:
        with pytest.raises(ValueError, match="Unknown style"):
            templates.build_request(SCREEN, media(), "no-such-style")

    @pytest.mark.parametrize("style", list(templates.STYLES))
    def test_ring_matches_the_style_fraction(self, style: str) -> None:
        spec = templates.STYLES[style]
        req = templates.build_request(SCREEN, media(), style)
        if spec.bottom_ring is not None:
            expected = ring_target_mm(SCREEN, spec.ring, 2.0, spec.bottom_ring)
        else:
            expected = ring_target_mm(SCREEN, spec.ring, 2.0)
        assert req.ring == expected

    def test_effects_and_mat_colour_come_from_the_style(self) -> None:
        for name, spec in templates.STYLES.items():
            req = templates.build_request(SCREEN, media(), name)
            assert req.effects.shadow == spec.shadow
            assert req.effects.shadow_strength == spec.shadow_strength
            assert req.effects.border == spec.border
            assert req.effects.border_width == spec.border_width
            assert req.mat_colour == spec.mat_colour

    def test_explicit_overflow_defaults_the_ambient_strategy(self) -> None:
        assert templates.build_request(SCREEN, media(), overflow="crop").ambient.strategy == "bars"
        assert templates.build_request(SCREEN, media(), overflow="fill").ambient.strategy == "solid"

    def test_explicit_ambient_strategy_wins(self) -> None:
        req = templates.build_request(SCREEN, media(), overflow="crop", ambient_strategy="blur")
        assert req.ambient.strategy == "blur"

    def test_ambient_parameters_pass_through(self) -> None:
        req = templates.build_request(
            SCREEN,
            media(),
            ambient_colour="#123456",
            ambient_blur_radius=42.0,
            ambient_darken=0.1,
            ambient_blur_filter="gaussian",
        )
        assert req.ambient.colour == "#123456"
        assert req.ambient.blur_radius == pytest.approx(42.0)
        assert req.ambient.darken == pytest.approx(0.1)
        assert req.ambient.blur_filter == "gaussian"

    def test_whitespace_forces_crop(self) -> None:
        req = templates.build_request(SCREEN, media(), whitespace=True)
        assert req.whitespace.enabled
        assert req.overflow == "crop"

    def test_whitespace_gap_follows_the_resolution(self) -> None:
        req = templates.build_request(SCREEN, media(), whitespace=True, whitespace_gap=9.0)
        assert req.whitespace.gap == pytest.approx(9.0)
        req = templates.build_request(SCREEN, media(), whitespace=False)
        assert not req.whitespace.enabled and req.whitespace.gap == 0.0

    def test_print_presentation_enables_whitespace(self) -> None:
        req = templates.build_request(SCREEN, media(), presentation="print")
        assert req.whitespace.enabled and req.whitespace.colour == "#ffffff"

    def test_explicit_ring_forms_bypass_the_style_fraction(self) -> None:
        assert templates.build_request(SCREEN, media(), ring=10.0).ring == Insets.uniform(10.0)
        assert templates.build_request(SCREEN, media(), ring=(1, 2, 3, 4)).ring == Insets(
            1, 2, 3, 4
        )
        insets = Insets(5, 6, 7, 8)
        assert templates.build_request(SCREEN, media(), ring=insets).ring is insets

    def test_ring_tuple_must_have_four_sides(self) -> None:
        with pytest.raises(ValueError, match="ring tuple"):
            templates.build_request(SCREEN, media(), ring=(1, 2, 3))

    def test_physical_defaults_the_window_to_the_inset_active_area(self) -> None:
        req = templates.build_request(SCREEN, media(), physical=True)
        assert req.mat_window == SCREEN.inset(2.0)

    def test_physical_ring_is_scaled_to_match_the_virtual_ratio(self) -> None:
        for name, spec in templates.STYLES.items():
            if spec.ring == 0.0:
                continue
            virtual = templates.build_request(SCREEN, media(), name)
            physical = templates.build_request(SCREEN, media(), name, physical=True)
            factor = templates.physical_ring_factor(spec.ring)
            # ``ring`` is a SideInput (float / Insets / tuple): normalise to
            # (horizontal, vertical) before comparing side by side.
            for v, p in zip(_ring_xy(virtual.ring), _ring_xy(physical.ring), strict=True):
                assert close(p, v * factor)

    def test_physical_explicit_window_is_kept(self) -> None:
        window = Rect(10.0, 10.0, 100.0, 100.0)
        req = templates.build_request(SCREEN, media(), physical=True, mat_window=window)
        assert req.mat_window is window


class TestBuildRequestForPreset:
    @pytest.mark.parametrize("preset", list(templates.OVERFLOW_PRESETS))
    def test_preset_applies_its_overflow_and_strategy(self, preset: str) -> None:
        entry = templates.OVERFLOW_PRESETS[preset]
        req = templates.build_request_for_preset(SCREEN, media(), preset)
        assert req.overflow == entry.overflow
        assert req.ambient.strategy == entry.ambient_strategy
        assert req.ring == templates.build_request(SCREEN, media(), entry.style).ring

    def test_explicit_kwargs_override_the_preset(self) -> None:
        entry = templates.OVERFLOW_PRESETS["immersive"]
        req = templates.build_request_for_preset(SCREEN, media(), "immersive", overflow="fill")
        assert req.overflow == "fill"
        # The preset's ambient strategy still applies (setdefault semantics).
        assert req.ambient.strategy == entry.ambient_strategy

    def test_unknown_preset_raises(self) -> None:
        with pytest.raises(ValueError, match="Unknown overflow preset"):
            templates.build_request_for_preset(SCREEN, media(), "no-such-preset")


# ---------------------------------------------------------------------------
# Tables (UI-facing summaries)
# ---------------------------------------------------------------------------


class TestTables:
    def test_style_table_covers_every_style(self) -> None:
        table = templates.style_table()
        assert set(table) == set(templates.STYLES)
        reference = SCREEN.reference_dimension(2.0)
        for name, row in table.items():
            spec = templates.STYLES[name]
            assert row["fraction"] == spec.ring
            assert row["guideline"] == spec.guideline
            assert row["mental_model"] == spec.mental_model
            assert row["ring_mm"] == pytest.approx(round(spec.ring * reference, 2))
            if spec.bottom_ring is not None:
                assert row["bottom_fraction"] == spec.bottom_ring
                assert row["bottom_ring_mm"] == pytest.approx(
                    round(spec.bottom_ring * reference, 2)
                )
            else:
                assert "bottom_fraction" not in row

    def test_screen_table_covers_every_screen(self) -> None:
        table = templates.screen_table()
        assert set(table) == set(templates.SCREENS)
        for name, row in table.items():
            screen = templates.SCREENS[name]
            assert row["active_area"] == [screen.width_mm, screen.height_mm]
            assert row["panel"] == list(screen.panel_size)
            assert row["pixels"] == [screen.width_px, screen.height_px]
            assert row["aspect"] == pytest.approx(round(screen.aspect, 3))
            assert row["minimum_rebate"] == list(screen.minimum_rebate.as_dict().values())
