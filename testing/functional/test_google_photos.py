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
``PUT /api/config/sync`` first, snapshot the sync directory before the
destructive cycles run, and restore both on teardown — the test albums may BE
the frame's real albums, and a suite that finished with album rows whose media
was deleted would leave the Sources card listing albums the media library does
not have.

Every cycle also asserts the MEDIA LIBRARY agrees with the sync directory:
the suite deletes and restores whole folder contents, and the dashboard must
never be left showing something the disk does not have (or hiding something
it does).
"""

from __future__ import annotations

import json
import logging
import shutil
import tempfile
import time
import urllib.request
from collections.abc import Callable, Iterator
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
    """Syncer-written files (``gphoto_*``) as paths relative to the sync dir.

    Files live in ``album_<album_key>/`` subfolders, so the search is
    recursive and the returned names carry their subfolder.
    """
    d = _sync_dir()
    if not d.exists():
        return set()
    return {str(e.relative_to(d)) for e in d.rglob("gphoto_*") if e.is_file()}


def _clear_gphoto_files() -> None:
    """Delete everything a previous sync downloaded, for a clean cycle.

    Settles the pipeline first.  Unlinking a file the optimiser has open does not empty the
    folder on this device — the client keeps it alive inside that folder until the last handle
    closes — so a cleanup that races the queue leaves ``album_*`` folders behind for the next
    suite to trip over, which is exactly how a passing run contaminates the run after it.
    """
    wait_for_pipeline_idle()
    for rel in _gphoto_files():
        try:
            (_sync_dir() / rel).unlink()
        except OSError as e:  # pragma: no cover — best-effort cleanup
            logger.warning("Could not remove %s: %s", rel, e)
    # Remove the (now empty) album subfolders too, with one retry: a leftover from a handle
    # that is closing is gone a moment later, and there is nothing to fix in the meantime.
    for attempt in (1, 2):
        d = _sync_dir()
        if not d.exists():
            return
        remaining = [
            entry
            for entry in sorted(d.iterdir(), reverse=True)
            if entry.is_dir() and entry.name.startswith("album_")
        ]
        if not remaining:
            return
        for entry in remaining:
            try:
                entry.rmdir()  # only succeeds when empty
            except OSError:
                if attempt == 2:
                    logger.warning(
                        "Album folder %s still holds: %s",
                        entry.name,
                        ", ".join(child.name for child in entry.iterdir()),
                    )
        time.sleep(5)


def _snapshot_sync_dir(dest: Path) -> None:
    """Copy the sync directory's current contents into ``dest``.

    The cycles are destructive by design (strict sync deletes, remove-album
    deletes), so teardown needs the pre-run state to put back.
    """
    d = _sync_dir()
    if d.exists():
        shutil.copytree(d, dest, dirs_exist_ok=True)


def _restore_sync_dir(snapshot: Path) -> None:
    """Put the pre-run sync directory contents back (best effort)."""
    try:
        if snapshot.exists() and any(snapshot.iterdir()):
            d = _sync_dir()
            d.mkdir(parents=True, exist_ok=True)
            shutil.copytree(snapshot, d, dirs_exist_ok=True)
    except OSError as e:  # pragma: no cover — cleanup must not mask results
        logger.warning("Could not restore the Google Photos sync dir: %s", e)


def _library_gphoto_files() -> set[str]:
    """gphoto_* paths the MEDIA LIBRARY currently exposes.

    What the dashboard's Media page shows: ``/api/media/list`` scans the
    watch paths, and the sync directory is one of them, so the returned
    paths carry the same ``album_<key>/<file>`` form as ``_gphoto_files()``.
    """
    found: set[str] = set()
    offset = 0
    while True:
        resp = _api_get(f"/api/media/list?limit=200&offset={offset}&name=gphoto")
        for item in resp.get("items", []):
            if str(item.get("name") or "").startswith("gphoto_"):
                found.add(str(item.get("path") or item.get("name") or ""))
        if not resp.get("has_more"):
            return found
        offset += 200


def _wait_for_library(want: Callable[[set[str]], bool], timeout: int = 150) -> set[str]:
    """Poll the media library until ``want(names)`` holds; fail otherwise.

    The list endpoint caches its filesystem scan for ~60 s, so a sync
    directory that just changed can take a minute to reach the UI — poll
    instead of racing the cache.
    """
    deadline = time.monotonic() + timeout
    names: set[str] = set()
    while True:
        names = _library_gphoto_files()
        if want(names):
            return names
        if time.monotonic() >= deadline:
            pytest.fail(f"media library never matched — last seen: {sorted(names)[:8]}")
        time.sleep(5)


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


def _sync_is_running() -> bool:
    """Whether the backend has a Google Photos cycle in flight right now."""
    status = _api_get("/api/google-photos/status")
    live = status.get("syncing")
    if live is None:
        # Older backend: the live progress file is the only in-flight signal it offers.
        return bool(status.get("progress"))
    return bool(live)


def _wait_for_sync_idle(timeout: int = _SYNC_WAIT) -> bool:
    """Wait for a cycle this test did not start to finish.

    The syncer runs a cycle on backend startup, and the runner restarts the backend between
    suites, so a test that POSTs /sync immediately collides with a cycle it never triggered.
    The syncer drops the duplicate, so the trigger's own result would never arrive and the
    only symptom would be a timeout.  Waiting for the in-flight cycle is what makes that
    collision visible as what it is — a collision — instead of a hung sync.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _sync_is_running():
            return True
        time.sleep(3)
    return False


def _trigger_sync_and_wait() -> dict:
    """Start a manual sync cycle and return its result."""
    _wait_for_sync_idle()
    for _ in range(3):
        resp = _api_post("/api/google-photos/sync", {})
        if resp.get("status") == "already_running":
            # A cycle began between the idle check and the POST.  Let it finish and retry —
            # the backend now says this out loud instead of claiming it started something.
            logger.warning("a Google Photos cycle was already running — retrying the trigger")
            _wait_for_sync_idle()
            continue
        assert resp.get("status") == "started", f"sync did not start: {resp}"
        return _wait_for_sync_done()
    pytest.fail("could not start a Google Photos sync cycle — one was always already running")


@pytest.fixture(scope="module")
def gphotos_configured(gphotos_creds: dict[str, str]) -> Iterator[dict[str, str]]:
    """Configure the running backend's Google Photos settings from ``.env``.

    Saves the original ``sync.google_photos`` config and a snapshot of the
    sync directory, points the frame at the test album, and restores both on
    teardown.  The cycles are destructive and the test albums may be the
    frame's REAL albums, so without the snapshot the suite would finish with
    album rows whose media was deleted: the Sources card listing albums the
    media library does not have.  Also deletes any ``gphoto_*`` files the sync
    test downloaded so the pipeline isn't left processing a backlog of test
    media.
    """
    if not gphotos_creds["url"]:
        pytest.skip("METIXEL_TEST_GPHOTOS_ALBUM_URL not set in functional/.env")

    original = _api_get("/api/config/sync").get("google_photos", {})
    snapshot = Path(tempfile.mkdtemp(prefix="metixel-gphotos-snapshot-"))

    try:
        _snapshot_sync_dir(snapshot)
        _api_put(
            "/api/config/sync",
            {
                "google_photos": {
                    "albums": [{"url": gphotos_creds["url"]}],
                    "enabled": True,
                }
            },
        )
        yield gphotos_creds
    finally:
        # Stop any cycle still running BEFORE clearing files.  Deleting a download folder out
        # from under an in-flight cycle leaves ``.gphoto_*.tmp`` partials behind — which is how
        # one teardown created the very leftover its own cleanup then reported.
        _api_post("/api/google-photos/cancel", {})
        if not _wait_for_sync_idle():
            logger.warning(
                "a Google Photos cycle was still running at teardown — cleanup may be partial"
            )
        _api_put("/api/config/sync", {"google_photos": original})
        _clear_gphoto_files()
        _restore_sync_dir(snapshot)
        shutil.rmtree(snapshot, ignore_errors=True)
        # The sync dir is a watch path, so the deletions leave the pipeline
        # briefly busy; don't hand the next suite a rebuilding frame.
        wait_for_pipeline_idle()
        # Leaving-the-frame gate: the media library must agree with the
        # restored sync directory exactly.  A mismatch means the suite
        # finished in an unexpected state — album rows the Media page cannot
        # back with files, or library entries with no files behind them —
        # and that has to fail the run, not pass silently.
        _wait_for_library(lambda names: names == _gphoto_files())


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

    # The files must be on disk, inside the album's own subfolder, with the
    # syncer's deterministic naming.
    files = _gphoto_files()
    assert files, f"no gphoto_* files in {_sync_dir()}"
    assert len(files) >= result.get("downloaded", 1)
    assert all(Path(f).parent.name.startswith("album_") for f in files), (
        f"downloads are not in album_* subfolders: {sorted(files)}"
    )
    # …and in the MEDIA LIBRARY — the disk and what the Media page shows must
    # agree, or the suite is testing a state the dashboard cannot display.
    _wait_for_library(lambda names: names == files)


def test_gphotos_strict_mirror(gphotos_configured: dict[str, str]) -> None:
    """Strict sync must mirror the album: switching to a second album deletes
    the first album's files and its ``album_*`` folder.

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
    #
    # Settle first: the prune at the end of this cycle deletes album 1's photos, and those
    # are the very files the optimiser is chewing through after the previous sync.  Deleting
    # under a live reader is the bug that used to leave the folder stranded.  A busy frame is
    # not a reason to fail the test, though: the product now DEFERS whatever it cannot safely
    # unlink, so a settle that times out is logged and the deferral is honoured below by
    # running the next cycle rather than calling a healthy frame failed.
    if not wait_for_pipeline_idle(timeout=600):
        logger.warning(
            "Pipeline still busy before the album switch — the prune will defer what it "
            "cannot safely delete and this test will run another cycle for it"
        )
    _api_put(
        "/api/config/sync",
        {"google_photos": {"albums": [{"url": gphotos_configured["url_2"]}]}},
    )
    second = _trigger_sync_and_wait()
    assert second.get("success") is True, f"album-2 sync failed: {second}"
    cycles = [second]
    attempts = 0
    while second.get("deferred") and attempts < 4:
        attempts += 1
        assert wait_for_pipeline_idle(timeout=600), "the deferred media never went idle"
        second = _trigger_sync_and_wait()
        assert second.get("success") is True, f"follow-up sync failed: {second}"
        cycles.append(second)
    assert not second.get("deferred"), (
        f"strict sync was still deferring media after {len(cycles)} cycles: {cycles}"
    )
    deleted = sum(int(c.get("deleted", 0)) for c in cycles)
    assert deleted >= 1, f"strict sync deleted nothing: {cycles}"

    # Every album-1 file must be gone; album 2's files must be present.
    remaining = _gphoto_files()
    assert not (album1_files & remaining), (
        f"album-1 files survived strict sync: {sorted(album1_files & remaining)}"
    )
    assert remaining, f"album 2 downloaded nothing: {second}"
    # Album 1's own subfolder must be removed too, not left empty behind.
    sync_dir = _sync_dir()
    for rel_dir in {Path(f).parent for f in album1_files}:
        assert not (sync_dir / rel_dir).exists(), f"stale album folder survived: {rel_dir}"
    # The library must mirror the switch as well: album 1's entries gone,
    # album 2's present — nothing stale left for the Media page to show.
    _wait_for_library(lambda names: names == remaining)


def test_gphotos_remove_album(gphotos_configured: dict[str, str]) -> None:
    """Remove Album drops the row and deletes only that album's media.

    Runs last in the file: it empties the configured albums, so any test
    before it that depends on downloaded files must not run after it.
    """
    _clear_gphoto_files()
    result = _trigger_sync_and_wait()
    assert result.get("success") is True, f"sync failed: {result}"
    assert _gphoto_files(), "nothing downloaded — cannot test remove-album"

    # The first successful sync wrote the resolved album key back onto the
    # row; removal is addressed by it.
    rows = _api_get("/api/config").get("sync", {}).get("google_photos", {}).get("albums", [])
    assert rows and rows[0].get("album_key"), f"album key was not written back: {rows!r}"

    resp = _api_post("/api/google-photos/remove-album", {"album_key": rows[0]["album_key"]})
    assert resp.get("status") == "ok", f"remove-album failed: {resp}"
    assert resp.get("deleted_files", 0) >= 1, f"nothing deleted: {resp}"

    assert not _gphoto_files(), "synced files survived remove-album"
    # Removal must reach the library too — no orphan entries on the Media page.
    _wait_for_library(lambda names: not names)
    cfg = _api_get("/api/config").get("sync", {}).get("google_photos", {})
    assert not cfg.get("albums"), f"album row was not removed: {cfg!r}"
