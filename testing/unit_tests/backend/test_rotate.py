# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""In-place 90° rotation of library images (``processing/rotate.py``)."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image, ImageOps

from metixel.backend.processing.rotate import (
    ORIENTATION_TAG,
    RotateError,
    next_orientation,
    rotate_image_file,
)


def _pattern(size=(6, 4)) -> Image.Image:
    """An asymmetric image, so every rotation/mirror is distinguishable."""
    img = Image.new("RGB", size, (0, 0, 0))
    img.putpixel((0, 0), (255, 0, 0))
    img.putpixel((size[0] - 1, 0), (0, 255, 0))
    img.putpixel((0, size[1] - 1), (0, 0, 255))
    return img


def _upright(path: Path) -> Image.Image:
    with Image.open(path) as img:
        return ImageOps.exif_transpose(img).convert("RGB")


def _orientation(path: Path) -> int:
    with Image.open(path) as img:
        return int(img.getexif().get(ORIENTATION_TAG, 1))


def _scan_data(data: bytes) -> bytes:
    """The compressed image data (from SOS on) — must be untouched."""
    return data[data.index(b"\xff\xda") :]


def _jpeg(path: Path, orientation: int | None = None, extra_exif: bool = False) -> Path:
    img = _pattern()
    exif = Image.Exif()
    if orientation is not None:
        exif[ORIENTATION_TAG] = orientation
    if extra_exif:
        exif[0x010F] = "Camera Maker"  # Make
    kwargs = {"exif": exif.tobytes()} if (orientation is not None or extra_exif) else {}
    img.save(path, "JPEG", quality=95, **kwargs)
    return path


class TestOrientationTable:
    @pytest.mark.parametrize("start", range(1, 9))
    def test_four_turns_are_identity(self, start):
        o = start
        for _ in range(4):
            o = next_orientation(o, clockwise=True)
        assert o == start

    @pytest.mark.parametrize("start", range(1, 9))
    def test_cw_then_ccw_is_identity(self, start):
        assert next_orientation(next_orientation(start, True), False) == start

    def test_invalid_orientation_treated_as_upright(self):
        assert next_orientation(0, True) == 6
        assert next_orientation(99, False) == 8


class TestJpegRotation:
    @pytest.mark.parametrize("start", [1, 3, 6, 8, 2, 5])
    @pytest.mark.parametrize("clockwise", [True, False])
    def test_existing_tag_patched_in_place(self, tmp_path, start, clockwise):
        path = _jpeg(tmp_path / "p.jpg", orientation=start)
        before_bytes = path.read_bytes()
        before = _upright(path)

        rotate_image_file(path, clockwise=clockwise)

        after_bytes = path.read_bytes()
        assert len(after_bytes) == len(before_bytes)  # 2-byte patch only
        assert _scan_data(after_bytes) == _scan_data(before_bytes)  # lossless
        expected = before.transpose(
            Image.Transpose.ROTATE_270 if clockwise else Image.Transpose.ROTATE_90
        )
        assert _upright(path).tobytes() == expected.tobytes()

    def test_no_exif_inserts_orientation(self, tmp_path):
        path = _jpeg(tmp_path / "plain.jpg")
        before_bytes = path.read_bytes()
        before = _upright(path)

        rotate_image_file(path, clockwise=True)

        assert _orientation(path) == 6
        assert _scan_data(path.read_bytes()) == _scan_data(before_bytes)
        assert _upright(path).size == (before.height, before.width)

    def test_exif_without_orientation_keeps_other_tags(self, tmp_path):
        path = _jpeg(tmp_path / "make.jpg", extra_exif=True)
        before_bytes = path.read_bytes()

        rotate_image_file(path, clockwise=False)

        assert _orientation(path) == 8
        with Image.open(path) as img:
            assert img.getexif().get(0x010F) == "Camera Maker"
        assert _scan_data(path.read_bytes()) == _scan_data(before_bytes)

    def test_four_turns_restore_the_original_bytes(self, tmp_path):
        path = _jpeg(tmp_path / "p.jpg", orientation=1)
        original = path.read_bytes()
        for _ in range(4):
            rotate_image_file(path, clockwise=True)
        assert path.read_bytes() == original

    def test_mtime_changes_so_the_watcher_reprocesses(self, tmp_path):
        import os

        path = _jpeg(tmp_path / "p.jpg", orientation=1)
        os.utime(path, ns=(1_000_000_000, 1_000_000_000))
        rotate_image_file(path, clockwise=True)
        assert path.stat().st_mtime_ns != 1_000_000_000

    def test_no_temp_file_left_behind(self, tmp_path):
        path = _jpeg(tmp_path / "p.jpg")
        rotate_image_file(path, clockwise=True)
        assert sorted(p.name for p in tmp_path.iterdir()) == ["p.jpg"]

    def test_truncated_jpeg_header_rejected(self, tmp_path):
        path = tmp_path / "bad.jpg"
        path.write_bytes(b"\xff\xd8\xff\xe1\x7f\xff" + b"\x00" * 10)
        with pytest.raises(RotateError):
            rotate_image_file(path, clockwise=True)


class TestPixelRotation:
    @pytest.mark.parametrize("fmt,ext", [("PNG", "png"), ("BMP", "bmp"), ("WEBP", "webp")])
    def test_pixels_rotated_in_own_format(self, tmp_path, fmt, ext):
        path = tmp_path / f"p.{ext}"
        save_kwargs = {"lossless": True} if fmt == "WEBP" else {}
        _pattern().save(path, fmt, **save_kwargs)
        before = _upright(path)

        rotate_image_file(path, clockwise=True)

        with Image.open(path) as img:
            assert img.format == fmt
        after = _upright(path)
        assert after.size == (before.height, before.width)
        if fmt != "WEBP":  # WebP is re-saved lossy
            assert after.tobytes() == before.transpose(Image.Transpose.ROTATE_270).tobytes()

    def test_animated_gif_refused(self, tmp_path):
        path = tmp_path / "anim.gif"
        frames = [Image.new("RGB", (4, 4), c) for c in ((255, 0, 0), (0, 0, 255))]
        frames[0].save(path, save_all=True, append_images=frames[1:])
        original = path.read_bytes()
        with pytest.raises(RotateError):
            rotate_image_file(path, clockwise=True)
        assert path.read_bytes() == original

    def test_unreadable_file_refused(self, tmp_path):
        path = tmp_path / "junk.png"
        path.write_bytes(b"not an image")
        with pytest.raises(RotateError):
            rotate_image_file(path, clockwise=True)


def test_thumbnail_honours_exif_orientation(tmp_path):
    """Thumbnails must follow the tag, or a rotate is invisible in the grid."""
    from metixel.backend.processing.thumbnail import generate_image_thumbnail

    path = tmp_path / "p.jpg"
    _pattern((60, 40)).save(path, "JPEG")
    rotate_image_file(path, clockwise=True)
    thumb = generate_image_thumbnail(path, tmp_path / "cache")
    assert thumb is not None
    with Image.open(thumb) as img:
        assert img.size == (40, 60)


def test_probe_image_reports_displayed_size(tmp_path):
    from metixel.backend.web.media_service import probe_image

    path = tmp_path / "p.jpg"
    _pattern((60, 40)).save(path, "JPEG")
    assert probe_image(path) == (60, 40)
    rotate_image_file(path, clockwise=False)
    assert probe_image(path) == (40, 60)
