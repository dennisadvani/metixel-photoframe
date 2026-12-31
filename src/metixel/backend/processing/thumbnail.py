# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Standalone thumbnail generation — usable from FolderWatcher (Phase 1).

Generates thumbnails for images and videos **regardless of whether the
media needs optimisation**.  Thumbnails are cached in
``<cache_dir>/thumbnails/`` and regenerated only when missing or corrupt.

This module is intentionally separate from ``ImageProcessor`` and
``VideoProcessor`` so that thumbnails can be generated early — during
the folder-watch metadata phase — before the optimisation queue decides
whether to resize or transcode.
"""

from __future__ import annotations

import contextlib
import logging
import subprocess
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from metixel.backend.processing.ffmpeg_cmds import COLOUR_NORMALISE
from metixel.backend.processing.utils import ensure_heif_support, nice_cmd
from metixel.shared.media import content_hash, upright
from metixel.shared.paths import resolve_install_path

logger = logging.getLogger(__name__)

# Register the optional HEIF decoder so HEIC originals (often mislabelled
# .jpg via Immich sync) can be thumbnailed.
ensure_heif_support()

THUMBNAIL_SIZE = 320

# ── helpers ───────────────────────────────────────────────────────────


def _thumb_scale_filter(size: int) -> str:
    """Downscale to a *size* box, aspect preserved, never upscaled.

    Prefixed with :data:`~metixel.backend.processing.ffmpeg_cmds.COLOUR_NORMALISE`
    for the same reason the frame extractors are: without it, a BT.2020
    constant-luminance source — the usual tagging on HDR10 masters — cannot be
    converted by libswscale at all, ffmpeg exits 218, and the video ends up with
    no thumbnail.
    """
    return (
        COLOUR_NORMALISE + f"scale='min({size},iw)':'min({size},ih)'"
        ":force_original_aspect_ratio=decrease"
    )


def _validate_thumbnail(path: Path) -> bool:
    """Check that a cached thumbnail JPEG is readable (not corrupt/truncated)."""
    try:
        if path.stat().st_size < 512:
            return False
        with Image.open(path) as img:
            img.verify()
        return True
    except Exception:
        return False


#: JPEG comment on thumbnails known to honour EXIF orientation.
_UPRIGHT_MARK = b"metixel-upright"


def _made_sideways(source: Path, thumb: Path) -> bool:
    """True when ``thumb`` may predate EXIF support and so be turned wrong.

    Thumbnails are keyed by content and outlive rotates, so an old one can be
    picked up again when a photo is turned back.  Images that need no turning
    are unaffected; for the rest only marked thumbnails are trusted.
    """
    with Image.open(source) as img:
        try:
            orientation = int(img.getexif().get(0x0112, 1) or 1)
        except Exception:
            orientation = 1
    if orientation not in range(2, 9):
        return False
    with Image.open(thumb) as img:
        return img.info.get("comment") != _UPRIGHT_MARK


def _resolve_thumb_dir(cache_dir: str | Path) -> Path:
    """Resolve and create the thumbnails cache directory."""
    cd = resolve_install_path(cache_dir)
    thumb_dir = cd / "thumbnails"
    thumb_dir.mkdir(parents=True, exist_ok=True)
    return thumb_dir


# ── public API ────────────────────────────────────────────────────────


def resolve_thumb_cache_dir(config_cache_dir: str | Path) -> Path:
    """Resolve the thumbnails directory from the configured cache dir.

    This is a convenience for callers that already have the config value
    and just need the :class:`Path`.
    """
    return _resolve_thumb_dir(config_cache_dir)


def generate_image_thumbnail(
    source_path: Path,
    cache_dir: str | Path = "cache",
) -> Path | None:
    """Generate a 320 px thumbnail for an image file.

    Args:
        source_path: Path to the source image.
        cache_dir: Cache root directory (default ``"cache"``).

    Returns:
        Path to the cached ``<hash>.jpg`` thumbnail, or ``None`` on failure.
        Skips generation when a valid thumbnail already exists.
    """
    try:
        file_hash = content_hash(source_path)
        thumb_dir = _resolve_thumb_dir(cache_dir)
        thumb_path = thumb_dir / f"{file_hash}.jpg"

        # Reuse valid cached thumbnail
        if (
            thumb_path.exists()
            and _validate_thumbnail(thumb_path)
            and not _made_sideways(source_path, thumb_path)
        ):
            return thumb_path

        # Remove stale/corrupt thumbnail before regenerating
        if thumb_path.exists():
            with contextlib.suppress(OSError):
                thumb_path.unlink()

        with Image.open(source_path) as handle:
            # Honour EXIF orientation like the optimisation worker and the
            # frontend do — otherwise phone photos (and images rotated from
            # the web UI, which only change the tag) show sideways here.
            img: Image.Image = upright(handle)
            # Composite transparent images onto black before converting
            # to RGB — otherwise transparent areas render as white.  Convert
            # to RGBA before using the image as its own mask: PIL rejects
            # "PA"/"P" (palette) images as a paste mask with ValueError.
            if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", img.size, (0, 0, 0))
                bg.paste(rgba, mask=rgba.split()[3])
                img = bg
            elif img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            thumb = img.copy()
            thumb.thumbnail((THUMBNAIL_SIZE, THUMBNAIL_SIZE), Image.Resampling.LANCZOS)
            thumb.save(thumb_path, "JPEG", quality=70, comment=_UPRIGHT_MARK)

        logger.debug("Image thumbnail generated: %s → %s", source_path.name, thumb_path.name)
        return thumb_path

    except UnidentifiedImageError:
        logger.warning(
            "Corrupt/unreadable image — cannot generate thumbnail: %s",
            source_path.name,
        )
        return None
    except Exception:
        logger.warning(
            "Failed to generate image thumbnail: %s",
            source_path.name,
            exc_info=True,
        )
        return None


def generate_video_thumbnail(
    source_path: Path,
    cache_dir: str | Path = "cache",
) -> Path | None:
    """Extract a thumbnail frame at 2 seconds into a video.

    Uses fast keyframe seeking (``-ss`` before ``-i`` with
    ``-noaccurate_seek``).  A generous 300 s timeout accommodates
    heavy 4K sources on a Pi 2/3 where software decode of a single
    frame can take > 120 seconds under CPU contention.

    Args:
        source_path: Path to the source video.
        cache_dir: Cache root directory (default ``"cache"``).

    Returns:
        Path to the cached ``<hash>.jpg`` thumbnail, or ``None`` on failure.
        Skips generation when a valid thumbnail already exists.
    """
    try:
        file_hash = content_hash(source_path)
        thumb_dir = _resolve_thumb_dir(cache_dir)
        thumb_path = thumb_dir / f"{file_hash}.jpg"

        # Reuse valid cached thumbnail
        if thumb_path.exists() and _validate_thumbnail(thumb_path):
            return thumb_path

        # Remove stale/corrupt thumbnail before regenerating
        if thumb_path.exists():
            with contextlib.suppress(OSError):
                thumb_path.unlink()

        # Downscale to the thumbnail box (aspect preserved, never upscaled)
        # so a 4K frame is not written out as a multi-MB "thumbnail" — the
        # same limit image thumbnails get from ``Image.thumbnail``.
        scale = _thumb_scale_filter(THUMBNAIL_SIZE)
        cmd = nice_cmd(
            [
                "ffmpeg",
                "-y",
                "-noaccurate_seek",
                "-ss",
                "2",
                "-i",
                str(source_path),
                "-vf",
                scale,
                "-vframes",
                "1",
                "-q:v",
                "2",
                str(thumb_path),
            ]
        )
        subprocess.run(
            cmd,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=300,
        )

        # Validate the generated thumbnail
        if thumb_path.exists() and _validate_thumbnail(thumb_path):
            logger.debug("Video thumbnail generated: %s → %s", source_path.name, thumb_path.name)
            return thumb_path

        # Clean up invalid output (ffmpeg created a file but it's corrupt)
        logger.warning("Generated thumbnail is invalid — discarding: %s", thumb_path.name)
        with contextlib.suppress(OSError):
            thumb_path.unlink()
        return None

    except subprocess.TimeoutExpired:
        logger.warning(
            "Thumbnail generation timed out (300 s) for: %s",
            source_path.name,
        )
        return None
    except subprocess.CalledProcessError:
        logger.warning(
            "ffmpeg failed to generate thumbnail for: %s",
            source_path.name,
        )
        return None
    except Exception:
        logger.warning(
            "Failed to generate video thumbnail: %s",
            source_path.name,
            exc_info=True,
        )
        return None
