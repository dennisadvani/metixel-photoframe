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


def test_unopenable_jpeg_is_refused_and_untouched(tmp_path):
    path = tmp_path / "bad.jpg"
    original = b"\xff\xd8\xff\xd9"
    path.write_bytes(original)
    with pytest.raises(RotateError):
        rotate_image_file(path, clockwise=True)
    assert path.read_bytes() == original


def test_folder_watcher_records_displayed_size(tmp_path):
    """Layout uses these dimensions: the raw ones would stretch the photo."""
    from metixel.backend.sync.folder_watcher import FolderWatcher

    path = tmp_path / "p.jpg"
    _pattern((60, 40)).save(path, "JPEG")
    rotate_image_file(path, clockwise=True)
    item = FolderWatcher._gather_image_metadata(None, path, tmp_path / "cache")
    assert (item.width, item.height) == (40, 60)


def _malformed_exif_jpeg(path: Path, orientation: int) -> Path:
    """A good photo whose ResolutionUnit tag is text: exif_transpose crashes."""
    import io
    import struct

    buf = io.BytesIO()
    _pattern((60, 40)).save(buf, "JPEG")
    data = buf.getvalue()
    ifd = b"".join(
        struct.pack("<HHI4s", *entry)
        for entry in (
            (ORIENTATION_TAG, 3, 1, struct.pack("<HH", orientation, 0)),
            (0x0128, 2, 4, b"abc\0"),
        )
    )
    payload = b"Exif\0\0II*\0" + struct.pack("<IH", 8, 2) + ifd + b"\0" * 4
    segment = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    path.write_bytes(data[:2] + segment + data[2:])
    return path


class TestUpright:
    @pytest.mark.parametrize("orientation", range(1, 9))
    def test_matches_pillow_for_every_orientation(self, tmp_path, orientation):
        from metixel.shared.media import upright

        path = _jpeg(tmp_path / "p.jpg", orientation=orientation)
        with Image.open(path) as img:
            ours = upright(img)
        with Image.open(path) as img:
            theirs = ImageOps.exif_transpose(img)
        assert (ours.size, ours.tobytes()) == (theirs.size, theirs.tobytes())

    def test_turned_image_cannot_be_turned_twice(self, tmp_path):
        from metixel.shared.media import upright

        with Image.open(_jpeg(tmp_path / "p.jpg", orientation=6)) as img:
            once = upright(img)
        assert upright(once).size == once.size
        out = tmp_path / "o.png"
        once.save(out)
        assert _orientation(out) == 1

    def test_malformed_exif_survives_every_turn(self, tmp_path):
        import argparse

        from metixel.backend.processing.thumbnail import generate_image_thumbnail
        from metixel.backend.processing.worker import _process
        from metixel.backend.web.media_service import render_preview_bytes

        path = _malformed_exif_jpeg(tmp_path / "p.jpg", 6)
        with pytest.raises(Exception), Image.open(path) as img:  # noqa: B017, PT011
            ImageOps.exif_transpose(img)  # the fixture really triggers the bug
        for turn in range(5):
            size = (40, 60) if turn % 2 == 0 else (60, 40)
            cached = tmp_path / f"c{turn}.jpg"
            args = argparse.Namespace(
                source=path, cache=cached, thumb=tmp_path / f"t{turn}.jpg", screen=(1920, 1080)
            )
            result = _process(args)
            assert result["status"] == "ok", result
            assert (result["width"], result["height"]) == size
            with Image.open(generate_image_thumbnail(path, tmp_path / "cache")) as img:
                assert img.size == size
            assert render_preview_bytes(path) is not None
            rotate_image_file(path, clockwise=True)


class TestStaleThumbnail:
    @pytest.mark.parametrize("orientation", [3, 6])
    def test_old_sideways_thumbnail_is_rebuilt_once(self, tmp_path, orientation):
        from metixel.backend.processing.thumbnail import generate_image_thumbnail
        from metixel.shared.media import content_hash

        path = tmp_path / "p.jpg"
        exif = Image.Exif()
        exif[ORIENTATION_TAG] = orientation
        noise = Image.effect_noise((600, 400), 80).convert("RGB")
        noise.save(path, "JPEG", exif=exif.tobytes())
        stale = tmp_path / "cache" / "thumbnails" / f"{content_hash(path)}.jpg"
        stale.parent.mkdir(parents=True)
        noise.resize((320, 213)).save(stale, "JPEG")  # what the old code wrote
        old = stale.read_bytes()

        assert generate_image_thumbnail(path, tmp_path / "cache") == stale
        rebuilt = stale.read_bytes()
        assert rebuilt != old
        if orientation == 6:
            with Image.open(stale) as img:
                assert img.height > img.width
        mtime = stale.stat().st_mtime_ns
        generate_image_thumbnail(path, tmp_path / "cache")
        assert stale.stat().st_mtime_ns == mtime  # now trusted, not rebuilt again

    def test_upright_photo_keeps_existing_thumbnail(self, tmp_path):
        from metixel.backend.processing.thumbnail import generate_image_thumbnail
        from metixel.shared.media import content_hash

        path = tmp_path / "p.jpg"
        noise = Image.effect_noise((600, 400), 80).convert("RGB")
        noise.save(path, "JPEG")
        thumb = tmp_path / "cache" / "thumbnails" / f"{content_hash(path)}.jpg"
        thumb.parent.mkdir(parents=True)
        noise.resize((320, 213)).save(thumb, "JPEG")
        old = thumb.read_bytes()
        generate_image_thumbnail(path, tmp_path / "cache")
        assert thumb.read_bytes() == old


def test_worker_result_exif_drops_the_orientation_tag(tmp_path):
    """The worker's cached copy is upright, so the EXIF dict it reports must
    not carry the orientation tag — a consumer applying it would turn the
    photo a second time."""
    import argparse

    from metixel.backend.processing.worker import _process

    path = _jpeg(tmp_path / "p.jpg", orientation=6, extra_exif=True)
    args = argparse.Namespace(
        source=path,
        cache=tmp_path / "c.jpg",
        thumb=tmp_path / "t.jpg",
        screen=(1920, 1080),
    )

    result = _process(args)

    assert result["status"] == "ok"
    assert (result["width"], result["height"]) == (4, 6)  # displayed, upright
    assert "Orientation" not in result["exif"]
    assert result["exif"].get("Make") == "Camera Maker"  # other tags survive
