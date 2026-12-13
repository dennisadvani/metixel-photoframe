# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for IPC (Inter-Process Communication) control messages."""

from __future__ import annotations

import json
import logging
import tempfile
from pathlib import Path

import pytest

from metixel.shared.ipc import DEFAULT_SOCKET_PATH, ControlMessage, IPCClient, IPCServer

# ---------------------------------------------------------------------------
# ControlMessage serialization
# ---------------------------------------------------------------------------


class TestControlMessage:
    """Tests for ControlMessage JSON serialization."""

    def test_to_json_basic(self) -> None:
        msg = ControlMessage(cmd="next")
        data = json.loads(msg.to_json())
        assert data["cmd"] == "next"
        assert data["args"] == {}

    def test_to_json_with_args(self) -> None:
        msg = ControlMessage(cmd="switch_album", args={"album_id": "abc123"})
        data = json.loads(msg.to_json())
        assert data["cmd"] == "switch_album"
        assert data["args"] == {"album_id": "abc123"}

    def test_from_json_basic(self) -> None:
        msg = ControlMessage.from_json('{"cmd": "pause"}')
        assert msg.cmd == "pause"
        assert msg.args == {}

    def test_from_json_with_args(self) -> None:
        msg = ControlMessage.from_json('{"cmd": "switch_album", "args": {"album_id": "xyz"}}')
        assert msg.cmd == "switch_album"
        assert msg.args == {"album_id": "xyz"}

    def test_roundtrip(self) -> None:
        original = ControlMessage(cmd="toggle_pause", args={"reason": "ir"})
        restored = ControlMessage.from_json(original.to_json())
        assert restored.cmd == original.cmd
        assert restored.args == original.args

    @pytest.mark.parametrize(
        "cmd",
        [
            "next",
            "prev",
            "pause",
            "resume",
            "toggle_pause",
            "switch_album",
            "screen_off",
            "screen_on",
        ],
    )
    def test_all_known_commands_roundtrip(self, cmd: str) -> None:
        msg = ControlMessage(cmd=cmd, args={"key": "val"})
        restored = ControlMessage.from_json(msg.to_json())
        assert restored.cmd == cmd
        assert restored.args == {"key": "val"}


# ---------------------------------------------------------------------------
# IPCServer (Windows-safe — AF_UNIX not available)
# ---------------------------------------------------------------------------


class TestIPCServer:
    """Tests for IPCServer behaviour on all platforms."""

    def test_default_socket_path(self) -> None:
        server = IPCServer()
        assert server._socket_path == DEFAULT_SOCKET_PATH
        assert "/run/metixel/control.sock" in DEFAULT_SOCKET_PATH

    def test_custom_socket_path(self) -> None:
        server = IPCServer(socket_path="/tmp/test.sock")
        assert server._socket_path == "/tmp/test.sock"

    def test_start_noop_without_af_unix(self, monkeypatch, tmp_path) -> None:
        """Without AF_UNIX (Windows), start() must be a silent no-op.

        The Windows branch is exercised on ANY platform by removing
        ``AF_UNIX`` from the socket module, so the no-op contract is
        genuinely tested here rather than assumed.  The Unix branch
        (start() binds a real socket under a temp dir, stop() cleans it
        up) is pinned by :meth:`test_start_stop_lifecycle`.
        """
        import socket as sock_mod

        monkeypatch.delattr(sock_mod, "AF_UNIX")
        sock_path = tmp_path / "nested" / "control.sock"
        server = IPCServer(socket_path=str(sock_path))
        server.start()
        server.stop()  # must also be safe after a no-op start
        assert server._socket is None
        assert not sock_path.exists()
        assert not sock_path.parent.exists(), "a no-op start() must not create directories"

    def test_poll_returns_none_when_not_started(self) -> None:
        server = IPCServer()
        assert server.poll() is None

    def test_poll_returns_none_when_stopped(self) -> None:
        server = IPCServer()
        server.stop()
        assert server.poll() is None

    def test_stop_idempotent(self) -> None:
        """Stopping twice should not crash."""
        server = IPCServer()
        server.stop()
        server.stop()  # Should not raise

    def test_start_stop_lifecycle(self) -> None:
        """Full lifecycle on a temp socket (Unix only)."""
        import socket as sock_mod

        if not hasattr(sock_mod, "AF_UNIX"):
            pytest.skip("AF_UNIX not available on this platform")

        with tempfile.TemporaryDirectory() as tmpdir:
            sock_path = Path(tmpdir) / "test.sock"
            server = IPCServer(socket_path=str(sock_path))
            server.start()
            assert sock_path.exists()
            server.stop()
            assert not sock_path.exists()


class TestClientWithoutAListener:
    """A frontend that is not running is a state of the device, not a crashed IPC layer.

    The backend sends control messages while the frontend may be starting, restarting or
    gone.  Every one of those moments used to write a traceback into the log, which is the
    shape a real IPC fault has, so a routine restart looked like one.
    """

    def test_send_reports_the_missing_listener_without_a_traceback(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = IPCClient(socket_path=str(tmp_path / "frontend.sock"))

        with caplog.at_level(logging.DEBUG, logger="metixel.shared.ipc"):
            assert client.send(ControlMessage(cmd="next")) is False

        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert not [r for r in caplog.records if r.exc_info]
        assert any("not listening" in r.getMessage() for r in caplog.records)

    def test_a_listening_frontend_still_receives_the_message(self, tmp_path: Path) -> None:
        """The quiet path must not hide a working channel behind it."""
        import socket as sock_mod

        if not hasattr(sock_mod, "AF_UNIX"):
            pytest.skip("AF_UNIX not available on this platform")

        sock_path = tmp_path / "frontend.sock"
        server = IPCServer(socket_path=str(sock_path))
        server.start()
        client = IPCClient(socket_path=str(sock_path))
        try:
            assert client.send(ControlMessage(cmd="pause")) is True
            received = server.poll()
            assert received is not None and received.cmd == "pause"
        finally:
            server.stop()
