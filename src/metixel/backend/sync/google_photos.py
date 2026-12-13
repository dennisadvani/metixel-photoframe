# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Google Photos synchronization client (public shared albums).

The frame mirrors **every configured Google Photos album, all of it**: the
user saves a share link per album, and every cycle re-reads each album through
:mod:`metixel.backend.sync.google_photos_album` and downloads what is new.
With strict sync on, photos removed from an album are removed from the frame
too, so each album's folder is an exact mirror of its album.

Each album mirrors into its own subfolder — ``album_<album_key>/`` under the
sync directory, the same convention Immich uses — keyed on Google's immutable
album id so renaming the album in Google Photos never renames the folder.
With strict sync, album folders that no configured row references (an edited
link, a removed row, a config rollback) are cleaned up, so the frame shows
exactly the configured albums and nothing else.

No Google account access is involved — no OAuth client, no tokens — only the
public share links.  (Google's Library API can no longer read user albums since
31 March 2025, and the Picker API only hands over a one-off snapshot of what a
person ticks, which cannot follow an album as it changes.)  The share page is
undocumented, so the reader is defensive and reports a clear error if Google
changes it.

Everything else mirrors :mod:`metixel.backend.sync.immich` — a background
thread on a poll interval, a sync directory under ``data/media/sync/``, live
progress and status files for the dashboard, cancellation, an optional mirror
("strict") mode, and per-album sub-results like Immich's album list.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import mimetypes
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests

from metixel.backend.ssl_manager import resolve_ca_path
from metixel.backend.state import StateManager
from metixel.backend.sync import google_photos_album as album
from metixel.backend.sync.prune import defer_busy_media
from metixel.shared.adapters import RequestsHttpGateway
from metixel.shared.paths import resolve_install_path, run_path
from metixel.shared.ports import HttpGateway, MediaPipeline

logger = logging.getLogger(__name__)

# ── Constants ───────────────────────────────────────────────────────────────

_REQUEST_TIMEOUT = (15.0, 120.0)  # (connect, read) seconds
_MAX_RETRIES = 3
_RETRY_DELAY = 5.0  # seconds between retries
#: Floor for the scheduled re-read, whatever the config says.
_MIN_POLL_INTERVAL = 60

#: Downloaded files are named ``gphoto_<digest>[<ext>]`` so the same album item
#: always maps to the same filename — an item already on disk is never fetched
#: twice.
_FILENAME_PREFIX = "gphoto_"
_DIGEST_CHARS = 16

#: Each album mirrors into its own ``album_<album_key>/`` subfolder under the
#: sync directory — the same convention Immich uses.  Keyed on Google's
#: immutable album id, so renaming the album in Google Photos never renames
#: the folder, and a future multi-album config can hold several side by side.
_ALBUM_DIR_PREFIX = "album_"

#: ``Content-Type`` → extension for the types Google actually serves.  Anything
#: else falls back to :mod:`mimetypes`, then to the item's media type.
_MIME_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "image/tiff": ".tif",
    "image/bmp": ".bmp",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/x-matroska": ".mkv",
    "video/webm": ".webm",
    "video/mpeg": ".mpg",
    "video/x-msvideo": ".avi",
}

# Runtime files under ``run_dir()`` — resolved through :func:`run_path` at call
# time so the writer (syncer) and the readers (web layer) always agree.
_SYNC_STATUS_FILE = "google_photos_sync_status.json"
_SYNC_PROGRESS_FILE = "google_photos_sync_progress.json"
_SYNC_CANCEL_FILE = "google_photos_sync_cancel"


def _album_dir_name(album_key: str, album_url: str) -> str:
    """Folder name for one album: ``album_<sanitised album_key>``.

    The album key is Google's immutable album id, so renaming the album in
    Google Photos never renames the folder (and never re-downloads it).  A
    missing key — only possible if the share page's format changed — falls
    back to a digest of the share URL, which is stable for the same link.
    Keys are filesystem-safe already; sanitise anyway and cap the length.
    """
    key = (album_key or "").strip()
    if not key:
        key = hashlib.blake2s((album_url or "").encode(), digest_size=8).hexdigest()
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", key)[:80]
    return _ALBUM_DIR_PREFIX + safe


def _parse_album_rows(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalise ``sync.google_photos`` into a list of album rows.

    Each row is ``{url, album_key, title}``.  Rows without a URL are dropped
    (nothing to sync); malformed entries are ignored rather than crashing the
    cycle.  The legacy single ``shared_album_url`` key is folded in as one row
    when ``albums`` is empty, so a config that never went through the load-time
    migration still syncs.
    """
    rows: list[dict[str, Any]] = []
    raw = cfg.get("albums")
    if isinstance(raw, list):
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            url = str(entry.get("url") or "").strip()
            if not url:
                continue
            rows.append(
                {
                    "url": url,
                    "album_key": str(entry.get("album_key") or "").strip(),
                    "title": str(entry.get("title") or "").strip(),
                }
            )
    if not rows:
        legacy = str(cfg.get("shared_album_url") or "").strip()
        if legacy:
            rows.append({"url": legacy, "album_key": "", "title": ""})
    return rows


def _sync_status_path() -> Path:
    return run_path(_SYNC_STATUS_FILE)


def _sync_progress_path() -> Path:
    return run_path(_SYNC_PROGRESS_FILE)


def _sync_cancel_path() -> Path:
    return run_path(_SYNC_CANCEL_FILE)


# ── Data classes ────────────────────────────────────────────────────────────


@dataclass
class AlbumSyncResult:
    """Outcome of mirroring one shared album within a sync cycle."""

    album_key: str = ""
    title: str = ""
    album_pages: int = 0
    #: False when this album's listing stopped before Google's last page;
    #: strict sync must then not delete anything for this album.
    complete: bool = True
    total_remote: int = 0
    downloaded: int = 0
    skipped: int = 0
    deleted: int = 0
    #: Prune candidates left in place this cycle because a worker is inside them.
    #: Not a failure: the next cycle removes them with nothing reading them.
    deferred: int = 0
    errors: list[str] = field(default_factory=list)
    success: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "album_key": self.album_key,
            "title": self.title,
            "album_pages": self.album_pages,
            "total_remote": self.total_remote,
            "downloaded": self.downloaded,
            "skipped": self.skipped,
            "deleted": self.deleted,
            "deferred": self.deferred,
            "errors": self.errors,
            "success": self.success,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AlbumSyncResult:
        """Build from a persisted dict, ignoring unknown keys."""
        return cls(
            **{
                k: v
                for k, v in data.items()
                if k in cls.__dataclass_fields__  # type: ignore[arg-type]
            }
        )


@dataclass
class SyncResult:
    """Outcome of a single sync cycle (one read of every configured album)."""

    started_at: float = 0.0
    finished_at: float = 0.0
    #: One entry per configured album attempted in this cycle, in order.
    albums: list[AlbumSyncResult] = field(default_factory=list)
    total_remote: int = 0
    downloaded: int = 0
    skipped: int = 0
    deleted: int = 0
    #: Files the prune left for the next cycle because the pipeline was still working on
    #: them (see :meth:`GooglePhotosSyncer._pipeline_busy`).
    deferred: int = 0
    errors: list[str] = field(default_factory=list)
    success: bool = False

    @property
    def duration_seconds(self) -> float:
        return self.finished_at - self.started_at

    def to_dict(self) -> dict[str, Any]:
        return {
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_seconds": round(self.duration_seconds, 1),
            "albums": [a.to_dict() for a in self.albums],
            "total_remote": self.total_remote,
            "downloaded": self.downloaded,
            "skipped": self.skipped,
            "deleted": self.deleted,
            "deferred": self.deferred,
            "errors": self.errors,
            "success": self.success,
        }


# ── GooglePhotosSyncer ──────────────────────────────────────────────────────


class GooglePhotosSyncer:
    """Mirrors configured Google Photos shared albums into the sync directory.

    Each album's files live in ``album_<album_key>/`` under the sync directory
    (the Immich convention), keyed on Google's immutable album id.

    Sync modes
    ----------
    * **Strict sync** (``strict_sync=True``, the default): each album's folder
      becomes an exact mirror of its album — files that are no longer in it
      are **deleted**, but only after a listing that reached the album's end.
      Album folders that no configured row references are removed too, so the
      frame shows exactly the configured albums.
    * **Pull-only** (``strict_sync=False``): album items missing from an
      album's folder are downloaded; everything already there is left alone.
    """

    def __init__(
        self,
        state: StateManager,
        http: HttpGateway | None = None,
        pipeline: MediaPipeline | None = None,
    ) -> None:
        self._state = state
        self._http = http if http is not None else RequestsHttpGateway()
        #: The optimisation pipeline, when one is running in this process.  A strict prune
        #: asks it what it is reading before unlinking anything (see _pipeline_busy); with
        #: nothing injected the prune deletes what it finds, as before.
        self._pipeline = pipeline
        self._reload_config()
        self._running: bool = False
        self._last_result: SyncResult | None = None
        self._sync_lock = threading.Lock()
        self._syncing: bool = False
        self._cancel_requested: bool = False

    # -- Public API -----------------------------------------------------------

    def run(self) -> None:
        """Main loop — re-reads the album on the configured interval."""
        self._running = True
        logger.info(
            "Google Photos syncer started (interval: %ds, strict: %s, configured: %s)",
            self._poll_interval,
            self._strict_sync,
            self.is_configured(),
        )

        while self._running:
            try:
                self._reload_config()
                if not self._enabled or not self.is_configured():
                    logger.debug("Google Photos sync disabled or unconfigured — skipping cycle")
                elif self._syncing:
                    logger.debug("Previous sync still in progress — skipping this cycle")
                else:
                    self._sync()
            except requests.exceptions.ConnectionError:
                logger.warning("Google Photos unreachable — will retry")
            except requests.exceptions.Timeout:
                logger.warning("Google Photos request timed out — will retry")
            except Exception:
                logger.exception("Google Photos sync error")

            # Sleep in 5-second chunks so config changes are picked up promptly.
            remaining = self._poll_interval
            while self._running and remaining > 0:
                chunk = min(5, remaining)
                time.sleep(chunk)
                remaining -= chunk

    def stop(self) -> None:
        """Signal the sync loop to stop."""
        self._running = False

    def cancel(self) -> None:
        """Request cancellation of the running sync cycle (safe from any thread)."""
        with self._sync_lock:
            self._cancel_requested = True
        with contextlib.suppress(OSError):
            _sync_cancel_path().write_text("1")
        logger.info("Google Photos sync cancellation requested")

    def _is_cancel_requested(self) -> bool:
        """Thread-safe read of the cancellation flag."""
        with self._sync_lock:
            return self._cancel_requested

    def sync_once(self) -> SyncResult:
        """Sync the album synchronously (manual trigger)."""
        self._reload_config()
        if self._syncing:
            logger.warning("Google Photos sync already in progress — skipping manual trigger")
            result = SyncResult(started_at=time.time(), finished_at=time.time())
            result.errors.append("Sync already in progress")
            return result
        return self._sync()

    def get_last_result(self) -> SyncResult | None:
        """Return the result of the most recent sync, if any."""
        try:
            status_path = _sync_status_path()
            if status_path.is_file():
                with open(status_path) as f:
                    data = json.load(f)
                if (
                    self._last_result is None
                    or data.get("finished_at", 0) > self._last_result.finished_at
                ):
                    fields = SyncResult.__dataclass_fields__  # type: ignore[attr-defined]
                    albums = [
                        AlbumSyncResult.from_dict(a)
                        for a in (data.get("albums") or [])
                        if isinstance(a, dict)
                    ]
                    result = SyncResult(
                        **{
                            k: v
                            for k, v in data.items()
                            if k in fields and k != "albums"  # type: ignore[arg-type]
                        }
                    )
                    result.albums = albums
                    self._last_result = result
        except (OSError, json.JSONDecodeError, TypeError):
            pass
        return self._last_result

    def is_configured(self) -> bool:
        """True when at least one shared-album row is set."""
        return bool(self._albums)

    @property
    def is_syncing(self) -> bool:
        """True while a sync cycle is in flight."""
        return self._syncing

    # -- Config helpers -------------------------------------------------------

    def _reload_config(self) -> None:
        """Refresh config from the state manager (handles hot-reload).

        A no-op while a sync is running: the web routes and the daemon share
        this instance and the dashboard polls every 1.5 s, so reloading
        mid-cycle would switch the album or sync folder under downloads (and
        strict deletes) that are already in flight.  The next cycle picks the
        change up.
        """
        if getattr(self, "_syncing", False):
            return
        config = self._state.config
        cfg = config.sync.get("google_photos") or {}
        self._enabled: bool = cfg.get("enabled", False)
        self._albums: list[dict[str, Any]] = _parse_album_rows(cfg)
        self._strict_sync: bool = cfg.get("strict_sync", True)
        try:
            interval = int(cfg.get("poll_interval_seconds", 21600))
        except (TypeError, ValueError):
            interval = 21600
        # A zero/negative interval would re-read the album back-to-back.
        self._poll_interval: int = max(_MIN_POLL_INTERVAL, interval)
        self._sync_dir_setting: str = str(cfg.get("sync_dir") or "media/sync/google_photos/")
        self._sync_dir = resolve_install_path(Path(self._sync_dir_setting))
        # Optional CA certificate (uploaded via System → Security → HTTPS)
        # for endpoints with a self-signed / private-CA certificate.
        # None = system trust.
        self._ssl_verify: str | None = resolve_ca_path(cfg.get("ssl_ca_cert"))
        # Opt-in: skip TLS verification entirely (verify=False).  Default
        # False — Google endpoints always verify unless the user relaxes it.
        self._ssl_relaxed: bool = bool(cfg.get("ssl_relaxed", False))

    # -- Sync logic -----------------------------------------------------------

    def _sync(self) -> SyncResult:
        """Perform one sync cycle, guarding against overlapping runs."""
        # ── Network connectivity gate ─────────────────────────────────
        try:
            from metixel.backend.network_manager import is_connected
        except ImportError:
            pass  # Non-Linux / dev environment — assume connected.
        else:
            if not is_connected():
                logger.info("No network connectivity — skipping Google Photos sync cycle")
                result = SyncResult(started_at=time.time(), finished_at=time.time())
                result.errors.append("No network connectivity")
                self._persist_result(result)
                return result

        with self._sync_lock:
            if self._syncing:
                logger.warning("Google Photos sync already in progress — aborting duplicate")
                result = SyncResult(started_at=time.time(), finished_at=time.time())
                result.errors.append("Sync already in progress")
                return result
            self._syncing = True
            self._cancel_requested = False
            with contextlib.suppress(OSError):
                _sync_cancel_path().unlink(missing_ok=True)

        try:
            return self._do_sync()
        finally:
            self._syncing = False
            self._clear_progress()

    def _do_sync(self) -> SyncResult:
        """Read every configured album and download whatever is missing."""
        result = SyncResult(started_at=time.time())
        logger.info("=== Google Photos sync cycle starting ===")
        self._write_progress("starting", 0, 0, "", "")

        if not self.is_configured():
            return self._fail(result, "No Google Photos shared album link is set")

        # Album keys this cycle proved belong to a configured row — the
        # orphan-folder cleanup protects these plus every saved row's key.
        resolved_keys: set[str] = set()
        multi = len(self._albums) > 1
        for index, album_row in enumerate(self._albums, start=1):
            if self._is_cancel_requested():
                break
            album_result = self._sync_one_album(album_row, index, len(self._albums), resolved_keys)
            result.albums.append(album_result)
            result.total_remote += album_result.total_remote
            result.downloaded += album_result.downloaded
            result.skipped += album_result.skipped
            result.deleted += album_result.deleted
            result.deferred += album_result.deferred
            prefix = f"{album_result.title or album_result.album_key}: " if multi else ""
            result.errors.extend(prefix + e for e in album_result.errors)

        cancelled = self._is_cancel_requested()
        if cancelled and "Cancelled by user" not in result.errors:
            result.errors.append("Cancelled by user")

        if result.downloaded:
            self._ensure_watch_path()

        # Orphan cleanup last, and only after EVERY album was read to its end:
        # a partly-read album means the cycle cannot prove what the frame
        # should keep, so nothing is deleted anywhere.
        if (
            self._strict_sync
            and not cancelled
            and len(result.albums) == len(self._albums)
            and all(a.complete for a in result.albums)
        ):
            self._write_progress("cleaning", 0, 0, "", "")
            self._remove_orphan_album_dirs(resolved_keys, result)

        return self._finish(result, cancelled=cancelled)

    def _sync_one_album(
        self,
        album_row: dict[str, Any],
        index: int,
        total: int,
        resolved_keys: set[str],
    ) -> AlbumSyncResult:
        """Mirror one configured album.  Never raises — errors land on the
        result, and one album's failure never aborts the others."""
        url = str(album_row.get("url") or "")
        res = AlbumSyncResult(
            album_key=str(album_row.get("album_key") or ""),
            title=str(album_row.get("title") or ""),
        )
        where = f"[album {index}/{total}]"
        logger.info("Google Photos %s reading %s", where, url)

        def _progress(count: int, pages: int) -> None:
            self._write_progress(
                "fetching_album", 0, count, f"{count} photos · page {pages}", res.title or url
            )

        try:
            # Relaxed verification (verify=False) takes precedence over a CA
            # selection — same rule as _verify_kwargs().
            get_text, post_form = album.make_default_transport(
                False if self._ssl_relaxed else self._ssl_verify
            )
            listing = album.fetch_album(
                url,
                get_text=get_text,
                post_form=post_form,
                on_progress=_progress,
                should_cancel=self._is_cancel_requested,
            )
        except album.SharedAlbumError as e:
            # Unknown completeness: the orphan cleanup must not run either.
            res.complete = False
            res.errors.append(str(e))
            res.success = False
            return res
        except requests.exceptions.RequestException as e:
            res.complete = False
            res.errors.append(f"Could not read the shared album: {e}")
            res.success = False
            return res

        res.album_key = str(listing.get("album_key") or res.album_key)
        res.title = str(listing.get("title") or res.title)
        res.album_pages = int(listing.get("pages") or 0)
        res.complete = bool(listing.get("complete", not listing.get("truncated")))
        items: list[dict[str, Any]] = list(listing.get("items") or [])
        res.total_remote = len(items)
        logger.info(
            "Google Photos %s shared album '%s' holds %d item(s) across %d page(s)%s",
            where,
            res.title,
            len(items),
            res.album_pages,
            " (truncated)" if listing.get("truncated") else "",
        )
        if listing.get("truncated"):
            res.errors.append(
                f"Only the first {len(items)} photos could be read — "
                "the album is larger than Metixel's page limit, or Google stopped paging"
            )
        if self._is_cancel_requested():
            res.success = not res.errors
            return res

        # Protect this album's folder from the orphan cleanup below — by its
        # RESOLVED suffix, so a row whose key is still unknown (and whose
        # folder is therefore the URL-digest fallback) is protected too.
        resolved_keys.add(_album_dir_name(res.album_key, url)[len(_ALBUM_DIR_PREFIX) :])
        self._remember_album_identity(album_row, res)

        return self._download_album(res, items, url)

    def _remember_album_identity(self, album_row: dict[str, Any], res: AlbumSyncResult) -> None:
        """Persist the resolved album key/title onto the saved row.

        The key names the album's subfolder and is what the orphan-folder
        cleanup and remove-album match on, so a row that never went through
        the save flow (the legacy single-link migration, a hand-edited config)
        gets it on its first successful sync.  The write happens only when the
        value actually changes — once per album in its lifetime, never
        per-cycle — and a failure here is a convenience loss, not a sync
        failure.
        """
        url = str(album_row.get("url") or "")
        row_key = str(album_row.get("album_key") or "")
        row_title = str(album_row.get("title") or "")
        if res.album_key == row_key and (not res.title or res.title == row_title):
            return
        try:
            rows = _parse_album_rows(self._state.config.sync.get("google_photos") or {})
            changed = False
            for row in rows:
                if row["url"] != url:
                    continue
                if res.album_key:
                    row["album_key"] = res.album_key
                if res.title:
                    row["title"] = res.title
                changed = True
            if not changed:
                return
            self._state.update_config("sync", {"google_photos": {"albums": rows}})
            logger.info("Stored the resolved album key/title for %s", url)
        except Exception:  # noqa: BLE001 — a convenience, never a sync failure
            logger.warning("Could not store the resolved album identity for %s", url)

    # -- Download ------------------------------------------------------------

    def _download_album(
        self, res: AlbumSyncResult, items: list[dict[str, Any]], url: str
    ) -> AlbumSyncResult:
        """Download the missing items into the album's folder, then apply strict mode.

        Files are matched by *stem* (``gphoto_<digest>``) rather than full
        filename, because the real file type is only known once the download
        responds — so the extension cannot be part of the identity of an item.
        """
        album_dir = self._sync_dir / _album_dir_name(res.album_key, url)
        remote_map: dict[str, dict[str, Any]] = {self._stem_for(item): item for item in items}
        try:
            self._sync_dir.mkdir(parents=True, exist_ok=True)
            album_dir.mkdir(parents=True, exist_ok=True)
            self._migrate_flat_files(album_dir, set(remote_map))
            # Only files this syncer wrote are ours to match or delete: the
            # folder is user-configurable, and strict sync must never remove
            # someone's own uploads from it.
            local_names = [
                e.name
                for e in album_dir.iterdir()
                if e.is_file() and e.name.startswith(_FILENAME_PREFIX)
            ]
        except OSError as e:
            res.errors.append(f"Local directory error: {e}")
            res.success = False
            return res

        local_by_stem: dict[str, list[str]] = {}
        for name in local_names:
            local_by_stem.setdefault(Path(name).stem, []).append(name)

        to_download = sorted(set(remote_map) - set(local_by_stem))
        download_total = len(to_download)
        logger.info(
            "Google Photos '%s': local=%d, remote=%d, to download=%d",
            res.title,
            len(local_by_stem),
            res.total_remote,
            download_total,
        )

        downloaded = 0
        for stem in to_download:
            if self._is_cancel_requested():
                res.errors.append("Cancelled by user")
                logger.info(
                    "Google Photos sync cancelled — %d/%d downloaded", downloaded, download_total
                )
                break
            self._write_progress("downloading", download_total, downloaded, stem, res.title or url)
            try:
                self._download_item(remote_map[stem], stem, album_dir)
                res.downloaded += 1
                downloaded += 1
            except Exception as e:  # noqa: BLE001 — reported, never fatal
                logger.error("Failed to download %s: %s", stem, e)
                res.errors.append(f"Download failed for {stem}: {e}")
                self._write_progress(
                    "downloading", download_total, downloaded, f"{stem} — FAILED", res.title or url
                )

        # "Already here" is what was found on disk — never items a cancel
        # left unattempted.
        res.skipped = len(remote_map) - download_total

        # ── Strict (mirror) mode, scoped to this album's folder ─────────
        if self._strict_sync and not res.complete:
            # Deleting against a partial listing would remove every photo
            # beyond the pages that were read.
            logger.warning("Strict sync skipped — the shared album was only partly read")
            res.errors.append(
                "Strict sync skipped this cycle: the album was only partly read, "
                "so nothing was deleted"
            )
        elif self._strict_sync and not self._is_cancel_requested():
            self._write_progress("cleaning", 0, 0, "", res.title or url)
            doomed = [
                album_dir / name
                for stem in sorted(set(local_by_stem) - set(remote_map))
                for name in local_by_stem[stem]
            ]
            busy = self._pipeline_busy(doomed, res)
            for path in doomed:
                if self._is_cancel_requested():
                    break
                if path in busy:
                    continue  # a worker has this file open — the next cycle prunes it
                try:
                    path.unlink()
                    logger.info("Deleted (no longer in the shared album): %s", path.name)
                    res.deleted += 1
                except OSError as e:
                    logger.error("Failed to delete %s: %s", path.name, e)
                    res.errors.append(f"Delete failed for {path.name}: {e}")

        res.success = not res.errors
        return res

    def _migrate_flat_files(self, album_dir: Path, stems: set[str]) -> None:
        """Move pre-subfolder ``gphoto_*`` downloads into the album folder.

        Older versions downloaded flat into the sync directory.  A flat file
        belongs to the album whose listing contains its stem, so attribution
        is exact even with several albums configured; moving (not
        re-downloading) keeps an album already on the frame from being fetched
        a second time after the upgrade.  A file already present in the album
        folder wins — the flat copy is redundant.  Flat files matching no
        album's listing are left in place.
        """
        try:
            entries = list(self._sync_dir.iterdir())
        except OSError:
            return  # the caller's mkdir/scan reports directory problems
        for entry in entries:
            if not (entry.is_file() and entry.name.startswith(_FILENAME_PREFIX)):
                continue
            if entry.stem not in stems:
                continue
            target = album_dir / entry.name
            try:
                if target.exists():
                    entry.unlink()  # the album-folder copy wins
                else:
                    entry.replace(target)
                logger.info("Moved legacy flat download into the album folder: %s", entry.name)
            except OSError as e:
                logger.warning("Could not move %s into the album folder: %s", entry.name, e)

    def _pipeline_busy(
        self,
        candidates: list[Path],
        result: SyncResult | AlbumSyncResult,
    ) -> set[Path]:
        """Split prune candidates into what the frame is reading, and the rest.

        The mechanism — and what it costs when a prune ignores it — is documented in
        :mod:`metixel.backend.sync.prune`.  Returns the paths to leave in place this cycle;
        the next one, seconds later, removes them with nothing reading them.
        """
        busy, deferred = defer_busy_media(self._pipeline, candidates, label="Google Photos prune")
        result.deferred += deferred
        return busy

    def _remove_orphan_album_dirs(self, resolved_keys: set[str], result: SyncResult) -> None:
        """Delete album folders that no configured row references.

        A folder survives when its key belongs to a saved row or was proven
        this cycle.  Anything else — an edited link's
        old album, a rolled-back config — is a remnant the frame should not
        show.  Only folders holding nothing but this syncer's own files are
        removed; a folder containing anything else is left in place and
        reported, never deleted.
        """
        protected = {
            _album_dir_name(key, "")[len(_ALBUM_DIR_PREFIX) :]
            for key in {str(r.get("album_key") or "") for r in self._albums}
        }
        protected.discard("")
        protected |= resolved_keys
        try:
            entries = sorted(self._sync_dir.iterdir())
        except OSError as e:
            result.errors.append(f"Could not list the sync directory: {e}")
            return
        for entry in entries:
            if self._is_cancel_requested():
                break
            if not (entry.is_dir() and entry.name.startswith(_ALBUM_DIR_PREFIX)):
                continue
            if entry.name[len(_ALBUM_DIR_PREFIX) :] in protected:
                continue
            try:
                children = list(entry.iterdir())
            except OSError as e:
                result.errors.append(f"Could not read orphan album folder {entry.name}: {e}")
                continue
            foreign = [
                c
                for c in children
                if not (
                    c.is_file()
                    and (
                        c.name.startswith(_FILENAME_PREFIX)
                        or c.name.startswith("." + _FILENAME_PREFIX)
                    )
                )
            ]
            if foreign:
                logger.warning(
                    "Leaving orphan album folder in place — it holds files this "
                    "syncer did not write: %s",
                    entry.name,
                )
                continue
            busy = self._pipeline_busy(children, result)
            for c in children:
                if self._is_cancel_requested():
                    break
                if c in busy:
                    continue  # a worker has this file open — the next cycle takes it
                try:
                    c.unlink()
                    logger.info("Deleted (no configured album references it): %s", c.name)
                    result.deleted += 1
                except OSError as e:
                    logger.error("Failed to delete %s: %s", c.name, e)
                    result.errors.append(f"Delete failed for {c.name}: {e}")
            if busy:
                # Nothing to gain from attempting the removal: the folder really is not
                # empty yet.  Saying so at INFO keeps this out of the failure column — the
                # next cycle, seconds later, finds these files idle and removes the folder.
                logger.info(
                    "Album folder %s stays for now — %d file(s) are still being processed",
                    entry.name,
                    len(busy),
                )
            elif not self._is_cancel_requested():
                self._remove_empty_album_dir(entry, result)

    def _remove_empty_album_dir(self, entry: Path, result: SyncResult) -> None:
        """Remove an album folder this syncer has emptied — and say so if it cannot.

        Deleting the photos is only half the job.  The empty ``album_*`` folder is what
        the Media page lists and what the next cycle's scan walks, so a leftover is
        indistinguishable from an album that still has media in it.

        The folder is re-listed rather than trusted: an entry can appear while the prune
        runs (a download's ``.gphoto_*.tmp`` from a cycle that overlapped it, or one a
        cancelled download abandoned).  Those are files this syncer wrote, so they go too
        and the removal is tried again.  Anything else in the way is left alone and
        reported — but a failure to remove is now an outcome the sync actually reports,
        instead of a suppressed error that leaves a stale folder behind with nothing in the
        log to explain it.

        A folder this syncer has *just* emptied can also refuse removal for a moment without
        anything being wrong.  A file unlinked while something on this device still has it
        open does not leave the directory until that handle closes — on a network-mounted
        data tree the client renames it aside, inside the same folder, instead of removing
        it.  So the removal gets a few attempts, with a sweep for this syncer's own leftovers
        and half a second between them, before anything is called a failure.
        """
        for attempt in (1, 2, 3):
            try:
                entry.rmdir()
                return
            except FileNotFoundError:
                return  # somebody else removed it — that is the outcome we wanted
            except OSError as e:
                if attempt == 3:
                    blockers = self._folder_blockers(entry)
                    logger.warning(
                        "Album folder %s is still in place: %s — it still holds: %s",
                        entry.name,
                        e,
                        blockers,
                    )
                    result.errors.append(
                        f"Could not remove album folder {entry.name}: {e} (holds: {blockers})"
                    )
                    return
                try:
                    stragglers = [
                        c
                        for c in entry.iterdir()
                        if c.name.startswith(_FILENAME_PREFIX)
                        or c.name.startswith("." + _FILENAME_PREFIX)
                    ]
                except OSError:
                    continue
                for c in stragglers:
                    with contextlib.suppress(OSError):
                        c.unlink()
                        logger.info(
                            "Deleted (left behind mid-prune): %s",
                            c.name,
                        )
                        result.deleted += 1
                time.sleep(0.5)  # a handle on its way closed releases the folder

    def _folder_blockers(self, entry: Path) -> str:
        """Name whatever is standing in the way of removing a folder.

        A failure to remove a folder used to be suppressed, which is why this case took
        several runs to characterise at all: the photos were gone, the folder stayed, and
        nothing in the log said why.  Naming the leftovers makes the difference visible —
        a download temp this syncer abandoned, a folder someone else put in the way, or a
        file appearing while the prune was running.
        """
        try:
            children = list(entry.iterdir())
        except OSError as e:
            return f"could not list the folder: {e}"
        if not children:
            return "nothing — the folder changed while it was being removed"
        named = ", ".join(f"{c.name}{' [dir]' if c.is_dir() else ''}" for c in children[:8])
        if len(children) > 8:
            named += f", +{len(children) - 8} more"
        return named

    def _finish(self, result: SyncResult, *, cancelled: bool = False) -> SyncResult:
        """Stamp, log and persist a completed cycle."""
        result.success = not result.errors
        result.finished_at = time.time()
        logger.info(
            "=== Google Photos sync complete: %d downloaded, %d skipped, "
            "%d deleted, %d errors (%.1fs) ===",
            result.downloaded,
            result.skipped,
            result.deleted,
            len(result.errors),
            result.duration_seconds,
        )
        self._last_result = result
        self._persist_result(result)
        self._write_progress("cancelled" if cancelled else "complete", 0, 0, "")
        return result

    def _fail(self, result: SyncResult, message: str) -> SyncResult:
        """Record *message* as the reason this cycle could not run."""
        result.errors.append(message)
        result.finished_at = time.time()
        result.success = False
        logger.warning("Google Photos sync aborted: %s", message)
        self._write_progress("error", 0, 0, message)
        self._last_result = result
        self._persist_result(result)
        return result

    def _download_item(self, item: dict[str, Any], stem: str, album_dir: Path) -> Path:
        """Download one album item into the album folder as ``<stem><ext>``.

        Streams to a temp file and renames atomically, so an interrupted
        download never leaves a half-written photo for the frame to render.
        The share page carries no MIME type, so the extension comes from the
        download's own ``Content-Type``.

        Returns the path written.
        """
        base_url = str(item.get("base_url") or "")
        if not base_url:
            raise RuntimeError("item has no download URL")

        is_video = bool(item.get("is_video"))
        # ``=d`` fetches the original bytes (EXIF intact); videos use ``=dv``.
        url = base_url + ("=dv" if is_video else "=d")

        album_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = album_dir / f".{stem}.tmp"
        self._check_disk_space(tmp_path)

        try:
            content_type = self._download_with_retries(url, tmp_path, stem)
            final_path = album_dir / (stem + _extension_for(content_type, is_video))
            os.replace(tmp_path, final_path)
            logger.info("Downloaded: %s (%d bytes)", final_path.name, final_path.stat().st_size)
            return final_path
        finally:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)

    def _verify_kwargs(self) -> dict[str, Any]:
        """TLS verification kwargs for media downloads.

        ``{"verify": False}`` when the user opted into relaxed verification
        (takes precedence over any CA selection); ``{"verify": <path>}`` when
        a CA certificate is selected; empty otherwise (system trust — and so
        the port fakes in tests are never called with an unexpected kwarg).
        """
        if getattr(self, "_ssl_relaxed", False):
            return {"verify": False}
        if getattr(self, "_ssl_verify", None):
            return {"verify": self._ssl_verify}
        return {}

    def _download_with_retries(self, url: str, tmp_path: Path, stem: str) -> str:
        """Stream *url* into *tmp_path*; returns the response ``Content-Type``.

        A public shared album's media URLs need no credentials, only a
        browser-ish User-Agent.
        """
        headers = {"Accept": "application/octet-stream", "User-Agent": album.USER_AGENT}
        for attempt in range(1, _MAX_RETRIES + 1):
            try:
                with self._http.get(
                    url,
                    headers=headers,
                    stream=True,
                    timeout=_REQUEST_TIMEOUT,
                    **self._verify_kwargs(),
                ) as r:
                    if r.status_code in (401, 403):
                        raise RuntimeError(
                            f"Google refused the download (HTTP {r.status_code}) — "
                            "the shared album link may have been turned off"
                        )
                    r.raise_for_status()

                    content_type = ""
                    getter = getattr(r, "headers", None)
                    if getter is not None:
                        content_type = str(getter.get("Content-Type") or "")
                    # An HTML body here is a sign-in or error page, not media —
                    # writing it would put a broken "photo" in the library.
                    if content_type.split(";")[0].strip().lower().startswith("text/"):
                        raise RuntimeError(
                            f"Google returned {content_type.split(';')[0]} instead of media"
                        )

                    with open(tmp_path, "wb") as f:
                        for chunk in r.iter_content(chunk_size=65536):
                            if chunk:
                                f.write(chunk)
                        f.flush()
                        os.fsync(f.fileno())

                return content_type

            except requests.exceptions.HTTPError as e:
                status = e.response.status_code if e.response is not None else 0
                if attempt >= _MAX_RETRIES:
                    raise
                logger.warning(
                    "HTTP %s downloading %s, retry %d/%d in %ds",
                    status,
                    stem,
                    attempt,
                    _MAX_RETRIES,
                    _RETRY_DELAY,
                )
                time.sleep(_RETRY_DELAY)

            except requests.exceptions.Timeout as e:
                if attempt >= _MAX_RETRIES:
                    raise RuntimeError(
                        f"Timeout downloading {stem} after {_MAX_RETRIES} attempts"
                    ) from e
                logger.warning(
                    "Timeout downloading %s, retry %d/%d in %ds",
                    stem,
                    attempt,
                    _MAX_RETRIES,
                    _RETRY_DELAY,
                )
                time.sleep(_RETRY_DELAY)

            except requests.exceptions.ConnectionError as e:
                if attempt >= _MAX_RETRIES:
                    raise RuntimeError(
                        f"Connection failed for {stem} after {_MAX_RETRIES} attempts"
                    ) from e
                logger.warning(
                    "Connection error downloading %s, retry %d/%d in %ds",
                    stem,
                    attempt,
                    _MAX_RETRIES,
                    _RETRY_DELAY * 2,
                )
                time.sleep(_RETRY_DELAY * 2)

        # Every branch above returns or raises; this is a safety net.
        raise RuntimeError(f"Download failed for {stem} after {_MAX_RETRIES} attempts")

    # -- Helpers --------------------------------------------------------------

    @staticmethod
    def _stem_for(item: dict[str, Any]) -> str:
        """Build the deterministic on-disk *stem* for an album item.

        ``gphoto_<digest of the media key>`` — the digest keeps the name short
        and unique (Google's keys are long and contain characters that are
        awkward in filenames).  Because it derives only from the media key, an
        item already on disk is never fetched twice — which is also why the
        extension is deliberately *not* part of it: the real file type only
        arrives with the download.
        """
        media_key = str(item.get("media_key") or "")
        digest = hashlib.blake2s(media_key.encode(), digest_size=8).hexdigest()[:_DIGEST_CHARS]
        return _FILENAME_PREFIX + digest

    def _ensure_watch_path(self) -> None:
        """Add the sync directory to the local watch paths if it is missing.

        Without this, a frame upgraded from an older config downloads photos
        that the folder watcher never looks at — the user sees a successful
        sync and an unchanged slideshow.
        """
        try:
            config = self._state.config
            local = config.sync.get("local") or {}
            watch_paths = list(local.get("watch_paths") or [])
            target = self._sync_dir.resolve()
            for entry in watch_paths:
                existing = str((entry or {}).get("path") or "")
                if not existing:
                    continue
                with contextlib.suppress(OSError):
                    if resolve_install_path(Path(existing)).resolve() == target:
                        return
            watch_paths.append({"path": self._sync_dir_setting, "enabled": True})
            self._state.update_config("sync", {"local": {"watch_paths": watch_paths}})
            logger.info(
                "Added the Google Photos sync folder to the local watch paths: %s",
                self._sync_dir_setting,
            )
        except Exception:  # noqa: BLE001 — a convenience, never a sync failure
            logger.warning("Could not add the Google Photos sync folder to the watch paths")

    def _check_disk_space(self, target_path: Path) -> None:
        """Raise ``OSError`` if the target volume has less than 50 MB free."""
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            free_bytes = shutil.disk_usage(target_path.parent).free
            min_free = 50 * 1024 * 1024  # 50 MB
            if free_bytes < min_free:
                raise OSError(
                    f"Insufficient disk space: {free_bytes / (1024**2):.1f} MB free "
                    f"(need at least {min_free / (1024**2):.0f} MB)"
                )
        except OSError as e:
            if "Insufficient" in str(e):
                raise
            # If statvfs fails, proceed anyway (e.g. network share).

    def _persist_result(self, result: SyncResult) -> None:
        """Write the sync result to the status file for the web dashboard."""
        try:
            status_path = _sync_status_path()
            status_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = status_path.with_name(status_path.name + ".tmp")
            with open(tmp, "w") as f:
                json.dump(result.to_dict(), f, indent=2)
            os.replace(tmp, status_path)
        except OSError:
            logger.debug("Could not write sync status file — /run/metixel unavailable?")

    def _write_progress(
        self, phase: str, total: int, processed: int, current_file: str, album: str = ""
    ) -> None:
        """Write a live progress snapshot for the web dashboard to poll."""
        try:
            progress_path = _sync_progress_path()
            progress_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = progress_path.with_name(progress_path.name + ".tmp")
            data = {
                "phase": phase,
                "total": total,
                "processed": processed,
                "current_file": current_file,
                "album": album,
                "syncing": self._syncing,
                "timestamp": time.time(),
            }
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, progress_path)
        except OSError:
            pass

    def _clear_progress(self) -> None:
        """Remove the live progress file."""
        with contextlib.suppress(OSError):
            _sync_progress_path().unlink(missing_ok=True)


# ── Module helpers ──────────────────────────────────────────────────────────


def probe_shared_album(
    url: str,
    *,
    get_text: Any = None,
    post_form: Any = None,
    ssl_ca_cert: str | None = None,
    ssl_relaxed: bool = False,
) -> dict[str, Any]:
    """Check that a shared-album URL can be read, without syncing it.

    Only the album page itself is read (no continuation pages), so this stays
    quick on a huge album.  It always answers rather than raising, so an
    upstream failure never looks like the dashboard's own backend failing.

    ``ssl_ca_cert`` optionally names an uploaded CA certificate to verify the
    endpoint with (self-signed / private-CA setups); ``ssl_relaxed`` skips
    verification entirely (the per-source "relax" opt-in, which takes
    precedence).  Both are ignored when the caller already supplied explicit
    ``get_text``/``post_form`` callables.
    """
    url = (url or "").strip()
    if not url:
        return {"ok": False, "error": "Paste the album's share link first"}
    if not album.is_album_url(url):
        return {
            "ok": False,
            "error": (
                "That doesn't look like a Google Photos share link — expected "
                "https://photos.google.com/share/… or https://photos.app.goo.gl/…"
            ),
        }

    if get_text is None and post_form is None and (ssl_relaxed or ssl_ca_cert):
        if ssl_relaxed:
            get_text, post_form = album.make_default_transport(False)
        else:
            ca_path = resolve_ca_path(ssl_ca_cert)
            if ca_path is None:
                return {
                    "ok": False,
                    "error": (
                        f"CA certificate '{ssl_ca_cert}' is no longer available — re-select it"
                    ),
                }
            get_text, post_form = album.make_default_transport(ca_path)

    try:
        listing = album.fetch_album(url, max_pages=1, get_text=get_text, post_form=post_form)
    except album.SharedAlbumError as e:
        return {"ok": False, "error": str(e)}
    except requests.exceptions.ConnectionError:
        return {"ok": False, "error": "Could not reach Google — check the network."}
    except requests.exceptions.Timeout:
        return {"ok": False, "error": "Connection to Google timed out."}
    except Exception as e:  # noqa: BLE001 — a probe must always answer
        return {"ok": False, "error": str(e)}

    count = len(listing.get("items") or [])
    title = str(listing.get("title") or "")
    more = bool(listing.get("truncated"))
    message = (
        f"Read “{title}” — {count} photo(s) on the first page"
        if title
        else (f"Read the album — {count} photo(s) on the first page")
    )
    if more:
        message += "; the rest will be paged in on sync"
    return {
        "ok": True,
        "message": message,
        "count": count,
        "title": title,
        # The immutable album id — the UI stores it on the saved row so the
        # folder (album_<album_key>/) and removal are deterministic.
        "album_key": str(listing.get("album_key") or ""),
        "has_more_pages": more,
    }


def _extension_for(content_type: str, is_video: bool) -> str:
    """Pick a file extension from a download's ``Content-Type``.

    Only image/video types are trusted; a generic ``application/octet-stream``
    (which the request's ``Accept`` header invites) would otherwise become
    ``.bin``, a file the slideshow ignores.
    """
    mime = (content_type or "").split(";")[0].strip().lower()
    if mime in _MIME_EXTENSIONS:
        return _MIME_EXTENSIONS[mime]
    if mime.startswith(("image/", "video/")):
        guessed = mimetypes.guess_extension(mime)
        if guessed:
            return ".jpg" if guessed == ".jpe" else guessed
    return ".mp4" if is_video else ".jpg"
