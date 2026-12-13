# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""GooglePhotosSyncer — unit tests driven through the ``HttpGateway`` port.

The syncer mirrors one public shared album.  Here the album reader
(:func:`google_photos_album.fetch_album`) is stubbed with a canned listing and
a ``FakeHttpGateway`` serves the media downloads, so no network access is
required.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

ALBUM_URL = "https://photos.google.com/share/SHARE123?key=KEY456"

#: The album_key the ``album_stub`` fixture reports, so downloads land under
#: ``album_AF1QipAlbum/``.
STUB_ALBUM_KEY = "AF1QipAlbum"


def _album_dir(syncer) -> Path:
    """The per-album subfolder the syncer writes into."""
    sync_dir: Path = syncer._sync_dir
    return sync_dir / f"album_{STUB_ALBUM_KEY}"


class FakeResponse:
    """Implements the ``HttpResponse`` port surface."""

    def __init__(
        self,
        json_data: Any = None,
        status_code: int = 200,
        iter_chunks: tuple[bytes, ...] = (),
        headers: dict[str, str] | None = None,
    ) -> None:
        self.json_data = json_data
        self.status_code = status_code
        self._iter_chunks = iter_chunks
        self.headers = headers or {}

    @property
    def ok(self) -> bool:
        return self.status_code < 400

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> Any:
        return self.json_data

    def iter_content(self, chunk_size: int = 1):
        return iter(self._iter_chunks)

    def __enter__(self):
        return self

    def __exit__(self, *args: Any) -> None:
        return None


class FakeHttpGateway:
    """Configurable ``HttpGateway`` fake with per-route canned responses."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.headers_seen: list[dict[str, str]] = []
        self._routes: dict[tuple[str, str], Any] = {}

    def route(self, method: str, url: str, response: Any) -> None:
        self._routes[(method, url)] = response

    def get(
        self, url, *, headers=None, params=None, stream: bool = False, timeout=None, verify=None
    ):
        self.calls.append(("GET", url, params))
        self.headers_seen.append(dict(headers or {}))
        return self._resolve("GET", url, params)

    def post(self, url, *, headers=None, json=None, timeout=None, verify=None):
        self.calls.append(("POST", url, json))
        return self._resolve("POST", url, json)

    def _resolve(self, method: str, url: str, body: Any) -> Any:
        response = self._routes.get((method, url))
        if response is None:
            raise AssertionError(f"No route registered for {method} {url}")
        if callable(response):
            return response(body)
        return response


@pytest.fixture(autouse=True)
def runtime_dir(tmp_path: Path, monkeypatch):
    """Keep status/progress files out of ``/run/metixel``."""
    monkeypatch.setenv("METIXEL_RUN_DIR", str(tmp_path / "run"))
    return tmp_path / "run"


@pytest.fixture(autouse=True)
def online(monkeypatch):
    """The sync cycle's connectivity gate always passes in tests."""
    try:
        import metixel.backend.network_manager as nm
    except ImportError:  # pragma: no cover — non-Linux dev box
        return
    monkeypatch.setattr(nm, "is_connected", lambda: True)


def _make_syncer(
    tmp_path: Path,
    http: FakeHttpGateway,
    cfg: dict | None = None,
    pipeline: Any = None,
):
    from metixel.backend.state import StateManager
    from metixel.backend.sync.google_photos import GooglePhotosSyncer
    from metixel.shared.config import Config

    config = Config()
    overrides: dict[str, Any] = dict(cfg or {})
    overrides.setdefault(
        "albums",
        [{"url": ALBUM_URL, "album_key": STUB_ALBUM_KEY, "title": "Holiday"}],
    )
    overrides.setdefault("sync_dir", str(tmp_path / "gphotos"))
    config.update("sync", {"google_photos": overrides})
    config_path = tmp_path / "config.json"
    config.save(config_path)

    state = StateManager(config_path, tmp_path / "run")
    return GooglePhotosSyncer(state, http=http, pipeline=pipeline)


def _item(key: str, *, video: bool = False) -> dict[str, Any]:
    """One album item, as :func:`google_photos_album.fetch_album` returns it."""
    media_key = f"AF1QipItem{key}".ljust(40, "0")
    return {
        "media_key": media_key,
        "base_url": f"https://lh3.googleusercontent.com/{key}",
        "width": 4032,
        "height": 3024,
        "taken_ms": 1_700_000_000_000,
        "dedup_key": None,
        "is_video": video,
    }


def _media_url(item: dict[str, Any]) -> str:
    return str(item["base_url"]) + ("=dv" if item["is_video"] else "=d")


@pytest.fixture
def album_stub(monkeypatch):
    """Replace the album reader with a canned listing.

    Returns a ``listing`` dict the test can edit before syncing: ``items``,
    ``pages``, ``truncated``, ``complete``, ``album_key``, or ``raise`` (an
    exception).  ``by_url`` maps a share URL to its own listing overrides for
    multi-album tests; URLs without an entry get the default listing.
    """
    import metixel.backend.sync.google_photos as gp

    listing: dict[str, Any] = {"items": [], "pages": 1, "truncated": False}
    calls: list[str] = []

    def _fetch_album(url, **kwargs):
        calls.append(url)
        per_url = dict(listing.get("by_url", {}).get(url, {}))
        merged = {**listing, **per_url}
        if merged.get("raise"):
            raise merged["raise"]
        on_progress = kwargs.get("on_progress")
        if on_progress:
            on_progress(len(merged["items"]), merged["pages"])
        payload = {
            "url": url,
            "title": merged.get("title", "Holiday"),
            "album_key": merged.get("album_key", STUB_ALBUM_KEY),
            "pages": merged["pages"],
            "truncated": merged["truncated"],
            "items": list(merged["items"]),
        }
        if "complete" in merged:
            payload["complete"] = merged["complete"]
        return payload

    monkeypatch.setattr(gp.album, "fetch_album", _fetch_album)
    listing["calls"] = calls
    return listing


class FakePipeline:
    """``MediaPipeline`` fake: names the files a worker is inside right now.

    The whole point of the port is that a prune can ask what is in flight before it
    unlinks anything (see :mod:`metixel.backend.sync.prune`), so the fake records what the
    syncer offers to ``forget_paths`` — a pruned file that is still queued is a bug, and
    this is the only place that shows it.
    """

    def __init__(self, active: Any = (), *, broken: bool = False) -> None:
        self.active = set(active)
        self.broken = broken
        self.forgotten: list[list[Path]] = []

    def active_paths(self) -> set[Path]:
        if self.broken:
            raise RuntimeError("pipeline is not answering")
        return set(self.active)

    def forget_paths(self, paths: Any) -> int:
        batch = list(paths)
        self.forgotten.append(batch)
        return len(batch)


def _wire(
    tmp_path: Path,
    album_stub,
    items: list[dict],
    cfg: dict | None = None,
    pipeline: Any = None,
    **listing,
) -> Any:
    """A syncer whose album holds *items*, each downloadable as a JPEG/MP4."""
    album_stub["items"] = items
    album_stub.update(listing)
    http = FakeHttpGateway()
    for item in items:
        http.route(
            "GET",
            _media_url(item),
            FakeResponse(
                iter_chunks=(b"bytes-", item["media_key"].encode()),
                headers={"Content-Type": "video/mp4" if item["is_video"] else "image/jpeg"},
            ),
        )
    return _make_syncer(tmp_path, http, cfg, pipeline=pipeline)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class TestConfiguration:
    def test_configured_by_album_rows(self, tmp_path: Path) -> None:
        assert _make_syncer(tmp_path, FakeHttpGateway()).is_configured() is True

    def test_short_links_count_as_configured(self, tmp_path: Path) -> None:
        syncer = _make_syncer(
            tmp_path,
            FakeHttpGateway(),
            {"albums": [{"url": "https://photos.app.goo.gl/abc"}]},
        )
        assert syncer.is_configured() is True

    @pytest.mark.parametrize("albums", [[], [{"url": ""}], [{}]])
    def test_rows_without_a_url_are_not_configured(self, tmp_path: Path, albums) -> None:
        """A row with no link has nothing to sync and is dropped at parse time."""
        syncer = _make_syncer(tmp_path, FakeHttpGateway(), {"albums": albums})
        assert syncer.is_configured() is False

    def test_legacy_single_url_still_configures(self, tmp_path: Path) -> None:
        """A config that never went through the load-time migration syncs."""
        syncer = _make_syncer(
            tmp_path, FakeHttpGateway(), {"albums": [], "shared_album_url": ALBUM_URL}
        )
        assert syncer.is_configured() is True
        assert [a["url"] for a in syncer._albums] == [ALBUM_URL]

    def test_sync_dir_defaults_under_the_data_tree(self, tmp_path: Path) -> None:
        syncer = _make_syncer(tmp_path, FakeHttpGateway(), {"sync_dir": ""})
        assert syncer._sync_dir.name == "google_photos"

    @pytest.mark.parametrize("value", [0, -5, "0", None, "soon"])
    def test_poll_interval_is_clamped(self, tmp_path: Path, value) -> None:
        """A zero interval would re-read the album in a tight loop."""
        syncer = _make_syncer(tmp_path, FakeHttpGateway(), {"poll_interval_seconds": value})
        assert syncer._poll_interval >= 60

    def test_poll_interval_is_kept_when_sane(self, tmp_path: Path) -> None:
        syncer = _make_syncer(tmp_path, FakeHttpGateway(), {"poll_interval_seconds": 43200})
        assert syncer._poll_interval == 43200

    def test_is_syncing_tracks_the_flag(self, tmp_path: Path) -> None:
        """The remove-album route cancels an in-flight cycle via this flag."""
        syncer = _make_syncer(tmp_path, FakeHttpGateway())
        assert syncer.is_syncing is False
        syncer._syncing = True
        assert syncer.is_syncing is True

    def test_config_is_not_reloaded_mid_sync(self, tmp_path: Path) -> None:
        """A dashboard poll during a sync must not switch album or folder under it."""
        syncer = _make_syncer(tmp_path, FakeHttpGateway())
        original_dir = syncer._sync_dir
        syncer._state.update_config(
            "sync",
            {
                "google_photos": {
                    "albums": [{"url": "https://photos.app.goo.gl/other"}],
                    "sync_dir": str(tmp_path / "elsewhere"),
                }
            },
        )

        syncer._syncing = True
        syncer._reload_config()
        assert [a["url"] for a in syncer._albums] == [ALBUM_URL]
        assert syncer._sync_dir == original_dir

        syncer._syncing = False
        syncer._reload_config()
        assert [a["url"] for a in syncer._albums] == ["https://photos.app.goo.gl/other"]


# ---------------------------------------------------------------------------
# Filenames
# ---------------------------------------------------------------------------


class TestFilenames:
    def test_stem_is_deterministic_for_an_item(self) -> None:
        from metixel.backend.sync.google_photos import GooglePhotosSyncer

        first = GooglePhotosSyncer._stem_for(_item("abc"))
        assert first == GooglePhotosSyncer._stem_for(_item("abc"))
        assert first.startswith("gphoto_")

    def test_different_items_get_different_stems(self) -> None:
        from metixel.backend.sync.google_photos import GooglePhotosSyncer

        assert GooglePhotosSyncer._stem_for(_item("abc")) != GooglePhotosSyncer._stem_for(
            _item("xyz")
        )

    def test_stem_matches_files_already_on_frames(self) -> None:
        """Changing the naming would re-download every photo already synced."""
        from metixel.backend.sync.google_photos import GooglePhotosSyncer

        key = "AF1QipPg4kkwxVMshxETCLNTqR540cscnN03Dtr0wAEc"
        expected = "gphoto_" + hashlib.blake2s(key.encode(), digest_size=8).hexdigest()
        assert GooglePhotosSyncer._stem_for({"media_key": key}) == expected

    def test_extension_comes_from_the_content_type(self) -> None:
        from metixel.backend.sync.google_photos import _extension_for

        assert _extension_for("image/heic", False) == ".heic"
        assert _extension_for("image/jpeg; charset=binary", False) == ".jpg"
        assert _extension_for("video/quicktime", True) == ".mov"

    def test_unknown_content_type_falls_back_by_media_type(self) -> None:
        from metixel.backend.sync.google_photos import _extension_for

        assert _extension_for("", True) == ".mp4"
        assert _extension_for("", False) == ".jpg"

    def test_generic_content_types_never_become_bin(self) -> None:
        """``Accept: application/octet-stream`` invites exactly that answer."""
        from metixel.backend.sync.google_photos import _extension_for

        assert _extension_for("application/octet-stream", False) == ".jpg"
        assert _extension_for("application/octet-stream", True) == ".mp4"
        assert _extension_for("text/plain", False) == ".jpg"


# ---------------------------------------------------------------------------
# Sync cycle
# ---------------------------------------------------------------------------


class TestSyncCycle:
    def test_downloads_the_album(self, tmp_path: Path, album_stub) -> None:
        syncer = _wire(tmp_path, album_stub, [_item("a"), _item("b")])

        result = syncer.sync_once()

        assert result.success is True
        assert result.total_remote == 2
        assert result.downloaded == 2
        assert result.albums[0].title == "Holiday"
        assert album_stub["calls"] == [ALBUM_URL]
        files = sorted(p.name for p in _album_dir(syncer).iterdir())
        assert len(files) == 2
        assert all(f.startswith("gphoto_") and f.endswith(".jpg") for f in files)
        assert (_album_dir(syncer) / files[0]).read_bytes().startswith(b"bytes-")

    def test_downloads_send_no_credentials(self, tmp_path: Path, album_stub) -> None:
        syncer = _wire(tmp_path, album_stub, [_item("a")])
        syncer.sync_once()
        assert syncer._http.headers_seen
        assert all("Authorization" not in h for h in syncer._http.headers_seen)

    def test_second_run_downloads_nothing_new(self, tmp_path: Path, album_stub) -> None:
        syncer = _wire(tmp_path, album_stub, [_item("a")])
        syncer.sync_once()

        result = syncer.sync_once()

        assert result.downloaded == 0
        assert result.skipped == 1

    def test_new_album_photos_arrive_on_the_next_cycle(self, tmp_path: Path, album_stub) -> None:
        syncer = _wire(tmp_path, album_stub, [_item("a")])
        syncer.sync_once()

        grown = _wire(tmp_path, album_stub, [_item("a"), _item("b"), _item("c")])
        result = grown.sync_once()

        assert result.downloaded == 2
        assert len(list(_album_dir(grown).iterdir())) == 3

    def test_videos_use_the_video_download_suffix(self, tmp_path: Path, album_stub) -> None:
        syncer = _wire(tmp_path, album_stub, [_item("v", video=True)])

        result = syncer.sync_once()

        assert result.downloaded == 1
        assert any(url.endswith("=dv") for _m, url, _p in syncer._http.calls)
        assert [p.suffix for p in _album_dir(syncer).iterdir()] == [".mp4"]

    def test_result_is_persisted_for_the_dashboard(
        self, tmp_path: Path, album_stub, runtime_dir: Path
    ) -> None:
        syncer = _wire(tmp_path, album_stub, [_item("a")])
        syncer.sync_once()

        status_file = runtime_dir / "google_photos_sync_status.json"
        saved = json.loads(status_file.read_text())
        assert saved["downloaded"] == 1
        assert saved["albums"][0]["title"] == "Holiday"
        # And it survives a fresh syncer instance.
        reloaded = _make_syncer(tmp_path, FakeHttpGateway())
        assert reloaded.get_last_result().downloaded == 1

    def test_sync_adds_the_folder_to_the_watch_paths(self, tmp_path: Path, album_stub) -> None:
        syncer = _wire(tmp_path, album_stub, [_item("a")])
        syncer.sync_once()

        paths = [p["path"] for p in syncer._state.config.sync["local"]["watch_paths"]]
        assert str(tmp_path / "gphotos") in paths

    def test_download_failure_is_reported(self, tmp_path: Path, album_stub) -> None:
        item = _item("a")
        syncer = _wire(tmp_path, album_stub, [item])
        syncer._http.route("GET", _media_url(item), FakeResponse(status_code=403))

        result = syncer.sync_once()

        assert result.success is False
        assert result.downloaded == 0
        assert any("link may have been turned off" in e for e in result.errors)

    def test_html_response_is_refused(self, tmp_path: Path, album_stub) -> None:
        """A sign-in page must never be written out as a photo."""
        item = _item("a")
        syncer = _wire(tmp_path, album_stub, [item])
        syncer._http.route(
            "GET",
            _media_url(item),
            FakeResponse(iter_chunks=(b"<html>",), headers={"Content-Type": "text/html"}),
        )

        result = syncer.sync_once()

        assert result.downloaded == 0
        assert any("instead of media" in e for e in result.errors)
        assert list(_album_dir(syncer).iterdir()) == []

    def test_unconfigured_sync_does_not_call_google(self, tmp_path: Path, album_stub) -> None:
        http = FakeHttpGateway()  # every route raises if called
        syncer = _make_syncer(tmp_path, http, {"albums": []})

        result = syncer.sync_once()

        assert result.success is False
        assert "No Google Photos shared album link" in result.errors[0]
        assert http.calls == []
        assert album_stub["calls"] == []

    def test_unreadable_album_fails_clearly(self, tmp_path: Path, album_stub) -> None:
        from metixel.backend.sync.google_photos_album import SharedAlbumError

        syncer = _wire(tmp_path, album_stub, [_item("a")])
        album_stub["raise"] = SharedAlbumError("No photos found on the album page")

        result = syncer.sync_once()

        assert result.success is False
        assert "No photos found" in result.errors[0]
        assert result.downloaded == 0

    def test_truncated_album_is_reported_but_still_downloaded(
        self, tmp_path: Path, album_stub
    ) -> None:
        syncer = _wire(tmp_path, album_stub, [_item("a"), _item("b")], pages=200, truncated=True)

        result = syncer.sync_once()

        assert result.downloaded == 2
        assert result.albums[0].album_pages == 200
        assert any("could be read" in e for e in result.errors)
        assert result.success is False

    def test_cancellation_stops_the_download_loop(self, tmp_path: Path, album_stub) -> None:
        """A cancel mid-download finishes the current file, then stops."""
        items = [_item("a"), _item("b")]
        syncer = _wire(tmp_path, album_stub, items)

        def _responder(_params):
            syncer.cancel()
            return FakeResponse(iter_chunks=(b"bytes",), headers={"Content-Type": "image/jpeg"})

        for item in items:
            syncer._http.route("GET", _media_url(item), _responder)

        result = syncer.sync_once()

        assert result.downloaded == 1
        assert any("Cancelled" in e for e in result.errors)
        # The item the cancel left unattempted is not "already here".
        assert result.skipped == 0

    def test_skipped_counts_only_files_found_on_disk(self, tmp_path: Path, album_stub) -> None:
        items = [_item("a"), _item("b"), _item("c")]
        syncer = _wire(tmp_path, album_stub, items[:1])
        syncer.sync_once()  # "a" is now on disk

        syncer = _wire(tmp_path, album_stub, items)
        syncer._http.route("GET", _media_url(items[2]), FakeResponse(status_code=500))
        result = syncer.sync_once()

        assert result.downloaded == 1  # b
        assert result.skipped == 1  # a
        assert len(result.errors) == 1  # c failed


# ---------------------------------------------------------------------------
# Strict (mirror) mode
# ---------------------------------------------------------------------------


class TestStrictSync:
    def test_strict_sync_mirrors_the_album(self, tmp_path: Path, album_stub) -> None:
        syncer = _wire(tmp_path, album_stub, [_item("a")], {"strict_sync": True})
        album_dir = _album_dir(syncer)
        album_dir.mkdir(parents=True, exist_ok=True)
        removed_from_album = album_dir / "gphoto_gone.jpg"
        removed_from_album.write_bytes(b"old")

        result = syncer.sync_once()

        assert result.deleted == 1
        assert not removed_from_album.exists()
        assert len(list(album_dir.iterdir())) == 1

    def test_strict_sync_leaves_files_it_did_not_write(self, tmp_path: Path, album_stub) -> None:
        """The folder is user-configurable — their own uploads are never ours to delete."""
        syncer = _wire(tmp_path, album_stub, [_item("a")], {"strict_sync": True})
        album_dir = _album_dir(syncer)
        album_dir.mkdir(parents=True, exist_ok=True)
        own_upload = album_dir / "IMG_4521.jpg"
        own_upload.write_bytes(b"mine")
        gone_from_album = album_dir / "gphoto_gone.jpg"
        gone_from_album.write_bytes(b"old")

        result = syncer.sync_once()

        assert own_upload.exists()
        assert not gone_from_album.exists()
        assert result.deleted == 1

    def test_strict_sync_is_the_default(self, tmp_path: Path, album_stub) -> None:
        syncer = _wire(tmp_path, album_stub, [_item("a")])
        album_dir = _album_dir(syncer)
        album_dir.mkdir(parents=True, exist_ok=True)
        gone_from_album = album_dir / "gphoto_stale.jpg"
        gone_from_album.write_bytes(b"old")

        result = syncer.sync_once()

        assert result.deleted == 1
        assert not gone_from_album.exists()

    def test_pull_only_keeps_files_removed_from_the_album(self, tmp_path: Path, album_stub) -> None:
        syncer = _wire(tmp_path, album_stub, [_item("a")], {"strict_sync": False})
        album_dir = _album_dir(syncer)
        album_dir.mkdir(parents=True, exist_ok=True)
        stray = album_dir / "gphoto_stale.jpg"
        stray.write_bytes(b"old")

        result = syncer.sync_once()

        assert result.deleted == 0
        assert stray.exists()

    def test_strict_sync_never_deletes_from_a_partial_listing(
        self, tmp_path: Path, album_stub
    ) -> None:
        """A partly-read album must not look like the photos beyond it were removed."""
        syncer = _wire(tmp_path, album_stub, [_item("a")], {"strict_sync": True}, complete=False)
        album_dir = _album_dir(syncer)
        album_dir.mkdir(parents=True, exist_ok=True)
        beyond_page_one = album_dir / "gphoto_on_a_later_page.jpg"
        beyond_page_one.write_bytes(b"keep")

        result = syncer.sync_once()

        assert result.downloaded == 1
        assert result.deleted == 0
        assert beyond_page_one.exists()
        assert any("Strict sync skipped" in e for e in result.errors)

    def test_strict_sync_skips_a_truncated_album_too(self, tmp_path: Path, album_stub) -> None:
        syncer = _wire(tmp_path, album_stub, [_item("a")], {"strict_sync": True}, truncated=True)
        album_dir = _album_dir(syncer)
        album_dir.mkdir(parents=True, exist_ok=True)
        stray = album_dir / "gphoto_later.jpg"
        stray.write_bytes(b"keep")

        result = syncer.sync_once()

        assert result.deleted == 0
        assert stray.exists()

    def test_cancelled_sync_deletes_nothing(self, tmp_path: Path, album_stub) -> None:
        item = _item("a")
        syncer = _wire(tmp_path, album_stub, [item], {"strict_sync": True})
        album_dir = _album_dir(syncer)
        album_dir.mkdir(parents=True, exist_ok=True)
        stray = album_dir / "gphoto_gone.jpg"
        stray.write_bytes(b"old")

        def _responder(_params):
            syncer.cancel()
            return FakeResponse(iter_chunks=(b"bytes",), headers={"Content-Type": "image/jpeg"})

        syncer._http.route("GET", _media_url(item), _responder)

        result = syncer.sync_once()

        assert result.deleted == 0
        assert stray.exists()


# ---------------------------------------------------------------------------
# Album subfolder layout (album_<album_key>/), flat-layout migration, and
# stale-album cleanup
# ---------------------------------------------------------------------------


class TestAlbumSubfolders:
    def test_files_land_in_an_album_subfolder(self, tmp_path: Path, album_stub) -> None:
        """Downloads go into album_<album_key>/, never flat into the sync dir."""
        from metixel.backend.sync.google_photos import _FILENAME_PREFIX

        syncer = _wire(tmp_path, album_stub, [_item("a")])

        result = syncer.sync_once()

        assert result.success is True, result.errors
        album_dir = _album_dir(syncer)
        assert album_dir.is_dir()
        files = list(album_dir.iterdir())
        assert len(files) == 1
        assert files[0].name.startswith(_FILENAME_PREFIX)
        # Nothing flat at the sync-dir root any more.
        assert [e.name for e in syncer._sync_dir.iterdir() if e.is_file()] == []

    def test_album_dir_name_comes_from_the_album_key(self) -> None:
        from metixel.backend.sync.google_photos import _album_dir_name

        assert _album_dir_name("AF1QipAlbum", ALBUM_URL) == "album_AF1QipAlbum"

    def test_album_dir_name_sanitises_unsafe_characters(self) -> None:
        from metixel.backend.sync.google_photos import _album_dir_name

        assert _album_dir_name("AF1Qip/x:y z", ALBUM_URL) == "album_AF1Qip_x_y_z"
        # Length is capped so a pathological key can't exceed filesystem limits.
        assert len(_album_dir_name("k" * 500, ALBUM_URL)) <= len("album_") + 80

    def test_missing_album_key_falls_back_to_a_url_digest(self, tmp_path: Path, album_stub) -> None:
        """If neither the share page nor the saved row carries the album key,
        the folder name stays stable (a digest of the share URL) instead of
        collapsing to 'album_'."""
        import hashlib

        album_stub["album_key"] = ""
        syncer = _wire(
            tmp_path,
            album_stub,
            [_item("a")],
            {"albums": [{"url": ALBUM_URL, "album_key": ""}]},
        )

        result = syncer.sync_once()

        assert result.success is True, result.errors
        digest = hashlib.blake2s(ALBUM_URL.encode(), digest_size=8).hexdigest()
        assert (syncer._sync_dir / f"album_{digest}").is_dir()

    def test_legacy_flat_files_are_moved_not_redownloaded(self, tmp_path: Path, album_stub) -> None:
        """Upgrading from the flat layout must not re-fetch an album already on
        the frame — the old files are moved into the album folder."""
        from metixel.backend.sync.google_photos import GooglePhotosSyncer

        item = _item("a")
        syncer = _wire(tmp_path, album_stub, [item])
        syncer._sync_dir.mkdir(parents=True, exist_ok=True)
        legacy = syncer._sync_dir / (GooglePhotosSyncer._stem_for(item) + ".jpg")
        legacy.write_bytes(b"bytes-old")

        result = syncer.sync_once()

        assert result.downloaded == 0  # moved, not re-fetched
        assert result.skipped == 1
        assert not legacy.exists()
        moved = _album_dir(syncer) / legacy.name
        assert moved.read_bytes() == b"bytes-old"

    def test_row_without_a_key_gets_it_after_the_first_sync(
        self, tmp_path: Path, album_stub
    ) -> None:
        """The legacy/migrated row has no album key; the first successful sync
        resolves it and stores it (once) so the folder and removal are
        deterministic afterwards."""
        syncer = _wire(
            tmp_path,
            album_stub,
            [_item("a")],
            {"albums": [{"url": ALBUM_URL, "album_key": ""}]},
        )

        result = syncer.sync_once()

        assert result.success is True, result.errors
        rows = syncer._state.config.sync["google_photos"]["albums"]
        assert rows[0]["album_key"] == STUB_ALBUM_KEY
        assert rows[0]["title"] == "Holiday"
        # The folder follows the resolved key.
        assert (syncer._sync_dir / f"album_{STUB_ALBUM_KEY}").is_dir()

    def test_migration_leaves_user_files_at_the_root_alone(
        self, tmp_path: Path, album_stub
    ) -> None:
        item = _item("a")
        syncer = _wire(tmp_path, album_stub, [item])
        syncer._sync_dir.mkdir(parents=True, exist_ok=True)
        own_upload = syncer._sync_dir / "IMG_4521.jpg"
        own_upload.write_bytes(b"mine")

        result = syncer.sync_once()

        assert result.success is True, result.errors
        assert own_upload.exists()
        assert own_upload.read_bytes() == b"mine"


class TestStaleAlbumFolders:
    """One album is configured at a time — an album folder left behind by a
    previously configured share link must not linger on the frame."""

    @staticmethod
    def _plant_stale_album(syncer) -> tuple[Path, Path]:
        stale_dir = syncer._sync_dir / "album_OLDKEY123"
        stale_dir.mkdir(parents=True, exist_ok=True)
        old_file = stale_dir / "gphoto_oldalbum.jpg"
        old_file.write_bytes(b"old")
        return stale_dir, old_file

    def test_strict_sync_removes_a_previous_albums_folder(self, tmp_path: Path, album_stub) -> None:
        syncer = _wire(tmp_path, album_stub, [_item("a")])
        syncer._sync_dir.mkdir(parents=True, exist_ok=True)
        stale_dir, old_file = self._plant_stale_album(syncer)

        result = syncer.sync_once()

        assert result.success is True, result.errors
        assert result.deleted == 1
        assert not stale_dir.exists()
        assert not old_file.exists()

    def test_pull_only_keeps_stale_album_folders(self, tmp_path: Path, album_stub) -> None:
        syncer = _wire(tmp_path, album_stub, [_item("a")], {"strict_sync": False})
        syncer._sync_dir.mkdir(parents=True, exist_ok=True)
        stale_dir, old_file = self._plant_stale_album(syncer)

        result = syncer.sync_once()

        assert result.deleted == 0
        assert old_file.exists()
        assert stale_dir.is_dir()

    def test_partial_listing_keeps_stale_album_folders(self, tmp_path: Path, album_stub) -> None:
        """Deleting anything after a partly-read album is never safe."""
        syncer = _wire(tmp_path, album_stub, [_item("a")], complete=False)
        syncer._sync_dir.mkdir(parents=True, exist_ok=True)
        stale_dir, old_file = self._plant_stale_album(syncer)

        result = syncer.sync_once()

        assert result.deleted == 0
        assert old_file.exists()
        assert stale_dir.is_dir()

    def test_cancelled_sync_keeps_stale_album_folders(self, tmp_path: Path, album_stub) -> None:
        item = _item("a")
        syncer = _wire(tmp_path, album_stub, [item])
        syncer._sync_dir.mkdir(parents=True, exist_ok=True)
        stale_dir, old_file = self._plant_stale_album(syncer)

        def _responder(_params):
            syncer.cancel()
            return FakeResponse(iter_chunks=(b"bytes",), headers={"Content-Type": "image/jpeg"})

        syncer._http.route("GET", _media_url(item), _responder)

        result = syncer.sync_once()

        assert result.deleted == 0
        assert old_file.exists()
        assert stale_dir.is_dir()

    def test_stale_folder_holding_foreign_files_is_left_alone(
        self, tmp_path: Path, album_stub
    ) -> None:
        """Only folders holding nothing but this syncer's files are removed."""
        syncer = _wire(tmp_path, album_stub, [_item("a")])
        syncer._sync_dir.mkdir(parents=True, exist_ok=True)
        stale_dir, old_file = self._plant_stale_album(syncer)
        (stale_dir / "my_own_upload.jpg").write_bytes(b"mine")

        result = syncer.sync_once()

        assert result.deleted == 0
        assert old_file.exists()
        assert stale_dir.is_dir()

    def test_non_album_directories_are_never_touched(self, tmp_path: Path, album_stub) -> None:
        syncer = _wire(tmp_path, album_stub, [_item("a")])
        syncer._sync_dir.mkdir(parents=True, exist_ok=True)
        user_dir = syncer._sync_dir / "holiday-photos"
        user_dir.mkdir()
        (user_dir / "gphoto_lookalike.jpg").write_bytes(b"theirs")

        result = syncer.sync_once()

        assert result.success is True, result.errors
        assert (user_dir / "gphoto_lookalike.jpg").exists()

    def test_partial_listing_blocks_orphan_cleanup(self, tmp_path: Path, album_stub) -> None:
        """A partly-read album means the cycle cannot prove what to keep —
        nothing anywhere is deleted."""
        syncer = _wire(tmp_path, album_stub, [_item("a")], truncated=True)
        orphan = syncer._sync_dir / "album_ORPHANKEY"
        orphan.mkdir(parents=True)
        (orphan / "gphoto_old.jpg").write_bytes(b"old")

        result = syncer.sync_once()

        assert result.success is False  # truncation is reported
        assert orphan.is_dir()

    def test_a_folder_emptied_mid_prune_is_still_removed(self, tmp_path: Path, album_stub) -> None:
        """An entry that appears while the prune runs must not strand the folder.

        The functional suite hit exactly this on a live frame: every photo in the
        unconfigured album was deleted, the folder was not, and the frame's log said
        nothing at all — the failed ``rmdir()`` was suppressed.  A leftover ``album_*``
        folder is what the Media page lists and what the next scan walks, so it reads as
        an album that still has media.
        """
        from metixel.backend.sync.google_photos import SyncResult

        syncer = _wire(tmp_path, album_stub, [_item("a")])
        stale = syncer._sync_dir / "album_OLDKEY123"
        stale.mkdir(parents=True)
        # A download temp from a cycle that overlapped the prune.
        (stale / ".gphoto_late.tmp").write_bytes(b"partial")
        result = SyncResult()

        syncer._remove_empty_album_dir(stale, result)

        assert not stale.exists()
        assert result.deleted == 1
        assert result.errors == []

    def test_a_folder_holding_something_else_is_left_and_reported(
        self, tmp_path: Path, album_stub
    ) -> None:
        """Never delete a stranger's file — but never hide the leftover either."""
        from metixel.backend.sync.google_photos import SyncResult

        syncer = _wire(tmp_path, album_stub, [_item("a")])
        stale = syncer._sync_dir / "album_OLDKEY123"
        stale.mkdir(parents=True)
        (stale / "holiday.jpg").write_bytes(b"not written by this syncer")
        result = SyncResult()

        syncer._remove_empty_album_dir(stale, result)

        assert stale.is_dir()
        assert (stale / "holiday.jpg").is_file()
        assert result.errors, "a folder the prune could not remove must be reported"
        assert "album_OLDKEY123" in result.errors[0]
        assert "holiday.jpg" in result.errors[0], (
            "the report must name what is in the way: this case hid for several runs "
            "precisely because the log said only that the folder was still there"
        )

    def test_a_folder_blocked_by_someone_elses_subfolder_says_so(
        self, tmp_path: Path, album_stub
    ) -> None:
        from metixel.backend.sync.google_photos import SyncResult

        syncer = _wire(tmp_path, album_stub, [_item("a")])
        stale = syncer._sync_dir / "album_OLDKEY123"
        (stale / "shots").mkdir(parents=True)
        result = SyncResult()

        syncer._remove_empty_album_dir(stale, result)

        assert stale.is_dir()
        assert "shots [dir]" in result.errors[0]

    def test_a_folder_that_is_already_gone_is_not_an_error(
        self, tmp_path: Path, album_stub
    ) -> None:
        """Something else removing the folder first is the outcome we wanted."""
        from metixel.backend.sync.google_photos import SyncResult

        syncer = _wire(tmp_path, album_stub, [_item("a")])
        result = SyncResult()

        syncer._remove_empty_album_dir(syncer._sync_dir / "album_OLDKEY123", result)

        assert result.errors == []


# ---------------------------------------------------------------------------
# Pruning media the pipeline is still working on
# ---------------------------------------------------------------------------


class TestPruneCooperation:
    """A strict prune must not yank a file out from under the optimiser.

    This is what the intermittent stale-album-folder failure turned out to be.  One sync
    cycle downloads 28 photos, hands them to the optimisation queue, and its own prune at
    the end of the cycle unlinks them seconds later.  On the frame's network-mounted data
    tree, unlinking a file a worker still has open does not remove it: the client renames it
    to ``.nfs…`` *inside its own folder* and releases it when the last handle closes, so the
    folder the prune had just emptied refused ``rmdir()`` (``[Errno 39] Directory not
    empty``) and the leftover matched nothing either syncer recognises.

    Waiting one cycle (seconds) for a busy file is cheap.  Deleting under a live reader is
    what costs.
    """

    @staticmethod
    def _plant_orphan(syncer) -> tuple[Path, Path, Path]:
        orphan = syncer._sync_dir / "album_OLDKEY123"
        orphan.mkdir(parents=True, exist_ok=True)
        held = orphan / "gphoto_held.jpg"
        free = orphan / "gphoto_free.jpg"
        held.write_bytes(b"held")
        free.write_bytes(b"free")
        return orphan, held, free

    def test_the_file_a_worker_is_inside_survives_the_prune(
        self, tmp_path: Path, album_stub, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging

        syncer = _wire(tmp_path, album_stub, [_item("a")])
        syncer._sync_dir.mkdir(parents=True, exist_ok=True)
        orphan, held, free = self._plant_orphan(syncer)
        pipeline = FakePipeline(active=[held])
        syncer._pipeline = pipeline
        caplog.set_level(logging.INFO)

        result = syncer.sync_once()

        assert not free.exists(), "an idle file in an orphan folder is still deleted"
        assert held.exists(), "the optimiser has this file open — deleting it is the bug"
        assert orphan.is_dir(), "the folder genuinely still has media in it"
        assert result.deleted == 1
        assert result.deferred == 1
        assert result.errors == [], "deferring is a decision, not a failure"
        assert "still being processed" in caplog.text, (
            "a deferred file has to be findable in the log"
        )
        assert pipeline.forgotten == [[free]], "the queue must not keep optimising a pruned file"

    def test_the_folder_is_removed_in_full_once_nothing_is_reading_it(
        self, tmp_path: Path, album_stub
    ) -> None:
        """The next cycle, seconds later, finishes what this one deferred."""
        syncer = _wire(tmp_path, album_stub, [_item("a")])
        syncer._sync_dir.mkdir(parents=True, exist_ok=True)
        orphan, held, _free = self._plant_orphan(syncer)
        syncer._pipeline = FakePipeline(active=[])

        result = syncer.sync_once()

        assert not orphan.exists()
        assert not held.exists()
        assert result.deferred == 0

    def test_strict_sync_defers_the_album_photo_being_optimised(
        self, tmp_path: Path, album_stub
    ) -> None:
        """The same rule inside a live album: a mirror delete waits for the reader."""
        syncer = _wire(tmp_path, album_stub, [])
        album_dir = _album_dir(syncer)
        album_dir.mkdir(parents=True, exist_ok=True)
        held = album_dir / "gphoto_held.jpg"
        free = album_dir / "gphoto_free.jpg"
        held.write_bytes(b"held")
        free.write_bytes(b"free")
        syncer._pipeline = FakePipeline(active=[held])

        result = syncer.sync_once()

        assert result.success is True, result.errors
        assert held.exists()
        assert not free.exists()
        assert result.deleted == 1
        assert result.deferred == 1

    def test_a_pipeline_that_cannot_answer_does_not_abort_the_prune(
        self, tmp_path: Path, album_stub
    ) -> None:
        """Being unable to ask is not a reason to stop mirroring the album."""
        syncer = _wire(tmp_path, album_stub, [_item("a")])
        syncer._sync_dir.mkdir(parents=True, exist_ok=True)
        orphan, held, free = self._plant_orphan(syncer)
        syncer._pipeline = FakePipeline(active=[held], broken=True)

        result = syncer.sync_once()

        assert result.success is True, result.errors
        assert not held.exists()
        assert not free.exists()
        assert not orphan.exists()
        assert result.deferred == 0

    def test_without_a_pipeline_the_prune_deletes_what_it_finds(
        self, tmp_path: Path, album_stub
    ) -> None:
        """Nothing injected means the behaviour is exactly what it was before."""
        syncer = _wire(tmp_path, album_stub, [_item("a")])
        syncer._sync_dir.mkdir(parents=True, exist_ok=True)
        orphan, held, free = self._plant_orphan(syncer)

        result = syncer.sync_once()

        assert not held.exists()
        assert not orphan.exists()
        assert result.deferred == 0

    def test_the_pipeline_is_an_injected_port_not_the_concrete_queue(self) -> None:
        from metixel.shared.ports import MediaPipeline

        assert isinstance(FakePipeline(), MediaPipeline)


# ---------------------------------------------------------------------------
# Multiple albums in one cycle
# ---------------------------------------------------------------------------

SECOND_URL = "https://photos.app.goo.gl/SecondAlbum"


class TestMultiAlbum:
    def _wire_two(self, tmp_path: Path, album_stub, cfg_albums: list | None = None):
        album_stub["by_url"] = {
            ALBUM_URL: {"items": [_item("a")], "album_key": "KEY1", "title": "Holiday"},
            SECOND_URL: {"items": [_item("b")], "album_key": "KEY2", "title": "Wedding"},
        }
        http = FakeHttpGateway()
        for key in ("a", "b"):
            item = _item(key)
            http.route(
                "GET",
                _media_url(item),
                FakeResponse(
                    iter_chunks=(b"bytes-", item["media_key"].encode()),
                    headers={"Content-Type": "image/jpeg"},
                ),
            )
        return _make_syncer(
            tmp_path,
            http,
            {
                "albums": cfg_albums
                or [
                    {"url": ALBUM_URL, "album_key": "KEY1", "title": "Holiday"},
                    {"url": SECOND_URL, "album_key": "KEY2", "title": "Wedding"},
                ]
            },
        )

    def test_each_album_mirrors_into_its_own_folder(self, tmp_path: Path, album_stub) -> None:
        from metixel.backend.sync.google_photos import GooglePhotosSyncer

        syncer = self._wire_two(tmp_path, album_stub)

        result = syncer.sync_once()

        assert result.success is True, result.errors
        assert result.downloaded == 2
        assert [a.title for a in result.albums] == ["Holiday", "Wedding"]
        stem_a = GooglePhotosSyncer._stem_for(_item("a")) + ".jpg"
        stem_b = GooglePhotosSyncer._stem_for(_item("b")) + ".jpg"
        assert (syncer._sync_dir / "album_KEY1" / stem_a).exists()
        assert (syncer._sync_dir / "album_KEY2" / stem_b).exists()

    def test_a_failed_album_does_not_abort_the_others(self, tmp_path: Path, album_stub) -> None:
        from metixel.backend.sync.google_photos_album import SharedAlbumError

        syncer = self._wire_two(tmp_path, album_stub)
        album_stub["by_url"][ALBUM_URL]["raise"] = SharedAlbumError("No photos found")

        result = syncer.sync_once()

        assert result.success is False
        assert result.downloaded == 1  # the Wedding album still synced
        assert result.albums[0].success is False
        assert result.albums[1].success is True
        # Errors are attributed to their album when several are in play.
        assert any("Holiday: No photos found" in e for e in result.errors)


# ---------------------------------------------------------------------------
# Connection probe
# ---------------------------------------------------------------------------


class TestProbeSharedAlbum:
    def test_empty_url(self) -> None:
        from metixel.backend.sync.google_photos import probe_shared_album

        assert probe_shared_album("")["ok"] is False

    def test_non_album_url(self) -> None:
        from metixel.backend.sync.google_photos import probe_shared_album

        result = probe_shared_album("https://example.com/album")
        assert result["ok"] is False
        assert "share link" in result["error"]

    def test_reports_the_first_page_count(self, monkeypatch) -> None:
        import metixel.backend.sync.google_photos as gp

        monkeypatch.setattr(
            gp.album,
            "fetch_album",
            lambda url, **k: {
                "title": "Holiday",
                "items": [{}, {}, {}],
                "pages": 1,
                "truncated": True,
            },
        )

        result = gp.probe_shared_album("https://photos.google.com/share/ABC?key=K")

        assert result["ok"] is True
        assert result["count"] == 3
        assert result["has_more_pages"] is True
        assert "Holiday" in result["message"]

    def test_reader_failure_is_reported(self, monkeypatch) -> None:
        import metixel.backend.sync.google_photos as gp
        from metixel.backend.sync.google_photos_album import SharedAlbumError

        def _boom(url, **k):
            raise SharedAlbumError("Album not found (HTTP 404)")

        monkeypatch.setattr(gp.album, "fetch_album", _boom)

        result = gp.probe_shared_album("https://photos.google.com/share/ABC?key=K")

        assert result["ok"] is False
        assert "404" in result["error"]

    def test_connection_error_is_reported(self, monkeypatch) -> None:
        import requests

        import metixel.backend.sync.google_photos as gp

        def _boom(url, **k):
            raise requests.exceptions.ConnectionError("no route to host")

        monkeypatch.setattr(gp.album, "fetch_album", _boom)

        result = gp.probe_shared_album("https://photos.google.com/share/ABC?key=K")

        assert result["ok"] is False
        assert "Could not reach Google" in result["error"]

    def test_timeout_is_reported(self, monkeypatch) -> None:
        import requests

        import metixel.backend.sync.google_photos as gp

        def _boom(url, **k):
            raise requests.exceptions.Timeout("read timed out")

        monkeypatch.setattr(gp.album, "fetch_album", _boom)

        result = gp.probe_shared_album("https://photos.google.com/share/ABC?key=K")

        assert result["ok"] is False
        assert "timed out" in result["error"]


# ---------------------------------------------------------------------------
# Download retries and disk-space guard
# ---------------------------------------------------------------------------


def _http_error(status: int) -> Exception:
    """A requests ``HTTPError`` (the retry loop only logs its status code)."""
    import requests

    return requests.exceptions.HTTPError(f"HTTP {status}")


class FlakyDownloadGateway:
    """Serves every GET by failing *fail_with* times, then returning *final*."""

    def __init__(self, fail_with: list[Exception], final: Any) -> None:
        self._fail_with = fail_with
        self._final = final
        self.attempts = 0

    def get(
        self, url, *, headers=None, params=None, stream: bool = False, timeout=None, verify=None
    ):
        self.attempts += 1
        if self.attempts <= len(self._fail_with):
            raise self._fail_with[self.attempts - 1]
        return self._final


class TestDownloadRetries:
    """``_download_with_retries`` backs off on transient statuses, gives up loudly."""

    @pytest.fixture(autouse=True)
    def no_sleep(self, monkeypatch):
        """The 5 s / 10 s backoff delays must not slow the suite down."""
        import metixel.backend.sync.google_photos as gp

        monkeypatch.setattr(gp.time, "sleep", lambda _s: None)

    def _syncer_with_one_item(self, tmp_path: Path, album_stub, gateway):
        """A syncer whose album holds one downloadable item, served by *gateway*."""
        album_stub["items"] = [_item("retry")]
        return _make_syncer(tmp_path, gateway)

    def test_transient_http_error_is_retried_then_succeeds(
        self, tmp_path: Path, album_stub
    ) -> None:
        gateway = FlakyDownloadGateway(
            [_http_error(500), _http_error(503)],
            FakeResponse(iter_chunks=(b"bytes",), headers={"Content-Type": "image/jpeg"}),
        )
        syncer = self._syncer_with_one_item(tmp_path, album_stub, gateway)

        result = syncer.sync_once()

        assert result.success is True, result.errors
        assert result.downloaded == 1
        assert gateway.attempts == 3  # two failures + the success

    def test_timeout_exhaustion_is_reported(self, tmp_path: Path, album_stub) -> None:
        import requests

        import metixel.backend.sync.google_photos as gp

        gateway = FlakyDownloadGateway(
            [requests.exceptions.Timeout("t")] * gp._MAX_RETRIES,
            FakeResponse(),  # never reached
        )
        syncer = self._syncer_with_one_item(tmp_path, album_stub, gateway)

        result = syncer.sync_once()

        assert result.success is False
        assert any("Timeout downloading" in e for e in result.errors)
        assert gateway.attempts == gp._MAX_RETRIES

    def test_connection_error_exhaustion_is_reported(self, tmp_path: Path, album_stub) -> None:
        import requests

        import metixel.backend.sync.google_photos as gp

        gateway = FlakyDownloadGateway(
            [requests.exceptions.ConnectionError("c")] * gp._MAX_RETRIES,
            FakeResponse(),  # never reached
        )
        syncer = self._syncer_with_one_item(tmp_path, album_stub, gateway)

        result = syncer.sync_once()

        assert result.success is False
        assert any("Connection failed" in e for e in result.errors)
        assert gateway.attempts == gp._MAX_RETRIES


class FakeDiskUsage:
    """The ``shutil.disk_usage`` return surface (only ``free`` is read)."""

    def __init__(self, free: int) -> None:
        self.free = free


class TestDiskSpaceGuard:
    def test_low_free_space_aborts_the_download(
        self, tmp_path: Path, album_stub, monkeypatch
    ) -> None:
        import metixel.backend.sync.google_photos as gp

        syncer = _wire(tmp_path, album_stub, [_item("a")])
        monkeypatch.setattr(
            gp.shutil,
            "disk_usage",
            lambda _p: FakeDiskUsage(free=1024 * 1024),  # 1 MB
        )

        result = syncer.sync_once()

        assert result.success is False
        assert any("Insufficient disk space" in e for e in result.errors)
        assert list(_album_dir(syncer).iterdir()) == []

    def test_unreadable_filesystem_proceeds_anyway(
        self, tmp_path: Path, album_stub, monkeypatch
    ) -> None:
        """A statvfs failure (e.g. a network share) must not block downloads."""
        import metixel.backend.sync.google_photos as gp

        syncer = _wire(tmp_path, album_stub, [_item("a")])

        def _boom(_p):
            raise OSError("statvfs not supported")

        monkeypatch.setattr(gp.shutil, "disk_usage", _boom)

        result = syncer.sync_once()

        assert result.success is True, result.errors
        assert result.downloaded == 1


# ---------------------------------------------------------------------------
# The background run() loop
# ---------------------------------------------------------------------------


class TestRunLoop:
    @pytest.fixture
    def stop_after_first_sleep(self, monkeypatch):
        """Make ``time.sleep`` flip the stop flag, so run() exits after one cycle."""

        def _install(syncer) -> None:
            import metixel.backend.sync.google_photos as gp

            def _sleep(_s):
                syncer._running = False

            monkeypatch.setattr(gp.time, "sleep", _sleep)

        return _install

    def test_disabled_syncer_runs_no_cycles(
        self, tmp_path: Path, album_stub, stop_after_first_sleep
    ) -> None:
        syncer = _make_syncer(tmp_path, FakeHttpGateway(), {"enabled": False})
        stop_after_first_sleep(syncer)

        syncer.run()  # must return, not raise

        assert album_stub["calls"] == []

    def test_enabled_syncer_runs_one_cycle(
        self, tmp_path: Path, album_stub, stop_after_first_sleep
    ) -> None:
        syncer = _wire(tmp_path, album_stub, [_item("a")], {"enabled": True})
        stop_after_first_sleep(syncer)

        syncer.run()

        assert len(album_stub["calls"]) == 1
        assert syncer.get_last_result() is not None
        assert syncer.get_last_result().downloaded == 1

    def test_an_unreadable_album_does_not_kill_the_loop(
        self, tmp_path: Path, album_stub, stop_after_first_sleep
    ) -> None:
        """A failed cycle is recorded and the loop still exits cleanly."""
        from metixel.backend.sync.google_photos_album import SharedAlbumError

        syncer = _wire(tmp_path, album_stub, [], {"enabled": True})
        album_stub["raise"] = SharedAlbumError("Google changed the page")
        stop_after_first_sleep(syncer)

        syncer.run()  # must not propagate

        result = syncer.get_last_result()
        assert result is not None
        assert result.success is False
        assert "Google changed the page" in result.errors[0]


# ---------------------------------------------------------------------------
# Daemon wiring — the web routes must drive the daemon's syncer instance
# ---------------------------------------------------------------------------


class TestDaemonWiring:
    def test_daemon_starts_and_exposes_the_shared_syncer(self, tmp_path: Path, monkeypatch) -> None:
        """``_start_sync_engine`` must expose ``daemon.google_photos_syncer``
        and run THAT instance — the web routes rely on the identity to share
        the overlap guard and the cancel flag with the scheduled cycle."""
        from unittest import mock

        import metixel.backend.daemon as daemon_mod
        from metixel.backend.sync.google_photos import GooglePhotosSyncer
        from metixel.shared.config import Config

        config_path = tmp_path / "config.json"
        Config().save(config_path)
        monkeypatch.setattr(daemon_mod, "IPCClient", mock.Mock())
        monkeypatch.setenv("METIXEL_RUN_DIR", str(tmp_path / "run"))

        daemon = daemon_mod.BackendDaemon(config_path)

        # Capture the threads instead of running them.
        threads: list[mock.Mock] = []

        def _fake_thread(target=None, name=None, daemon=None):  # noqa: ARG001
            t = mock.Mock()
            t.target = target
            t.name = name
            threads.append(t)
            return t

        monkeypatch.setattr(daemon_mod.threading, "Thread", _fake_thread)

        daemon._start_sync_engine()

        gp_threads = [t for t in threads if t.name == "google-photos-syncer"]
        assert len(gp_threads) == 1, "the Google Photos syncer thread was not started"
        syncer = getattr(daemon, "google_photos_syncer", None)
        assert isinstance(syncer, GooglePhotosSyncer)
        assert gp_threads[0].target == syncer.run


# ---------------------------------------------------------------------------
# TLS verification kwargs (ssl_ca_cert / ssl_relaxed)
# ---------------------------------------------------------------------------


class TestGooglePhotosSslVerification:
    """Strict system trust by default; an uploaded CA or the opt-in
    ``ssl_relaxed`` toggle change the ``verify`` kwarg."""

    def _kwargs(self, tmp_path: Path, cfg: dict) -> dict:
        syncer = _make_syncer(tmp_path, FakeHttpGateway(), cfg)
        kwargs: dict[str, Any] = syncer._verify_kwargs()
        return kwargs

    def test_default_verifies_against_system_trust(self, tmp_path: Path) -> None:
        # No kwargs at all → requests' default (system trust, verification on).
        assert self._kwargs(tmp_path, {}) == {}

    def test_selected_ca_is_passed_as_verify_path(self, tmp_path: Path, monkeypatch) -> None:
        import metixel.backend.sync.google_photos as gp_mod

        monkeypatch.setattr(gp_mod, "resolve_ca_path", lambda name: f"/ca/{name}.pem")
        kwargs = self._kwargs(tmp_path, {"ssl_ca_cert": "my-ca"})
        assert kwargs == {"verify": "/ca/my-ca.pem"}

    def test_relaxed_disables_verification(self, tmp_path: Path) -> None:
        assert self._kwargs(tmp_path, {"ssl_relaxed": True}) == {"verify": False}

    def test_relaxed_takes_precedence_over_ca(self, tmp_path: Path, monkeypatch) -> None:
        import metixel.backend.sync.google_photos as gp_mod

        monkeypatch.setattr(gp_mod, "resolve_ca_path", lambda name: f"/ca/{name}.pem")
        kwargs = self._kwargs(tmp_path, {"ssl_relaxed": True, "ssl_ca_cert": "my-ca"})
        assert kwargs == {"verify": False}
