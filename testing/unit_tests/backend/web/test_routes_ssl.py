# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for the HTTPS / certificate API endpoints (``/api/ssl/*``).

The real Flask app + StateManager from the shared web conftest are used; the
only things mocked are the two boundaries that cannot run in CI:

* ``SSLManager.apply_host_state_async`` — real runs need root + nginx + iptables;
* ``ssl_manager.data_dir`` — certificates are written into a temp tree.

Certificate generation itself is REAL (EC P-256, milliseconds) so the
validation paths are exercised end to end.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from metixel.backend import ssl_manager as sm
from metixel.backend.ssl_manager import SSLManager


@pytest.fixture(autouse=True)
def _isolate_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Certificates + CA store live under a temp data dir, never /opt."""
    monkeypatch.setattr(sm, "data_dir", lambda: tmp_path)
    (tmp_path / "certs").mkdir(exist_ok=True)


@pytest.fixture
def no_apply(monkeypatch: pytest.MonkeyPatch):
    """Neutralise host-state application (needs root + nginx on a real Pi).

    Patches the ASYNC wrapper, not ``apply_host_state``: a real background
    thread (with its start delay) would outlive its test and pollute the next
    test's call list.  The thread mechanics themselves are covered by
    ``TestAsyncApply`` in ``test_ssl_manager.py``.
    """
    calls: list[dict] = []

    def _fake_apply_async(
        self: SSLManager, *, dry_run: bool = False, offline: bool = False
    ) -> None:
        calls.append({"dry_run": dry_run, "offline": offline})

    monkeypatch.setattr(SSLManager, "apply_host_state_async", _fake_apply_async)
    return calls


def _drain_applies(client, timeout: float = 10.0) -> None:
    """Join the async host-state applies a request scheduled.

    The toggling routes answer BEFORE nginx/iptables move (see
    ``SSLManager.apply_host_state_async``), so assertions about converged host
    state must wait for the background apply — this is that wait.
    """
    manager = client.application.config.get("METIXEL_SSL")
    assert manager is not None, "route never created an SSLManager"
    assert manager.wait_for_pending_applies(timeout), "async apply did not finish in time"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _generate_pair(manager: SSLManager, cn: str = "test.example") -> tuple[bytes, bytes]:
    """Generate a real cert/key pair and return the PEM bytes."""
    info = manager.generate_self_signed(cn=cn)
    assert info["common_name"] == cn
    return manager.cert_path().read_bytes(), manager.key_path().read_bytes()


# ---------------------------------------------------------------------------
# GET /api/ssl/status
# ---------------------------------------------------------------------------


class TestStatus:
    def test_defaults(self, client) -> None:
        resp = client.get("/api/ssl/status")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["https_enabled"] is False
        assert data["redirect_http_to_https"] is False
        assert data["cert"] is None
        assert "nginx" in data

    def test_reflects_config(self, client, mock_state) -> None:
        mock_state.update_config("web", {"https_enabled": True, "ssl_cert_cn": "frame.test"})
        data = json.loads(client.get("/api/ssl/status").data)
        assert data["https_enabled"] is True
        assert data["cert_cn"] == "frame.test"


# ---------------------------------------------------------------------------
# POST /api/ssl/enable  +  /disable  +  /redirect
# ---------------------------------------------------------------------------


class TestEnableDisable:
    def test_enable_generates_cert_saves_config_applies(self, client, mock_state, no_apply) -> None:
        resp = client.post("/api/ssl/enable", json={"redirect_http_to_https": False})
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["status"] == "ok"
        assert data["applying"] is True
        # Config persisted…
        assert mock_state.config.web["https_enabled"] is True
        assert mock_state.config.web["redirect_http_to_https"] is False
        # …a certificate exists…
        cert_path = SSLManager(mock_state).cert_path()
        assert cert_path.is_file()
        # …and the host state was applied once (async — drained here).
        _drain_applies(client)
        assert len(no_apply) == 1

    def test_enable_keeps_existing_redirect_when_omitted(
        self, client, mock_state, no_apply
    ) -> None:
        mock_state.update_config("web", {"redirect_http_to_https": True})
        client.post("/api/ssl/enable", json={})
        assert mock_state.config.web["redirect_http_to_https"] is True

    def test_enable_rejects_non_boolean_redirect(self, client, no_apply) -> None:
        resp = client.post("/api/ssl/enable", json={"redirect_http_to_https": "yes"})
        assert resp.status_code == 400
        assert no_apply == []

    def test_enable_response_not_blocked_by_host_state_apply(
        self, client, mock_state, no_apply
    ) -> None:
        # Pinned here: the enable response is NOT blocked by the host-state
        # apply (it is dispatched asynchronously — see ``enable_https``), and
        # the apply IS dispatched exactly once with the route's arguments.
        # ``no_apply`` records the async-wrapper calls instead of spawning the
        # real delayed thread, which would outlive the test and run
        # ``sudo -n systemd-run`` after it (the thread mechanics themselves
        # are covered by ``TestAsyncApply`` in ``test_ssl_manager.py``).
        resp = client.post("/api/ssl/enable", json={"redirect_http_to_https": True})
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["status"] == "ok"
        assert data["applying"] is True
        # Config is saved despite the apply having not run yet.
        assert mock_state.config.web["https_enabled"] is True
        # …and the host-state apply was dispatched with the expected kwargs.
        assert no_apply == [{"dry_run": False, "offline": False}]

    def test_disable(self, client, mock_state, no_apply) -> None:
        mock_state.update_config("web", {"https_enabled": True})
        resp = client.post("/api/ssl/disable", json={})
        assert resp.status_code == 200
        assert json.loads(resp.data)["status"] == "ok"
        assert mock_state.config.web["https_enabled"] is False
        _drain_applies(client)
        assert len(no_apply) == 1

    def test_redirect_requires_https(self, client, no_apply) -> None:
        resp = client.post("/api/ssl/redirect", json={"enabled": True})
        assert resp.status_code == 400
        assert no_apply == []

    def test_redirect_toggles(self, client, mock_state, no_apply) -> None:
        mock_state.update_config("web", {"https_enabled": True})
        resp = client.post("/api/ssl/redirect", json={"enabled": True})
        assert resp.status_code == 200
        assert mock_state.config.web["redirect_http_to_https"] is True
        resp = client.post("/api/ssl/redirect", json={"enabled": False})
        assert mock_state.config.web["redirect_http_to_https"] is False
        _drain_applies(client)
        assert len(no_apply) == 2

    def test_redirect_rejects_non_boolean(self, client, mock_state, no_apply) -> None:
        mock_state.update_config("web", {"https_enabled": True})
        resp = client.post("/api/ssl/redirect", json={"enabled": 1})
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# POST /api/ssl/generate  +  /upload-cert
# ---------------------------------------------------------------------------


class TestCertificateManagement:
    def test_generate_creates_pair(self, client, no_apply) -> None:
        resp = client.post("/api/ssl/generate", json={"cn": "regen.test"})
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["status"] == "ok"
        assert data["cert"]["common_name"] == "regen.test"
        # The CN is persisted for future auto-generations.
        status = json.loads(client.get("/api/ssl/status").data)
        assert status["cert_cn"] == "regen.test"

    def test_generate_rejects_empty_cn(self, client) -> None:
        resp = client.post("/api/ssl/generate", json={"cn": "  "})
        assert resp.status_code == 400

    def test_generate_applies_when_enabled(self, client, mock_state, no_apply) -> None:
        mock_state.update_config("web", {"https_enabled": True})
        client.post("/api/ssl/generate", json={})
        _drain_applies(client)
        assert len(no_apply) == 1

    def test_upload_cert_json_pem(self, client, mock_state, no_apply) -> None:
        mgr = SSLManager(mock_state)
        cert_pem, key_pem = _generate_pair(mgr)
        # Move the generated pair out of the way so the upload is a real change.
        mgr.cert_path().unlink()
        mgr.key_path().unlink()

        resp = client.post(
            "/api/ssl/upload-cert",
            json={"cert_pem": cert_pem.decode(), "key_pem": key_pem.decode()},
        )
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["status"] == "ok"
        assert mgr.cert_path().is_file()
        assert mgr.key_path().is_file()

    def test_upload_cert_multipart(self, client, mock_state, no_apply) -> None:
        import io

        mgr = SSLManager(mock_state)
        cert_pem, key_pem = _generate_pair(mgr)
        mgr.cert_path().unlink()
        mgr.key_path().unlink()

        # The werkzeug test client needs file-like parts (a real browser
        # multipart body lands as request.files the same way).
        resp = client.post(
            "/api/ssl/upload-cert",
            data={
                "cert": (io.BytesIO(cert_pem), "server.crt"),
                "key": (io.BytesIO(key_pem), "server.key"),
            },
            content_type="multipart/form-data",
        )
        assert resp.status_code == 200
        assert mgr.cert_path().is_file()

    def test_upload_cert_mismatch_rejected(self, client, mock_state, no_apply) -> None:
        mgr = SSLManager(mock_state)
        cert_pem, _ = _generate_pair(mgr)
        mgr.cert_path().unlink()
        mgr.key_path().unlink()
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        other_key = ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
        resp = client.post(
            "/api/ssl/upload-cert",
            json={"cert_pem": cert_pem.decode(), "key_pem": other_key.decode()},
        )
        assert resp.status_code == 400
        assert "do not match" in json.loads(resp.data)["error"]
        # Nothing was installed.
        assert not mgr.cert_path().exists()
        assert not mgr.key_path().exists()

    def test_upload_cert_requires_both_parts(self, client) -> None:
        resp = client.post("/api/ssl/upload-cert", json={"cert_pem": "x"})
        assert resp.status_code == 400

    def test_upload_cert_applies_when_enabled(self, client, mock_state, no_apply) -> None:
        mgr = SSLManager(mock_state)
        cert_pem, key_pem = _generate_pair(mgr)
        mock_state.update_config("web", {"https_enabled": True})
        resp = client.post(
            "/api/ssl/upload-cert",
            json={"cert_pem": cert_pem.decode(), "key_pem": key_pem.decode()},
        )
        assert resp.status_code == 200
        _drain_applies(client)
        assert len(no_apply) == 1

    def test_upload_cert_rejects_oversized_body(self, client) -> None:
        # PEM payloads are small by nature.  The per-endpoint cap keeps a
        # huge body from being buffered into RAM before X.509 parsing
        # rejects it — the global MAX_CONTENT_LENGTH is far larger because
        # of media uploads.
        big = "x" * (257 * 1024)
        resp = client.post("/api/ssl/upload-cert", json={"cert_pem": big, "key_pem": big})
        assert resp.status_code == 413


# ---------------------------------------------------------------------------
# CA certificate endpoints
# ---------------------------------------------------------------------------


class TestCaEndpoints:
    def _ca_pem(self, mock_state) -> bytes:
        mgr = SSLManager(mock_state)
        mgr.generate_self_signed(cn="ca.test")
        return mgr.cert_path().read_bytes()

    def test_ca_list_empty(self, client) -> None:
        data = json.loads(client.get("/api/ssl/ca-list").data)
        assert data["ca_certs"] == []

    def test_ca_upload_json(self, client, mock_state) -> None:
        pem = self._ca_pem(mock_state)
        resp = client.post("/api/ssl/ca-upload", json={"name": "immich-ca", "pem": pem.decode()})
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["ca_cert"]["name"] == "immich-ca"

        listing = json.loads(client.get("/api/ssl/ca-list").data)["ca_certs"]
        assert [c["name"] for c in listing] == ["immich-ca"]

    def test_ca_upload_multipart_uses_filename(self, client, mock_state) -> None:
        import io

        pem = self._ca_pem(mock_state)
        resp = client.post(
            "/api/ssl/ca-upload",
            data={"file": (io.BytesIO(pem), "my-company-ca.pem")},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 200
        assert json.loads(resp.data)["ca_cert"]["name"] == "my-company-ca"

    def test_ca_upload_rejects_garbage(self, client) -> None:
        resp = client.post("/api/ssl/ca-upload", json={"name": "bad", "pem": "not a certificate"})
        assert resp.status_code == 400

    def test_ca_upload_requires_name_and_pem(self, client) -> None:
        assert client.post("/api/ssl/ca-upload", json={}).status_code == 400

    def test_ca_upload_rejects_oversized_body(self, client) -> None:
        big = "x" * (257 * 1024)
        resp = client.post("/api/ssl/ca-upload", json={"name": "big", "pem": big})
        assert resp.status_code == 413

    def test_ca_delete(self, client, mock_state) -> None:
        pem = self._ca_pem(mock_state)
        client.post("/api/ssl/ca-upload", json={"name": "tmp-ca", "pem": pem.decode()})
        resp = client.delete("/api/ssl/ca/tmp-ca")
        assert resp.status_code == 200
        assert json.loads(resp.data)["cleared_references"] == []
        assert client.get("/api/ssl/ca-list").status_code == 200
        listing = json.loads(client.get("/api/ssl/ca-list").data)["ca_certs"]
        assert listing == []

    def test_ca_delete_missing_404(self, client) -> None:
        assert client.delete("/api/ssl/ca/nope").status_code == 404

    def test_ca_delete_clears_source_references(self, client, mock_state) -> None:
        pem = self._ca_pem(mock_state)
        client.post("/api/ssl/ca-upload", json={"name": "used-ca", "pem": pem.decode()})
        mock_state.update_config(
            "sync",
            {
                "immich": {"ssl_ca_cert": "used-ca"},
                "google_photos": {"ssl_ca_cert": "used-ca"},
            },
        )
        resp = client.delete("/api/ssl/ca/used-ca")
        data = json.loads(resp.data)
        assert sorted(data["cleared_references"]) == ["google_photos", "immich"]
        assert mock_state.config.sync["immich"]["ssl_ca_cert"] == ""
        assert mock_state.config.sync["google_photos"]["ssl_ca_cert"] == ""

    def test_ca_delete_rejects_invalid_name(self, client, mock_state) -> None:
        # Names outside the accepted charset are refused before the
        # filesystem is touched (the CA dir itself is the only write target).
        # The route answers 404 for invalid names and missing files alike, so
        # the guard itself is pinned at unit level: plant a file matching the
        # invalid name and prove ``remove_ca_cert`` refuses to delete it —
        # removing the ``_CA_NAME_RE`` check unlinks the planted file here.
        resp = client.delete("/api/ssl/ca/..hidden")
        assert resp.status_code == 404

        ca_dir = sm.ca_dir()
        ca_dir.mkdir(parents=True, exist_ok=True)
        victim = ca_dir / "..hidden.pem"
        victim.write_text("not a cert", encoding="utf-8")
        manager = SSLManager(mock_state)
        assert manager.remove_ca_cert("..hidden") is False
        assert victim.is_file(), "invalid name escaped the guard and hit the filesystem"
