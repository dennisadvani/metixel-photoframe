# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Media API endpoints — thumbnail serving and media listing."""

from __future__ import annotations

import io
import json

import pytest


class TestServeThumbnail:
    def test_invalid_extension_returns_403(self, client):
        resp = client.get("/api/media/thumbnail/evil.png")
        assert resp.status_code == 403

    def test_served_from_cache(self, client, tmp_path, monkeypatch):
        import metixel.backend.web.routes.media as media_mod

        thumb_dir = tmp_path / "thumbnails"
        thumb_dir.mkdir(parents=True)
        (thumb_dir / "photo.jpg").write_bytes(b"\xff\xd8fakejpeg")
        monkeypatch.setattr(media_mod, "_resolve_cache_dir", lambda state: tmp_path)

        resp = client.get("/api/media/thumbnail/photo.jpg")
        assert resp.status_code == 200
        assert resp.data == b"\xff\xd8fakejpeg"
        assert resp.mimetype == "image/jpeg"

    def test_missing_thumbnail_returns_404(self, client, tmp_path, monkeypatch):
        import metixel.backend.web.routes.media as media_mod

        monkeypatch.setattr(media_mod, "_resolve_cache_dir", lambda state: tmp_path)
        resp = client.get("/api/media/thumbnail/nope.jpg")
        assert resp.status_code == 404

    def test_video_frame_served_from_cache_videos(self, client, tmp_path, monkeypatch):
        """``<cache>/videos/<hash>.<N>.frame.jpg`` frames are served (resized)."""
        import metixel.backend.web.routes.media as media_mod

        pytest.importorskip("PIL")
        from PIL import Image

        videos_dir = tmp_path / "videos"
        videos_dir.mkdir(parents=True)
        Image.new("RGB", (1280, 720), "red").save(videos_dir / "abc123.2.frame.jpg", "JPEG")
        monkeypatch.setattr(media_mod, "_resolve_cache_dir", lambda state: tmp_path)

        resp = client.get("/api/media/thumbnail/abc123.2.frame.jpg")
        assert resp.status_code == 200
        assert resp.mimetype == "image/jpeg"
        with Image.open(io.BytesIO(resp.data)) as img:
            assert max(img.size) <= 320

    def test_non_frame_name_not_looked_up_in_videos(self, client, tmp_path, monkeypatch):
        """Only the strict ``<hash>.<N>.frame.jpg`` shape is served from
        cache/videos — an arbitrary jpg dropped there is not exposed."""
        import metixel.backend.web.routes.media as media_mod

        videos_dir = tmp_path / "videos"
        videos_dir.mkdir(parents=True)
        (videos_dir / "random.jpg").write_bytes(b"\xff\xd8fake")
        monkeypatch.setattr(media_mod, "_resolve_cache_dir", lambda state: tmp_path)
        assert client.get("/api/media/thumbnail/random.jpg").status_code == 404

    def test_media_tree_not_searched(self, client, tmp_path, monkeypatch):
        """The old rglob-the-media-tree fallback is gone: a jpg in the watch
        folder is not served via the thumbnail route."""
        import metixel.backend.web.routes.media as media_mod
        import metixel.shared.config as config_mod

        media_dir = tmp_path / "media"
        media_dir.mkdir()
        (media_dir / "photo.jpg").write_bytes(b"\xff\xd8fake")
        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: [media_dir])
        monkeypatch.setattr(media_mod, "_resolve_cache_dir", lambda state: tmp_path / "cache")
        assert client.get("/api/media/thumbnail/photo.jpg").status_code == 404


class TestListMedia:
    def test_list_empty_watch_path(self, client, tmp_path, monkeypatch):
        import metixel.shared.config as config_mod

        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: [tmp_path])
        resp = client.get("/api/media/list")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["total"] == 0
        assert data["items"] == []
        assert data["images"] == 0
        assert data["videos"] == 0

    def test_list_image_in_watch_path(self, client, tmp_path, monkeypatch):
        from PIL import Image

        import metixel.shared.config as config_mod

        img_path = tmp_path / "photo.png"
        Image.new("RGB", (2, 3)).save(img_path)
        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: [tmp_path])

        resp = client.get("/api/media/list")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["total"] == 1
        assert data["images"] == 1
        item = data["items"][0]
        assert item["name"] == "photo.png"
        assert item["width"] == 2
        assert item["height"] == 3
        assert item["media_type"] == "image"


class TestListMediaFileVanishesMidRequest:
    """A file listed by the cached scan can be gone before it is serialised.

    Regression guard for an HTTP 500 that took down the WHOLE listing.

    ``list_media()`` caches the file list, then calls ``entry.stat()`` per
    item.  If a file disappeared in between — the user deleted it, or
    Immich/rsync moved it — ``stat()`` raised ``FileNotFoundError``.  That is
    the case the ``except`` block below was written for, but the old handler
    **re-called ``entry.stat()``** while building its fallback dict, so the
    same exception escaped unhandled and Flask returned:

        HTTP 500 /api/media/list
        FileNotFoundError: [Errno 2] No such file or directory: .../photo.png

    The window is wide because the cache lives for ``_CACHE_TTL`` (60 s), so a
    delete is followed by up to a minute of calls that still have the dead
    path in their list.  A user sees "Could not load the media library" purely
    as a consequence of having deleted a photo.

    These tests inject the race directly (delete between scan and serialise)
    rather than trying to time it over HTTP, so the failure mode is
    deterministic.
    """

    @staticmethod
    def _library(tmp_path):
        from PIL import Image

        root = tmp_path / "my_media"
        root.mkdir()
        Image.new("RGB", (2, 3)).save(root / "keeper.png")
        Image.new("RGB", (2, 3)).save(root / "vanishes.png")
        return root

    def test_missing_file_is_skipped_and_listing_still_succeeds(
        self, client, tmp_path, monkeypatch
    ):
        """Deleting between scan and serialise must not 500 the listing."""
        root = self._library(tmp_path)
        monkeypatch.setattr("metixel.shared.config.resolve_watch_paths", lambda config: [root])

        # Prime the cache with both files.
        first = json.loads(client.get("/api/media/list").data)
        assert first["total"] == 2
        assert {i["name"] for i in first["items"]} == {"keeper.png", "vanishes.png"}

        # The file disappears WITHOUT invalidating the cache — exactly the
        # window the 500 lived in.
        (root / "vanishes.png").unlink()

        resp = client.get("/api/media/list")
        assert resp.status_code == 200, (
            "a file disappearing mid-request must not fail the whole listing "
            f"(got HTTP {resp.status_code})"
        )
        data = json.loads(resp.data)
        names = [i["name"] for i in data["items"]]
        assert names == ["keeper.png"], "the vanished file must not be listed"
        assert data["total"] == 1, "total must exclude the vanished file"

    def test_total_matches_items_so_pagination_is_honest(self, client, tmp_path, monkeypatch):
        """``total`` must not count files that were dropped.

        ``has_more`` is ``(offset + limit) < total``, so a ``total`` that
        includes vanished files would offer a "Load more" button that returns
        nothing.
        """
        root = self._library(tmp_path)
        monkeypatch.setattr("metixel.shared.config.resolve_watch_paths", lambda config: [root])

        client.get("/api/media/list")  # prime the cache
        (root / "vanishes.png").unlink()

        data = json.loads(client.get("/api/media/list").data)
        assert data["total"] == len(data["items"])
        assert data["has_more"] is False

    def test_unreadable_probe_still_lists_the_item(self, client, tmp_path, monkeypatch):
        """A corrupt image must still be LISTED (so it can be deleted).

        This is the case the ``except`` block legitimately exists for.  The
        file is present and stat-able but cannot be probed, so it should come
        back with zero dimensions rather than being dropped.
        """
        root = tmp_path / "my_media"
        root.mkdir()
        bad = root / "corrupt.png"
        # Valid extension, stat-able, but not a decodable image.  Padded so the
        # reported size is a non-zero number of KB.
        bad.write_bytes(b"not really a png" + b"0" * 4096)
        monkeypatch.setattr("metixel.shared.config.resolve_watch_paths", lambda config: [root])

        resp = client.get("/api/media/list")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert [i["name"] for i in data["items"]] == ["corrupt.png"]
        item = data["items"][0]
        assert item["width"] == 0
        assert item["height"] == 0
        # The size comes from the single stat() taken before probing — the
        # handler must not need to touch the filesystem again.
        assert item["size_kb"] == round(bad.stat().st_size / 1024, 1)

    def test_fallback_handler_does_not_re_read_the_filesystem(self, client, tmp_path, monkeypatch):
        """The ``except`` branch must not call ``stat()`` again.

        This is the precise defect that caused the 500: the fallback dict was
        built with ``round(entry.stat().st_size / 1024, 1)``, so when the
        original failure WAS a missing file, the handler raised the identical
        exception and Flask returned 500 for the whole listing.

        Reproduced by making the probe raise *and* removing the file
        afterwards — the window is real (the probe is the slow part: PIL open
        for an image, ffprobe for a video), so a file deleted while its
        thumbnail is being generated lands exactly here.  A re-stat in the
        handler then kills the request.

        Asserting on the SIZE is what makes this pin the implementation: the
        value must come from the stat taken before the probe, never from a
        second read.
        """
        import metixel.backend.web.routes.media as media_mod

        root = tmp_path / "my_media"
        root.mkdir()
        victim = root / "vanishing.png"
        victim.write_bytes(b"not really a png" + b"0" * 4096)
        expected_size_kb = round(victim.stat().st_size / 1024, 1)

        monkeypatch.setattr("metixel.shared.config.resolve_watch_paths", lambda config: [root])

        # Make the probe fail, and delete the file as a side effect — i.e. the
        # file is gone by the time the handler builds its fallback, while the
        # stat taken before the probe is still valid.
        def probe_then_vanish(entry):
            victim.unlink(missing_ok=True)
            raise OSError("thumbnail generation failed")

        monkeypatch.setattr(media_mod, "_probe_image", probe_then_vanish)

        resp = client.get("/api/media/list")
        assert resp.status_code == 200, (
            "a probe failure must not 500 the listing; the fallback handler "
            "re-read the filesystem and re-raised"
        )
        data = json.loads(resp.data)
        assert [i["name"] for i in data["items"]] == ["vanishing.png"]
        assert data["items"][0]["size_kb"] == expected_size_kb


class TestListMediaFilters:
    """Server-side filtering of the media list (name / folder / type)."""

    @staticmethod
    def _make_library(tmp_path):
        """Create a small library: two images + one video across two folders."""
        from PIL import Image

        folder_a = tmp_path / "folder_a"
        folder_b = tmp_path / "folder_b"
        folder_a.mkdir()
        folder_b.mkdir()
        Image.new("RGB", (2, 3)).save(folder_a / "beach.png")
        Image.new("RGB", (2, 3)).save(folder_a / "mountain.png")
        Image.new("RGB", (2, 3)).save(folder_b / "beach.png")
        # A tiny video file (probe will fail gracefully → width/height 0)
        (folder_b / "clip.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
        return [folder_a, folder_b]

    def test_filter_by_name(self, client, tmp_path, monkeypatch):
        import metixel.shared.config as config_mod

        paths = self._make_library(tmp_path)
        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: paths)

        resp = client.get("/api/media/list?name=mountain")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["total"] == 1
        assert data["items"][0]["name"] == "mountain.png"

    def test_filter_by_name_case_insensitive(self, client, tmp_path, monkeypatch):
        import metixel.shared.config as config_mod

        paths = self._make_library(tmp_path)
        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: paths)

        resp = client.get("/api/media/list?name=MOUNTAIN")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["total"] == 1
        assert data["items"][0]["name"] == "mountain.png"

    def test_filter_by_type_video(self, client, tmp_path, monkeypatch):
        import metixel.shared.config as config_mod

        paths = self._make_library(tmp_path)
        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: paths)

        resp = client.get("/api/media/list?type=video")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["total"] == 1
        assert data["videos"] == 1
        assert data["images"] == 0
        assert data["items"][0]["name"] == "clip.mp4"

    def test_filter_by_type_image(self, client, tmp_path, monkeypatch):
        import metixel.shared.config as config_mod

        paths = self._make_library(tmp_path)
        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: paths)

        resp = client.get("/api/media/list?type=image")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["total"] == 3
        assert data["images"] == 3
        assert data["videos"] == 0
        assert all(i["media_type"] == "image" for i in data["items"])

    def test_filter_by_folder(self, client, tmp_path, monkeypatch):
        import metixel.shared.config as config_mod

        paths = self._make_library(tmp_path)
        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: paths)

        resp = client.get("/api/media/list?folder=folder_b")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["total"] == 2
        names = {i["name"] for i in data["items"]}
        assert names == {"beach.png", "clip.mp4"}

    def test_combined_filters(self, client, tmp_path, monkeypatch):
        import metixel.shared.config as config_mod

        paths = self._make_library(tmp_path)
        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: paths)

        # beach.png exists in both folders; folder_a + name=beach → 1 result
        resp = client.get("/api/media/list?folder=folder_a&name=beach")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["total"] == 1
        assert data["items"][0]["name"] == "beach.png"
        assert data["items"][0]["folder"] == "folder_a"

    def test_filter_no_match_returns_empty(self, client, tmp_path, monkeypatch):
        import metixel.shared.config as config_mod

        paths = self._make_library(tmp_path)
        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: paths)

        resp = client.get("/api/media/list?name=doesnotexist")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["total"] == 0
        assert data["items"] == []
        assert data["images"] == 0
        assert data["videos"] == 0

    def test_filter_respects_pagination(self, client, tmp_path, monkeypatch):
        import metixel.shared.config as config_mod

        paths = self._make_library(tmp_path)
        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: paths)

        # 3 images total; limit=2 → first page has 2, has_more True
        resp = client.get("/api/media/list?type=image&limit=2")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["total"] == 3
        assert len(data["items"]) == 2
        assert data["has_more"] is True

        # Second page returns the remaining 1
        resp2 = client.get("/api/media/list?type=image&limit=2&offset=2")
        data2 = json.loads(resp2.data)
        assert len(data2["items"]) == 1
        assert data2["has_more"] is False


class TestListMediaSyncedFlag:
    """Items under a syncer's folder are flagged ``synced`` so the UI can hide
    the per-item Delete menu for them."""

    def test_synced_flag_reflects_immich_sync_dir(self, client, mock_state, tmp_path, monkeypatch):
        from PIL import Image

        import metixel.shared.config as config_mod

        local = tmp_path / "my_media"
        synced = tmp_path / "immich"
        local.mkdir()
        synced.mkdir()
        Image.new("RGB", (2, 3)).save(local / "mine.png")
        Image.new("RGB", (2, 3)).save(synced / "theirs.png")
        mock_state.update_config("sync", {"immich": {"sync_dir": str(synced)}})
        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: [local, synced])

        resp = client.get("/api/media/list")
        assert resp.status_code == 200
        by_name = {i["name"]: i for i in json.loads(resp.data)["items"]}
        assert by_name["mine.png"]["synced"] is False
        assert by_name["theirs.png"]["synced"] is True

    def test_synced_flag_reflects_google_photos_sync_dir(
        self, client, mock_state, tmp_path, monkeypatch
    ):
        from PIL import Image

        import metixel.shared.config as config_mod

        local = tmp_path / "my_media"
        synced = tmp_path / "gphotos"
        local.mkdir()
        synced.mkdir()
        Image.new("RGB", (2, 3)).save(local / "mine.png")
        Image.new("RGB", (2, 3)).save(synced / "gphoto_abc.png")
        mock_state.update_config("sync", {"google_photos": {"sync_dir": str(synced)}})
        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: [local, synced])

        resp = client.get("/api/media/list")
        assert resp.status_code == 200
        by_name = {i["name"]: i for i in json.loads(resp.data)["items"]}
        assert by_name["mine.png"]["synced"] is False
        assert by_name["gphoto_abc.png"]["synced"] is True

    def test_delete_refuses_a_google_photos_file(self, client, mock_state, tmp_path, monkeypatch):
        from PIL import Image

        import metixel.shared.config as config_mod

        synced = tmp_path / "gphotos"
        synced.mkdir()
        target = synced / "gphoto_abc.png"
        Image.new("RGB", (2, 3)).save(target)
        mock_state.update_config("sync", {"google_photos": {"sync_dir": str(synced)}})
        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: [synced])

        resp = client.post(
            "/api/media/delete", json={"folder": synced.name, "path": "gphoto_abc.png"}
        )

        assert resp.status_code == 403
        # The hint must point at the shared album — the Picker-mode wording
        # ("picked selection") was retired with the OAuth flow.
        assert "shared album" in json.loads(resp.data)["hint"]
        assert target.exists()


class TestDeleteLibraryMedia:
    """``POST /api/media/delete`` — delete one library item by folder + path."""

    @staticmethod
    def _library(tmp_path):
        from PIL import Image

        root = tmp_path / "my_media"
        (root / "sub").mkdir(parents=True)
        Image.new("RGB", (2, 3)).save(root / "top.png")
        Image.new("RGB", (2, 3)).save(root / "sub" / "nested.png")
        return root

    def test_deletes_file_by_folder_and_relative_path(
        self, client, mock_state, tmp_path, monkeypatch
    ):
        import metixel.shared.config as config_mod

        root = self._library(tmp_path)
        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: [root])

        resp = client.post(
            "/api/media/delete", json={"folder": "my_media", "path": "sub/nested.png"}
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["status"] == "ok"
        assert body["deleted"] is True
        assert body["name"] == "nested.png"
        assert not (root / "sub" / "nested.png").exists()
        assert (root / "top.png").exists()

    def test_deleted_file_disappears_from_next_listing(
        self, client, mock_state, tmp_path, monkeypatch
    ):
        """The file-list cache must be invalidated so the UI doesn't keep
        showing a file that is gone."""
        import metixel.shared.config as config_mod

        root = self._library(tmp_path)
        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: [root])

        first = json.loads(client.get("/api/media/list").data)
        assert first["total"] == 2

        client.post("/api/media/delete", json={"folder": "my_media", "path": "top.png"})

        second = json.loads(client.get("/api/media/list").data)
        assert second["total"] == 1
        assert [i["name"] for i in second["items"]] == ["nested.png"]

    def test_removes_matching_playlist_item(self, client, mock_state, tmp_path, monkeypatch):
        import metixel.shared.config as config_mod
        from metixel.shared.models import MediaItem, MediaType

        root = self._library(tmp_path)
        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: [root])
        target = (root / "top.png").resolve()
        mock_state.add_playlist_items(
            [
                MediaItem(
                    id="top",
                    original_path=target,
                    cached_path=target,
                    media_type=MediaType.IMAGE,
                    width=2,
                    height=3,
                )
            ]
        )

        resp = client.post("/api/media/delete", json={"folder": "my_media", "path": "top.png"})
        assert resp.status_code == 200
        assert all(i.id != "top" for i in mock_state.get_playlist())

    def test_falls_back_to_any_watch_path_when_folder_name_is_wrong(
        self, client, mock_state, tmp_path, monkeypatch
    ):
        import metixel.shared.config as config_mod

        root = self._library(tmp_path)
        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: [root])

        resp = client.post("/api/media/delete", json={"folder": "", "path": "top.png"})
        assert resp.status_code == 200
        assert not (root / "top.png").exists()

    def test_requires_path(self, client):
        resp = client.post("/api/media/delete", json={"folder": "my_media"})
        assert resp.status_code == 400

    def test_unknown_file_is_404(self, client, mock_state, tmp_path, monkeypatch):
        import metixel.shared.config as config_mod

        root = self._library(tmp_path)
        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: [root])

        resp = client.post("/api/media/delete", json={"folder": "my_media", "path": "nope.png"})
        assert resp.status_code == 404

    @pytest.mark.parametrize(
        "bad_path",
        ["../outside.png", "sub/../../outside.png", "/etc/passwd"],
    )
    def test_refuses_paths_outside_watch_folder(
        self, client, mock_state, tmp_path, monkeypatch, bad_path
    ):
        import metixel.shared.config as config_mod

        root = self._library(tmp_path)
        outside = tmp_path / "outside.png"
        outside.write_bytes(b"x")
        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: [root])

        resp = client.post("/api/media/delete", json={"folder": "my_media", "path": bad_path})
        assert resp.status_code == 404
        assert outside.exists()

    def test_refuses_symlink_escaping_watch_folder(self, client, mock_state, tmp_path, monkeypatch):
        import metixel.shared.config as config_mod

        root = self._library(tmp_path)
        outside = tmp_path / "outside.png"
        outside.write_bytes(b"x")
        (root / "link.png").symlink_to(outside)
        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: [root])

        resp = client.post("/api/media/delete", json={"folder": "my_media", "path": "link.png"})
        assert resp.status_code == 404
        assert outside.exists()

    def test_refuses_immich_synced_file(self, client, mock_state, tmp_path, monkeypatch):
        from PIL import Image

        import metixel.shared.config as config_mod

        synced = tmp_path / "immich"
        synced.mkdir()
        Image.new("RGB", (2, 3)).save(synced / "theirs.png")
        mock_state.update_config("sync", {"immich": {"sync_dir": str(synced)}})
        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: [synced])

        resp = client.post("/api/media/delete", json={"folder": "immich", "path": "theirs.png"})
        assert resp.status_code == 403
        assert (synced / "theirs.png").exists()


class TestRotateShowPreview:
    """``/api/media/rotate``, ``/api/media/show`` and ``/api/media/preview``."""

    @staticmethod
    def _library(tmp_path, monkeypatch):
        from PIL import Image

        import metixel.shared.config as config_mod

        root = tmp_path / "my_media"
        root.mkdir()
        Image.new("RGB", (60, 40), "red").save(root / "photo.jpg", "JPEG")
        (root / "clip.mp4").write_bytes(b"\x00" * 64)
        monkeypatch.setattr(config_mod, "resolve_watch_paths", lambda config: [root])
        return root

    @staticmethod
    def _playlist_item(mock_state, path, item_id="pid"):
        from metixel.shared.models import MediaItem, MediaType

        item = MediaItem(
            id=item_id,
            original_path=path.resolve(),
            cached_path=path.resolve(),
            media_type=MediaType.IMAGE,
            width=60,
            height=40,
        )
        mock_state.add_playlist_items([item])
        return item

    # -- rotate --------------------------------------------------------------

    def test_rotate_turns_image_and_returns_fresh_thumbnail(
        self, client, mock_state, tmp_path, monkeypatch
    ):
        from PIL import Image

        root = self._library(tmp_path, monkeypatch)
        resp = client.post(
            "/api/media/rotate",
            json={"folder": "my_media", "path": "photo.jpg", "direction": "cw"},
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert (body["width"], body["height"]) == (40, 60)
        assert body["thumbnail_url"].startswith("/api/media/thumbnail/")
        assert "/api/media/preview?" in body["preview_url"]
        with Image.open(root / "photo.jpg") as img:
            assert img.getexif().get(0x0112) == 6
        thumb = client.get(body["thumbnail_url"])
        assert thumb.status_code == 200
        with Image.open(io.BytesIO(thumb.data)) as img:
            assert img.size == (40, 60)

    def _rotate(self, client, direction="cw"):
        return client.post(
            "/api/media/rotate",
            json={"folder": "my_media", "path": "photo.jpg", "direction": direction},
        )

    def test_rotate_swaps_entry_in_place(self, client, mock_state, tmp_path, monkeypatch):
        from metixel.shared.media import content_hash

        root = self._library(tmp_path, monkeypatch)
        photo = root / "photo.jpg"
        self._playlist_item(mock_state, tmp_path / "before.jpg", item_id="before")
        self._playlist_item(mock_state, photo, item_id=content_hash(photo))
        self._playlist_item(mock_state, tmp_path / "after.jpg", item_id="after")

        assert self._rotate(client).get_json()["ready"] is True
        playlist = mock_state.get_playlist()
        assert [i.id for i in playlist] == ["before", content_hash(photo), "after"]
        assert (playlist[1].width, playlist[1].height) == (40, 60)

    def test_playlist_is_never_missing_the_photo(self, client, mock_state, tmp_path, monkeypatch):
        root = self._library(tmp_path, monkeypatch)
        photo = (root / "photo.jpg").resolve()
        self._playlist_item(mock_state, photo)
        writes = []
        original = mock_state._write_playlist_file

        def spy():
            writes.append([i.original_path for i in mock_state._playlist])
            original()

        monkeypatch.setattr(mock_state, "_write_playlist_file", spy)
        self._rotate(client)
        assert writes and all(w.count(photo) == 1 for w in writes)

    def test_show_now_works_straight_after_rotate(
        self, client, mock_state, mock_ipc, tmp_path, monkeypatch
    ):
        from metixel.shared.media import content_hash

        root = self._library(tmp_path, monkeypatch)
        self._playlist_item(mock_state, root / "photo.jpg")
        self._rotate(client)
        resp = client.post("/api/media/show", json={"folder": "my_media", "path": "photo.jpg"})
        assert resp.status_code == 200
        assert mock_ipc.send.call_args[0][0].args["id"] == content_hash(root / "photo.jpg")

    def test_large_photo_gets_rotated_cached_copy(self, client, mock_state, tmp_path, monkeypatch):
        """Runs the real worker subprocess."""
        from pathlib import Path

        from PIL import Image

        import metixel

        # As metixel-backend.service does; pytest's own path isn't inherited.
        monkeypatch.setenv("PYTHONPATH", str(Path(metixel.__file__).parents[1]))

        root = self._library(tmp_path, monkeypatch)
        Image.effect_noise((3000, 2000), 80).convert("RGB").save(root / "photo.jpg", "JPEG")
        assert self._rotate(client).get_json()["ready"] is True
        (item,) = mock_state.get_playlist()
        assert item.cached_path == tmp_path / "cache" / "images" / f"{item.id}.jpg"
        with Image.open(item.cached_path) as img:
            assert img.size == (item.width, item.height)
            assert img.height > img.width
        assert not list((tmp_path / "cache" / "images").glob("*.tmp"))
        assert not list((tmp_path / "cache" / "images").glob(".*"))

    @pytest.mark.parametrize("status", ["corrupt", "error"])
    def test_failed_processing_keeps_entry_source_and_retries_by_scan(
        self, client, mock_state, tmp_path, monkeypatch, status
    ):
        import subprocess

        import metixel.backend.processing.reprocess as rp
        from metixel.shared.media import content_hash

        root = self._library(tmp_path, monkeypatch)
        photo = (root / "photo.jpg").resolve()
        item = self._playlist_item(mock_state, photo, item_id=content_hash(photo))
        st = photo.stat()
        mock_state.journal.mark_pending(photo, (st.st_mtime_ns, st.st_size))
        mock_state.journal.mark_ready(photo)
        monkeypatch.setattr(rp, "image_play_path", lambda c, i: tmp_path / "cache/images/x.jpg")
        monkeypatch.setattr(
            rp,
            "run_in_session",
            lambda *a, **k: subprocess.CompletedProcess([], 1, json.dumps({"status": status}), ""),
        )
        body = self._rotate(client).get_json()
        assert body["status"] == "ok" and body["ready"] is False
        assert photo.exists()
        assert mock_state.get_playlist() == [item]
        # Old fingerprint kept → the watcher sees a changed file.
        assert mock_state.journal.get(photo)["mtime_ns"] != photo.stat().st_mtime_ns

    def test_watcher_does_not_redo_a_finished_rotate(
        self, client, mock_state, tmp_path, monkeypatch
    ):
        root = self._library(tmp_path, monkeypatch)
        photo = (root / "photo.jpg").resolve()
        self._rotate(client)
        entry, st = mock_state.journal.get(photo), photo.stat()
        assert (entry["mtime_ns"], entry["size"]) == (st.st_mtime_ns, st.st_size)
        assert entry["state"] == "ready"

    def test_stale_cache_dropped_only_when_unused(self, mock_state, tmp_path):
        import metixel.backend.web.routes.media as media_mod

        cached = tmp_path / "old.jpg"
        cached.write_bytes(b"x")
        self._playlist_item(mock_state, tmp_path / "p.jpg", item_id="old")
        media_mod._drop_cache_if_unused(mock_state, cached, "old")
        assert cached.exists()
        mock_state.remove_playlist_items({"old"})
        media_mod._drop_cache_if_unused(mock_state, cached, "old")
        assert not cached.exists()

    def test_show_duplicate_listed_under_another_path(
        self, client, mock_state, mock_ipc, tmp_path, monkeypatch
    ):
        import shutil

        from metixel.shared.media import content_hash

        root = self._library(tmp_path, monkeypatch)
        shutil.copy(root / "photo.jpg", root / "twin.jpg")
        self._playlist_item(mock_state, root / "twin.jpg", content_hash(root / "twin.jpg"))
        resp = client.post("/api/media/show", json={"folder": "my_media", "path": "photo.jpg"})
        assert resp.status_code == 200

    def test_rotate_keeps_cache_shared_with_a_duplicate(
        self, client, mock_state, tmp_path, monkeypatch
    ):
        import shutil

        from metixel.shared.media import content_hash

        root = self._library(tmp_path, monkeypatch)
        photo = root / "photo.jpg"
        twin = root / "twin.jpg"
        shutil.copy(photo, twin)
        old_hash = content_hash(photo)
        cached = tmp_path / "cache" / "images" / f"{old_hash}.jpg"
        cached.parent.mkdir(parents=True)
        cached.write_bytes(b"\xff\xd8shared")
        self._playlist_item(mock_state, twin, item_id=old_hash)

        client.post(
            "/api/media/rotate",
            json={"folder": "my_media", "path": "photo.jpg", "direction": "cw"},
        )
        assert cached.exists()
        assert old_hash in [i.id for i in mock_state.get_playlist()]
        assert {i.original_path.name for i in mock_state.get_playlist()} == {
            "photo.jpg",
            "twin.jpg",
        }

    @pytest.mark.parametrize(
        "body,status",
        [
            ({"folder": "my_media", "path": "photo.jpg", "direction": "up"}, 400),
            ({"folder": "my_media", "path": "clip.mp4", "direction": "cw"}, 400),
            ({"folder": "my_media", "path": "nope.jpg", "direction": "cw"}, 404),
            ({"folder": "my_media", "path": "../outside.jpg", "direction": "cw"}, 404),
            ({"folder": "my_media", "direction": "cw"}, 400),
        ],
    )
    def test_rotate_rejects_bad_requests(
        self, client, mock_state, tmp_path, monkeypatch, body, status
    ):
        self._library(tmp_path, monkeypatch)
        (tmp_path / "outside.jpg").write_bytes(b"\xff\xd8")
        assert client.post("/api/media/rotate", json=body).status_code == status

    # -- show ----------------------------------------------------------------

    def test_show_sends_ipc_for_playlist_item(
        self, client, mock_state, mock_ipc, tmp_path, monkeypatch
    ):
        root = self._library(tmp_path, monkeypatch)
        item = self._playlist_item(mock_state, root / "photo.jpg")

        resp = client.post("/api/media/show", json={"folder": "my_media", "path": "photo.jpg"})
        assert resp.status_code == 200
        msg = mock_ipc.send.call_args[0][0]
        assert msg.cmd == "show_item"
        assert msg.args == {"id": "pid", "path": str(item.original_path)}

    def test_show_item_not_in_playlist_is_409(
        self, client, mock_state, mock_ipc, tmp_path, monkeypatch
    ):
        self._library(tmp_path, monkeypatch)
        resp = client.post("/api/media/show", json={"folder": "my_media", "path": "photo.jpg"})
        assert resp.status_code == 409
        mock_ipc.send.assert_not_called()

    def test_show_failed_file_says_so(self, client, mock_state, tmp_path, monkeypatch):
        root = self._library(tmp_path, monkeypatch)
        mock_state.journal.mark_failed((root / "photo.jpg").resolve(), "boom")
        resp = client.post("/api/media/show", json={"folder": "my_media", "path": "photo.jpg"})
        assert resp.status_code == 409
        assert "couldn't process" in resp.get_json()["error"]

    def test_show_unknown_file_is_404(self, client, mock_state, tmp_path, monkeypatch):
        self._library(tmp_path, monkeypatch)
        resp = client.post("/api/media/show", json={"folder": "my_media", "path": "x.jpg"})
        assert resp.status_code == 404

    # -- preview -------------------------------------------------------------

    def test_list_publishes_preview_url_for_images_only(
        self, client, mock_state, tmp_path, monkeypatch
    ):
        self._library(tmp_path, monkeypatch)
        items = {i["name"]: i for i in client.get("/api/media/list").get_json()["items"]}
        assert items["photo.jpg"]["preview_url"].startswith("/api/media/preview?")
        assert "preview_url" not in items["clip.mp4"]

    def test_preview_renders_upright_image(self, client, mock_state, tmp_path, monkeypatch):
        from PIL import Image

        from metixel.backend.processing.rotate import rotate_image_file

        root = self._library(tmp_path, monkeypatch)
        rotate_image_file(root / "photo.jpg", clockwise=True)
        items = client.get("/api/media/list").get_json()["items"]
        url = next(i["preview_url"] for i in items if i["name"] == "photo.jpg")

        resp = client.get(url)
        assert resp.status_code == 200
        assert resp.mimetype == "image/jpeg"
        assert "max-age" in resp.headers["Cache-Control"]
        with Image.open(io.BytesIO(resp.data)) as img:
            assert img.size == (40, 60)

    def test_preview_prefers_optimised_cache(self, client, mock_state, tmp_path, monkeypatch):
        from metixel.shared.media import content_hash

        root = self._library(tmp_path, monkeypatch)
        cached = tmp_path / "cache" / "images" / f"{content_hash(root / 'photo.jpg')}.jpg"
        cached.parent.mkdir(parents=True)
        cached.write_bytes(b"\xff\xd8cached")
        resp = client.get("/api/media/preview?folder=my_media&path=photo.jpg")
        assert resp.status_code == 200
        assert resp.data == b"\xff\xd8cached"

    def test_preview_refuses_videos_and_escapes(self, client, mock_state, tmp_path, monkeypatch):
        self._library(tmp_path, monkeypatch)
        assert client.get("/api/media/preview?folder=my_media&path=clip.mp4").status_code == 400
        assert (
            client.get("/api/media/preview?folder=my_media&path=../config.json").status_code == 404
        )

    # -- error paths -----------------------------------------------------------

    def test_rotate_refuses_animated_gif(self, client, tmp_path, monkeypatch):
        """Animated formats cannot be rotated in place — 415, source untouched."""
        from PIL import Image

        root = self._library(tmp_path, monkeypatch)
        frames = [Image.new("RGB", (10, 10), c) for c in ("red", "blue")]
        frames[0].save(
            root / "anim.gif", save_all=True, append_images=frames[1:], duration=100, loop=0
        )

        resp = client.post(
            "/api/media/rotate",
            json={"folder": "my_media", "path": "anim.gif", "direction": "cw"},
        )
        assert resp.status_code == 415
        assert "Animated" in resp.get_json()["error"]

    def test_rotate_permission_error_maps_to_500(self, client, tmp_path, monkeypatch):
        import metixel.backend.processing.rotate as rotate_mod

        self._library(tmp_path, monkeypatch)

        def refuse(path, *, clockwise):
            raise PermissionError("read-only filesystem")

        monkeypatch.setattr(rotate_mod, "rotate_image_file", refuse)
        resp = self._rotate(client)
        assert resp.status_code == 500
        assert "not allowed to modify" in resp.get_json()["error"]

    def test_rotate_oserror_maps_to_500(self, client, tmp_path, monkeypatch):
        import metixel.backend.processing.rotate as rotate_mod

        self._library(tmp_path, monkeypatch)

        def refuse(path, *, clockwise):
            raise OSError("disk full")

        monkeypatch.setattr(rotate_mod, "rotate_image_file", refuse)
        resp = self._rotate(client)
        assert resp.status_code == 500
        assert "Could not rotate" in resp.get_json()["error"]

    def test_rotate_when_file_vanished_is_404(self, client, tmp_path, monkeypatch):
        """The file resolved a moment ago but is gone now (watcher/delete race)."""
        import metixel.backend.web.routes.media as media_mod

        self._library(tmp_path, monkeypatch)

        def vanished(path):
            raise OSError("no such file")

        monkeypatch.setattr(media_mod, "content_hash", vanished)
        resp = self._rotate(client)
        assert resp.status_code == 404
        assert "not found" in resp.get_json()["error"]

    def test_rotate_preview_url_version_follows_the_new_mtime(self, client, tmp_path, monkeypatch):
        """A rotate must hand the UI a fresh preview URL (the `v` cache-buster)."""
        self._library(tmp_path, monkeypatch)
        before = next(
            i["preview_url"]
            for i in client.get("/api/media/list").get_json()["items"]
            if i["name"] == "photo.jpg"
        )
        assert self._rotate(client).status_code == 200
        after = next(
            i["preview_url"]
            for i in client.get("/api/media/list").get_json()["items"]
            if i["name"] == "photo.jpg"
        )
        assert before != after

    def test_show_requires_path(self, client, tmp_path, monkeypatch):
        self._library(tmp_path, monkeypatch)
        resp = client.post("/api/media/show", json={"folder": "my_media"})
        assert resp.status_code == 400

    def test_show_without_display_is_503(self, client, app, mock_state, tmp_path, monkeypatch):
        """Frontend not connected: the jump cannot happen, say so (not a 409)."""
        root = self._library(tmp_path, monkeypatch)
        self._playlist_item(mock_state, root / "photo.jpg")
        app.config["METIXEL_IPC"] = None

        resp = client.post("/api/media/show", json={"folder": "my_media", "path": "photo.jpg"})
        assert resp.status_code == 503
        assert "not connected" in resp.get_json()["error"]

    def test_show_skipped_file_says_so(self, client, mock_state, tmp_path, monkeypatch):
        root = self._library(tmp_path, monkeypatch)
        mock_state.journal.mark_skipped((root / "photo.jpg").resolve(), "unsupported codec")
        resp = client.post("/api/media/show", json={"folder": "my_media", "path": "photo.jpg"})
        assert resp.status_code == 409
        assert "couldn't process" in resp.get_json()["error"]

    def test_preview_undecodable_image_is_422(self, client, tmp_path, monkeypatch):
        """A file the library lists but nobody can decode: 422, not a crash."""
        root = self._library(tmp_path, monkeypatch)
        (root / "broken.jpg").write_bytes(b"this is not a jpeg")

        resp = client.get("/api/media/preview?folder=my_media&path=broken.jpg")
        assert resp.status_code == 422
        assert "Could not read" in resp.get_json()["error"]
