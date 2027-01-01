# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Pixel-level tests for ``metixel.display.ambient_blur.blur_to_file``.

Unlike ``test_backdrop_warm`` (which fakes the subprocess and checks the
runner's plumbing), these tests run the actual Pillow work in-process against
real images in ``tmp_path`` and check what lands on disk: dimensions, filter
behaviour, radius clamping and the never-raise failure contract.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from metixel.display.ambient_blur import MAX_RADIUS, MIN_RADIUS, blur_to_file, clamp_radius, main


def _make_source(path: Path, size: tuple[int, int] = (24, 16)) -> Path:
    """A deterministic gradient, so box and gaussian blurs differ visibly."""
    image = Image.new("RGB", size)
    pixels = image.load()
    assert pixels is not None
    for y in range(size[1]):
        for x in range(size[0]):
            pixels[x, y] = (x * 10 % 256, y * 16 % 256, (x + y) * 5 % 256)
    image.save(path)
    return path


def _dims(path: Path) -> tuple[int, int]:
    with Image.open(path) as image:
        return image.size


class TestBlurToFile:
    def test_writes_output_and_returns_true(self, tmp_path: Path) -> None:
        source = _make_source(tmp_path / "src.png")
        dest = tmp_path / "out" / "backdrop.jpg"

        assert blur_to_file(source, dest, 40, 30, 4.0) is True
        assert dest.is_file()
        assert dest.stat().st_size > 0

    def test_output_dimensions_are_the_requested_size(self, tmp_path: Path) -> None:
        source = _make_source(tmp_path / "src.png", size=(10, 20))
        dest = tmp_path / "backdrop.jpg"

        assert blur_to_file(source, dest, 40, 30, 4.0) is True
        # Stretch, ignoring aspect ratio: 10x20 -> 40x30 exactly.
        assert _dims(dest) == (40, 30)

    def test_stretch_ignores_aspect_ratio(self, tmp_path: Path) -> None:
        source = _make_source(tmp_path / "src.png", size=(50, 10))
        dest = tmp_path / "backdrop.jpg"

        assert blur_to_file(source, dest, 20, 40, 4.0) is True
        assert _dims(dest) == (20, 40)

    @pytest.mark.parametrize("blur_filter", ["box", "gaussian"])
    def test_both_filters_produce_output(self, tmp_path: Path, blur_filter: str) -> None:
        source = _make_source(tmp_path / "src.png")
        dest = tmp_path / f"{blur_filter}.jpg"

        assert blur_to_file(source, dest, 40, 30, 6.0, blur_filter) is True
        assert _dims(dest) == (40, 30)

    def test_box_and_gaussian_differ(self, tmp_path: Path) -> None:
        source = _make_source(tmp_path / "src.png")
        box = tmp_path / "box.jpg"
        gaussian = tmp_path / "gaussian.jpg"

        assert blur_to_file(source, box, 40, 30, 6.0, "box") is True
        assert blur_to_file(source, gaussian, 40, 30, 6.0, "gaussian") is True
        assert box.read_bytes() != gaussian.read_bytes()

    def test_default_filter_is_gaussian(self, tmp_path: Path) -> None:
        source = _make_source(tmp_path / "src.png")
        default = tmp_path / "default.jpg"
        explicit = tmp_path / "explicit.jpg"

        assert blur_to_file(source, default, 40, 30, 6.0) is True
        assert blur_to_file(source, explicit, 40, 30, 6.0, "gaussian") is True
        assert default.read_bytes() == explicit.read_bytes()

    def test_unknown_filter_falls_back_to_gaussian(self, tmp_path: Path) -> None:
        source = _make_source(tmp_path / "src.png")
        unknown = tmp_path / "unknown.jpg"
        gaussian = tmp_path / "gaussian.jpg"

        assert blur_to_file(source, unknown, 40, 30, 6.0, "median") is True
        assert blur_to_file(source, gaussian, 40, 30, 6.0, "gaussian") is True
        assert unknown.read_bytes() == gaussian.read_bytes()

    def test_missing_source_returns_false_without_raising(self, tmp_path: Path) -> None:
        dest = tmp_path / "backdrop.jpg"

        assert blur_to_file(tmp_path / "does-not-exist.png", dest, 40, 30, 4.0) is False
        assert not dest.exists()

    def test_corrupt_source_returns_false_without_raising(self, tmp_path: Path) -> None:
        source = tmp_path / "corrupt.png"
        source.write_bytes(b"this is not an image at all")
        dest = tmp_path / "backdrop.jpg"

        assert blur_to_file(source, dest, 40, 30, 4.0) is False
        assert not dest.exists()

    def test_truncated_image_returns_false_without_raising(self, tmp_path: Path) -> None:
        source = _make_source(tmp_path / "src.png")
        truncated = tmp_path / "truncated.png"
        truncated.write_bytes(source.read_bytes()[:16])
        dest = tmp_path / "backdrop.jpg"

        assert blur_to_file(truncated, dest, 40, 30, 4.0) is False


class TestRadiusClamping:
    def test_clamp_radius_bounds(self) -> None:
        assert clamp_radius(999.0) == MAX_RADIUS
        assert clamp_radius(100.0) == MAX_RADIUS
        assert clamp_radius(50.0) == 50.0
        assert clamp_radius(0.0) == MIN_RADIUS
        assert clamp_radius(-5.0) == MIN_RADIUS

    def test_huge_radius_behaves_like_max_radius(self, tmp_path: Path) -> None:
        source = _make_source(tmp_path / "src.png")
        huge = tmp_path / "huge.jpg"
        maxed = tmp_path / "maxed.jpg"

        assert blur_to_file(source, huge, 40, 30, 999.0) is True
        assert blur_to_file(source, maxed, 40, 30, 100.0) is True
        assert huge.read_bytes() == maxed.read_bytes()

    def test_negative_radius_behaves_like_min_radius(self, tmp_path: Path) -> None:
        source = _make_source(tmp_path / "src.png")
        negative = tmp_path / "negative.jpg"
        minimum = tmp_path / "minimum.jpg"

        assert blur_to_file(source, negative, 40, 30, -5.0) is True
        assert blur_to_file(source, minimum, 40, 30, MIN_RADIUS) is True
        assert negative.read_bytes() == minimum.read_bytes()


class TestMainCli:
    def test_exit_zero_on_success(self, tmp_path: Path) -> None:
        source = _make_source(tmp_path / "src.png")
        dest = tmp_path / "backdrop.jpg"

        assert (
            main(
                [
                    "--source",
                    str(source),
                    "--dest",
                    str(dest),
                    "--width",
                    "40",
                    "--height",
                    "30",
                    "--radius",
                    "4",
                    "--filter",
                    "gaussian",
                ]
            )
            == 0
        )
        assert dest.is_file()

    def test_exit_one_on_missing_source(self, tmp_path: Path) -> None:
        assert (
            main(
                [
                    "--source",
                    str(tmp_path / "nope.png"),
                    "--dest",
                    str(tmp_path / "backdrop.jpg"),
                    "--width",
                    "40",
                    "--height",
                    "30",
                    "--radius",
                    "4",
                ]
            )
            == 1
        )

    def test_exit_one_on_corrupt_source(self, tmp_path: Path) -> None:
        source = tmp_path / "corrupt.png"
        source.write_bytes(b"not an image")
        assert (
            main(
                [
                    "--source",
                    str(source),
                    "--dest",
                    str(tmp_path / "backdrop.jpg"),
                    "--width",
                    "40",
                    "--height",
                    "30",
                    "--radius",
                    "4",
                ]
            )
            == 1
        )

    def test_invalid_filter_is_rejected_by_argparse(self, tmp_path: Path) -> None:
        source = _make_source(tmp_path / "src.png")
        with pytest.raises(SystemExit):
            main(
                [
                    "--source",
                    str(source),
                    "--dest",
                    str(tmp_path / "backdrop.jpg"),
                    "--width",
                    "40",
                    "--height",
                    "30",
                    "--radius",
                    "4",
                    "--filter",
                    "median",
                ]
            )
