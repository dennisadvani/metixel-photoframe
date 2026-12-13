# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Media management API endpoints.

Thin Flask handlers — the filesystem logic lives in
:mod:`metixel.backend.web.media_service`.  Underscore aliases are kept so
existing tests that monkeypatch ``media_mod._resolve_cache_dir`` /
``media_mod._convert_heic`` keep working.
"""

import logging
import os
import re
import subprocess
import threading
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from flask import Blueprint, Response, current_app, jsonify, request, send_from_directory

from metixel.backend.web.helpers import get_body, jsonify_error
from metixel.backend.web.media_service import (
    clear_cache,
    convert_heic,
    delete_source_file,
    find_playlist_item,
    has_free_space,
    lookup_thumbnail,
    probe_image,
    probe_video,
    relative_to_any,
    render_preview_bytes,
    resolve_cache_dir,
    resolve_library_file,
    resolve_upload_dir,
    sanitize_filename,
    serve_resized_frame_bytes,
    stream_size,
    unique_path,
    watch_folder_name,
)
from metixel.shared.media import (
    HEIC_EXTENSIONS,
    IMAGE_EXTENSIONS,
    VIDEO_EXTENSIONS,
    content_hash,
)
from metixel.shared.paths import resolve_install_path
from metixel.shared.subprocess import mark_service_restart_scheduled

logger = logging.getLogger(__name__)

media_bp = Blueprint("media", __name__)

_rotate_lock = threading.Lock()
#: How long a replaced cached image is kept: the frontend re-reads the
#: playlist every 3 s and may still be loading the old copy.
_STALE_CACHE_GRACE_S = 30.0

#: Video first/last frame caches live in ``<cache_dir>/videos/`` and are named
#: ``<content_hash>.<N>.frame.jpg`` (see ``processing/frames.py``).  Only
#: names of exactly that shape are looked up there.
_VIDEO_FRAME_RE = re.compile(r"^[A-Za-z0-9]+\.[0-9]+\.frame\.jpg$")

# Backwards-compatible aliases (logic lives in media_service.py).
UPLOAD_SUBDIR = "my_media"
FREE_SPACE_BUFFER_FRACTION = 0.05
_CACHE_TTL = 60.0
_file_list_cache = __import__(
    "metixel.backend.web.media_service", fromlist=["file_list_cache"]
).file_list_cache
_file_list_lock = __import__(
    "metixel.backend.web.media_service", fromlist=["_file_list_lock"]
)._file_list_lock
_resolve_cache_dir = resolve_cache_dir
_probe_image = probe_image
_probe_video = probe_video
_lookup_thumbnail = lookup_thumbnail
_relative_to_any = relative_to_any
_watch_folder_name = watch_folder_name
_resolve_upload_dir = resolve_upload_dir
_sanitize_filename = sanitize_filename
_unique_path = unique_path
_has_free_space = has_free_space
_stream_size = stream_size
_convert_heic = convert_heic


def find_thumbnail(state: Any, name: str) -> tuple[Path, bool] | None:
    """Locate the file ``/api/media/thumbnail/<name>`` would serve.

    Returns ``(path, is_full_res_frame)`` or ``None``.  Shared with the
    health route so the ``thumbnail_url`` it publishes is only ever one this
    endpoint can actually serve.  Lookup order:

    1. ``<cache_dir>/thumbnails/<name>`` — image/video thumbnails (320 px).
    2. ``<cache_dir>/videos/<hash>.<N>.frame.jpg`` — video first/last frame
       caches (full resolution; downscaled on the way out).
    """
    safe_name = Path(name).name
    if not safe_name or safe_name in (".", ".."):
        return None
    if not (safe_name.endswith(".jpg") or safe_name.endswith(".jpeg")):
        return None
    cache_dir = _resolve_cache_dir(state)
    thumb_path = cache_dir / "thumbnails" / safe_name
    if thumb_path.is_file():
        return thumb_path, False
    if _VIDEO_FRAME_RE.match(safe_name):
        frame_path = cache_dir / "videos" / safe_name
        if frame_path.is_file():
            return frame_path, True
    return None


def _immich_sync_dir(config: Any) -> Path | None:
    """Resolved Immich sync folder, or ``None`` when not configured."""
    immich_cfg = config.sync.get("immich") or {}
    sync_dir = immich_cfg.get("sync_dir") or "media/sync/immich/"
    try:
        return resolve_install_path(sync_dir).resolve()
    except OSError:
        return None


def _google_photos_sync_dir(config: Any) -> Path | None:
    """Resolved Google Photos sync folder, or ``None`` when not configured."""
    cfg = config.sync.get("google_photos") or {}
    sync_dir = cfg.get("sync_dir") or "media/sync/google_photos/"
    try:
        return resolve_install_path(sync_dir).resolve()
    except OSError:
        return None


def _synced_dirs(config: Any) -> list[Path]:
    """Every folder a syncer owns (Immich, Google Photos)."""
    return [d for d in (_immich_sync_dir(config), _google_photos_sync_dir(config)) if d is not None]


def _is_synced(path: Path, sync_dirs: Path | None | Iterable[Path]) -> bool:
    """True when ``path`` lives under one of the syncers' folders.

    Synced files are owned by their syncer — deleting one locally is pointless
    (the next sync restores it), so the UI hides Delete for them and the
    delete endpoint refuses them.
    """
    if sync_dirs is None:
        return False
    candidates = [sync_dirs] if isinstance(sync_dirs, Path) else list(sync_dirs)
    for sync_dir in candidates:
        try:
            path.resolve().relative_to(sync_dir)
            return True
        except (OSError, ValueError):
            continue
    return False


@media_bp.route("/thumbnail/<path:filename>")
def serve_thumbnail(filename: str):
    """Serve a cached thumbnail or video frame image.

    Only files under the processed-media cache are served (see
    :func:`find_thumbnail`).  Video frame files are full-resolution — they
    are downscaled to 320 px max before serving, matching image thumbnail
    sizing.
    """
    state = current_app.config["METIXEL_STATE"]
    safe_name = Path(filename).name

    # Security: only allow known safe extensions
    if not (safe_name.endswith(".jpg") or safe_name.endswith(".jpeg")):
        return jsonify({"error": "Invalid file type"}), 403

    found = find_thumbnail(state, safe_name)
    if found is None:
        return jsonify({"error": "Thumbnail not found"}), 404
    path, is_frame = found
    if is_frame:
        return _serve_resized_frame(path)
    return send_from_directory(str(path.parent), path.name, mimetype="image/jpeg")


def _serve_resized_frame(path: Path) -> Response:
    """Resize a full-resolution video frame to thumbnail size and serve it."""
    data = serve_resized_frame_bytes(path)
    if data is not None:
        return Response(data, mimetype="image/jpeg")
    # Fall back to serving the original
    return send_from_directory(str(path.parent), path.name, mimetype="image/jpeg")


@media_bp.route("/list", methods=["GET"])
def list_media():
    """List media items with pagination across all configured watch paths.

    Query params:
        offset (int): 0-based start index (default 0)
        limit  (int): max items per page (default 20, max 200)

    Returns:
        JSON: ``{items, total, offset, limit, has_more, images, videos}``

    A lightweight in-memory cache avoids re-scanning the filesystem
    on every request.  Only the requested page is processed (PIL open,
    hash, ffprobe) — not the entire directory.
    """
    state = current_app.config["METIXEL_STATE"]
    config = state.config

    # Resolve all watch paths — multiple directories are supported
    from metixel.shared.config import resolve_watch_paths

    watch_paths: list[Path] = resolve_watch_paths(config)

    # Parse pagination
    try:
        offset = max(0, int(request.args.get("offset", 0)))
    except (ValueError, TypeError):
        offset = 0
    try:
        limit = max(1, min(200, int(request.args.get("limit", 20))))
    except (ValueError, TypeError):
        limit = 20

    # Parse filters (server-side — keeps the browser from downloading the
    # whole library just to filter it, which matters on low-power Pis).
    name_filter = (request.args.get("name") or "").strip().lower()
    folder_filter = (request.args.get("folder") or "").strip()
    type_filter = (request.args.get("type") or "").strip()

    cache_dir = _resolve_cache_dir(state)
    thumb_dir = cache_dir / "thumbnails"

    # ── Get or populate the file-list cache ──────────────────────────
    # Cache key is the sorted tuple of resolved paths — invalidates if
    # the watch_paths config changes.
    cache_key = str(tuple(sorted(str(p) for p in watch_paths)))
    now = time.monotonic()

    all_paths: list[Path]
    with _file_list_lock:
        cached = _file_list_cache.get(cache_key)

        if cached is not None and (now - cached[0]) < _CACHE_TTL:
            all_paths, img_count, vid_count = cached[1], cached[2], cached[3]
        else:
            all_paths = []
            img_count = 0
            vid_count = 0
            for media_folder in watch_paths:
                if not media_folder.exists():
                    continue
                for entry in sorted(media_folder.rglob("*")):
                    if not entry.is_file():
                        continue
                    suffix = entry.suffix.lower()
                    if suffix in IMAGE_EXTENSIONS:
                        all_paths.append(entry)
                        img_count += 1
                    elif suffix in VIDEO_EXTENSIONS:
                        all_paths.append(entry)
                        vid_count += 1
            _file_list_cache[cache_key] = (now, all_paths, img_count, vid_count)

    # ── Apply filters to the full path list ──────────────────────────
    # Filtering happens server-side (before pagination) so the browser only
    # ever receives the page it displays, not the entire library.
    filtered_paths: list[Path] = []
    for entry in all_paths:
        suffix = entry.suffix.lower()
        is_video = suffix in VIDEO_EXTENSIONS
        if type_filter == "video" and not is_video:
            continue
        if type_filter == "image" and is_video:
            continue
        if name_filter and name_filter not in entry.name.lower():
            continue
        if folder_filter and _watch_folder_name(entry, watch_paths) != folder_filter:
            continue
        filtered_paths.append(entry)

    total = len(filtered_paths)
    img_count = sum(1 for p in filtered_paths if p.suffix.lower() in IMAGE_EXTENSIONS)
    vid_count = total - img_count

    # ── Snapshot video transcode queue status ─────────────────────────
    # Cross-reference file hashes so the web UI can show "Queued" /
    # "Transcoding" tags on video items.
    video_status: dict[str, str] = {}
    opt_queue = current_app.config.get("METIXEL_OPT_QUEUE")
    if opt_queue is not None:
        try:
            video_status = opt_queue.get_video_queue_status()
        except Exception:
            logger.debug("Could not query video queue status", exc_info=True)

    # ── Slice the requested page ─────────────────────────────────────
    page_paths = filtered_paths[offset : offset + limit]
    sync_dirs = _synced_dirs(config)

    items = []
    #: Page entries that vanished before they could be serialised — subtracted
    #: from ``total`` at the end so pagination stays honest.
    dropped_missing = 0
    for entry in page_paths:
        suffix = entry.suffix.lower()
        is_video = suffix in VIDEO_EXTENSIONS

        # A file listed by the (cached) scan can be gone by the time we
        # serialise it — the user deleted it, or Immich/rsync moved it.  Drop
        # it rather than publishing a phantom tile: the alternative is a
        # listing that offers a Delete button for something that no longer
        # exists.  `stat()` also gives us the size, so it is done once here
        # and never re-attempted below.
        try:
            st = entry.stat()
            size_bytes = st.st_size
        except OSError:
            # Gone (or unreadable) between scan and serialise.  Skip it — and
            # note the count must shrink too, or `has_more` pagination lies.
            dropped_missing += 1
            continue

        try:
            if is_video:
                w, h = _probe_video(entry)
            else:
                w, h = _probe_image(entry)

            # Look up the thumbnail (generated by FolderWatcher during scan)
            thumbnail_url = _lookup_thumbnail(entry, thumb_dir)

            # Determine the containing watch folder
            folder = _watch_folder_name(entry, watch_paths)

            # Show path relative to the first matching watch path
            rel_path = _relative_to_any(entry, watch_paths)

            item_data: dict = {
                "name": entry.name,
                "path": rel_path,
                "folder": folder,
                "width": w,
                "height": h,
                "size_kb": round(size_bytes / 1024, 1),
                "media_type": "video" if is_video else "image",
                "thumbnail_url": thumbnail_url,
                "synced": _is_synced(entry, sync_dirs),
            }
            if not is_video:
                # Full-picture popup.  ``v`` (the mtime) busts the browser
                # cache after a rotate rewrites the file.
                item_data["preview_url"] = _preview_url(folder, rel_path, st.st_mtime_ns)

            # Attach transcode queue status for videos
            if is_video and video_status:
                file_hash = content_hash(entry)
                status = video_status.get(file_hash)
                if status:
                    item_data["transcode_status"] = status

            items.append(item_data)
        except Exception:
            # Probing failed (a corrupt image, a video ffprobe cannot read).
            # Still list the item — the user needs to see the file in order to
            # delete it — but with zero dimensions.
            #
            # This block MUST NOT re-read the filesystem: `size_bytes` was
            # obtained above, outside this handler.  Re-calling `entry.stat()`
            # here is what used to turn a deleted file into an unhandled
            # FileNotFoundError and an HTTP 500 on the whole listing.
            folder = _watch_folder_name(entry, watch_paths)
            rel_path = _relative_to_any(entry, watch_paths)
            items.append(
                {
                    "name": entry.name,
                    "path": rel_path,
                    "folder": folder,
                    "width": 0,
                    "height": 0,
                    "size_kb": round(size_bytes / 1024, 1),
                    "media_type": "video" if is_video else "image",
                    "thumbnail_url": None,
                    "synced": _is_synced(entry, sync_dirs),
                }
            )

    # Files that vanished mid-serialise were counted in `total` (it comes from
    # the scan) but are not in `items`.  Reconcile so the client's pagination
    # arithmetic stays consistent: `offset + limit < total` decides whether to
    # offer "Load more".
    total -= dropped_missing

    return jsonify(
        {
            "items": items,
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": (offset + limit) < total,
            "images": img_count,
            "videos": vid_count,
        }
    )


def _resolve_watch_folder_by_name(state: Any, folder: str) -> Path | None:
    """Map a watch-folder *name* (as the library lists it) to its path.

    Only enabled watch paths qualify — an upload into a disabled folder
    would never reach the slideshow.  Returns ``None`` when nothing matches.
    """
    from metixel.shared.config import resolve_watch_paths

    for wp in resolve_watch_paths(state.config):
        if wp.name == folder:
            return wp
    return None


@media_bp.route("/upload", methods=["POST"])
def upload_media():
    """Upload media files into the user-media watch folder.

    Accepts ``multipart/form-data`` with multiple files under the ``files``
    field name.  Files land in the destination chosen with the toolbar's
    "Save to" control (the ``system.upload_dir`` config value, else
    ``media/my_media/``).

    A ``folder`` field naming an enabled watch folder is still honoured when
    present, because the Media Library sends it — but nothing requires it,
    and an unrecognised value falls back to the configured destination
    rather than failing the upload.

    Files are auto-renamed on name collision and must satisfy the extension
    whitelist.  HEIC/HEIF images are converted to JPEG on arrival because
    the media pipeline only handles the classic image formats.  Uploads are
    rejected when they would leave less than 5% of the filesystem free.

    Returns:
        JSON ``{saved: [...], errors: [...]}`` with per-file results.
    """
    files = request.files.getlist("files")
    if not files:
        return (
            jsonify({"saved": [], "errors": [{"name": None, "error": "No files supplied"}]}),
            400,
        )

    # Only touch the filesystem once we know there is something to save.
    state = current_app.config["METIXEL_STATE"]
    folder = (request.form.get("folder") or "").strip()
    try:
        upload_dir = _resolve_watch_folder_by_name(state, folder) if folder else None
        if upload_dir is None:
            upload_dir = _resolve_upload_dir(state)
        upload_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.error("Cannot create upload directory: %s", exc)
        return (
            jsonify(
                {
                    "status": "error",
                    "error": "Upload directory is not writable",
                    "message": f"Upload directory is not writable: {exc}",
                    "saved": [],
                    "errors": [{"name": None, "error": "Upload directory is not writable"}],
                }
            ),
            500,
        )

    saved: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for f in files:
        original = _sanitize_filename(f.filename or "")
        if not original:
            errors.append({"name": f.filename, "error": "Invalid filename"})
            continue

        suffix = os.path.splitext(original)[1].lower()
        if suffix not in (IMAGE_EXTENSIONS | VIDEO_EXTENSIONS | HEIC_EXTENSIONS):
            errors.append({"name": original, "error": f"Unsupported file type: {suffix}"})
            continue

        size = _stream_size(f.stream)
        if size <= 0:
            errors.append({"name": original, "error": "Empty file"})
            continue
        if not _has_free_space(upload_dir, size):
            errors.append({"name": original, "error": "Insufficient disk space"})
            continue

        if suffix in HEIC_EXTENSIONS:
            out_name = os.path.splitext(original)[0] + ".jpg"
            out_path = _unique_path(upload_dir, out_name)
            if not _convert_heic(f.stream, out_path):
                errors.append({"name": original, "error": "HEIC conversion failed"})
                continue
            saved.append(
                {"name": original, "saved_as": out_path.name, "size": out_path.stat().st_size}
            )
        else:
            out_path = _unique_path(upload_dir, original)
            try:
                f.save(str(out_path))
            except OSError:
                errors.append({"name": original, "error": "Failed to save file"})
                continue
            saved.append({"name": original, "saved_as": out_path.name, "size": size})

    status = 201 if saved else 400
    return (
        jsonify(
            {
                "saved": saved,
                "errors": errors,
                "saved_count": len(saved),
                "error_count": len(errors),
            }
        ),
        status,
    )


@media_bp.route("/delete", methods=["POST"])
def delete_library_media():
    """Delete one file from the media library.

    Body: ``{"folder": "<watch folder name>", "path": "<relative path>"}`` —
    the ``folder`` and ``path`` fields exactly as ``/api/media/list``
    publishes them, so the browser never handles absolute paths.

    Safety: the file is looked up inside the enabled watch folders only
    (traversal outside them is rejected), and files under the Immich sync
    folder are refused because the syncer owns them.  The file is removed
    from disk and from the playlist immediately; the folder watcher cleans
    up cached derivatives on its next scan.

    Returns:
        JSON ``{"status": "ok", "deleted": true, "name": "<file name>"}``.
    """
    state = current_app.config["METIXEL_STATE"]
    data = get_body()
    folder = str(data.get("folder") or "").strip()
    rel_path = str(data.get("path") or "").strip()
    if not rel_path:
        return jsonify_error(
            "Missing 'path'",
            400,
            hint='Send {"folder": "<watch folder>", "path": "sub/photo.jpg"}',
        )

    from metixel.shared.config import resolve_watch_paths

    watch_paths = resolve_watch_paths(state.config)
    target = resolve_library_file(folder, rel_path, watch_paths)
    if target is None:
        logger.warning("Refusing to delete unknown library file: %s / %s", folder, rel_path)
        return jsonify_error("File not found in the media library", 404)

    if _is_synced(target, _synced_dirs(state.config)):
        return jsonify_error(
            "This file is managed by a sync source and cannot be deleted here",
            403,
            hint=(
                "Remove it from the synced Immich album, or from the Google "
                "Photos shared album itself — strict sync removes it from the "
                "frame on the next cycle"
            ),
        )

    try:
        deleted = delete_source_file(state, target)
    except OSError:
        logger.warning("Could not delete media file: %s", target, exc_info=True)
        return jsonify_error("Could not delete file", 500)

    logger.info("[MEDIA] Deleted library file: %s", target)
    return jsonify({"status": "ok", "deleted": deleted, "name": target.name})


def _preview_url(folder: str, rel_path: str, version: int) -> str:
    """URL of the full-picture preview for a library image."""
    return "/api/media/preview?" + urlencode({"folder": folder, "path": rel_path, "v": version})


def _library_target(data: Any) -> tuple[Path | None, Any]:
    """Resolve a ``{folder, path}`` body to a library file.

    Returns ``(path, None)`` on success or ``(None, error_response)``.
    """
    state = current_app.config["METIXEL_STATE"]
    folder = str(data.get("folder") or "").strip()
    rel_path = str(data.get("path") or "").strip()
    if not rel_path:
        return None, jsonify_error(
            "Missing 'path'",
            400,
            hint='Send {"folder": "<watch folder>", "path": "sub/photo.jpg"}',
        )
    from metixel.shared.config import resolve_watch_paths

    target = resolve_library_file(folder, rel_path, resolve_watch_paths(state.config))
    if target is None:
        return None, jsonify_error("File not found in the media library", 404)
    return target, None


@media_bp.route("/preview", methods=["GET"])
def preview_library_media():
    """Serve an upright, screen-sized JPEG of one library image.

    Query: ``folder`` and ``path`` exactly as ``/api/media/list`` publishes
    them (``v`` is a cache-buster and ignored).  Used by the web UI's
    full-picture popup.  The optimiser's cached screen-sized copy is served
    when it exists; otherwise the preview is rendered on the fly.
    """
    target, error = _library_target(request.args)
    if error is not None:
        return error
    assert target is not None
    if target.suffix.lower() not in IMAGE_EXTENSIONS:
        return jsonify_error("Previews are only available for images", 400)

    state = current_app.config["METIXEL_STATE"]
    response: Response
    try:
        cached = _resolve_cache_dir(state) / "images" / f"{content_hash(target)}.jpg"
    except OSError:
        return jsonify_error("File not found in the media library", 404)
    if cached.is_file():
        response = send_from_directory(str(cached.parent), cached.name, mimetype="image/jpeg")
    else:
        data = render_preview_bytes(target)
        if data is None:
            return jsonify_error("Could not read this image", 422)
        response = Response(data, mimetype="image/jpeg")
    # The URL carries the file's mtime, so a rotate gets a fresh URL.
    response.headers["Cache-Control"] = "private, max-age=86400"
    return response


@media_bp.route("/show", methods=["POST"])
def show_library_media():
    """Jump the slideshow to one library item right now.

    Body: ``{"folder": ..., "path": ...}`` as ``/api/media/list`` publishes
    them.  The item must already be in the slideshow playlist — a file that
    is still being processed (or a video while playback is off) answers 409.
    The slideshow then carries on from that item.
    """
    target, error = _library_target(get_body())
    if error is not None:
        return error
    assert target is not None

    state = current_app.config["METIXEL_STATE"]
    item = find_playlist_item(state, target)
    if item is None:
        # Identical files share one entry, listed under whichever came first.
        try:
            file_id = content_hash(target)
        except OSError:
            file_id = ""
        item = next((i for i in state.get_playlist() if i.id == file_id), None)
    if item is None:
        entry = state.journal.get(target) or {}
        if entry.get("state") in ("failed", "skipped"):
            return jsonify_error(
                "Metixel couldn't process this file, so it isn't in the slideshow",
                409,
                hint=entry.get("reason") or "See Background Processing on the Dashboard",
            )
        return jsonify_error(
            "This item isn't in the slideshow yet — it may still be processing",
            409,
            hint="Try again in a minute; videos also need video playback turned on",
        )

    ipc = current_app.config.get("METIXEL_IPC")
    if ipc is None:
        return jsonify_error("The display is not connected", 503)
    from metixel.shared.ipc import ControlMessage

    ipc.send(ControlMessage(cmd="show_item", args={"id": item.id, "path": str(item.original_path)}))
    logger.info("[MEDIA] Show now: %s", target)
    return jsonify({"status": "ok", "name": target.name})


@media_bp.route("/rotate", methods=["POST"])
def rotate_library_media():
    """Rotate one library image 90° on disk.

    Body: ``{"folder": ..., "path": ..., "direction": "cw" | "ccw"}``.

    JPEGs are rotated losslessly via their EXIF orientation; PNG/BMP/GIF/WebP
    have their pixels rotated.  Synced files may be rotated too — the
    syncers only ever check whether a file exists, so the change sticks.

    The rotated image is prepared before answering and then swapped into the
    playlist in one step, so it is never missing from the slideshow and Show
    now works immediately.  If preparing fails, the old entry stays and the
    folder watcher picks the changed file up on its next scan.

    Returns ``{"status": "ok", "ready", "thumbnail_url", "preview_url",
    "width", "height"}``; ``ready`` is false when it waits for that scan.
    """
    data = get_body()
    direction = str(data.get("direction") or "").strip().lower()
    if direction not in ("cw", "ccw"):
        return jsonify_error(
            "'direction' must be 'cw' or 'ccw'",
            400,
            hint='Send {"folder": ..., "path": ..., "direction": "cw"}',
        )
    target, error = _library_target(data)
    if error is not None:
        return error
    assert target is not None
    if target.suffix.lower() not in IMAGE_EXTENSIONS:
        return jsonify_error("Only images can be rotated", 400)

    # One at a time: two turns of the same file must not interleave, and
    # decodes must not stack up on a small Pi.
    with _rotate_lock:
        return _rotate_and_swap(target, clockwise=direction == "cw")


def _rotate_and_swap(target: Path, *, clockwise: bool) -> Any:
    """Body of the rotate route; the caller holds ``_rotate_lock``."""
    from metixel.backend.processing.reprocess import prepare_image
    from metixel.backend.processing.rotate import RotateError, rotate_image_file
    from metixel.backend.processing.thumbnail import generate_image_thumbnail
    from metixel.backend.web.media_service import invalidate_file_list_cache

    state = current_app.config["METIXEL_STATE"]
    cache_dir = _resolve_cache_dir(state)
    try:
        old_hash = content_hash(target)
    except OSError:
        return jsonify_error("File not found in the media library", 404)

    try:
        rotate_image_file(target, clockwise=clockwise)
    except RotateError as exc:
        return jsonify_error(str(exc), 415)
    except PermissionError:
        logger.warning("No permission to rotate %s", target, exc_info=True)
        # Not 403: the web UI treats 401/403 as "log in again".
        return jsonify_error("Metixel is not allowed to modify this file", 500)
    except OSError:
        logger.warning("Could not rotate %s", target, exc_info=True)
        return jsonify_error("Could not rotate this image", 500)

    st = target.stat()
    old_item = find_playlist_item(state, target)
    item = prepare_image(state.config, target, old_item.source if old_item else "local")
    if item is not None:
        # Record the new fingerprint so the watcher doesn't redo this.  On
        # failure the journal is left alone, so the watcher sees a change.
        state.journal.mark_pending(target, (st.st_mtime_ns, st.st_size))
        state.swap_playlist_item(old_item.original_path if old_item else target, item)
        state.journal.mark_ready(target)
        _drop_cache_later(state, cache_dir / "images" / f"{old_hash}.jpg", old_hash)
    invalidate_file_list_cache()

    thumb = item.thumbnail_path if item else generate_image_thumbnail(target, cache_dir)
    from metixel.shared.config import resolve_watch_paths

    watch_paths = resolve_watch_paths(state.config)
    w, h = _probe_image(target)
    logger.info(
        "[MEDIA] Rotated %s %s (ready=%s)", "cw" if clockwise else "ccw", target, item is not None
    )
    return jsonify(
        {
            "status": "ok",
            "ready": item is not None,
            "name": target.name,
            "thumbnail_url": f"/api/media/thumbnail/{thumb.name}" if thumb else None,
            "preview_url": _preview_url(
                _watch_folder_name(target, watch_paths),
                _relative_to_any(target, watch_paths),
                target.stat().st_mtime_ns,
            ),
            "width": w,
            "height": h,
        }
    )


def _drop_cache_if_unused(state: Any, cached: Path, media_id: str) -> None:
    """Delete a replaced cached image unless something plays it again."""
    # The cache is keyed by content: a duplicate file, or turning the photo
    # back, brings the same id back into the playlist.
    with _rotate_lock:
        if any(item.id == media_id for item in state.get_playlist()):
            return
        try:
            cached.unlink(missing_ok=True)
        except OSError:
            logger.debug("Could not drop stale cached image %s", cached, exc_info=True)


def _drop_cache_later(state: Any, cached: Path, media_id: str) -> None:
    timer = threading.Timer(_STALE_CACHE_GRACE_S, _drop_cache_if_unused, (state, cached, media_id))
    timer.daemon = True
    timer.start()


@media_bp.route("/cache/clear", methods=["POST"])
def clear_image_cache():
    """Clear all processed media caches.

    Deletes all files in cache/images, cache/thumbnails, and cache/videos.
    Clears the backend playlist and signals the frontend to reset its queue.
    The next folder scan will re-process source files from scratch.

    Returns:
        JSON: ``{"status": "ok", "deleted_files": N, "freed_bytes": B}``
    """
    state = current_app.config["METIXEL_STATE"]

    # Delete cache files, reset journal/playlist, and invalidate the
    # file-list cache (all handled by the media service).
    deleted_files, freed_bytes = clear_cache(state)

    # ── Signal frontend to reset its queue ──────────────────────────
    # The frontend watches playlist.json — an empty file triggers a
    # full queue reset.  The next folder-watcher scan will re-discover
    # source files, re-process them, and repopulate the playlist.
    ipc = current_app.config.get("METIXEL_IPC")
    if ipc is not None:
        from metixel.shared.ipc import ControlMessage

        ipc.send(ControlMessage(cmd="pause"))
        logger.debug(
            "Sent pause via IPC before cache clear — frontend will reset on empty playlist"
        )

    # ── Schedule services restart ────────────────────────────────────
    # Restart both services after a short delay so the HTTP response
    # is sent before the backend process is killed.  Uses a detached
    # subprocess so the restart survives the backend's own shutdown.
    # Because it bypasses schedule_sudo(), the pending restart is published
    # here: /api/health must report it, or the next API client races a backend
    # that is about to be replaced.
    mark_service_restart_scheduled(
        ["systemctl", "restart", "metixel-backend", "metixel-cage"],
        reason="media-cache-clear",
        delay=1.5,
    )
    subprocess.Popen(
        ["bash", "-c", "sleep 1.5 && sudo systemctl restart metixel-backend metixel-cage"],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    logger.info("Services restart scheduled (metixel-backend + metixel-cage)")

    return jsonify(
        {
            "status": "ok",
            "deleted_files": deleted_files,
            "freed_bytes": freed_bytes,
            "freed_mb": round(freed_bytes / (1024 * 1024), 2),
        }
    )
