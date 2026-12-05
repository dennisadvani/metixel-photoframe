# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Prepare one image for the slideshow right now, outside the scan pipeline.

A file edited from the web UI (rotated) must not wait for the next folder
scan, nor behind a video transcode.  :func:`prepare_image` does for a single
image what the folder watcher and optimisation queue would do, and returns the
playlist item.

Unlike ``ImageProcessor.process`` it NEVER deletes the source file: a photo
must not vanish because the user pressed Rotate.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from metixel.backend.processing.thumbnail import generate_image_thumbnail
from metixel.backend.processing.utils import ensure_heif_support, nice_cmd, run_in_session
from metixel.shared.display import effective_screen_size
from metixel.shared.media import content_hash, displayed_size
from metixel.shared.models import MediaItem, MediaType
from metixel.shared.paths import resolve_install_path

logger = logging.getLogger(__name__)

_WORKER_TIMEOUT_S = 60


def image_play_path(config: Any, item: MediaItem) -> Path:
    """Where the slideshow plays an image from: the original or its cached copy.

    The single source of truth for this decision (the folder watcher uses it
    too).  HEIC is always converted — the frontend cannot display it.
    """
    screen_w, screen_h = effective_screen_size(config.display)
    cfg = config.image
    max_w = cfg.get("optimise_max_width", 0) or screen_w
    max_h = cfg.get("optimise_max_height", 0) or screen_h
    is_heif = (item.exif_data.get("format") or "").upper() in ("HEIF", "HEIC")
    if cfg.get("optimisation_enabled", True) and (
        is_heif or item.width > max_w or item.height > max_h
    ):
        cache_dir = resolve_install_path(config.system.get("cache_dir", "cache/"))
        return cache_dir / "images" / f"{item.id}.jpg"
    return item.original_path


def prepare_image(config: Any, path: Path, source: str = "local") -> MediaItem | None:
    """Return a ready-to-play item for ``path``, or ``None`` on any failure."""
    try:
        from PIL import Image

        ensure_heif_support()
        with Image.open(path) as img:
            width, height = displayed_size(img)
            fmt = img.format or ""
        item = MediaItem(
            id=content_hash(path),
            original_path=path,
            cached_path=path,
            media_type=MediaType.IMAGE,
            width=width,
            height=height,
            exif_data={"format": fmt},
            source=source,
        )
        item.cached_path = image_play_path(config, item)
        if item.cached_path != path and not _render_cached(config, item):
            return None
        cache_dir = resolve_install_path(config.system.get("cache_dir", "cache/"))
        item.thumbnail_path = generate_image_thumbnail(path, cache_dir)
        return item
    except Exception:
        logger.warning("Could not prepare %s for the slideshow", path, exc_info=True)
        return None


def _render_cached(config: Any, item: MediaItem) -> bool:
    """Render the screen-sized copy in a worker subprocess, atomically.

    Written under a private name and renamed, so neither the frontend nor the
    optimisation queue can ever see a half-written file.
    """
    cached = item.cached_path
    cached.parent.mkdir(parents=True, exist_ok=True)
    tag = uuid.uuid4().hex[:8]
    tmp_img = cached.with_name(f".{cached.name}.{tag}.tmp")
    tmp_thumb = cached.with_name(f".{cached.name}.{tag}.thumb.tmp")
    screen_w, screen_h = effective_screen_size(config.display)
    cmd = [
        sys.executable,
        "-m",
        "metixel.backend.processing.worker",
        "--source",
        str(item.original_path),
        "--cache",
        str(tmp_img),
        "--thumb",
        str(tmp_thumb),
        "--screen",
        f"{screen_w}x{screen_h}",
    ]
    try:
        # nice, but not cpulimit: someone is waiting for this one image.
        result = run_in_session(
            nice_cmd(cmd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=_WORKER_TIMEOUT_S,
        )
        lines = result.stdout.strip().splitlines()
        data = json.loads(lines[0]) if lines else {}
        # The id check catches a file changed underneath us mid-render.
        if data.get("status") != "ok" or data.get("id") != item.id:
            logger.warning(
                "Could not render %s: %s %s", item.original_path, data, result.stderr[:200]
            )
            return False
        os.replace(tmp_img, cached)
        item.width, item.height = int(data["width"]), int(data["height"])
        return True
    finally:
        for tmp in (tmp_img, tmp_thumb):
            with contextlib.suppress(OSError):
                tmp.unlink()
