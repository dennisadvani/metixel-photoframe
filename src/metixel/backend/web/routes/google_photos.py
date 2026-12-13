# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Google Photos sync API endpoints for the web dashboard.

Mirrors the Immich routes — status, manual sync, cancel, connection test — for
the one public shared album the frame mirrors (see
:mod:`metixel.backend.sync.google_photos`).
"""

from __future__ import annotations

import json as _json
import logging
import shutil
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

from flask import Blueprint, current_app, jsonify

from metixel.backend.web.helpers import get_body, jsonify_error
from metixel.shared.paths import resolve_install_path

if TYPE_CHECKING:
    from metixel.backend.sync.google_photos import GooglePhotosSyncer

logger = logging.getLogger(__name__)

google_photos_bp = Blueprint("google_photos", __name__)


# ── Status ──────────────────────────────────────────────────────────────────


@google_photos_bp.route("/status", methods=["GET"])
def sync_status():
    """Return the last sync result and live progress.

    ``syncing`` says whether a cycle is in flight *right now* — the daemon's poll cycle, the
    dashboard's Sync Now, and a test can all want the same album at the same moment, and a
    caller waiting for its own trigger needs to know it is not finished yet rather than
    guessing from the progress file.
    """
    state = current_app.config["METIXEL_STATE"]
    syncer = _get_or_create_syncer(state)
    result = syncer.get_last_result()
    progress = _read_progress()

    payload: dict[str, Any] = {
        "status": "ok" if result is not None else "never_run",
        "configured": syncer.is_configured(),
        "syncing": syncer.is_syncing,
        "last_sync": result.to_dict() if result is not None else None,
        "progress": progress,
    }
    return jsonify(payload)


# ── Sync ────────────────────────────────────────────────────────────────────


@google_photos_bp.route("/sync", methods=["POST"])
def trigger_sync():
    """Sync the shared album in the background.

    Returns quickly; progress and the outcome are polled from
    ``GET /api/google-photos/status``.

    A cycle that cannot start is reported as such.  The backend's own poll cycle, a manual
    trigger from the dashboard, and a trigger from a test can all want the same album at the
    same moment, and the syncer's overlap guard drops the duplicate — so answering
    ``"started"`` unconditionally was a lie the caller could only discover by timing out
    while waiting for a result that would never arrive.
    """
    state = current_app.config["METIXEL_STATE"]
    syncer = _get_or_create_syncer(state)

    if not syncer.is_configured():
        return jsonify_error(
            "No Google Photos shared album link is set",
            400,
            hint="Paste the album's share link, then test the connection",
        )

    if syncer.is_syncing:
        return jsonify(
            {
                "status": "already_running",
                "message": (
                    "A sync cycle is already running — its progress and result are on "
                    "GET /api/google-photos/status"
                ),
            }
        )

    def _run():
        try:
            result = syncer.sync_once()
            logger.info("Manual Google Photos sync finished: %s", result.to_dict())
        except Exception:
            logger.exception("Manual Google Photos sync failed")

    thread = threading.Thread(target=_run, name="google-photos-manual-sync", daemon=True)
    thread.start()

    return jsonify(
        {
            "status": "started",
            "message": (
                "Sync started in background — check GET /api/google-photos/status for results"
            ),
        }
    )


@google_photos_bp.route("/cancel", methods=["POST"])
def cancel_sync():
    """Cancel the running sync (it finishes the current file, then aborts)."""
    state = current_app.config["METIXEL_STATE"]
    syncer = _get_or_create_syncer(state)
    syncer.cancel()
    return jsonify({"status": "ok", "message": "Cancellation requested"})


@google_photos_bp.route("/test-connection", methods=["POST"])
def test_connection():
    """Check that a shared-album link can be read.

    Body (JSON, optional — the configured link is used when omitted)::

        {"shared_album_url": "https://photos.app.goo.gl/...",
         "ssl_ca_cert": "<name>", "ssl_relaxed": false}

    ``ssl_ca_cert`` optionally names an uploaded CA certificate (System →
    Security → HTTPS) for private-CA endpoints; when omitted the source's
    saved selection is used.  ``ssl_relaxed`` skips TLS verification entirely
    (same omitted-key fallback to the saved setting).

    As with the Immich probe the HTTP status stays 200 once the body is valid:
    upstream failures come back as ``{"ok": false, "error": ...}`` so the
    dashboard never mistakes Google's errors for its own backend failing.
    """
    from metixel.backend.sync import google_photos as gp  # noqa: PLC0415

    state = current_app.config["METIXEL_STATE"]
    data = get_body()
    if "shared_album_url" in data and not isinstance(data["shared_album_url"], str):
        return jsonify_error("'shared_album_url' must be a string", 400)

    url = str(data.get("shared_album_url") or "").strip()
    if not url:
        # No link in the body: fall back to the first configured album row
        # (which also covers the legacy single-link key via _parse_album_rows).
        from metixel.backend.sync.google_photos import _parse_album_rows

        rows = _parse_album_rows(state.config.sync.get("google_photos") or {})
        url = rows[0]["url"] if rows else ""

    raw_ca = data.get("ssl_ca_cert")
    if raw_ca is None:
        # Key omitted entirely: default to the source's saved selection.
        raw_ca = (state.config.sync.get("google_photos") or {}).get("ssl_ca_cert")
    # An explicit "" (the "System default" option in the UI) means system
    # trust — only an OMITTED key falls back to the saved selection, so the
    # test button honours what the dropdown currently shows.
    ca_cert = raw_ca if isinstance(raw_ca, str) else ""

    raw_relaxed = data.get("ssl_relaxed")
    if raw_relaxed is None:
        raw_relaxed = (state.config.sync.get("google_photos") or {}).get("ssl_relaxed", False)

    return jsonify(
        gp.probe_shared_album(url, ssl_ca_cert=ca_cert or None, ssl_relaxed=bool(raw_relaxed))
    )


@google_photos_bp.route("/remove-album", methods=["POST"])
def remove_album():
    """Remove one shared album: its row, its folder, and nothing else.

    The UI confirms before calling this.  The body names the album —
    ``{"album_key": "..."}`` or ``{"url": "..."}`` — and the backend drops
    that row from ``sync.google_photos.albums`` and deletes its
    ``album_<album_key>/`` subfolder.  Every other album's folder, the sync
    directory itself, and anything the syncer did not write are untouched:
    the config holds several albums side by side and only the removed one's
    folder may ever be deleted.  An in-flight sync is cancelled first so it
    cannot re-download what was just deleted.
    """
    from metixel.backend.sync.google_photos import _album_dir_name, _parse_album_rows

    state = current_app.config["METIXEL_STATE"]
    cfg = state.config.sync.get("google_photos") or {}
    # Same default as GooglePhotosSyncer — an empty path would resolve to the
    # data dir itself, which must never be wiped.
    sync_dir = resolve_install_path(
        Path(str(cfg.get("sync_dir") or "media/sync/google_photos/"))
    ).resolve()

    data = get_body()
    wanted_key = str(data.get("album_key") or "").strip()
    wanted_url = str(data.get("url") or "").strip()
    if not wanted_key and not wanted_url:
        return jsonify_error(
            "No album was specified",
            400,
            hint='Send {"album_key": "..."} or {"url": "..."}',
        )

    rows = _parse_album_rows(cfg)
    target = None
    for row in rows:
        if (wanted_key and row["album_key"] == wanted_key) or (
            not wanted_key and row["url"] == wanted_url
        ):
            target = row
            break
    if target is None:
        return jsonify_error(
            "That Google Photos album is not configured",
            404,
            hint="The album may already have been removed",
        )

    # Stop a running cycle before touching the folder or the config.
    syncer = _get_or_create_syncer(state)
    if syncer.is_syncing:
        syncer.cancel()

    # Drop the row so scheduled syncs stop mirroring it.
    remaining = [r for r in rows if r is not target]
    state.update_config("sync", {"google_photos": {"albums": remaining}})

    # Delete this album's folder only.  A row that never resolved a key has
    # no folder of its own yet; if one appears later, the syncer's orphan
    # cleanup removes it because no row references it any more.
    deleted = 0
    if target["album_key"]:
        folder = sync_dir / _album_dir_name(target["album_key"], target["url"])
        if folder.is_dir() and not folder.is_symlink():
            deleted = sum(1 for p in folder.rglob("*") if p.is_file())
            shutil.rmtree(folder, ignore_errors=True)

    logger.info(
        "Removed Google Photos album %s — deleted %d file(s) from %s",
        target["title"] or target["url"],
        deleted,
        sync_dir,
    )
    return jsonify({"status": "ok", "deleted_files": deleted})


# ── Module-level syncer cache ───────────────────────────────────────────────

_syncer_cache: GooglePhotosSyncer | None = None


def _get_or_create_syncer(state) -> GooglePhotosSyncer:
    """Return the :class:`GooglePhotosSyncer` the routes should drive.

    That is the daemon's own instance whenever there is one: a second,
    route-private instance would have its own ``_syncing`` flag and cancel
    flag, so Sync Now could overlap a scheduled cycle on the same folder and
    Cancel would never reach it.  A private cached instance is only used when
    no daemon is attached (tests, tooling).

    Config is refreshed on every call so a changed album link is picked up
    without a backend restart (the syncer skips the reload mid-sync).
    """
    from metixel.backend.sync.google_photos import GooglePhotosSyncer  # noqa: PLC0415

    daemon = current_app.config.get("METIXEL_DAEMON")
    shared = getattr(daemon, "google_photos_syncer", None)
    if isinstance(shared, GooglePhotosSyncer):
        shared._reload_config()  # noqa: SLF001 — pick up hot-reloaded config
        return shared

    global _syncer_cache  # noqa: PLW0603
    if _syncer_cache is None:
        _syncer_cache = GooglePhotosSyncer(
            state, pipeline=current_app.config.get("METIXEL_OPT_QUEUE")
        )
    else:
        _syncer_cache._reload_config()  # noqa: SLF001 — pick up hot-reloaded config
    return _syncer_cache


def _read_progress() -> dict | None:
    """Read the live sync progress file, if it exists."""
    from metixel.backend.sync.google_photos import _sync_progress_path  # noqa: PLC0415

    try:
        path = _sync_progress_path()
        if path.is_file():
            with open(path) as f:
                return _json.load(f)  # type: ignore[no-any-return]
    except (OSError, ValueError):
        pass
    return None
