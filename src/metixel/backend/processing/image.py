# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Image processor — EXIF parsing, resizing, downsampling, auto-rotation.

Processes high-resolution source images into screen-optimized cached versions.
Critical for memory-constrained Phase 1 hardware (Pi Zero 2 W: 512MB).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from pathlib import Path
from typing import Any

from PIL import Image

from metixel.backend.processing.utils import ensure_heif_support, run_in_session
from metixel.shared.media import content_hash
from metixel.shared.models import MediaItem, MediaType

# Register the optional HEIF decoder so HEIC originals (often mislabelled
# .jpg via Immich sync) can be processed by the image worker subprocess.
ensure_heif_support()

logger = logging.getLogger(__name__)

# ── CPU limit detection (cached at import time) ──────────────────────────

_CPULIMIT_PATH: str | None = None


def _detect_cpulimit() -> str | None:
    """Locate the ``cpulimit`` binary.  Returns the path or None."""
    global _CPULIMIT_PATH
    if _CPULIMIT_PATH is None:
        import shutil

        _CPULIMIT_PATH = shutil.which("cpulimit")
        if _CPULIMIT_PATH:
            logger.debug("cpulimit found at %s — workers will be CPU-capped", _CPULIMIT_PATH)
        else:
            logger.debug("cpulimit not installed — workers use nice-only (no CPU cap)")
    return _CPULIMIT_PATH


def _wrap_worker_cmd(worker_cmd: list[str]) -> list[str]:
    """Wrap the worker command with cpulimit and/or nice.

    Priority order:
    1. ``cpulimit -l 50`` (hard 50 % CPU cap) if installed
    2. ``nice -n 19`` (lowest scheduling priority) always

    On a Pi 3 with 4 cores, ``cpulimit -l 50`` means the worker uses
    at most half of one core — the other 3.5 cores stay free for the
    frontend renderer and Flask web server.

    ``nice``/``cpulimit`` are Unix-only.  On Windows (desktop dev via
    TkBackend) neither exists, so the worker command is returned
    unchanged.
    """
    if os.name != "posix":
        return worker_cmd
    cpulimit = _detect_cpulimit()
    if cpulimit:
        # cpulimit -l 50 -f -- nice -n 19 python3 ...
        # -f = foreground (wait for child to exit) — required on v3.1
        return [
            cpulimit,
            "-l",
            "50",
            "-f",
            "--",
            "nice",
            "-n",
            "19",
        ] + worker_cmd
    # cpulimit not available — nice only (scheduling hint, no hard cap)
    return ["nice", "-n", "19"] + worker_cmd


def _parse_worker_output(stdout: str) -> dict | None:
    """Return the worker's JSON result from *stdout*, or ``None``.

    cpulimit prints "Process NNNN detected" before the worker's output and
    "Exiting..." after it, so the JSON is neither necessarily the first nor
    the last line.  Take the first line that parses as a JSON object instead
    of guessing a position: taking the first line failed whenever cpulimit
    spoke first, and taking the last failed whenever it spoke last.
    """
    for line in stdout.splitlines():
        if not line.strip().startswith("{"):
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    return None


# ── ImageProcessor ───────────────────────────────────────────────────────


class ImageProcessor:
    """Processes images for display: resize, rotate, cache.

    Memory-conscious design:
    - Processes one image at a time
    - Releases PIL Image objects immediately after use
    - Saves EXIF data separately to avoid keeping it in memory
    - Target cache format: JPEG quality 85 (good balance of size/quality)

    Threshold gating:
    - Use :meth:`needs_optimisation` to check whether an image exceeds
      the optimisation threshold BEFORE calling :meth:`process`.
    - Images at or below the threshold don't need processing and can go
      directly to the slideshow playlist.
    """

    JPEG_QUALITY = 85
    THUMBNAIL_SIZE = 320

    def __init__(
        self, cache_dir: Path, screen_width: int = 1920, screen_height: int = 1080
    ) -> None:
        self._cache_dir = cache_dir
        self._image_cache = cache_dir / "images"
        self._thumb_cache = cache_dir / "thumbnails"
        self._screen_w = screen_width
        self._screen_h = screen_height
        self._image_cache.mkdir(parents=True, exist_ok=True)
        self._thumb_cache.mkdir(parents=True, exist_ok=True)

    def update_screen_size(self, screen_width: int, screen_height: int) -> None:
        """Update the resize target after runtime screen-size changes.

        The effective (post-rotation) screen size is only known once the
        frontend has written ``display_info.json`` during boot, which can
        arrive *after* this processor is constructed.  Call this when the
        resolved size changes so ``process()`` targets the correct dims.
        """
        if screen_width <= 0 or screen_height <= 0:
            return
        if (screen_width, screen_height) == (self._screen_w, self._screen_h):
            return
        logger.info(
            "ImageProcessor screen target updated %dx%d → %dx%d",
            self._screen_w,
            self._screen_h,
            screen_width,
            screen_height,
        )
        self._screen_w = screen_width
        self._screen_h = screen_height

    @staticmethod
    def needs_optimisation(
        width: int,
        height: int,
        max_width: int = 0,
        max_height: int = 0,
    ) -> bool:
        """Check whether an image exceeds the optimisation threshold.

        Args:
            width: Image pixel width.
            height: Image pixel height.
            max_width: Threshold width (0 = use display width).
            max_height: Threshold height (0 = use display height).

        Returns:
            True if the image should be resized, False if it's already
            within limits.
        """
        if width <= 0 or height <= 0:
            return True  # Unknown dimensions — optimise to be safe
        if max_width > 0 and width > max_width:
            return True
        return bool(max_height > 0 and height > max_height)

    def process(self, source_path: Path, source: str = "local") -> MediaItem | None:
        """Process a single image file.

        Heavy PIL operations (load, transpose, resize, save) are delegated
        to a subprocess via :mod:`metixel.backend.processing.worker` so that:

        * Memory is reclaimed by the OS when the subprocess exits
        * ``nice -n 19`` gives the subprocess lowest CPU priority
        * A crash/OOM in PIL kills only the worker, not the backend daemon

        Returns a MediaItem with paths to the cached version, or None on failure.
        Corrupt/unreadable images are automatically deleted.
        """
        import subprocess
        import sys

        try:
            # Compute content hash for cache key (in-process — fast)
            file_hash = self._hash_file(source_path)

            # Resolve cache paths
            cached_path = self._image_cache / f"{file_hash}.jpg"
            thumb_path = self._thumb_cache / f"{file_hash}.jpg"

            # ── Cache hit ────────────────────────────────────────────
            if cached_path.exists():
                if cached_path.stat().st_size < 1024 or not self._validate_cached_image(
                    cached_path
                ):
                    logger.warning(
                        "Cached image is corrupt — will re-process: %s",
                        cached_path.name,
                    )
                    with contextlib.suppress(OSError):
                        cached_path.unlink()
                else:
                    logger.debug("Image already cached: %s", file_hash)
                    if not thumb_path.exists():
                        self._regenerate_thumbnail(cached_path, thumb_path)
                    exif = self._read_exif(source_path)
                    w, h = self._get_cached_dimensions(cached_path)
                    return MediaItem(
                        id=file_hash,
                        original_path=source_path,
                        cached_path=cached_path,
                        media_type=MediaType.IMAGE,
                        width=w,
                        height=h,
                        thumbnail_path=thumb_path,
                        exif_data=exif,
                        source=source,
                    )

            # ── Cache miss — delegate to subprocess ──────────────────
            logger.debug("Spawning worker for: %s", source_path.name)
            screen = f"{self._screen_w}x{self._screen_h}"
            worker_cmd = [
                sys.executable,
                "-m",
                "metixel.backend.processing.worker",
                "--source",
                str(source_path),
                "--cache",
                str(cached_path),
                "--thumb",
                str(thumb_path),
                "--screen",
                screen,
            ]
            # Wrap with cpulimit (hard CPU cap) if installed, otherwise
            # fall back to nice-only (priority hint, no hard cap).
            cmd = _wrap_worker_cmd(worker_cmd)
            # Own session + process-group kill on timeout: with the cpulimit
            # wrapper, subprocess.run() would only kill cpulimit and orphan a
            # (possibly SIGSTOPped) worker.
            result = run_in_session(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=120,
            )

            # Parse JSON output from the worker (see _parse_worker_output
            # for why the JSON line cannot be assumed first or last).
            data = _parse_worker_output(result.stdout)
            if data is None:
                # No JSON at all and a clean exit means the *wrapper* died,
                # not the worker: a backend restart (systemd stops the whole
                # cgroup) kills cpulimit mid-flight, leaving only its
                # "Process detected / Exiting..." chatter.  A genuine worker
                # failure exits 1/2 or prints an error JSON, so this case is
                # a transient restart race — the file is re-queued on the
                # next scan — not a defect worth an ERROR.
                if result.returncode == 0 and not any(
                    line.strip().startswith("{") for line in result.stdout.splitlines()
                ):
                    logger.warning(
                        "Worker produced no output for %s (rc=0 — likely killed "
                        "by a restart); will retry on next scan",
                        source_path.name,
                    )
                else:
                    logger.error(
                        "Worker returned invalid JSON for %s (rc=%d, stderr=%r, stdout=%r)",
                        source_path.name,
                        result.returncode,
                        result.stderr[:200] if result.stderr else "",
                        result.stdout[:200] if result.stdout else "",
                    )
                return None

            status = data.get("status", "error")

            # ── Corrupt image — delete source ────────────────────────
            if status == "corrupt":
                logger.warning(
                    "Corrupt/unreadable image — deleting: %s",
                    source_path.name,
                )
                self._safe_delete(source_path)
                return None

            # ── Transient error ──────────────────────────────────────
            if status == "error":
                logger.warning(
                    "Worker failed for %s: %s (rc=%d)",
                    source_path.name,
                    data.get("message", "unknown"),
                    result.returncode,
                )
                return None

            # ── Success ──────────────────────────────────────────────
            logger.info("Image processed: %s → %s", source_path.name, file_hash)
            return MediaItem(
                id=file_hash,
                original_path=source_path,
                cached_path=cached_path,
                media_type=MediaType.IMAGE,
                width=data.get("width", 0),
                height=data.get("height", 0),
                thumbnail_path=thumb_path,
                exif_data=data.get("exif", {}),
                source=source,
            )

        except subprocess.TimeoutExpired:
            logger.error("Worker timed out after 120s: %s", source_path.name)
            return None
        except FileNotFoundError:
            # Nothing was there to process.  A queued file can be deleted before its
            # turn comes — by a strict album sync, the Media page, or the Samba share —
            # and the queue only learns about it when it looks.  That is a vanished
            # file, not a broken one, and a traceback here is what makes a healthy frame
            # look faulty in the log.
            logger.info("Image was removed before it could be processed: %s", source_path)
            return None
        except Exception:
            logger.exception("Failed to process image: %s", source_path)
            return None

    # -- Helpers -------------------------------------------------------------

    def _regenerate_thumbnail(self, cached_path: Path, thumb_path: Path) -> None:
        """Generate a thumbnail from an already-cached image.

        Called when the cached image exists but the thumbnail was deleted
        (e.g. after a cache clear).
        """
        try:
            with Image.open(cached_path) as img:
                thumb = img.copy()
                thumb.thumbnail(
                    (self.THUMBNAIL_SIZE, self.THUMBNAIL_SIZE), Image.Resampling.LANCZOS
                )
                thumb.save(thumb_path, "JPEG", quality=70)
            logger.debug("Thumbnail regenerated: %s", thumb_path.name)
        except Exception:
            logger.warning(
                "Failed to regenerate thumbnail for %s",
                cached_path.name,
                exc_info=True,
            )

    @staticmethod
    def _validate_cached_image(path: Path) -> bool:
        """Check that a cached JPEG is readable (not corrupt/truncated).

        Uses PIL's ``.verify()`` which checks the file structure without
        fully decoding pixel data — fast enough for a startup check.
        """
        try:
            from PIL import Image as PILImage

            with PILImage.open(path) as img:
                img.verify()
            return True
        except Exception:
            return False

    @staticmethod
    def _get_cached_dimensions(path: Path) -> tuple[int, int]:
        """Read image dimensions without decoding pixel data."""
        try:
            from PIL import Image as PILImage

            with PILImage.open(path) as img:
                return img.size
        except Exception:
            return (0, 0)

    @staticmethod
    def _read_exif(path: Path) -> dict[str, Any]:
        """Read EXIF from a file without loading the full image."""
        try:
            with Image.open(path) as img:
                exif = img.getexif()
                if exif:
                    from PIL.ExifTags import TAGS

                    return {
                        TAGS.get(k, str(k)): str(v)
                        for k, v in exif.items()
                        if not isinstance(v, bytes)
                    }
        except Exception:
            pass
        return {}

    @staticmethod
    def _hash_file(path: Path) -> str:
        """Compute SHA-256 hash of a file (first 1MB for speed)."""
        return content_hash(path)

    @staticmethod
    def _safe_delete(path: Path) -> None:
        """Delete a file, logging any errors instead of raising.

        Used to clean up corrupt images so they don't block future scans.
        """
        try:
            if path.exists():
                path.unlink()
                logger.info("Deleted corrupt file: %s", path.name)
        except OSError as e:
            logger.warning("Could not delete corrupt file %s: %s", path.name, e)
