# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Media constants, content hashing, and file fingerprints.

Centralises the accepted-file-extension sets, the "first 1 MB + last 1 KB
SHA-256" content hash, and the ``(mtime_ns, size)`` file fingerprint that
were previously re-declared/re-implemented across the optimisation queue,
folder watcher, state manager, web media route, engine, video player and
pre-cache script.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

#: Accepted image file extensions (lowercase, with dot).
IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".bmp", ".gif", ".webp"})

#: Accepted video file extensions (lowercase, with dot).
VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v", ".mpg", ".mpeg"})

#: All accepted media file extensions.
MEDIA_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS

#: HEIC/HEIF image extensions (transcoded to JPEG on upload).
HEIC_EXTENSIONS = frozenset({".heic", ".heif"})

#: Bytes read from the head of a file when content-hashing.
_HASH_HEAD_BYTES = 1024 * 1024
#: Bytes read from the tail of a file when content-hashing.
_HASH_TAIL_BYTES = 1024


def is_image(path: Path | str) -> bool:
    """True if *path* has an accepted image extension (case-insensitive)."""
    return Path(path).suffix.lower() in IMAGE_EXTENSIONS


def is_video(path: Path | str) -> bool:
    """True if *path* has an accepted video extension (case-insensitive)."""
    return Path(path).suffix.lower() in VIDEO_EXTENSIONS


def is_media(path: Path | str) -> bool:
    """True if *path* has an accepted image or video extension."""
    return Path(path).suffix.lower() in MEDIA_EXTENSIONS


def displayed_size(img: Any) -> tuple[int, int]:
    """Size of an open PIL image as shown, i.e. after EXIF orientation.

    Orientations 5-8 turn the image a quarter, swapping width and height.
    Layout uses these dimensions, so the raw ones would stretch the picture.
    """
    width, height = img.size
    try:
        turned = int(img.getexif().get(0x0112, 1) or 1) in (5, 6, 7, 8)
    except Exception:
        turned = False
    return (height, width) if turned else (width, height)


#: EXIF orientation → PIL ``Image.Transpose`` value that makes it upright.
#: (2 flip-h, 3 rotate-180, 4 flip-v, 5 transpose, 6 rotate-270,
#: 7 transverse, 8 rotate-90)
_UPRIGHT_TRANSPOSE = {2: 0, 3: 3, 4: 1, 5: 5, 6: 4, 7: 6, 8: 2}


def upright(img: Any) -> Any:
    """Return an open PIL image turned the way its EXIF orientation says.

    Use instead of ``ImageOps.exif_transpose``, which re-serialises the whole
    EXIF block and so fails on a perfectly good photo if any unrelated tag is
    malformed.  Only the pixels matter here: a turned image is returned
    without its EXIF/XMP, so nothing can apply the orientation twice.
    """
    try:
        method = _UPRIGHT_TRANSPOSE.get(int(img.getexif().get(0x0112, 1) or 1))
    except Exception:
        method = None
    if method is None:
        return img.copy()
    turned = img.transpose(method)
    for key in ("exif", "Raw profile type exif", "xmp", "XML:com.adobe.xmp"):
        turned.info.pop(key, None)
    return turned


def content_hash(path: Path | str) -> str:
    """Return a stable content hash for a media file.

    Hashes the first 1 MB plus the last 1 KB of the file (SHA-256,
    truncated to 16 hex chars) — fast for large files while still
    distinguishing different media.  Files smaller than 1 KB are hashed
    in full.  Raises ``OSError`` if the file cannot be read.
    """
    p = Path(path)
    digest = hashlib.sha256()
    with open(p, "rb") as f:
        chunk = f.read(_HASH_HEAD_BYTES)
        digest.update(chunk)
        # Only hash the tail if the file is large enough to have one.
        if len(chunk) >= _HASH_TAIL_BYTES:
            f.seek(-_HASH_TAIL_BYTES, 2)
            digest.update(f.read(_HASH_TAIL_BYTES))
    return digest.hexdigest()[:16]


def fingerprint(path: Path | str) -> tuple[int, int]:
    """Return the ``(mtime_ns, size)`` fingerprint of a file.

    Used by the processing journal and folder watcher to detect file
    changes without hashing.  Raises ``OSError`` if stat fails.
    """
    st = Path(path).stat()
    return (st.st_mtime_ns, st.st_size)
