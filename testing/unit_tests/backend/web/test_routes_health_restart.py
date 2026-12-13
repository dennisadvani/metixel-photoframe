# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for ``GET /api/health``'s ``restart_pending`` settle signal.

A settings save can schedule a backend restart ~2 s after its own response has
flushed.  Health alone then says "healthy" about a process that is about to be
replaced, and the restart lands in the middle of whatever the caller does next.
Publishing the schedule is what lets the web UI, the functional suite and the OTA
gate wait for the service to settle instead of racing it.
"""

from __future__ import annotations

import json

import pytest

from metixel.shared import subprocess as sp


@pytest.fixture(autouse=True)
def _no_pending_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sp, "_pending_restart", None)


class TestRestartPending:
    def test_clean_backend_reports_nothing_pending(self, client) -> None:
        data = json.loads(client.get("/api/health").data)
        assert data["restart_pending"] is None

    def test_scheduled_restart_is_reported_with_its_reason(self, client) -> None:
        sp.mark_service_restart_scheduled(
            ["systemctl", "restart", "metixel-backend"],
            reason="pipeline-rebuild-restart",
            delay=2.0,
        )

        data = json.loads(client.get("/api/health").data)
        pending = data["restart_pending"]
        assert pending is not None, "a scheduled restart must be visible on /api/health"
        assert pending["units"] == ["metixel-backend"]
        assert pending["reason"] == "pipeline-rebuild-restart"
        assert pending["due_in_seconds"] >= 0

    def test_pending_restart_does_not_make_health_unhealthy(self, client) -> None:
        """It is a heads-up, not a fault: the dashboard treats non-2xx as fatal."""
        sp.mark_service_restart_scheduled(
            ["systemctl", "restart", "metixel-backend"], reason="pipeline-rebuild-restart"
        )

        resp = client.get("/api/health")
        assert resp.status_code == 200
        assert json.loads(resp.data)["healthy"] is True
