# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Rotate a library image by 90° in place, on disk.

JPEGs are rotated **losslessly**: only the EXIF Orientation tag changes, and
every consumer (the optimisation worker, thumbnails, the frontend preload)
already honours it via ``shared.media.upright``.  The pixel data is never
re-encoded.

Other still formats (PNG, BMP, single-frame GIF/WebP) have no reliable
orientation tag, so their pixels are rotated and the file is re-saved in its
own format (lossless for PNG/BMP/GIF, high quality for WebP).

The file is replaced atomically, which changes its mtime: the folder watcher
then treats it as modified and re-runs it through the pipeline — new content
hash, new cached image and thumbnail — with no extra bookkeeping here.
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
from pathlib import Path
from typing import Literal

from PIL import Image

from metixel.shared.media import upright

#: EXIF tag id of Orientation (IFD0).
ORIENTATION_TAG = 0x0112

#: New EXIF orientation after turning the *displayed* image 90° clockwise /
#: counter-clockwise, keyed by the current orientation.  Derived empirically
#: from ``ImageOps.exif_transpose`` (covers the mirrored values 2/4/5/7 too).
_ROTATE_CW = {1: 6, 2: 7, 3: 8, 4: 5, 5: 2, 6: 3, 7: 4, 8: 1}
_ROTATE_CCW = {1: 8, 2: 5, 3: 6, 4: 7, 5: 4, 6: 1, 7: 2, 8: 3}

#: Formats whose pixels may be rotated and re-saved.
_PIXEL_FORMATS = {"PNG", "BMP", "GIF", "WEBP"}

_EXIF_HEADER = b"Exif\x00\x00"


class RotateError(Exception):
    """The image cannot be rotated (unsupported format, corrupt file)."""


def next_orientation(current: int, clockwise: bool) -> int:
    """Return the EXIF orientation after a 90° turn of the displayed image."""
    table = _ROTATE_CW if clockwise else _ROTATE_CCW
    return table.get(current, table[1])


def rotate_image_file(path: Path, clockwise: bool) -> None:
    """Rotate the image at ``path`` by 90° (clockwise or counter-clockwise).

    Raises :class:`RotateError` for files that cannot be rotated, and
    ``OSError`` if the file cannot be read or replaced.
    """
    data = path.read_bytes()
    if data[:2] == b"\xff\xd8":
        new_data = _rotate_jpeg_bytes(data, clockwise)
    else:
        new_data = _rotate_pixels(data, clockwise)
    # Never replace the user's file with something that can't be opened.
    try:
        with Image.open(io.BytesIO(new_data)):
            pass
    except Exception as exc:  # noqa: BLE001 — PIL raises many types
        raise RotateError("Not a readable image") from exc
    _atomic_replace(path, new_data)


# -- JPEG: EXIF orientation only ----------------------------------------------


def _rotate_jpeg_bytes(data: bytes, clockwise: bool) -> bytes:
    """Return ``data`` with its EXIF orientation turned 90°."""
    app0_end, exif_seg = _scan_jpeg_segments(data)

    if exif_seg is None:
        # No EXIF at all — insert a minimal APP1 carrying only Orientation,
        # after the JFIF APP0 header when there is one.
        app1 = _app1_segment(_minimal_tiff(next_orientation(1, clockwise)))
        pos = app0_end or 2
        return data[:pos] + app1 + data[pos:]

    seg_start, seg_end = exif_seg
    tiff_start = seg_start + 4 + len(_EXIF_HEADER)
    entry = _find_orientation_entry(data, tiff_start, seg_end)
    if entry is not None:
        # The common case: patch the 2-byte value in place.  Same size, no
        # other byte touched — maker notes and offsets stay valid.
        value_pos, big_endian = entry
        current = int.from_bytes(data[value_pos : value_pos + 2], "big" if big_endian else "little")
        new = next_orientation(current, clockwise)
        patched = new.to_bytes(2, "big" if big_endian else "little")
        return data[:value_pos] + patched + data[value_pos + 2 :]

    # EXIF without an Orientation entry — adding one shifts every offset, so
    # let Pillow re-serialise the EXIF block (pixel data is still untouched).
    try:
        with Image.open(io.BytesIO(data)) as img:
            exif = img.getexif()
            exif[ORIENTATION_TAG] = next_orientation(1, clockwise)
            payload = exif.tobytes()
    except Exception as exc:  # noqa: BLE001 — malformed tags raise many types
        raise RotateError("This photo's EXIF data is malformed, so it can't be rotated") from exc
    if len(payload) + 2 > 0xFFFF:
        raise RotateError("EXIF block is too large to rewrite")
    app1 = b"\xff\xe1" + (len(payload) + 2).to_bytes(2, "big") + payload
    return data[:seg_start] + app1 + data[seg_end:]


def _scan_jpeg_segments(data: bytes) -> tuple[int | None, tuple[int, int] | None]:
    """Walk the JPEG header segments up to the image data.

    Returns ``(app0_end, exif_segment)`` where ``app0_end`` is the offset just
    past a JFIF APP0 segment (or ``None``) and ``exif_segment`` the
    ``(start, end)`` byte range of the EXIF APP1 segment (or ``None``).
    """
    app0_end: int | None = None
    exif_seg: tuple[int, int] | None = None
    pos = 2
    n = len(data)
    while pos + 4 <= n:
        if data[pos] != 0xFF:
            raise RotateError("Malformed JPEG header")
        marker = data[pos + 1]
        if marker == 0xFF:  # fill byte
            pos += 1
            continue
        if marker in (0xDA, 0xD9):  # start of scan / end of image
            break
        if 0xD0 <= marker <= 0xD7 or marker == 0x01:  # markers without a length
            pos += 2
            continue
        length = int.from_bytes(data[pos + 2 : pos + 4], "big")
        end = pos + 2 + length
        if length < 2 or end > n:
            raise RotateError("Malformed JPEG segment")
        if marker == 0xE0 and app0_end is None and pos == 2:
            app0_end = end
        elif (
            marker == 0xE1
            and exif_seg is None
            and data[pos + 4 : pos + 4 + len(_EXIF_HEADER)] == _EXIF_HEADER
        ):
            exif_seg = (pos, end)
        pos = end
    return app0_end, exif_seg


def _find_orientation_entry(data: bytes, tiff: int, limit: int) -> tuple[int, bool] | None:
    """Locate IFD0's Orientation value inside the TIFF block at ``tiff``.

    Returns ``(absolute offset of the 2-byte value, big_endian)`` or ``None``
    when IFD0 has no well-formed Orientation entry.
    """
    order = data[tiff : tiff + 2]
    if order == b"MM":
        big = True
    elif order == b"II":
        big = False
    else:
        return None
    endian: Literal["big", "little"] = "big" if big else "little"

    def u16(off: int) -> int:
        return int.from_bytes(data[off : off + 2], endian)

    def u32(off: int) -> int:
        return int.from_bytes(data[off : off + 4], endian)

    if tiff + 8 > limit or u16(tiff + 2) != 42:
        return None
    ifd = tiff + u32(tiff + 4)
    if ifd + 2 > limit:
        return None
    for i in range(u16(ifd)):
        entry = ifd + 2 + i * 12
        if entry + 12 > limit:
            return None
        # type 3 = SHORT, count 1 → value left-justified in the value field.
        if u16(entry) == ORIENTATION_TAG and u16(entry + 2) == 3 and u32(entry + 4) == 1:
            return entry + 8, big
    return None


def _minimal_tiff(orientation: int) -> bytes:
    """A big-endian TIFF header + IFD0 holding only the Orientation tag."""
    return (
        b"MM\x00\x2a\x00\x00\x00\x08"  # header, IFD0 at offset 8
        + b"\x00\x01"  # one entry
        + ORIENTATION_TAG.to_bytes(2, "big")
        + b"\x00\x03"  # SHORT
        + b"\x00\x00\x00\x01"  # count
        + orientation.to_bytes(2, "big")
        + b"\x00\x00"  # value padding
        + b"\x00\x00\x00\x00"  # no next IFD
    )


def _app1_segment(tiff: bytes) -> bytes:
    payload = _EXIF_HEADER + tiff
    return b"\xff\xe1" + (len(payload) + 2).to_bytes(2, "big") + payload


# -- Other formats: rotate pixels ---------------------------------------------


def _rotate_pixels(data: bytes, clockwise: bool) -> bytes:
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception as exc:  # noqa: BLE001 — PIL raises many types
        raise RotateError("Not a readable image") from exc

    fmt = (img.format or "").upper()
    if fmt not in _PIXEL_FORMATS:
        raise RotateError(f"Rotating {fmt or 'this'} images is not supported")
    if getattr(img, "n_frames", 1) > 1:
        raise RotateError("Animated images cannot be rotated")

    info = img.info
    turned = upright(img).transpose(
        Image.Transpose.ROTATE_270 if clockwise else Image.Transpose.ROTATE_90
    )

    save_kwargs: dict = {}
    if "icc_profile" in info:
        save_kwargs["icc_profile"] = info["icc_profile"]
    if fmt == "WEBP":
        save_kwargs.update(quality=95, method=4)
    elif fmt == "GIF" and "transparency" in info:
        save_kwargs["transparency"] = info["transparency"]

    out = io.BytesIO()
    turned.save(out, fmt, **save_kwargs)
    return out.getvalue()


def _atomic_replace(path: Path, data: bytes) -> None:
    """Write ``data`` next to ``path`` and swap it in atomically.

    The temp name has no media extension, so the folder watcher never picks
    it up mid-write.
    """
    tmp = path.with_name(f".{path.name}.rotating")
    try:
        tmp.write_bytes(data)
        with contextlib.suppress(OSError):
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()
