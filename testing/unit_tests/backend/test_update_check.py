# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for what an OTA update check reports when GitHub cannot be reached.

A Metixel frame spends a real share of its life behind a dead or flaky uplink, and the
update check runs on a schedule.  Two things were wrong with how a failure arrived.  It
came as a four-block chained ``requests`` traceback per check, which is the shape a
genuine fault has, so the log of a healthy offline device looked like a broken one.  And
the check then reported "Metixel is up to date" — a conclusion it had not reached, because
it had not reached GitHub at all.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from metixel.backend.state import StateManager
from metixel.backend.update_manager import UpdateManager


class FakeResponse:
    """Implements the ``HttpResponse`` port surface."""

    def __init__(self, payload: Any) -> None:
        self._payload = payload
        self.status_code = 200
        self.headers: dict[str, str] = {}
        self.text = ""

    @property
    def ok(self) -> bool:
        return self.status_code < 400

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> Any:
        return self._payload

    def iter_content(self, chunk_size: int = 1) -> Iterator[bytes]:
        return iter(())

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args: Any) -> None:
        return None


class FakeHttp:
    """``HttpGateway`` stand-in that can be asked to fail like a network would."""

    def __init__(self, fail: Exception | None = None) -> None:
        self.fail = fail
        self.urls: list[str] = []

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        stream: bool = False,
        timeout: Any = None,
        verify: Any = None,
    ) -> FakeResponse:
        self.urls.append(url)
        if self.fail is not None:
            raise self.fail
        return FakeResponse([])  # no releases, no commits — the channels report nothing

    def post(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json: Any = None,
        timeout: Any = None,
        verify: Any = None,
    ) -> FakeResponse:
        self.urls.append(url)
        if self.fail is not None:
            raise self.fail
        return FakeResponse([])


@pytest.fixture
def state(tmp_path: Path) -> StateManager:
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps({"system": {"cache_dir": str(tmp_path / "cache")}}), encoding="utf-8"
    )
    return StateManager(config_path, run_dir=tmp_path / "run")


def _unreachable() -> ConnectionError:
    """The shape of a DNS failure as ``requests`` raises it: a chained OSError."""
    return ConnectionError(
        "HTTPSConnectionPool(host='api.github.com', port=443): Max retries exceeded "
        'with url: /repos/x/y/releases (Caused by NameResolutionError("Failed to '
        "resolve 'api.github.com' ([Errno -3] Temporary failure in name resolution)\"))"
    )


class TestUnreachableGitHub:
    def test_a_transport_failure_is_one_line_not_a_traceback(
        self, state: StateManager, caplog: pytest.LogCaptureFixture
    ) -> None:
        mgr = UpdateManager(state, http=FakeHttp(_unreachable()))

        with caplog.at_level(logging.DEBUG, logger="metixel.backend.update_manager"):
            mgr.check_for_updates(force=True)

        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert warnings, "an unreachable update server must be reported"
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert not [r for r in caplog.records if r.exc_info], (
            "a frame that never left the device must not arrive as a library traceback"
        )
        assert "Could not reach GitHub" in warnings[0].getMessage()
        assert "name resolution" in warnings[0].getMessage(), "the reason must be readable"

    def test_the_failure_is_visible_on_the_status_api(self, state: StateManager) -> None:
        """``last_error`` is on the dashboard: it must say the check failed."""
        mgr = UpdateManager(state, http=FakeHttp(_unreachable()))

        mgr.check_for_updates(force=True)

        status = mgr.get_status()
        assert status["last_error"], status
        assert "resolve" in str(status["last_error"])

    def test_a_failed_check_does_not_claim_the_device_is_up_to_date(
        self, state: StateManager, caplog: pytest.LogCaptureFixture
    ) -> None:
        mgr = UpdateManager(state, http=FakeHttp(_unreachable()))

        with caplog.at_level(logging.INFO, logger="metixel.backend.update_manager"):
            mgr.check_for_updates(force=True)

        messages = [r.getMessage() for r in caplog.records]
        assert not any("up to date" in m for m in messages), (
            "a check that never reached GitHub cannot know the device is up to date"
        )
        assert any("Update check incomplete" in m for m in messages)

    def test_a_failed_check_keeps_the_last_result_and_the_cache_window(
        self, state: StateManager
    ) -> None:
        """An empty result must not overwrite what was learned, nor age it gracefully."""
        mgr = UpdateManager(state, http=FakeHttp())
        mgr.check_for_updates(force=True)
        learned = {"stable": {"version": "9.9.9", "is_newer": True}}
        mgr._cache["available"] = learned
        stamped = time.monotonic() - 60
        mgr._cache_time = stamped

        mgr._http = FakeHttp(_unreachable())
        mgr.check_for_updates(force=True)

        assert mgr._cache["available"] == learned
        assert mgr._cache_time == stamped, (
            "a failed check must not refresh the TTL, or the next check trusts nothing"
        )


class TestGenuineFailuresAreStillNoisy:
    """The quiet path must not swallow the real faults it sits next to."""

    def test_an_unexpected_error_keeps_its_traceback(
        self, state: StateManager, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mgr = UpdateManager(state, http=FakeHttp())

        def _corrupt(*a: Any, **kw: Any) -> list[dict[str, Any]]:
            raise ValueError("GitHub returned something that is not a release list")

        monkeypatch.setattr(mgr, "_fetch_releases", _corrupt)

        with caplog.at_level(logging.DEBUG, logger="metixel.backend.update_manager"):
            mgr.check_for_updates(force=True)

        assert any(r.exc_info for r in caplog.records), (
            "a bug in the check must still be logged with its traceback"
        )
        assert mgr.get_status()["last_error"]
