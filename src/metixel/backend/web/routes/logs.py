# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""System log viewer API.

Reads recent log entries from the in-memory ring buffer attached to the
``metixel`` logger. Falls back to reading the last lines of the log file
if the ring buffer is empty (e.g., on a fresh start before any records
have been emitted).
"""

import logging
import os

from flask import Blueprint, current_app, jsonify

from metixel.shared.paths import data_dir

logger = logging.getLogger(__name__)

logs_bp = Blueprint("logs", __name__)

# Log files written by the pi-run processes.  Each process owns its OWN file —
# they must never share one, because two RotatingFileHandlers on the same path
# race and truncate each other's output.  The Logs page merges these.
_LOG_FILES = ("metixel-backend.log", "metixel-frontend.log")

# Legacy single-file name, still surfaced so an upgraded device's existing
# history remains readable until it rotates away.
_LEGACY_LOG_NAME = "metixel.log"


def _read_from_ring_buffer(count: int = 200) -> list[dict]:
    """Read recent log entries from the in-memory ring buffer.

    The buffer is attached to the ROOT logger in production
    (``__main__._setup_logging`` attaches it there only, so a record is not
    captured twice via propagation), so looking only at the ``metixel``
    logger's handlers always missed it and the Logs card fell back to the
    on-disk files — which are empty under the default ``log_level: NONE``,
    leaving the card permanently blank.  ``logging_setup.ring_buffer()``
    walks every logger and finds the buffer wherever it is attached.
    """
    from metixel.shared import logging_setup  # noqa: PLC0415

    buffer = logging_setup.ring_buffer()
    if buffer is not None:
        return buffer.get_recent(count)
    return []


def _tail_file(path: str, lines: int = 200) -> list[str]:
    """Read the last *lines* lines from a text file efficiently.

    Returns an empty list if the file does not exist or cannot be read.
    """
    try:
        if not os.path.isfile(path):
            return []
        # Use a simple approach: read backwards in chunks
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            if size == 0:
                return []

            # Accumulate raw bytes backwards until the buffer holds MORE than
            # *lines* newlines (so its first, possibly partial, segment can be
            # discarded), then split once.  Splitting per chunk and stitching
            # the seams fused two complete lines whenever a chunk boundary
            # fell right after a newline.
            chunk_size = 4096
            buf = b""
            while size > 0:
                read_size = min(chunk_size, size)
                size -= read_size
                f.seek(size)
                buf = f.read(read_size) + buf
                if buf.count(b"\n") > lines:
                    break

            collected = buf.decode("utf-8", errors="replace").splitlines()
            return collected[-lines:]
    except OSError:
        return []


def _log_files() -> list[str]:
    """Return the log files that currently exist, in display order.

    Includes the legacy single-file name so history written before the
    per-process split stays readable.
    """
    log_dir = data_dir() / "logs"
    found: list[str] = []
    for name in (*_LOG_FILES, _LEGACY_LOG_NAME):
        path = log_dir / name
        if os.path.isfile(path):
            found.append(str(path))
    return found


def _find_log_file() -> str | None:
    """Return the primary log file path (the backend's, when present).

    Retained for callers that want a single file; prefer :func:`_log_files`.
    """
    files = _log_files()
    if files:
        return files[0]
    return None


def _tail_files(count: int) -> list[str]:
    """Return the most recent *count* lines merged across ALL process logs.

    Each process writes its own file, so a single-file tail would hide half the
    picture — the whole point of the Logs page is to show what the backend AND
    the frontend are doing.  Lines carry a leading ``YYYY-MM-DD HH:MM:SS``
    timestamp, so the merge sorts on that prefix; anything unparseable falls
    back to its original position rather than being dropped.
    """
    per_file: list[list[str]] = []
    for path in _log_files():
        lines = _tail_file(path, count)
        if lines:
            per_file.append(lines)

    if not per_file:
        return []
    if len(per_file) == 1:
        return per_file[0][-count:]

    # Interleave: tag each line with its file order as a stable tiebreaker so
    # equal timestamps keep a deterministic, grouped output.
    tagged: list[tuple[str, int, int, str]] = []
    for file_idx, lines in enumerate(per_file):
        for line_idx, line in enumerate(lines):
            ts = line[:19]  # "YYYY-MM-DD HH:MM:SS"
            tagged.append((ts, file_idx, line_idx, line))

    tagged.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[3] for item in tagged][-count:]


# Sentinel level — above CRITICAL (50); no log record passes this filter.
_NONE_LEVEL = 100


def _count_file_handlers() -> int:
    """Count FileHandler instances across all loggers (for reporting only)."""
    seen: set[int] = set()
    total = 0

    def _count(logger_obj: logging.Logger) -> None:
        nonlocal total
        for handler in logger_obj.handlers:
            if isinstance(handler, logging.FileHandler) and id(handler) not in seen:
                seen.add(id(handler))
                total += 1

    for obj in logging.Logger.manager.loggerDict.values():
        if isinstance(obj, logging.Logger):
            _count(obj)
    _count(logging.getLogger())
    _count(logging.getLogger("metixel"))
    return total


@logs_bp.route("/level", methods=["POST"])
def set_log_level():
    """Change the **file-handler** log level at runtime.

    Accepts JSON: ``{"level": "DEBUG|INFO|WARNING|ERROR|NONE"}``

    Only ``FileHandler`` instances (i.e. the on-disk log file) are
    affected — the in-memory ring buffer stays at ``DEBUG`` so the
    dashboard severity checkboxes can always filter the full stream.
    Console handlers are left unchanged.

    The new level is persisted to ``config.json`` so it survives a
    restart.
    """
    from metixel.backend.web.helpers import get_body, jsonify_error

    data = get_body()
    if "level" not in data:
        return jsonify_error("Missing 'level' in JSON body", 400)

    if not isinstance(data["level"], str):
        return jsonify_error("'level' must be a string", 400)
    level_name = data["level"].upper()
    valid_levels = {
        "DEBUG": logging.DEBUG,
        "INFO": logging.INFO,
        "WARNING": logging.WARNING,
        "ERROR": logging.ERROR,
        "NONE": _NONE_LEVEL,
    }
    if level_name not in valid_levels:
        return jsonify_error(
            f"Invalid level: {data['level']}",
            400,
            valid=sorted(valid_levels.keys()),
        )

    new_level = valid_levels[level_name]

    # ── 1. Update every FileHandler across all loggers ──────────────────
    #     Reuses the same walk as startup so the runtime control and the
    #     persisted setting cannot apply levels differently.  Ring buffers and
    #     console handlers are deliberately skipped.
    from metixel.shared import logging_setup

    # 2.0.0 moved this out of __main__ — which is now a thin CLI/composition root
    # with no such helper — and into shared/logging_setup.py. Importing it from
    # __main__ made the CLI module a runtime dependency of a web route, which is
    # exactly the coupling the thin root was introduced to remove. `apply_level`
    # is the same operation in its new home; the FileHandler walk it performs is
    # the one _count_file_handlers() below expects.
    logging_setup.apply_level(new_level)
    updated = _count_file_handlers()

    # ── 2. Persist to config so it survives a restart ──────────────────
    state = current_app.config["METIXEL_STATE"]
    try:
        state.update_config("system", {"log_level": level_name})
    except Exception:
        logger.exception("Failed to persist log level to config")

    logger.warning(
        "File log level changed to %s — %d file handlers updated (ring buffer + console unchanged)",
        level_name,
        updated,
    )
    return jsonify(
        {
            "status": "ok",
            "level": level_name,
            "file_handlers_updated": updated,
        }
    )


@logs_bp.route("/recent", methods=["GET"])
def recent_logs():
    """Get the most recent log entries.

    Query params:
        count (int): Max entries to return (default 200, max 1000).

    Returns:
        JSON: ``{"logs": [...], "total": N}``
    """
    from flask import request

    count = request.args.get("count", 200, type=int)
    count = max(1, min(count, 1000))

    # Prefer the in-memory ring buffer
    entries = _read_from_ring_buffer(count)

    if entries:
        return jsonify({"logs": entries, "total": len(entries)})

    # Fall back to reading the log files (merged across processes)
    lines = _tail_files(count)
    return jsonify({"logs": lines, "total": len(lines)})
