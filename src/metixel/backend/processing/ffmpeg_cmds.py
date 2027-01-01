# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Pure ffmpeg/ffprobe command builders — no subprocess execution here.

Extracted from ``VideoProcessor`` (Phase 2 decomposition).  The transcode,
thumbnail, frame-extraction and probe command lists are assembled here so
they can be unit-tested and reviewed without running ffmpeg.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from metixel.backend.processing.utils import nice_cmd
from metixel.shared.system_stats import read_meminfo

logger = logging.getLogger(__name__)

#: Prepended to every frame-extraction filter chain, so FFmpeg can convert the
#: source at all.
#:
#: A source's colour tags decide whether libswscale will touch it.  HDR10 masters
#: are commonly tagged BT.2020 **constant luminance** — ``color_space=bt2020c``
#: with ``color_transfer=bt2020-10`` — and libswscale has no constant-luminance
#: conversion, so the auto-inserted scaler cannot be configured at all and ffmpeg
#: aborts with exit status 218:
#:
#:     Impossible to convert between the formats supported by the filter
#:     'graph -1 input from stream 0:0' and the filter 'auto_scale_0'
#:     Task finished with error code: -38 (Function not implemented)
#:
#: Measured on the frame with ``[LG] Eclipse {4K SDR & AAC 2.0}.mkv``, which is
#: HDR10 despite its filename.  Every frame extraction failed, so the video was
#: never scanned: no thumbnail, no first or last frame, and an unscreenable item
#: in the playlist.  Re-tagging the frames before the scaler runs puts swscale
#: back on its ordinary path.
#:
#: It MUST come first in the chain.  ``format=`` does not fix this — a frame that
#: only restates the pixel *format* still carries the unusable colour tags, and
#: ``format=yuv420p10le`` was measured to fail exactly as the unprefixed chain
#: did, as were ``-hwaccel none``, ``hwdownload``, ``-pix_fmt``, ``-c:v hevc``
#: and remuxing to MP4.
#:
#: This is re-tagging, not tone mapping: the 10-bit values are preserved and read
#: as bt709, so an HDR master renders flat rather than clipped.  That is a
#: deliberate trade — the panel is SDR and the frontend composites 8-bit, so the
#: HDR tags are ignored downstream either way.  Tone mapping would be a separate
#: improvement and would belong here.
#:
#: Inert on SDR sources, which already carry these tags.  Verified against the
#: bt709 4K PhotoJoseph clips, which extract exactly as before.
COLOUR_NORMALISE = "setparams=colorspace=bt709:color_trc=bt709:color_primaries=bt709,"


#: Version of the poster frame filter.  Bumped whenever :func:`_scale_filter`
#: changes in a way that re-extracting is worth the cost; frames cached under
#: an older version are re-extracted even when their dimensions still match
#: (see :mod:`metixel.backend.processing.frames`).
POSTER_FILTER_VERSION = 2


def _scale_filter(screen_w: int, screen_h: int) -> str:
    """Aspect-preserving scale + even-dimension rounding (screen-sized).

    Prefixed with :data:`COLOUR_NORMALISE`, which is load-bearing rather than
    cosmetic — see that constant.  The order matters: the re-tag must lead.

    The first ``scale`` converts coded pixels to display pixels
    (``iw*sar``, rounded down to even, then ``setsar=1``) before the fit
    scale runs.  Without it, a stream whose sample aspect ratio is not
    1:1 — e.g. 720×576 coded with SAR 64:45, displayed 16:9 — is scaled
    by its *coded* dimensions, so the poster carries the coded aspect
    (1.25) while the video itself plays at the display aspect (1.78).
    The fit scale then preserves the *display* aspect, which is the
    aspect the frontend lays the poster out at (the probe reports
    display dimensions — see :func:`metixel.backend.processing.probe.probe_video`).

    The final ``scale`` rounds up to even dimensions by *resampling*,
    never by ``pad``: ``pad`` fills the odd pixel with black, which baked
    a 2px black line into every portrait poster's right edge (fit width
    675 → padded to 676) — invisible while the video played, glaring
    once the last frame was presented as a still.
    """
    return (
        COLOUR_NORMALISE
        + "scale=trunc(iw*sar/2)*2:trunc(ih/2)*2,setsar=1,"
        + f"scale='min({screen_w},iw)':'min({screen_h},ih)'"
        f":force_original_aspect_ratio=decrease,"
        f"scale='ceil(iw/2)*2':'ceil(ih/2)*2'"
    )


def poster_size(
    source_w: int,
    source_h: int,
    sar: tuple[int, int] | None,
    screen_w: int,
    screen_h: int,
) -> tuple[int, int] | None:
    """The frame dimensions :func:`_scale_filter` produces for a source.

    Mirrors the filter exactly: coded pixels are first converted to
    display pixels by the sample aspect ratio (rounded *down* to even,
    as ``trunc(iw*sar/2)*2`` does), then fitted inside the
    ``min(screen, display)`` box preserving aspect, then rounded *up*
    to even.  Used to tell a cached first/last frame that was extracted
    for a different panel size (or before the SAR conversion existed)
    from one that is current, so a stale poster is re-extracted instead
    of being served at the wrong size forever.

    Returns ``None`` for unusable source dimensions, where no expected
    size can be stated.
    """
    if source_w <= 0 or source_h <= 0 or screen_w <= 0 or screen_h <= 0:
        return None
    if sar is not None and sar[0] > 0 and sar[1] > 0:
        display_w = int(source_w * sar[0] / sar[1]) // 2 * 2
    else:
        display_w = source_w // 2 * 2
    display_h = source_h // 2 * 2
    if display_w <= 0 or display_h <= 0:
        return None
    box_w = min(screen_w, display_w)
    box_h = min(screen_h, display_h)
    scale = min(box_w / display_w, box_h / display_h)
    width = int(display_w * scale)
    height = int(display_h * scale)
    return ((width + 1) // 2 * 2, (height + 1) // 2 * 2)


def probe_cmd(path: Path) -> list[str]:
    """ffprobe JSON command for a video file.

    ``-v error`` and not ``-v quiet``: JSON stays on stdout either way, but a failure has to
    leave its reason on stderr.  With ``quiet``, the only trace left in the log was an empty
    JSON decode error, which told the reader nothing about *why* the file could not be read.
    """
    return [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]


def validate_cmd(path: Path) -> list[str]:
    """Quick ffprobe command checking a file has a readable video stream."""
    return [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "stream=codec_type",
        "-of",
        "csv=p=0",
        str(path),
    ]


def thumbnail_cmd(source: Path, dest: Path, screen_w: int, screen_h: int) -> list[str]:
    """Extract a thumbnail frame at 2 seconds (fast keyframe seek)."""
    return [
        "ffmpeg",
        "-y",
        "-noaccurate_seek",
        "-ss",
        "2",
        "-i",
        str(source),
        "-vf",
        _scale_filter(screen_w, screen_h),
        "-vframes",
        "1",
        "-q:v",
        "2",
        str(dest),
    ]


def first_frame_cmd(source: Path, dest: Path, screen_w: int, screen_h: int) -> list[str]:
    """Extract the first frame (t=0, keyframe seek)."""
    return [
        "ffmpeg",
        "-y",
        "-noaccurate_seek",
        "-ss",
        "0",
        "-i",
        str(source),
        "-vf",
        _scale_filter(screen_w, screen_h),
        "-vframes",
        "1",
        "-q:v",
        "2",
        "-f",
        "image2",
        str(dest),
    ]


def last_frame_cmd(source: Path, dest: Path, screen_w: int, screen_h: int) -> list[str]:
    """Extract the final frame (``-sseof -1`` + ``-update 1``)."""
    return [
        "ffmpeg",
        "-y",
        "-sseof",
        "-1",
        "-i",
        str(source),
        "-vf",
        _scale_filter(screen_w, screen_h),
        "-q:v",
        "2",
        "-f",
        "image2",
        "-update",
        "1",
        str(dest),
    ]


def transcode_cmd(
    source: Path,
    dest: Path,
    encoder: str,
    profile: dict[str, Any],
    info: dict | None,
    *,
    transcode_quality: int,
    thread_limit: int | None,
    keep_audio: bool,
    fallback_max_w: int,
    fallback_max_h: int,
) -> list[str]:
    """Build the ffmpeg transcode command for a single encoder (no execution).

    ``fallback_max_w`` / ``fallback_max_h`` are used when the profile omits
    the resolution keys (mirrors the original ``VideoProcessor._transcode``).
    """
    max_w = profile.get("max_width", fallback_max_w)
    max_h = profile.get("max_height", fallback_max_h)
    max_fps = profile.get("max_fps", 0)
    h264_level = str(profile.get("h264_level", ""))
    h264_profile = profile.get("h264_profile", "high")
    color_depth = profile.get("color_depth", 8)
    hdr_support = profile.get("hdr_support", False)

    scale_filter = (
        f"scale='min({max_w},iw)':'min({max_h},ih)'"
        f":force_original_aspect_ratio=decrease"
        f",pad='ceil(iw/2)*2:ceil(ih/2)*2:(ow-iw)/2:(oh-ih)/2'"
    )
    # Color depth: use source depth, capped to profile limit.
    # Never upscale 8-bit → 10-bit — just wastes bitrate.
    src_depth = (info or {}).get("color_depth", 8) or 8
    out_depth = min(src_depth, color_depth)
    if out_depth >= 10:
        scale_filter += ",format=yuv420p10le"
    else:
        scale_filter += ",format=yuv420p"

    cmd = ["ffmpeg", "-y", "-i", str(source), "-c:v", encoder, "-vf", scale_filter]

    if encoder in ("libx264", "libx265"):
        crf = max(0, min(51, transcode_quality))
        preset = "fast"
        if encoder == "libx265":
            preset = _libx265_preset()
        # Use profile CRF if set, otherwise fall back to the global
        # transcode_quality config value.
        effective_crf = profile.get("crf", crf)
        cmd += ["-preset", preset, "-crf", str(effective_crf)]

        if thread_limit is not None and thread_limit > 0:
            param_key = "-x264-params" if encoder == "libx264" else "-x265-params"
            cmd += [param_key, f"threads={thread_limit}"]
    else:
        q = transcode_quality
        bitrate = "2M" if q <= 24 else "1M"
        cmd += ["-b:v", bitrate]

    # Profile constraints for smooth Pi playback
    if encoder == "libx264" and h264_level:
        cmd += ["-level", h264_level]
    if encoder == "libx264" and h264_profile:
        cmd += ["-profile:v", h264_profile]
    if encoder in ("libx264", "libx265"):
        cmd += ["-refs", "2", "-g", "30"]

    # Framerate: always set explicitly to prevent ffmpeg from silently
    # changing the output FPS (observed: 23.98→29.97).  Cap to profile
    # max, but never upscale.
    src_fps = (info or {}).get("fps", 0) or 0
    if src_fps > 0:
        target_fps = min(src_fps, max_fps) if max_fps else src_fps
        cmd += ["-r", str(target_fps)]

    # Audio: keep or strip
    if not keep_audio:
        cmd += ["-an"]

    # HDR → SDR downgrade
    if not hdr_support:
        cmd += [
            "-colorspace",
            "bt709",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
        ]

    # Max bitrate constraint — never exceed source quality.
    max_br = profile.get("max_bitrate", 0)
    src_br = (info or {}).get("bitrate", 0) or 0
    if max_br and max_br > 0:
        effective_max = min(src_br, max_br) if src_br else max_br
        cmd += ["-maxrate", f"{effective_max}M", "-bufsize", f"{effective_max * 2}M"]

    cmd += [
        "-movflags",
        "+faststart",
        str(dest),
    ]
    return cmd


def _libx265_preset() -> str:
    """Pick a lighter libx265 preset on memory-constrained devices (≤3 GB).

    libx265 uses 2–3× more RAM than libx264 at the same preset, so use
    ``ultrafast`` on devices with ≤3 GB total RAM (Pi 3 / 2 GB and 4 GB-class
    boards report just under 4 GB) to avoid OOM; ``superfast`` otherwise.
    """
    total_ram = read_meminfo().get("MemTotal", 0) * 1024
    return "ultrafast" if total_ram > 0 and total_ram <= 3 * 1024 * 1024 * 1024 else "superfast"


def wrap_with_throttle(
    cmd: list[str],
    cpu_throttle_enabled: bool,
    cpu_throttle_pct: int,
) -> list[str]:
    """Wrap an ffmpeg command with CPU throttling.

    Layered strategy:
    1. ``nice -n 19`` — lowest scheduling priority (ALWAYS applied when
       available, regardless of throttle settings).  The kernel gives the
       frontend render loop priority, so the slideshow never stutters —
       even at 100% CPU with throttling disabled.
    2. ``cpulimit -l N%`` — hard percentage cap (only when
       ``cpu_throttle_enabled`` is true).
    """
    # Strategy 1: nice — ALWAYS apply via the shared utility.
    cmd = nice_cmd(cmd)

    if not cpu_throttle_enabled:
        return cmd

    # Strategy 2: cpulimit — hard CPU ceiling (only when enabled).
    if shutil.which("cpulimit"):
        limit = max(5, min(1000, cpu_throttle_pct))
        logger.debug("Throttling transcode to %d%% CPU via cpulimit", limit)
        return [
            "cpulimit",
            "-l",
            str(limit),
            "-f",  # foreground: wait for child to exit (CRITICAL!)
            "--",
        ] + cmd

    logger.debug("cpulimit not installed — using nice + -threads only")
    return cmd


def compute_thread_limit(cpu_throttle_enabled: bool, cpu_throttle_pct: int) -> int | None:
    """Compute ffmpeg thread limit from the throttle percentage.

    Maps the user-facing percentage (0-1000, representing percentage of a
    single core) to a concrete thread count.  Returns ``None`` if no limit
    should be applied (throttle disabled or > 4 cores).

    Mapping:
    -   1–100  → 1 thread  (up to 1 core)
    - 101–200  → 2 threads (up to 2 cores)
    - 201–300  → 3 threads (up to 3 cores)
    - 301–400  → 4 threads (up to 4 cores)
    - 401+     → None (auto, use all cores)
    """
    if not cpu_throttle_enabled:
        return None

    pct = max(1, min(1000, cpu_throttle_pct))
    cores = os.cpu_count() or 4

    if pct >= 401:
        return None  # Let ffmpeg auto-detect (4+ cores worth)

    # Each 100 = 1 core worth of CPU
    threads = (pct + 99) // 100  # ceil division
    return min(threads, cores)


def select_encoders(force_software_encoder: bool, timeout: int) -> list[str]:
    """Return the H.264 encoder(s) to try, in priority order.

    When ``force_software_encoder`` is True (the default), only libx264 is
    used — it produces far better quality at the same bitrate than Pi
    hardware encoders.

    When False, hardware encoders are tried first with libx264 as a
    fallback.
    """
    if force_software_encoder:
        logger.debug("Software encoder forced — using libx264 only")
        return ["libx264"]

    # Detect available hardware encoders
    encoders: list[str] = []
    try:
        result = subprocess.run(
            ["ffmpeg", "-encoders"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if "h264_v4l2m2m" in result.stdout:
            encoders.append("h264_v4l2m2m")
        if "h264_mmal" in result.stdout:
            encoders.append("h264_mmal")
        if "h264_vaapi" in result.stdout:
            encoders.append("h264_vaapi")
    except Exception:
        pass
    # Software fallback always available
    encoders.append("libx264")
    logger.debug("Available video encoders: %s", encoders)
    return encoders
