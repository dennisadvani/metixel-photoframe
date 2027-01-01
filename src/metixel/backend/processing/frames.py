# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Thumbnail and first/last frame extraction execution for video files.

Extracted from ``VideoProcessor`` (Phase 2 decomposition).  Command lists are
built by ``ffmpeg_cmds``; this module runs them and manages the cache files.
"""

from __future__ import annotations

import contextlib
import logging
import subprocess
from collections.abc import Callable
from pathlib import Path

from metixel.backend.processing.ffmpeg_cmds import first_frame_cmd, last_frame_cmd, thumbnail_cmd
from metixel.backend.processing.utils import nice_cmd

logger = logging.getLogger(__name__)


def _is_stale(path: Path, expected: tuple[int, int] | None) -> bool:
    """Whether *path*'s frame was extracted for a different size than *expected*.

    A frame cached before the frontend reported the real panel size is
    capped at the 1920×1080 fallback box, and ``skip-if-exists`` then
    serves it forever — undersized for a 1200p panel.  A readable header
    whose dimensions differ by more than the one-pixel rounding the
    ffmpeg filter can produce means the frame was built for another
    box; unreadable or missing files keep the previous behaviour
    (skip, or extract when absent), so a corrupt cache entry is not
    turned into a failed extraction by the check.
    """
    if expected is None or not path.exists() or path.stat().st_size == 0:
        return False
    try:
        from PIL import Image

        with Image.open(path) as img:
            actual = img.size
    except Exception:  # noqa: BLE001 - unreadable header: leave the file alone
        return False
    return abs(actual[0] - expected[0]) > 2 or abs(actual[1] - expected[1]) > 2


def extract_thumbnail(
    source: Path,
    dest: Path,
    screen_w: int,
    screen_h: int,
    timeout: int,
    *,
    expected: tuple[int, int] | None = None,
) -> None:
    """Extract a thumbnail frame at 2 seconds into the video.

    Uses fast (keyframe) seeking with ``-ss`` before ``-i`` plus
    ``-noaccurate_seek`` to avoid decoding from the start.  Frame is
    downscaled to the display resolution to match image optimisation
    limits and avoid wasting GPU memory.

    A fresh cached thumbnail is left alone; one extracted for a
    different panel size (see :func:`_is_stale`) is re-extracted.
    """
    if dest.exists() and dest.stat().st_size > 0 and not _is_stale(dest, expected):
        return
    cmd = nice_cmd(thumbnail_cmd(source, dest, screen_w, screen_h))
    # Single-frame extraction — use nice only (no cpulimit).
    # Thumbnails are quick one-shot operations; cpulimit is for
    # long-running transcodes.
    subprocess.run(
        cmd,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
    )


def extract_video_frames(
    source: Path,
    file_hash: str,
    frame_dir: Path,
    screen_w: int,
    screen_h: int,
    timeout_fn: Callable[[str, int], int],
    *,
    expected: tuple[int, int] | None = None,
) -> tuple[Path | None, Path | None]:
    """Extract first (t=0) and last (``-sseof``) frame JPEGs.

    Returns ``(first_frame_path, last_frame_path)``.  Either may be
    ``None`` if extraction fails for that frame.

    Called during Phase 2 (OPTIMISE) so the frontend never needs to run
    ffmpeg — it just loads the pre-generated cache files.

    A cached frame whose dimensions do not match *expected* (the size
    :func:`ffmpeg_cmds.poster_size` predicts for this source at the
    current panel size) was extracted for a different panel or before
    the SAR conversion, and is re-extracted rather than served at the
    wrong size.  With no *expected*, the previous skip-if-exists
    behaviour applies.
    """
    first_path: Path | None = frame_dir / f"{file_hash}.1.frame.jpg"
    last_path: Path | None = frame_dir / f"{file_hash}.2.frame.jpg"

    # ── First frame (t=0, keyframe seek) ──────────────────────────────
    if first_path is not None and (
        not first_path.exists() or first_path.stat().st_size == 0 or _is_stale(first_path, expected)
    ):
        cmd = nice_cmd(first_frame_cmd(source, first_path, screen_w, screen_h))
        try:
            subprocess.run(
                cmd,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout_fn("frame_extract_first", 180),
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            logger.warning("Failed to extract first frame: %s", source.name)
            with contextlib.suppress(OSError):
                first_path.unlink()
            first_path = None

    # ── Last frame (sseof -1, decode final second) ────────────────────
    # Decode ALL frames from 1s before EOF to the actual end and keep only
    # the last one.  ``-update 1`` tells ffmpeg to overwrite the output
    # file with each frame, so the file on disk is always the *latest*
    # decoded frame — i.e. the true final frame regardless of keyframe
    # placement.  Using ``-vframes 1`` would grab the *first* frame after
    # the seek position, which is typically a keyframe several seconds
    # before the real end — causing a visible jitter when VLC exits and
    # the last frame appears underneath.
    if last_path is not None and (
        not last_path.exists() or last_path.stat().st_size == 0 or _is_stale(last_path, expected)
    ):
        cmd = nice_cmd(last_frame_cmd(source, last_path, screen_w, screen_h))
        try:
            subprocess.run(
                cmd,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout_fn("frame_extract_last", 120),
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            logger.warning("Failed to extract last frame: %s", source.name)
            with contextlib.suppress(OSError):
                last_path.unlink()
            last_path = None

    return first_path, last_path


def cleanup_cached_video(cached_path: Path, file_hash: str) -> None:
    """Delete a corrupt / profile-mismatched cached video (the ``.mp4`` only).

    The thumbnail and the ``<hash>.1.frame.jpg`` / ``<hash>.2.frame.jpg``
    first/last frames are NOT deleted: like the thumbnail they are extracted
    from the SOURCE file (see :func:`extract_video_frames`), so they stay
    valid whatever happens to the transcode output.  ``scan()`` has usually
    just extracted them, and nothing re-extracts after this cleanup — deleting
    them here left the resulting ``MediaItem`` pointing at missing files.
    """
    with contextlib.suppress(OSError):
        cached_path.unlink()
        logger.debug("Removed stale cached video: %s (hash %s)", cached_path.name, file_hash)
