# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Functional tests: Google Photos shared-album sync.

These run ON the Pi against the RUNNING backend.  They verify the Google
Photos integration end-to-end against a REAL public shared album: the share
link is readable (the canary for "Google changed the undocumented share
page"), a sync cycle downloads the album into the local sync directory, and
— with a second album configured — strict sync mirrors the album (switching
albums deletes the first album's files).

The tests require a shared-album link in ``functional/.env``:

    METIXEL_TEST_GPHOTOS_ALBUM_URL=https://photos.app.goo.gl/xxxxxxxx
    METIXEL_TEST_GPHOTOS_ALBUM_URL_2=https://photos.app.goo.gl/yyyyyyyy  (optional)

Use a SMALL album (a handful of photos, a few MB) — the suite polls Google's
live share page and should not invite rate limiting.  If the link is missing
the suite skips (it cannot run without a real album).

The ``/api/google-photos/*`` endpoints use the RUNNING backend's config (not
the ``.env`` value directly), so the tests configure the backend via
``PUT /api/config/sync`` first and restore the original settings after.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest
from conftest import parse_json_object, wait_for_pipeline_idle

logger = logging.getLogger(__name__)

pytestmark = pytest.mark.functional

BACKEND_PORT = 8080
BASE = f"http://127.0.0.1:{BACKEND_PORT}"

#: How long to wait for a sync cycle to finish.  The test album should be a
#: handful of photos, so this is generous headroom rather than a long wait —
#: a cycle that needs this long is already suspicious.
_SYNC_WAIT = 300


def _api_get(path: str) -> dict:
    with urllib.request.urlopen(f"{BASE}{path}", timeout=10) as resp:
        return parse_json_object(resp.read())


def _api_post(path: str, payload: dict) -> dict:
    req = urllib.request.Request(
        f"{BASE}{path}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return parse_json_object(resp.read())


def _api_put(path: str, payload: dict) -> dict:
    req = urllib.request.Request(
        f"{BASE}{path}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="PUT",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return parse_json_object(resp.read())


def _sync_dir() -> Path:
    """Resolve the Google Photos sync directory from the running config."""
    config = _api_get("/api/config")
    cfg = config.get("sync", {}).get("google_photos", {})
    sync_dir = cfg.get("sync_dir") or "media/sync/google_photos/"
    p = Path(sync_dir)
    if not p.is_absolute():
        p = Path("/opt/metixel/data") / p
    return p


def _gphoto_files() -> set[str]:
    """Names of the files the syncer has written (``gphoto_*``) right now."""
    d = _sync_dir()
    if not d.exists():
        return set()
    return {e.name for e in d.iterdir() if e.is_file() and e.name.startswith("gphoto_")}


def _clear_gphoto_files() -> None:
    """Delete everything a previous sync downloaded, for a clean cycle."""
    for name in _gphoto_files():
        try:
            (_sync_dir() / name).unlink()
        except OSError as e:  # pragma: no cover — best-effort cleanup
            logger.warning("Could not remove %s: %s", name, e)


def _wait_for_sync_done(timeout: int = _SYNC_WAIT) -> dict:
    """Poll the sync status until a sync cycle completes (or timeout).

    Waits for a ``last_sync`` result whose ``started_at`` is newer than the
    trigger time, so a stale result from a previous run — including one the
    daemon's own poll cycle fired — is not mistaken for our sync.
    """
    trigger_time = time.time()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = _api_get("/api/google-photos/status")
        last = status.get("last_sync")
        # Narrow explicitly: the API returns a nested object here, and mypy
        # cannot know that from the outer `dict` annotation.
        if isinstance(last, dict) and last.get("started_at", 0) >= trigger_time:
            return last
        time.sleep(3)
    pytest.fail("Google Photos sync did not complete within timeout")


def _trigger_sync_and_wait() -> dict:
    """Start a manual sync cycle and return its result."""
    resp = _api_post("/api/google-photos/sync", {})
    assert resp.get("status") == "started", f"sync did not start: {resp}"
    return _wait_for_sync_done()


@pytest.fixture(scope="module")
def gphotos_configured(gphotos_creds: dict[str, str]) -> Iterator[dict[str, str]]:
    """Configure the running backend's Google Photos settings from ``.env``.

    Saves the original ``sync.google_photos`` config, points the frame at the
    test album, and restores the original on teardown.  Also deletes any
    ``gphoto_*`` files the sync test downloaded so the pipeline isn't left
    processing a backlog of test media.
    """
    if not gphotos_creds["url"]:
        pytest.skip("METIXEL_TEST_GPHOTOS_ALBUM_URL not set in functional/.env")

    original = _api_get("/api/config/sync").get("google_photos", {})

    try:
        _api_put(
            "/api/config/sync",
            {"google_photos": {"shared_album_url": gphotos_creds["url"], "enabled": True}},
        )
        yield gphotos_creds
    finally:
        _api_put("/api/config/sync", {"google_photos": original})
        _clear_gphoto_files()
        # The sync dir is a watch path, so the deletions leave the pipeline
        # briefly busy; don't hand the next suite a rebuilding frame.
        wait_for_pipeline_idle()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_gphotos_test_connection_works(gphotos_creds: dict[str, str]) -> None:
    """The shared-album link must be readable — the canary for Google's
    undocumented share page still having the format Metixel expects."""
    if not gphotos_creds["url"]:
        pytest.skip("METIXEL_TEST_GPHOTOS_ALBUM_URL not set in functional/.env")

    resp = _api_post(
        "/api/google-photos/test-connection",
        {"shared_album_url": gphotos_creds["url"]},
    )
    assert resp.get("ok") is True, f"shared album not readable: {resp}"
    assert resp.get("count", 0) >= 1, f"album reported no photos: {resp}"


def test_gphotos_test_connection_rejects_garbage(gphotos_creds: dict[str, str]) -> None:
    """A non-Google URL must be refused locally, without a network round-trip."""
    if not gphotos_creds["url"]:
        pytest.skip("METIXEL_TEST_GPHOTOS_ALBUM_URL not set in functional/.env")

    resp = _api_post(
        "/api/google-photos/test-connection",
        {"shared_album_url": "https://example.com/not-an-album"},
    )
    assert resp.get("ok") is False, f"garbage URL was accepted: {resp}"
    assert resp.get("error"), "rejection carried no explanation"


def test_gphotos_sync_downloads_album(gphotos_configured: dict[str, str]) -> None:
    """A sync cycle must download the shared album into the sync directory."""
    _clear_gphoto_files()  # deterministic: this cycle must download everything

    result = _trigger_sync_and_wait()

    assert result.get("success") is True, f"sync reported failure: {result}"
    assert result.get("total_remote", 0) >= 1, f"album read as empty: {result}"
    assert result.get("downloaded", 0) >= 1, f"nothing downloaded: {result}"
    assert not result.get("errors"), f"sync reported errors: {result}"

    # The files must be on disk with the syncer's deterministic naming.
    files = _gphoto_files()
    assert files, f"no gphoto_* files in {_sync_dir()}"
    assert len(files) >= result.get("downloaded", 1)


def test_gphotos_strict_mirror(gphotos_configured: dict[str, str]) -> None:
    """Strict sync must mirror the album: switching to a second album deletes
    the first album's files.

    This is the automated stand-in for "remove a photo from the album" —
    which would need a hand-edit in the Google Photos UI mid-run.  Both
    albums must contain at least one photo for this to be meaningful.
    """
    if not gphotos_configured["url_2"]:
        pytest.skip("METIXEL_TEST_GPHOTOS_ALBUM_URL_2 not set in functional/.env")

    # Make sure album 1 is fully mirrored first (no-op if the previous test
    # already did it).
    first = _trigger_sync_and_wait()
    assert first.get("success") is True, f"album-1 sync failed: {first}"
    album1_files = _gphoto_files()
    assert album1_files, "album 1 downloaded nothing — cannot test the mirror"

    # Point the frame at the second album and sync again.
    _api_put(
        "/api/config/sync",
        {"google_photos": {"shared_album_url": gphotos_configured["url_2"]}},
    )
    second = _trigger_sync_and_wait()
    assert second.get("success") is True, f"album-2 sync failed: {second}"
    assert second.get("deleted", 0) >= 1, f"strict sync deleted nothing: {second}"

    # Every album-1 file must be gone; album 2's files must be present.
    remaining = _gphoto_files()
    assert not (album1_files & remaining), (
        f"album-1 files survived strict sync: {sorted(album1_files & remaining)}"
    )
    assert remaining, f"album 2 downloaded nothing: {second}"


def test_gphotos_remove_album(gphotos_configured: dict[str, str]) -> None:
    """Remove Album clears the link and deletes the downloaded media.

    Runs last in the file: it empties the sync directory, so any test before
    it that depends on downloaded files must not run after it.
    """
    _clear_gphoto_files()
    result = _trigger_sync_and_wait()
    assert result.get("success") is True, f"sync failed: {result}"
    assert _gphoto_files(), "nothing downloaded — cannot test remove-album"

    resp = _api_post("/api/google-photos/remove-album", {})
    assert resp.get("status") == "ok", f"remove-album failed: {resp}"
    assert resp.get("deleted_files", 0) >= 1, f"nothing deleted: {resp}"

    assert not _gphoto_files(), "synced files survived remove-album"
    cfg = _api_get("/api/config").get("sync", {}).get("google_photos", {})
    assert not cfg.get("shared_album_url"), f"album URL was not cleared: {cfg!r}"
