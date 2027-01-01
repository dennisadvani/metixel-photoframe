# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Video / system metadata probes — ffprobe wrappers plus RAM and Pi model detection.

Extracted from ``VideoProcessor`` (Phase 2 decomposition) so the probe logic
is unit-testable in isolation.  Command lists live in ``ffmpeg_cmds``.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from pathlib import Path

from metixel.backend.processing.ffmpeg_cmds import probe_cmd, validate_cmd
from metixel.backend.processing.utils import nice_cmd
from metixel.shared.platform import detect_pi_model as _detect_pi_model
from metixel.shared.system_stats import available_ram_bytes as _available_ram_bytes

logger = logging.getLogger(__name__)

#: 10-/12-bit pixel formats.  Matched on the bit-depth suffix (``yuv420p10le``,
#: ``p010``) — NOT a bare substring test, which misclassified ``yuv410p`` as
#: 10-bit and would force a needless transcode.
_PIX_FMT_10BIT = re.compile(r"10le|10be|p010")
_PIX_FMT_12BIT = re.compile(r"12le|12be|p012")


def _parse_aspect_ratio(raw: object) -> tuple[int, int] | None:
    """Parse an ffprobe aspect ratio (``"64:45"``, ``"1:1"``, ``"N/A"``).

    Returns ``(numerator, denominator)`` for a usable ratio, or ``None``
    for anything ffprobe reports as absent or unparseable.  A 1:1 ratio
    is returned as such — callers decide whether it changes anything.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or text.upper() == "N/A":
        return None
    try:
        num, den = text.split(":")
        num_i, den_i = int(num), int(den)
    except (ValueError, TypeError):
        return None
    if num_i <= 0 or den_i <= 0:
        return None
    return (num_i, den_i)


def _normalise_level(raw: object) -> float | str:
    """Normalise ffprobe's H.264 ``level`` to a comparable float.

    ffprobe reports the level as an int ``level_idc`` (``40`` → 4.0).  The
    special value ``9`` means level **1b** (below 1.1 — mapped to ``1.0``),
    and a negative value (``-99``) means unknown → ``""``.  Strings such as
    ``"5.1"`` are parsed; ``"1b"`` maps like the int.  Unparseable → ``""``.
    """
    if isinstance(raw, bool):
        return ""
    if isinstance(raw, int):
        if raw < 0:
            return ""
        if raw == 9:
            return 1.0
        if raw > 9:
            return float(raw) / 10.0
        return float(raw)
    if isinstance(raw, float):
        return raw if raw >= 0 else ""
    if isinstance(raw, str):
        text = raw.strip().lower()
        if not text:
            return ""
        if text == "1b":
            return 1.0
        try:
            value = float(text)
        except ValueError:
            return ""
        return value if value >= 0 else ""
    return ""


def available_ram_bytes() -> int | None:
    """Read available system RAM from ``/proc/meminfo`` (in bytes)."""
    return _available_ram_bytes()


def detect_pi_model() -> str | None:
    """Detect the Raspberry Pi model (transcode profile key).

    Returns the profile key (``pi2``, ``pi3``, ``pi4``, ``pi5``) or
    ``None`` if the model can't be determined.
    """
    return _detect_pi_model()


class VideoProbeError(RuntimeError):
    """ffprobe could not read the file, with the reason it gave.

    ffprobe failures used to surface as ``json.loads("")`` — a JSONDecodeError whose entire
    content was ``line 1 column 1``.  The command ran with ``-v quiet``, so ffprobe's own
    explanation was discarded before the failure ever reached the log, and a file that had
    been deleted mid-scan looked identical to a corrupt one.  This carries the reason so the
    caller can say it out loud.
    """

    def __init__(self, path: Path, reason: str, *, vanished: bool = False) -> None:
        super().__init__(f"{path}: {reason}")
        self.path = path
        self.reason = reason
        #: The file was gone by the time ffprobe ran: nothing to read, not a bad file.
        self.vanished = vanished


def _probe_failure(path: Path, result: subprocess.CompletedProcess[str]) -> VideoProbeError:
    """Build the explanation ffprobe was silenced from giving."""
    if not path.exists():
        return VideoProbeError(path, "the file is no longer on disk", vanished=True)
    stderr = (result.stderr or "").strip()
    # ffprobe writes one line per problem; the last one is the summary.
    detail = stderr.splitlines()[-1].strip() if stderr else ""
    if detail:
        return VideoProbeError(path, detail)
    return VideoProbeError(path, f"ffprobe exited {result.returncode} without explanation")


def probe_video(path: Path, timeout: int) -> dict:
    """Probe a video file for metadata using ffprobe.

    Returns a dict with keys: width, height (the *coded* dimensions),
    display_width, display_height (the dimensions as displayed, after
    the sample aspect ratio is applied), sample_aspect_ratio
    (``(num, den)`` or ``None``), duration, codec_name,
    fps, bitrate, color_depth, h264_profile, h264_level,
    color_primaries, color_trc, colorspace, pix_fmt.

    The display dimensions are what the frontend lays out and what the
    first/last-frame posters are extracted at.  ``width``/``height``
    stay coded because transcode decisions are about the stream as
    encoded.  A stream with SAR 1:1 (or no SAR reported) has
    display == coded.

    Raises :class:`VideoProbeError` when the file cannot be read, including when it has been
    deleted since it was queued.
    """
    cmd = nice_cmd(probe_cmd(path))
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        # The executable, not the media: ffprobe is missing from the host.
        raise VideoProbeError(path, "ffprobe is not installed") from None

    if result.returncode != 0:
        raise _probe_failure(path, result)

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise _probe_failure(path, result) from None
    info: dict = {
        "width": 0,
        "height": 0,
        "display_width": 0,
        "display_height": 0,
        "sample_aspect_ratio": None,
        "duration": 0.0,
        "codec_name": "",
        "fps": 0.0,
        "bitrate": 0,
        "color_depth": 8,
        "h264_profile": "",
        "h264_level": "",
        "color_primaries": "",
        "color_trc": "",
        "colorspace": "",
        "pix_fmt": "",
    }
    for stream in data.get("streams", []):
        if stream.get("codec_type") == "video":
            info["width"] = stream.get("width", 0)
            info["height"] = stream.get("height", 0)
            # Display dimensions: coded width stretched by the sample
            # aspect ratio (rounded down to even, matching the SAR
            # conversion in the frame-extraction filter).  Without this
            # a 720×576 SAR 64:45 clip reports as 1.25:1 while the
            # video itself plays at 16:9, and every poster laid out
            # from the coded dims is squashed against the video.
            sar = _parse_aspect_ratio(stream.get("sample_aspect_ratio"))
            info["sample_aspect_ratio"] = sar
            if sar is not None and info["width"] > 0:
                info["display_width"] = int(info["width"] * sar[0] / sar[1]) // 2 * 2
            else:
                info["display_width"] = info["width"] // 2 * 2
            info["display_height"] = info["height"] // 2 * 2
            info["codec_name"] = stream.get("codec_name", "")
            info["pix_fmt"] = stream.get("pix_fmt", "")
            info["h264_profile"] = stream.get("profile", "")
            # Normalise ffprobe level: integer 40 → float 4.0, 9 → 1b (1.0)
            info["h264_level"] = _normalise_level(stream.get("level", ""))
            info["color_primaries"] = stream.get("color_primaries", "")
            info["color_trc"] = stream.get("color_transfer", "")
            info["colorspace"] = stream.get("color_space", "")

            # Framerate
            fps_str = stream.get("r_frame_rate", "0/1")
            try:
                num, den = fps_str.split("/")
                info["fps"] = round(float(num) / float(den), 2)
            except (ValueError, ZeroDivisionError):
                info["fps"] = 0.0

            # Bitrate (prefer stream-level, fall back to format-level)
            if stream.get("bit_rate"):
                info["bitrate"] = int(stream["bit_rate"]) // 1_000_000
            break

    # Format-level bitrate fallback
    fmt = data.get("format", {})
    if info["bitrate"] == 0 and fmt.get("bit_rate"):
        info["bitrate"] = int(fmt["bit_rate"]) // 1_000_000
    info["duration"] = float(fmt.get("duration", 0))

    # Detect color depth from pixel format (yuv420p10le, p010, yuv444p12le …)
    pf = info["pix_fmt"] or ""
    if _PIX_FMT_12BIT.search(pf):
        info["color_depth"] = 12
    elif _PIX_FMT_10BIT.search(pf):
        info["color_depth"] = 10

    return info


def validate_cached_video(path: Path, timeout: int) -> bool:
    """Check that a cached video file is valid (not corrupt/partial).

    Runs a quick ``ffprobe`` to verify the file has a readable video
    stream.  Returns ``True`` if the file is valid.

    The timeout is generous (60s) because on CPU-starved Pi 2/3
    hardware, ffprobe can take 20–30s just to open a file when another
    transcode is saturating the I/O and CPU.
    """
    try:
        result = subprocess.run(
            nice_cmd(validate_cmd(path)),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return result.returncode == 0 and "video" in result.stdout.lower()
    except subprocess.TimeoutExpired:
        logger.warning(
            "ffprobe timed out validating cached video — system may be overloaded: %s",
            path.name,
        )
        return False
    except OSError:
        return False
