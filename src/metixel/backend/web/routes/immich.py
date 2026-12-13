# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Immich sync API endpoints for the web dashboard.

Provides manual sync triggering, album listing (for the album picker UI),
and sync status retrieval.
"""

from __future__ import annotations

import logging
import re
import threading
from typing import TYPE_CHECKING

from flask import Blueprint, current_app, jsonify

from metixel.backend.web.helpers import get_body, jsonify_error
from metixel.shared.paths import resolve_install_path, run_path

if TYPE_CHECKING:
    from metixel.backend.sync.immich import ImmichSyncer

logger = logging.getLogger(__name__)

immich_bp = Blueprint("immich", __name__)

#: Immich album ids are UUIDs.  The id is used to build the on-disk
#: ``album_<id>`` folder that gets ``rmtree``'d on removal, so anything
#: outside this strict character set is rejected outright.
_ALBUM_ID_RE = re.compile(r"^[A-Za-z0-9-]+$")


@immich_bp.route("/albums", methods=["GET"])
def list_albums():
    """List all albums from the configured Immich server.

    Uses the configured server URL and API key to fetch the album list.
    Returns a simplified list of ``{id, name, assetCount}`` objects.
    """

    state = current_app.config["METIXEL_STATE"]
    syncer = _get_or_create_syncer(state)

    try:
        albums = syncer._list_albums()  # noqa: SLF001 (internal access)
    except Exception as e:
        logger.exception("Failed to list Immich albums")
        return jsonify_error(
            str(e),
            502,
            hint="Check server URL, API key, and network connectivity",
        )

    # Simplify for the frontend — only return what the picker needs
    result = [
        {
            "id": a["id"],
            "name": a.get("albumName", "Untitled"),
            "assetCount": a.get("assetCount", 0),
        }
        for a in albums
    ]
    # Sort alphabetically, cap the list (the UI filters client-side).
    result.sort(key=lambda a: a["name"].lower())
    result = result[:5000]
    return jsonify(result)


@immich_bp.route("/albums/add", methods=["POST"])
def add_album():
    """Add an album to the configured sync group (deduplicated by id)."""

    data = get_body()
    album_id = data.get("id") or ""
    name = data.get("name") or ""
    if not isinstance(album_id, str) or not isinstance(name, str):
        return jsonify_error("'id' and 'name' must be strings", 400)
    album_id = album_id.strip()
    name = name.strip()
    if not album_id or not name:
        return jsonify_error("Missing album id or name", 400)
    if not _ALBUM_ID_RE.match(album_id):
        return jsonify_error("Invalid album id", 400)

    state = current_app.config["METIXEL_STATE"]
    config = state.config
    albums = list(config.sync["immich"].get("albums") or [])
    if not any(a.get("id") == album_id for a in albums):
        albums.append({"id": album_id, "name": name})
        state.update_config("sync", {"immich": {"albums": albums}})
        logger.info("Added Immich album to sync group: %s (%s)", name, album_id)

    return jsonify({"status": "ok", "albums": albums})


@immich_bp.route("/albums/remove", methods=["POST"])
def remove_album():
    """Remove an album from the sync group and delete its local folder.

    The UI confirms before calling this — the ``album_<id>`` folder and
    all downloaded files are deleted.
    """

    data = get_body()
    album_id = data.get("id") or ""
    if not isinstance(album_id, str):
        return jsonify_error("'id' must be a string", 400)
    album_id = album_id.strip()
    if not album_id:
        return jsonify_error("Missing album id", 400)
    if not _ALBUM_ID_RE.match(album_id):
        return jsonify_error("Invalid album id", 400)

    state = current_app.config["METIXEL_STATE"]
    config = state.config

    # Resolve the album folder FIRST and refuse anything that does not land
    # strictly inside the sync dir — this path is rmtree'd below.
    sync_dir = config.sync["immich"].get("sync_dir", "media/sync/immich/")
    sync_dir_path = resolve_install_path(sync_dir).resolve()
    album_dir = (sync_dir_path / f"album_{album_id}").resolve()
    if album_dir == sync_dir_path or sync_dir_path not in album_dir.parents:
        return jsonify_error("Invalid album id", 400)

    albums = [a for a in (config.sync["immich"].get("albums") or []) if a.get("id") != album_id]
    state.update_config("sync", {"immich": {"albums": albums}})

    # Delete the local album folder (best-effort).
    import shutil

    deleted = False
    if album_dir.is_dir():
        shutil.rmtree(album_dir, ignore_errors=True)
        deleted = True
        logger.info("Removed Immich album %s and deleted local folder %s", album_id, album_dir)

    return jsonify({"status": "ok", "albums": albums, "deleted_folder": deleted})


@immich_bp.route("/sync", methods=["POST"])
def trigger_sync():
    """Trigger a manual Immich sync cycle (all configured albums).

    Runs synchronously in a background thread so the HTTP request returns
    quickly. The result can be polled via ``GET /api/immich/status``.
    """

    state = current_app.config["METIXEL_STATE"]
    syncer = _get_or_create_syncer(state)

    # Run sync in a background thread so the request returns immediately
    def _run():
        try:
            result = syncer.sync_once()
            logger.info("Manual Immich sync finished: %s", result.to_dict())
        except Exception:
            logger.exception("Manual Immich sync failed")

    thread = threading.Thread(target=_run, name="immich-manual-sync", daemon=True)
    thread.start()

    return jsonify(
        {
            "status": "started",
            "message": "Sync started in background — check GET /api/immich/status for results",
        }
    )


@immich_bp.route("/status", methods=["GET"])
def sync_status():
    """Return the most recent Immich sync result plus live progress.

    Returns ``null`` if no sync has ever been performed.
    """

    state = current_app.config["METIXEL_STATE"]
    syncer = _get_or_create_syncer(state)
    result = syncer.get_last_result()

    # Also read live progress file
    progress = _read_progress()

    if result is None:
        return jsonify(
            {
                "status": "never_run",
                "last_sync": None,
                "progress": progress,
            }
        )

    return jsonify(
        {
            "status": "ok",
            "last_sync": result.to_dict(),
            "progress": progress,
        }
    )


@immich_bp.route("/cancel", methods=["POST"])
def cancel_sync():
    """Cancel the currently running Immich sync cycle.

    The sync will finish the current file download, then abort.
    """

    state = current_app.config["METIXEL_STATE"]
    syncer = _get_or_create_syncer(state)
    syncer.cancel()
    return jsonify({"status": "ok", "message": "Cancellation requested"})


@immich_bp.route("/test-connection", methods=["POST"])
def test_connection():
    """Test the Immich server connection and API key.

    Body (JSON):
        ``{"server_url": "...", "api_key": "...", "ssl_ca_cert": "...",
        "ssl_relaxed": false}``

    ``ssl_ca_cert`` is optional — the name of an uploaded CA certificate
    (System → Security → HTTPS) to verify the server's TLS cert with, for
    self-signed / private-CA Immich instances.  ``ssl_relaxed`` skips TLS
    verification entirely (the per-source "relax" opt-in) and takes
    precedence over ``ssl_ca_cert``.

    The HTTP status is always 200 once the request body is valid — this is a
    diagnostic probe of an *upstream* server, so its failures are reported in
    the body (``ok: false`` plus ``status`` = the upstream HTTP code, or
    ``"connection_error"`` / ``"timeout"``) rather than as our own 401/502/504.
    A 401 here would make the dashboard think *its* session had expired.
    """
    import requests as req_lib

    from metixel.backend.ssl_manager import resolve_ca_path

    data = get_body()
    server_url = data.get("server_url", "")
    api_key = data.get("api_key", "")
    ssl_ca_cert = data.get("ssl_ca_cert", "")
    if not isinstance(server_url, str) or not isinstance(api_key, str):
        return jsonify_error("'server_url' and 'api_key' must be strings", 400)
    server_url = server_url.rstrip("/")

    if not server_url or not api_key:
        return jsonify_error("Missing server_url or api_key", 400)

    headers = {"Accept": "application/json", "x-api-key": api_key}

    # Optional CA certificate for self-signed / private-CA servers.  The
    # relaxed toggle (skip verification) takes precedence when set.
    verify_kwargs: dict = {}
    ssl_relaxed = bool(data.get("ssl_relaxed", False))
    if ssl_relaxed:
        verify_kwargs["verify"] = False
    elif isinstance(ssl_ca_cert, str) and ssl_ca_cert:
        ca_path = resolve_ca_path(ssl_ca_cert)
        if ca_path is None:
            return jsonify_error(
                f"CA certificate '{ssl_ca_cert}' is no longer available — re-select it", 400
            )
        verify_kwargs["verify"] = ca_path

    try:
        # Try the /api/albums endpoint as a connectivity check
        resp = req_lib.get(
            f"{server_url}/api/albums",
            headers=headers,
            timeout=(10, 15),
            **verify_kwargs,
        )
        if resp.status_code == 401 or resp.status_code == 403:
            return jsonify(
                {
                    "ok": False,
                    "status": resp.status_code,
                    "error": (
                        f"Authentication failed (HTTP {resp.status_code}). Check your API key."
                    ),
                }
            )
        resp.raise_for_status()
        album_count = len(resp.json())
        return jsonify(
            {
                "ok": True,
                "message": f"Connected successfully — found {album_count} album(s)",
                "album_count": album_count,
            }
        )
    except req_lib.exceptions.ConnectionError:
        return jsonify(
            {
                "ok": False,
                "status": "connection_error",
                "error": "Could not connect to the server. Check the URL and network.",
            }
        )
    except req_lib.exceptions.Timeout:
        return jsonify(
            {
                "ok": False,
                "status": "timeout",
                "error": "Connection timed out. Check the server URL and network.",
            }
        )
    except req_lib.exceptions.HTTPError as e:
        code = getattr(e.response, "status_code", None)
        return jsonify({"ok": False, "status": code, "error": f"Server returned HTTP {code}"})
    except Exception as e:
        return jsonify({"ok": False, "status": "error", "error": str(e)})


# ── Module-level syncer cache ───────────────────────────────────────────────

_syncer_cache: ImmichSyncer | None = None


def _get_or_create_syncer(state) -> ImmichSyncer:
    """Return a cached ``ImmichSyncer`` for the current state manager.

    The syncer is lightweight — it just wraps API calls. We reuse it
    so album-listing and sync-trigger share the same instance.
    Config is refreshed on every call so hot-reloaded settings are picked up.
    """
    from metixel.backend.sync.immich import ImmichSyncer  # noqa: PLC0415

    global _syncer_cache  # noqa: PLW0603
    if _syncer_cache is None:
        _syncer_cache = ImmichSyncer(state)
    else:
        _syncer_cache._reload_config()  # noqa: SLF001  — pick up hot-reloaded config
    return _syncer_cache


def _read_progress() -> dict | None:
    """Read the live sync progress file, if it exists."""
    import json as _json

    try:
        path = run_path("immich_sync_progress.json")
        if path.is_file():
            with open(path) as f:
                return _json.load(f)  # type: ignore[no-any-return]
    except (OSError, ValueError):
        pass
    return None
