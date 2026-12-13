# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for the "a restart is pending" settle signal.

Saving pipeline-affecting settings restarts the backend about two seconds AFTER
the save's own HTTP response has flushed.  Every client that then asks "is the
backend healthy?" gets a truthful YES from a process that is about to be
replaced — which is how both the Playwright suite and the functional suite spent
a long time failing in whichever test happened to run inside the restart window.

``schedule_sudo`` now publishes that schedule, ``/api/health`` reports it, and a
harness can wait for the storm to pass instead of guessing at a sleep.
"""

from __future__ import annotations

import subprocess

import pytest

from metixel.shared import subprocess as sp


@pytest.fixture(autouse=True)
def _clean_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    """No marker leaks between tests, and no scheduled command ever runs."""
    monkeypatch.setattr(sp, "_pending_restart", None)

    def fake_run_sudo(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(sp, "run_sudo", fake_run_sudo)


def _schedule(
    monkeypatch: pytest.MonkeyPatch, cmd: list[str], *, thread_name: str = "pipeline-rebuild"
) -> None:
    """Schedule a restart far enough out that the thread is still asleep when
    the test ends — the fake never runs, so no test can ever touch systemctl."""
    monkeypatch.setattr(sp, "run_sudo", lambda cmd, **_: subprocess.CompletedProcess(cmd, 0))
    sp.schedule_sudo(
        cmd,
        ok_message="ok",
        fail_message="fail",
        thread_name=thread_name,
        delay=300.0,
    )


class TestPendingServiceRestart:
    def test_nothing_is_pending_by_default(self) -> None:
        assert sp.pending_service_restart() is None

    def test_backend_restart_is_published(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _schedule(monkeypatch, ["systemctl", "restart", "metixel-backend"])

        pending = sp.pending_service_restart()
        assert pending is not None
        assert pending["units"] == ["metixel-backend"]
        assert pending["reason"] == "pipeline-rebuild"
        # Reported as time remaining, not an absolute clock a client cannot use.
        assert pending["due_in_seconds"] > 0
        assert "due_at" not in pending

    def test_both_units_are_named_when_the_frontend_restarts_too(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _schedule(
            monkeypatch,
            ["systemctl", "restart", "metixel-backend", "metixel-cage"],
            thread_name="media-cache-clear",
        )

        pending = sp.pending_service_restart()
        assert pending is not None
        assert pending["units"] == ["metixel-backend", "metixel-cage"]

    def test_restarting_something_else_is_not_reported(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """nginx bouncing must not make the backend look like it is going away."""
        _schedule(monkeypatch, ["systemctl", "restart", "nginx"], thread_name="nginx-apply")
        assert sp.pending_service_restart() is None

    def test_detached_restart_reports_itself(self) -> None:
        """The media cache clear restarts via a detached subprocess.

        It deliberately bypasses schedule_sudo (the restart must survive the
        backend's own shutdown), so it has to publish the schedule explicitly —
        otherwise /api/health advertises a healthy backend that is seconds from
        being replaced.
        """
        sp.mark_service_restart_scheduled(
            ["systemctl", "restart", "metixel-backend", "metixel-cage"],
            reason="media-cache-clear",
            delay=1.5,
        )
        pending = sp.pending_service_restart()
        assert pending is not None
        assert pending["reason"] == "media-cache-clear"

    def test_marker_expires_instead_of_sticking(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A restart that FAILED must not advertise itself forever.

        A stuck "pending" would make every client wait on a healthy device, so
        the marker is only reportable for a bounded window past its due time.
        """
        sp.mark_service_restart_scheduled(
            ["systemctl", "restart", "metixel-backend"],
            reason="pipeline-rebuild-restart",
            delay=0.0,
        )
        assert sp.pending_service_restart() is not None

        real_now = sp.time.monotonic
        expired = real_now() + sp.RESTART_MARKER_TTL_SECONDS + 1
        monkeypatch.setattr(sp.time, "monotonic", lambda: expired)
        assert sp.pending_service_restart() is None
