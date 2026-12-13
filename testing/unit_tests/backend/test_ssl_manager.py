# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""``backend/ssl_manager.py`` — certificate lifecycle, CA store, nginx state.

Certificate tests use the real ``cryptography`` library (a runtime
dependency) against temporary key material — fast (EC P-256) and it exercises
the exact code paths the dashboard uses.  Host-state tests mock the
subprocess layer: nothing here may touch real nginx/iptables/systemd.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from metixel.backend import ssl_manager as sm
from metixel.backend.ssl_manager import SSLManager, SSLManagerError

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point ``ssl_manager.data_dir`` at a temp tree and seed config.json."""
    monkeypatch.setattr(sm, "data_dir", lambda: tmp_path)
    (tmp_path / "certs").mkdir()
    return tmp_path


@pytest.fixture
def manager(data_root: Path) -> SSLManager:
    return SSLManager(state=None)


def _config(data_root: Path, **web: Any) -> None:
    """Write a minimal config.json with the given ``web`` overrides."""
    cfg = {"web": {"port": 8080, **web}}
    (data_root / "config.json").write_text(json.dumps(cfg), encoding="utf-8")


def _fresh_key_pem() -> bytes:
    """An unrelated EC private key, PEM-encoded (for mismatch tests)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    return ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )


# ---------------------------------------------------------------------------
# Self-signed generation
# ---------------------------------------------------------------------------


class TestGenerateSelfSigned:
    def test_generates_matching_pair(self, manager: SSLManager, data_root: Path) -> None:
        _config(data_root, ssl_cert_cn="metixel.local")
        info = manager.generate_self_signed()

        cert_path = manager.cert_path()
        key_path = manager.key_path()
        assert cert_path.is_file()
        assert key_path.is_file()
        assert info["common_name"] == "metixel.local"
        assert info["self_signed"] is True
        assert info["expired"] is False
        assert info["days_left"] > 3000
        assert info.get("key_matches") is True

    def test_key_file_is_private(self, manager: SSLManager, data_root: Path) -> None:
        _config(data_root)
        manager.generate_self_signed()
        mode = manager.key_path().stat().st_mode & 0o777
        assert mode == 0o600, "private key must not be world/group readable"

    def test_sans_cover_localhost_and_loopback(self, manager: SSLManager, data_root: Path) -> None:
        _config(data_root, ssl_cert_cn="metixel.local")
        manager.generate_self_signed()
        info = manager.server_cert_info()
        assert info is not None
        sans = info["san"]
        assert "metixel.local" in sans
        assert "localhost" in sans
        assert "127.0.0.1" in sans
        assert "::1" in sans

    def test_cn_is_used_as_dns_san_when_not_an_ip(
        self, manager: SSLManager, data_root: Path
    ) -> None:
        _config(data_root)
        info = manager.generate_self_signed(cn="frame.example.com")
        assert "frame.example.com" in info["san"]

    def test_ensure_server_cert_is_idempotent(self, manager: SSLManager, data_root: Path) -> None:
        _config(data_root)
        first = manager.ensure_server_cert()
        mtime = manager.cert_path().stat().st_mtime_ns
        second = manager.ensure_server_cert()
        # An existing (valid) pair must NOT be regenerated.
        assert manager.cert_path().stat().st_mtime_ns == mtime
        assert first["common_name"] == second["common_name"]

    def test_ensure_server_cert_regenerates_when_key_missing(
        self, manager: SSLManager, data_root: Path
    ) -> None:
        _config(data_root)
        manager.ensure_server_cert()
        manager.key_path().unlink()
        manager.ensure_server_cert()
        assert manager.key_path().is_file()


# ---------------------------------------------------------------------------
# Inspection / validation
# ---------------------------------------------------------------------------


class TestInspectAndValidate:
    def test_validate_accepts_matching_pair(self, manager: SSLManager, data_root: Path) -> None:
        _config(data_root)
        info = manager.generate_self_signed()
        cert_pem = manager.cert_path().read_bytes()
        key_pem = manager.key_path().read_bytes()

        result = manager.validate_cert_pair(cert_pem, key_pem)
        assert result["valid"] is True
        assert result["errors"] == []
        assert result["info"]["common_name"] == info["common_name"]

    def test_validate_rejects_mismatched_pair(self, manager: SSLManager, data_root: Path) -> None:
        _config(data_root)
        manager.generate_self_signed()
        cert_a = manager.cert_path().read_bytes()
        # An unrelated key from a completely separate generation.
        key_b = _fresh_key_pem()
        result = manager.validate_cert_pair(cert_a, key_b)
        assert result["valid"] is False
        assert any("do not match" in e for e in result["errors"])

    def test_validate_rejects_garbage(self, manager: SSLManager) -> None:
        with pytest.raises(SSLManagerError):
            manager.validate_cert_pair(b"not a cert", b"not a key")

    def test_install_server_cert_writes_and_reports_warnings(
        self, manager: SSLManager, data_root: Path
    ) -> None:
        _config(data_root)
        manager.generate_self_signed()
        cert_pem = manager.cert_path().read_bytes()
        key_pem = manager.key_path().read_bytes()

        result = manager.install_server_cert(cert_pem, key_pem)
        assert result["valid"] is True
        # A self-signed pair always carries the self-signed warning.
        assert any("Self-signed" in w for w in result["warnings"])
        assert manager.server_cert_info() is not None
        assert manager.server_cert_info()["self_signed"] is True  # type: ignore[index]

    def test_server_cert_info_none_when_missing(self, manager: SSLManager, data_root: Path) -> None:
        _config(data_root)
        assert manager.server_cert_info() is None

    def test_cert_path_resolves_relative_to_data_dir(
        self, manager: SSLManager, data_root: Path
    ) -> None:
        _config(data_root, ssl_cert_path="certs/server.crt", ssl_key_path="certs/server.key")
        assert manager.cert_path() == data_root / "certs" / "server.crt"
        assert manager.key_path() == data_root / "certs" / "server.key"

    def test_cert_path_rejects_unsafe_values(self, manager: SSLManager, data_root: Path) -> None:
        # config.json can be hand-edited; a path escaping the data dir must
        # never be honoured — these feed filesystem writes (and the nginx
        # config rendered by scripts/nginx_apply.sh).
        _config(data_root, ssl_cert_path="/somewhere/cert.pem")
        assert manager.cert_path() == data_root / "certs" / "server.crt"
        _config(data_root, ssl_cert_path="../escape/cert.pem")
        assert manager.cert_path() == data_root / "certs" / "server.crt"
        _config(data_root, ssl_key_path="/etc/ssl/private.key")
        assert manager.key_path() == data_root / "certs" / "server.key"
        _config(data_root, ssl_key_path="")
        assert manager.key_path() == data_root / "certs" / "server.key"


# ---------------------------------------------------------------------------
# CA certificate store
# ---------------------------------------------------------------------------


class TestCaStore:
    def test_add_list_remove(self, manager: SSLManager, data_root: Path) -> None:
        _config(data_root)
        # Use a generated cert as a stand-in CA payload.
        manager.generate_self_signed()
        pem = manager.cert_path().read_bytes()

        stored = manager.add_ca_cert("my-ca", pem)
        assert stored["name"] == "my-ca"
        assert (data_root / "certs" / "ca" / "my-ca.pem").is_file()

        listing = manager.list_ca_certs()
        assert [c["name"] for c in listing] == ["my-ca"]
        assert listing[0]["subject"]

        assert manager.remove_ca_cert("my-ca") is True
        assert manager.list_ca_certs() == []
        assert manager.remove_ca_cert("my-ca") is False

    def test_rejects_invalid_names(self, manager: SSLManager, data_root: Path) -> None:
        _config(data_root)
        manager.generate_self_signed()
        pem = manager.cert_path().read_bytes()
        for bad in ("", "../etc", "a/b", "x" * 100, ".hidden"):
            with pytest.raises(SSLManagerError):
                manager.add_ca_cert(bad, pem)

    def test_rejects_non_certificate(self, manager: SSLManager, data_root: Path) -> None:
        _config(data_root)
        with pytest.raises(SSLManagerError):
            manager.add_ca_cert("junk", b"-----BEGIN NOTHING-----")

    def test_sanitize_ca_name(self) -> None:
        assert sm.sanitize_ca_name("My CA (1).pem") is not None
        assert sm.sanitize_ca_name("../../etc/passwd") != "../../etc/passwd"
        assert sm.sanitize_ca_name("") is None

    def test_resolve_ca_path(self, manager: SSLManager, data_root: Path) -> None:
        _config(data_root)
        manager.generate_self_signed()
        pem = manager.cert_path().read_bytes()
        manager.add_ca_cert("immich-ca", pem)

        assert sm.resolve_ca_path("immich-ca") == str(data_root / "certs" / "ca" / "immich-ca.pem")
        assert sm.resolve_ca_path("missing") is None
        assert sm.resolve_ca_path("") is None
        assert sm.resolve_ca_path(None) is None
        assert sm.resolve_ca_path("../escape") is None


# ---------------------------------------------------------------------------
# Config-driven behaviour (state=None path reads config.json)
# ---------------------------------------------------------------------------


class TestConfigAccess:
    def test_defaults_when_no_config_file(self, data_root: Path) -> None:
        mgr = SSLManager(state=None)
        web = mgr._web()  # noqa: SLF001 — testing the accessor directly
        assert web["https_enabled"] is False
        assert web["ssl_cert_cn"] == "metixel.local"

    def test_reads_config_json(self, data_root: Path) -> None:
        _config(data_root, https_enabled=True, ssl_cert_cn="frame.test")
        mgr = SSLManager(state=None)
        web = mgr._web()  # noqa: SLF001
        assert web["https_enabled"] is True
        assert web["ssl_cert_cn"] == "frame.test"

    def test_survives_broken_config_json(self, data_root: Path) -> None:
        (data_root / "config.json").write_text("{not json", encoding="utf-8")
        mgr = SSLManager(state=None)
        assert mgr._web()["https_enabled"] is False  # noqa: SLF001


# ---------------------------------------------------------------------------
# nginx host state (everything mocked — no real systemctl/iptables)
# ---------------------------------------------------------------------------


class TestApplyHostState:
    def test_root_path_runs_script_directly(self, manager: SSLManager, data_root: Path) -> None:
        _config(data_root)
        with (
            mock.patch.object(sm, "run_cmd") as run,
            mock.patch.object(sm.os, "geteuid", return_value=0),
        ):
            run.return_value = mock.Mock(returncode=0, stdout="ok", stderr="")
            result = manager.apply_host_state()
        assert result["ok"] is True
        cmd = run.call_args[0][0]
        assert cmd[0] == "/bin/bash"
        assert cmd[1].endswith("nginx_apply.sh")

    def test_non_root_path_uses_systemd_run(self, manager: SSLManager, data_root: Path) -> None:
        _config(data_root)
        with (
            mock.patch.object(sm, "run_cmd") as run,
            mock.patch.object(sm.os, "geteuid", return_value=1000),
        ):
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            manager.apply_host_state()
        cmd = run.call_args[0][0]
        assert cmd[:3] == ["sudo", "-n", "systemd-run"]
        assert "--unit=metixel-ssl-apply" in cmd
        assert any("--setenv=METIXEL_INSTALL_ROOT=" in part for part in cmd)

    def test_flags_are_forwarded(self, manager: SSLManager, data_root: Path) -> None:
        _config(data_root)
        with (
            mock.patch.object(sm, "run_cmd") as run,
            mock.patch.object(sm.os, "geteuid", return_value=0),
        ):
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            manager.apply_host_state(dry_run=True, offline=True)
        cmd = run.call_args[0][0]
        assert "--dry-run" in cmd
        assert "--offline" in cmd

    def test_failure_is_reported_not_raised(self, manager: SSLManager, data_root: Path) -> None:
        _config(data_root)
        with (
            mock.patch.object(sm, "run_cmd") as run,
            mock.patch.object(sm.os, "geteuid", return_value=0),
        ):
            run.return_value = mock.Mock(returncode=1, stdout="", stderr="boom")
            result = manager.apply_host_state()
        assert result["ok"] is False
        assert "boom" in result["output"]

    def test_missing_script_is_reported(self, manager: SSLManager, data_root: Path) -> None:
        _config(data_root)
        with mock.patch.object(SSLManager, "nginx_apply_script", return_value=data_root / "no.sh"):
            result = manager.apply_host_state()
        assert result["ok"] is False
        assert "not found" in result["error"]


class TestNginxStatus:
    def test_status_never_raises(self, data_root: Path) -> None:
        _config(data_root)
        mgr = SSLManager(state=None)
        with (
            mock.patch.object(sm.shutil, "which", return_value=None),
            # nginx_status() also probes /usr/sbin/nginx and the sites-enabled
            # symlink directly, because /usr/sbin is not on PATH under systemd.
            # Stub the filesystem so the "nothing installed" answer holds on a
            # host that actually HAS nginx (e.g. the ubuntu-latest CI runner),
            # not just on a dev machine without it.
            mock.patch.object(sm.Path, "is_file", return_value=False),
            mock.patch.object(sm.Path, "exists", return_value=False),
            mock.patch.object(sm, "run_cmd", side_effect=OSError("no systemctl")),
        ):
            status = mgr.nginx_status()
        assert status["installed"] is False
        assert status["active"] is False
        assert status["site_enabled"] is False


# ---------------------------------------------------------------------------
# Root entry point
# ---------------------------------------------------------------------------


class TestMain:
    def test_main_returns_zero_on_success(self, data_root: Path) -> None:
        _config(data_root)
        with mock.patch.object(
            SSLManager, "apply_host_state", return_value={"ok": True, "output": "= fine"}
        ):
            assert sm.main([]) == 0

    def test_main_returns_one_on_failure(self, data_root: Path) -> None:
        _config(data_root)
        with mock.patch.object(
            SSLManager, "apply_host_state", return_value={"ok": False, "output": ""}
        ):
            assert sm.main([]) == 1

    def test_main_forwards_flags(self, data_root: Path) -> None:
        _config(data_root)
        with mock.patch.object(SSLManager, "apply_host_state") as apply:
            apply.return_value = {"ok": True, "output": ""}
            sm.main(["--dry-run", "--offline"])
        assert apply.call_args.kwargs == {"dry_run": True, "offline": True}


# ---------------------------------------------------------------------------
# Async host-state application (routes answer before the flip)
# ---------------------------------------------------------------------------


class TestAsyncApply:
    """``apply_host_state_async``: the toggling routes answer BEFORE
    nginx/iptables move — a synchronous apply would black-hole the HTTP
    response on the very connection being reconfigured (port 80: the DNAT
    redirect or the nginx listener).  These tests cover the thread mechanics:
    joinability, serialisation, and failure containment."""

    def test_async_applies_run_and_are_joinable(
        self, manager: SSLManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[dict] = []

        def _fake(self: SSLManager, **kw: Any) -> dict:
            calls.append(kw)
            return {"ok": True, "output": ""}

        monkeypatch.setattr(SSLManager, "apply_host_state", _fake)
        manager._APPLY_START_DELAY_S = 0.0
        manager.apply_host_state_async()
        manager.apply_host_state_async()
        assert manager.wait_for_pending_applies(timeout=10)
        assert len(calls) == 2

    def test_async_applies_are_serialised(
        self, manager: SSLManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The systemd-run unit name is fixed, so two applies must never run
        # concurrently: the lock serialises them (start/end must not interleave).
        order: list[str] = []

        def _fake(self: SSLManager, **_kw: Any) -> dict:
            order.append("start")
            time.sleep(0.05)
            order.append("end")
            return {"ok": True, "output": ""}

        monkeypatch.setattr(SSLManager, "apply_host_state", _fake)
        manager._APPLY_START_DELAY_S = 0.0
        manager.apply_host_state_async()
        manager.apply_host_state_async()
        assert manager.wait_for_pending_applies(timeout=10)
        assert order == ["start", "end", "start", "end"]

    def test_async_apply_failures_never_raise(
        self, manager: SSLManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _boom(self: SSLManager, **_kw: Any) -> dict:
            raise RuntimeError("sudo exploded")

        monkeypatch.setattr(SSLManager, "apply_host_state", _boom)
        manager._APPLY_START_DELAY_S = 0.0
        manager.apply_host_state_async()
        # The thread finishes (failure contained + logged); join must succeed.
        assert manager.wait_for_pending_applies(timeout=10)
        assert manager._apply_threads == []
