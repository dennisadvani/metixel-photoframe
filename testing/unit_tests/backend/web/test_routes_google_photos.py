# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for the Google Photos sync API endpoints (shared-album sync)."""

from __future__ import annotations

import json
from typing import Any
from unittest import mock

import pytest

import metixel.backend.web.routes.google_photos as _gp_routes

#: The real factory, captured before the autouse fixture swaps in the fake.
_REAL_FACTORY = _gp_routes._get_or_create_syncer


@pytest.fixture
def fake_syncer():
    """MagicMock stand-in for the GooglePhotosSyncer used by the routes."""
    syncer = mock.MagicMock()
    syncer.is_configured.return_value = True
    syncer.get_last_result.return_value = None
    syncer.is_syncing = False
    return syncer


@pytest.fixture(autouse=True)
def patch_syncer(monkeypatch, fake_syncer):
    """Redirect the route's syncer factory to the fake."""
    monkeypatch.setattr(_gp_routes, "_get_or_create_syncer", lambda state: fake_syncer)


# ---------------------------------------------------------------------------
# GET /api/google-photos/status
# ---------------------------------------------------------------------------


class TestStatus:
    def test_never_run(self, client, fake_syncer) -> None:
        resp = client.get("/api/google-photos/status")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["status"] == "never_run"
        assert data["last_sync"] is None
        assert data["configured"] is True

    def test_reports_unconfigured(self, client, fake_syncer) -> None:
        fake_syncer.is_configured.return_value = False
        data = json.loads(client.get("/api/google-photos/status").data)
        assert data["configured"] is False

    def test_last_result(self, client, fake_syncer) -> None:
        fake_syncer.get_last_result.return_value = mock.MagicMock(
            to_dict=lambda: {"downloaded": 3, "album_title": "Holiday"}
        )
        data = json.loads(client.get("/api/google-photos/status").data)
        assert data["status"] == "ok"
        assert data["last_sync"]["downloaded"] == 3

    def test_no_picker_fields_remain(self, client) -> None:
        data = json.loads(client.get("/api/google-photos/status").data)
        assert "session" not in data
        assert "mode" not in data

    def test_status_says_whether_a_cycle_is_in_flight(self, client, fake_syncer) -> None:
        """A caller waiting for its own trigger must be able to see someone else's cycle."""
        fake_syncer.is_syncing = True
        assert json.loads(client.get("/api/google-photos/status").data)["syncing"] is True

        fake_syncer.is_syncing = False
        assert json.loads(client.get("/api/google-photos/status").data)["syncing"] is False


class TestRetiredPickerEndpoints:
    @pytest.mark.parametrize(
        "path", ["/api/google-photos/session", "/api/google-photos/session/clear"]
    )
    def test_session_endpoints_are_gone(self, client, path) -> None:
        assert client.post(path, json={}).status_code in (404, 405)

    def test_session_get_no_longer_returns_a_session(self, client) -> None:
        # Unknown GETs fall through to the SPA catch-all (index.html), so the
        # check is that no session JSON comes back, not the status code.
        resp = client.get("/api/google-photos/session")
        assert not resp.is_json


# ---------------------------------------------------------------------------
# POST /api/google-photos/sync  and  /cancel
# ---------------------------------------------------------------------------


class TestSync:
    def test_starts_in_the_background(self, client, fake_syncer) -> None:
        import time

        fake_syncer.sync_once.return_value = mock.MagicMock(to_dict=lambda: {})

        resp = client.post("/api/google-photos/sync", json={})

        assert resp.status_code == 200
        assert json.loads(resp.data)["status"] == "started"
        # The background thread must actually dispatch the sync (mirrors the
        # Immich twin) — deleting the thread-spawn fails here, not just the
        # response body.
        for _ in range(50):
            if fake_syncer.sync_once.called:
                break
            time.sleep(0.01)
        assert fake_syncer.sync_once.called

    def test_a_cycle_already_running_is_reported_as_such(self, client, fake_syncer) -> None:
        """The backend's own poll cycle can be mid-album when Sync Now is pressed.

        The syncer drops the duplicate, so answering ``started`` anyway left the caller
        waiting for a ``last_sync`` that would never be written — which is how a functional
        run spent its whole timeout on a sync that had been refused in one second.
        """
        fake_syncer.is_syncing = True

        resp = client.post("/api/google-photos/sync", json={})

        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["status"] == "already_running"
        assert "already running" in data["message"]
        fake_syncer.sync_once.assert_not_called()

    def test_requires_an_album_link(self, client, fake_syncer) -> None:
        fake_syncer.is_configured.return_value = False

        resp = client.post("/api/google-photos/sync", json={})

        assert resp.status_code == 400
        assert "shared album link" in json.loads(resp.data)["error"]
        fake_syncer.sync_once.assert_not_called()

    def test_cancel(self, client, fake_syncer) -> None:
        resp = client.post("/api/google-photos/cancel", json={})

        assert resp.status_code == 200
        assert json.loads(resp.data)["status"] == "ok"
        fake_syncer.cancel.assert_called_once()


# ---------------------------------------------------------------------------
# POST /api/google-photos/test-connection
# ---------------------------------------------------------------------------


class TestTestConnection:
    @pytest.fixture
    def probe(self, monkeypatch):
        import metixel.backend.sync.google_photos as gp

        seen: list[str] = []

        def _probe(url, **_kwargs):
            seen.append(url)
            return {"ok": True, "message": "Read “Holiday” — 42 photo(s)", "count": 42}

        monkeypatch.setattr(gp, "probe_shared_album", _probe)
        return seen

    def test_probes_the_posted_album(self, client, probe) -> None:
        resp = client.post(
            "/api/google-photos/test-connection",
            json={"shared_album_url": "https://photos.app.goo.gl/abc"},
        )

        assert resp.status_code == 200
        assert json.loads(resp.data)["count"] == 42
        assert probe == ["https://photos.app.goo.gl/abc"]

    def test_falls_back_to_the_saved_album(self, client, mock_state, probe) -> None:
        mock_state.update_config(
            "sync", {"google_photos": {"shared_album_url": "https://photos.app.goo.gl/saved"}}
        )

        client.post("/api/google-photos/test-connection", json={})

        assert probe == ["https://photos.app.goo.gl/saved"]

    def test_rejects_a_non_string_url(self, client, probe) -> None:
        resp = client.post("/api/google-photos/test-connection", json={"shared_album_url": 7})

        assert resp.status_code == 400
        assert probe == []

    def test_explicit_empty_ca_overrides_the_saved_selection(
        self, client, mock_state, monkeypatch
    ) -> None:
        """The UI's "System default" option posts ``ssl_ca_cert: ""`` — that
        must mean system trust, NOT "fall back to the saved selection".
        Only an OMITTED key falls back."""
        import metixel.backend.sync.google_photos as gp

        mock_state.update_config("sync", {"google_photos": {"ssl_ca_cert": "my-ca"}})
        seen: list = []

        def _probe(url, **kwargs):
            seen.append(kwargs.get("ssl_ca_cert"))
            return {"ok": True, "message": "ok", "count": 0}

        monkeypatch.setattr(gp, "probe_shared_album", _probe)
        client.post(
            "/api/google-photos/test-connection",
            json={"shared_album_url": "https://photos.app.goo.gl/abc", "ssl_ca_cert": ""},
        )

        assert seen == [None]

    def test_omitted_ca_falls_back_to_the_saved_selection(
        self, client, mock_state, monkeypatch
    ) -> None:
        import metixel.backend.sync.google_photos as gp

        mock_state.update_config("sync", {"google_photos": {"ssl_ca_cert": "my-ca"}})
        seen: list = []

        def _probe(url, **kwargs):
            seen.append(kwargs.get("ssl_ca_cert"))
            return {"ok": True, "message": "ok", "count": 0}

        monkeypatch.setattr(gp, "probe_shared_album", _probe)
        client.post(
            "/api/google-photos/test-connection",
            json={"shared_album_url": "https://photos.app.goo.gl/abc"},
        )

        assert seen == ["my-ca"]

    def test_explicit_relaxed_is_forwarded(self, client, monkeypatch) -> None:
        import metixel.backend.sync.google_photos as gp

        seen: list = []

        def _probe(url, **kwargs):
            seen.append(kwargs.get("ssl_relaxed"))
            return {"ok": True, "message": "ok", "count": 0}

        monkeypatch.setattr(gp, "probe_shared_album", _probe)
        client.post(
            "/api/google-photos/test-connection",
            json={"shared_album_url": "https://photos.app.goo.gl/abc", "ssl_relaxed": True},
        )

        assert seen == [True]

    def test_omitted_relaxed_falls_back_to_the_saved_setting(
        self, client, mock_state, monkeypatch
    ) -> None:
        import metixel.backend.sync.google_photos as gp

        mock_state.update_config("sync", {"google_photos": {"ssl_relaxed": True}})
        seen: list = []

        def _probe(url, **kwargs):
            seen.append(kwargs.get("ssl_relaxed"))
            return {"ok": True, "message": "ok", "count": 0}

        monkeypatch.setattr(gp, "probe_shared_album", _probe)
        client.post(
            "/api/google-photos/test-connection",
            json={"shared_album_url": "https://photos.app.goo.gl/abc"},
        )

        assert seen == [True]

    def test_omitted_relaxed_defaults_to_strict(self, client, monkeypatch) -> None:
        import metixel.backend.sync.google_photos as gp

        seen: list = []

        def _probe(url, **kwargs):
            seen.append(kwargs.get("ssl_relaxed"))
            return {"ok": True, "message": "ok", "count": 0}

        monkeypatch.setattr(gp, "probe_shared_album", _probe)
        client.post(
            "/api/google-photos/test-connection",
            json={"shared_album_url": "https://photos.app.goo.gl/abc"},
        )

        assert seen == [False]

    def test_upstream_failure_is_reported_in_the_body(self, client, monkeypatch) -> None:
        """A Google-side failure must not surface as our own HTTP error."""
        import metixel.backend.sync.google_photos as gp

        monkeypatch.setattr(
            gp,
            "probe_shared_album",
            lambda *a, **k: {"ok": False, "error": "Album not found (HTTP 404)"},
        )

        resp = client.post(
            "/api/google-photos/test-connection",
            json={"shared_album_url": "https://photos.app.goo.gl/abc"},
        )

        assert resp.status_code == 200
        body = json.loads(resp.data)
        assert body["ok"] is False
        assert "404" in body["error"]


# ---------------------------------------------------------------------------
# POST /api/google-photos/remove-album
# ---------------------------------------------------------------------------


class TestRemoveAlbum:
    @staticmethod
    def _two_albums(sync_dir) -> dict:
        """Two configured albums, each with its own folder of downloads."""
        for key in ("KEY1", "KEY2"):
            d = sync_dir / f"album_{key}"
            d.mkdir(parents=True, exist_ok=True)
            (d / f"gphoto_{key}.jpg").write_bytes(b"X")
        return {
            "albums": [
                {"url": "https://photos.app.goo.gl/one", "album_key": "KEY1", "title": "Holiday"},
                {"url": "https://photos.app.goo.gl/two", "album_key": "KEY2", "title": "Wedding"},
            ],
            "sync_dir": str(sync_dir),
        }

    def test_removes_only_the_named_album(self, client, mock_state, tmp_path) -> None:
        sync_dir = tmp_path / "gphotos"
        sync_dir.mkdir()
        mock_state.update_config("sync", {"google_photos": self._two_albums(sync_dir)})

        resp = client.post("/api/google-photos/remove-album", json={"album_key": "KEY1"})

        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["status"] == "ok"
        assert data["deleted_files"] == 1  # the one file in KEY1's folder
        # KEY1's row and folder are gone; KEY2 is untouched.
        assert not (sync_dir / "album_KEY1").exists()
        assert (sync_dir / "album_KEY2" / "gphoto_KEY2.jpg").exists()
        rows = mock_state.config.sync["google_photos"]["albums"]
        assert [r["album_key"] for r in rows] == ["KEY2"]
        assert sync_dir.is_dir()

    def test_accepts_a_url_instead_of_a_key(self, client, mock_state, tmp_path) -> None:
        sync_dir = tmp_path / "gphotos"
        sync_dir.mkdir()
        mock_state.update_config("sync", {"google_photos": self._two_albums(sync_dir)})

        resp = client.post(
            "/api/google-photos/remove-album", json={"url": "https://photos.app.goo.gl/two"}
        )

        assert resp.status_code == 200
        rows = mock_state.config.sync["google_photos"]["albums"]
        assert [r["album_key"] for r in rows] == ["KEY1"]
        assert (sync_dir / "album_KEY1").is_dir()
        assert not (sync_dir / "album_KEY2").exists()

    def test_leaves_user_files_alone(self, client, mock_state, tmp_path) -> None:
        """The sync dir is user-configurable: user files, user folders and
        non-album directories must survive the album removal untouched."""
        sync_dir = tmp_path / "gphotos"
        sync_dir.mkdir()
        mock_state.update_config("sync", {"google_photos": self._two_albums(sync_dir)})
        user_dir = sync_dir / "my-photos"
        user_dir.mkdir()
        (user_dir / "holiday.jpg").write_bytes(b"mine")
        (sync_dir / "IMG_4521.jpg").write_bytes(b"mine")

        resp = client.post("/api/google-photos/remove-album", json={"album_key": "KEY1"})

        assert resp.status_code == 200
        assert json.loads(resp.data)["deleted_files"] == 1
        assert (sync_dir / "IMG_4521.jpg").read_bytes() == b"mine"
        assert (user_dir / "holiday.jpg").read_bytes() == b"mine"
        assert (sync_dir / "album_KEY2").is_dir()

    def test_requires_an_identifier(self, client, mock_state, tmp_path) -> None:
        mock_state.update_config("sync", {"google_photos": self._two_albums(tmp_path / "gphotos")})

        resp = client.post("/api/google-photos/remove-album", json={})

        assert resp.status_code == 400
        assert mock_state.config.sync["google_photos"]["albums"]  # nothing removed

    def test_unknown_album_is_a_404(self, client, mock_state, tmp_path) -> None:
        mock_state.update_config("sync", {"google_photos": self._two_albums(tmp_path / "gphotos")})

        resp = client.post("/api/google-photos/remove-album", json={"album_key": "NOPE"})

        assert resp.status_code == 404
        assert len(mock_state.config.sync["google_photos"]["albums"]) == 2

    def test_row_without_a_key_just_drops_the_row(self, client, mock_state, tmp_path) -> None:
        """A row that never resolved a key has no folder of its own; removing
        it is config-only and never an error."""
        sync_dir = tmp_path / "gphotos"
        sync_dir.mkdir()
        mock_state.update_config(
            "sync",
            {
                "google_photos": {
                    "albums": [{"url": "https://photos.app.goo.gl/x", "album_key": ""}],
                    "sync_dir": str(sync_dir),
                }
            },
        )

        resp = client.post(
            "/api/google-photos/remove-album", json={"url": "https://photos.app.goo.gl/x"}
        )

        assert resp.status_code == 200
        assert json.loads(resp.data)["deleted_files"] == 0
        assert mock_state.config.sync["google_photos"]["albums"] == []

    def test_cancels_a_running_sync_first(self, client, fake_syncer, mock_state, tmp_path) -> None:
        fake_syncer.is_syncing = True
        mock_state.update_config("sync", {"google_photos": self._two_albums(tmp_path / "gphotos")})

        resp = client.post("/api/google-photos/remove-album", json={"album_key": "KEY1"})

        assert resp.status_code == 200
        fake_syncer.cancel.assert_called_once()


# ---------------------------------------------------------------------------
# Syncer instance sharing
# ---------------------------------------------------------------------------


class TestSyncerSharing:
    """The routes must drive the daemon's syncer, not a private copy of it."""

    def test_routes_use_the_daemons_syncer(self, app, mock_state, tmp_path) -> None:
        from metixel.backend.sync.google_photos import GooglePhotosSyncer

        daemon_syncer = mock.create_autospec(GooglePhotosSyncer, instance=True)
        # Taken before the ``is`` assert below narrows ``daemon_syncer`` to the
        # real class, where mypy would not know this method is a mock.
        reload_config: Any = daemon_syncer._reload_config
        app.config["METIXEL_DAEMON"] = mock.Mock(google_photos_syncer=daemon_syncer)

        with app.app_context():
            assert _REAL_FACTORY(mock_state) is daemon_syncer
        reload_config.assert_called_once()

    def test_falls_back_to_a_private_syncer_without_a_daemon(
        self, app, mock_state, monkeypatch
    ) -> None:
        from metixel.backend.sync.google_photos import GooglePhotosSyncer

        app.config["METIXEL_DAEMON"] = None
        monkeypatch.setattr(_gp_routes, "_syncer_cache", None)

        with app.app_context():
            first = _REAL_FACTORY(mock_state)
            assert isinstance(first, GooglePhotosSyncer)
            assert _REAL_FACTORY(mock_state) is first
