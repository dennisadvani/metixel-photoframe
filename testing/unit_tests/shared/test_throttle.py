# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Unit tests for ``metixel.shared.throttle``.

The wrapping is pure command construction, so every test stubs
``shutil.which`` rather than depending on whether ``nice``/``cpulimit``
happen to be installed on the development machine.
"""

from __future__ import annotations

import shutil

import pytest

from metixel.shared import throttle
from metixel.shared.throttle import (
    MAX_CPU_LIMIT,
    MIN_CPU_LIMIT,
    NICE_LEVEL,
    apply_nice,
    nice_cmd,
    throttle_cmd,
)


def _fake_which(monkeypatch, *, nice: str | None = "/usr/bin/nice", cpulimit: str | None = None):
    """Make ``shutil.which`` return *nice* / *cpulimit* for those names only."""

    def _which(name: str) -> str | None:
        if name == "nice":
            return nice
        if name == "cpulimit":
            return cpulimit
        return None

    monkeypatch.setattr(shutil, "which", _which)


class TestApplyNice:
    def test_prepends_nice_when_path_given(self) -> None:
        assert apply_nice(["ffmpeg", "-i", "in.mp4"], "/usr/bin/nice") == [
            "nice",
            "-n",
            str(NICE_LEVEL),
            "ffmpeg",
            "-i",
            "in.mp4",
        ]

    def test_uses_lowest_priority(self) -> None:
        assert NICE_LEVEL == 19
        assert apply_nice(["cmd"], "/usr/bin/nice")[1:3] == ["-n", "19"]

    @pytest.mark.parametrize("path", [None, ""])
    def test_returns_plain_copy_when_no_path(self, path: str | None) -> None:
        cmd = ["ffmpeg", "-i", "in.mp4"]
        result = apply_nice(cmd, path)
        assert result == cmd
        assert result is not cmd

    def test_empty_command_with_path(self) -> None:
        assert apply_nice([], "/usr/bin/nice") == ["nice", "-n", str(NICE_LEVEL)]

    def test_empty_command_without_path(self) -> None:
        assert apply_nice([], None) == []

    def test_does_not_mutate_input(self) -> None:
        cmd = ["ffmpeg", "-i", "in.mp4"]
        before = list(cmd)
        apply_nice(cmd, "/usr/bin/nice")
        assert cmd == before

    def test_accepts_tuple(self) -> None:
        assert apply_nice(("ffmpeg",), "/usr/bin/nice") == ["nice", "-n", "19", "ffmpeg"]


class TestNiceCmd:
    def test_wraps_when_nice_installed(self, monkeypatch) -> None:
        _fake_which(monkeypatch, nice="/bin/nice")
        assert nice_cmd(["ffmpeg", "-i", "in.mp4"]) == [
            "nice",
            "-n",
            "19",
            "ffmpeg",
            "-i",
            "in.mp4",
        ]

    def test_returns_copy_when_nice_missing(self, monkeypatch) -> None:
        _fake_which(monkeypatch, nice=None)
        cmd = ["ffmpeg"]
        result = nice_cmd(cmd)
        assert result == ["ffmpeg"]
        assert result is not cmd

    def test_does_not_mutate_input(self, monkeypatch) -> None:
        _fake_which(monkeypatch, nice="/bin/nice")
        cmd = ["ffmpeg"]
        nice_cmd(cmd)
        assert cmd == ["ffmpeg"]


class TestThrottleCmd:
    def test_none_limit_is_nice_only(self, monkeypatch) -> None:
        # cpulimit is available, but None must not consult it for a cap.
        _fake_which(monkeypatch, nice="/bin/nice", cpulimit="/usr/bin/cpulimit")
        assert throttle_cmd(["ffmpeg"], None) == ["nice", "-n", "19", "ffmpeg"]

    def test_none_limit_default_argument(self, monkeypatch) -> None:
        _fake_which(monkeypatch, nice="/bin/nice", cpulimit="/usr/bin/cpulimit")
        assert throttle_cmd(["ffmpeg"]) == ["nice", "-n", "19", "ffmpeg"]

    def test_none_limit_without_nice_is_unchanged(self, monkeypatch) -> None:
        _fake_which(monkeypatch, nice=None, cpulimit="/usr/bin/cpulimit")
        assert throttle_cmd(["ffmpeg"]) == ["ffmpeg"]

    def test_cpulimit_present_order(self, monkeypatch) -> None:
        _fake_which(monkeypatch, nice="/bin/nice", cpulimit="/usr/bin/cpulimit")
        assert throttle_cmd(["ffmpeg", "-i", "in.mp4"], 50) == [
            "/usr/bin/cpulimit",
            "-l",
            "50",
            "-f",
            "--",
            "nice",
            "-n",
            "19",
            "ffmpeg",
            "-i",
            "in.mp4",
        ]

    def test_cpulimit_uses_returned_path(self, monkeypatch) -> None:
        _fake_which(monkeypatch, nice="/bin/nice", cpulimit="/opt/bin/cpulimit")
        assert throttle_cmd(["ffmpeg"], 200)[0] == "/opt/bin/cpulimit"

    def test_cpulimit_missing_falls_back_to_nice_only(self, monkeypatch) -> None:
        _fake_which(monkeypatch, nice="/bin/nice", cpulimit=None)
        assert throttle_cmd(["ffmpeg"], 50) == ["nice", "-n", "19", "ffmpeg"]

    def test_cpulimit_missing_and_nice_missing_is_unchanged(self, monkeypatch) -> None:
        _fake_which(monkeypatch, nice=None, cpulimit=None)
        assert throttle_cmd(["ffmpeg"], 50) == ["ffmpeg"]

    def test_cpulimit_without_nice_wraps_raw_command(self, monkeypatch) -> None:
        _fake_which(monkeypatch, nice=None, cpulimit="/usr/bin/cpulimit")
        assert throttle_cmd(["ffmpeg"], 50) == [
            "/usr/bin/cpulimit",
            "-l",
            "50",
            "-f",
            "--",
            "ffmpeg",
        ]

    @pytest.mark.parametrize(
        "limit,expected",
        [
            (MIN_CPU_LIMIT, MIN_CPU_LIMIT),
            (MAX_CPU_LIMIT, MAX_CPU_LIMIT),
            (MIN_CPU_LIMIT - 1, MIN_CPU_LIMIT),
            (1, MIN_CPU_LIMIT),
            (0, MIN_CPU_LIMIT),
            (-10, MIN_CPU_LIMIT),
            (MAX_CPU_LIMIT + 1, MAX_CPU_LIMIT),
            (10_000, MAX_CPU_LIMIT),
            (50, 50),
            (200, 200),
        ],
    )
    def test_limit_is_clamped(self, monkeypatch, limit: int, expected: int) -> None:
        _fake_which(monkeypatch, nice="/bin/nice", cpulimit="/usr/bin/cpulimit")
        result = throttle_cmd(["ffmpeg"], limit)
        assert result[1:3] == ["-l", str(expected)]

    def test_empty_command_with_limit_does_not_raise(self, monkeypatch) -> None:
        _fake_which(monkeypatch, nice="/bin/nice", cpulimit="/usr/bin/cpulimit")
        assert throttle_cmd([], 50) == [
            "/usr/bin/cpulimit",
            "-l",
            "50",
            "-f",
            "--",
            "nice",
            "-n",
            "19",
        ]

    def test_empty_command_none_limit(self, monkeypatch) -> None:
        _fake_which(monkeypatch, nice="/bin/nice", cpulimit="/usr/bin/cpulimit")
        assert throttle_cmd([], None) == ["nice", "-n", "19"]

    def test_does_not_mutate_input(self, monkeypatch) -> None:
        _fake_which(monkeypatch, nice="/bin/nice", cpulimit="/usr/bin/cpulimit")
        cmd = ["ffmpeg", "-i", "in.mp4"]
        before = list(cmd)
        result = throttle_cmd(cmd, 50)
        assert cmd == before
        assert result is not cmd

    def test_accepts_tuple(self, monkeypatch) -> None:
        _fake_which(monkeypatch, nice="/bin/nice", cpulimit="/usr/bin/cpulimit")
        result = throttle_cmd(("ffmpeg",), 50)
        assert isinstance(result, list)
        assert result[-1] == "ffmpeg"

    def test_module_constants(self) -> None:
        assert (MIN_CPU_LIMIT, MAX_CPU_LIMIT) == (5, 1000)
        assert throttle.NICE_LEVEL == 19
