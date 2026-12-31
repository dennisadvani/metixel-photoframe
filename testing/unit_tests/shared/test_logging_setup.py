# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Unit tests for ``metixel.shared.logging_setup``.

The regression this module exists to prevent is that handler-only level
setting can never create records below the logger's level, so the key
assertions here are on the ``metixel`` logger itself, not just handlers.
"""

from __future__ import annotations

import contextlib
import logging
import sys

import pytest

from metixel.shared.log_buffer import LogRingBuffer
from metixel.shared.logging_setup import (
    LIVE_VIEW_LEVEL,
    LOG_LEVELS,
    NONE,
    PACKAGE_LOGGER,
    apply_level,
    level_name,
    live_view_level,
    logger_level,
    parse_level,
    ring_buffer,
)


@pytest.fixture(autouse=True)
def _restore_loggers():
    """Snapshot every logger's handlers/level; restore (and close new handlers) after."""
    root = logging.getLogger()
    known = [root]
    known.extend(
        candidate
        for candidate in logging.Logger.manager.loggerDict.values()
        if isinstance(candidate, logging.Logger)
    )
    snapshot = [(logger, logger.handlers[:], logger.level) for logger in known]
    known_ids = {id(logger) for logger in known}
    yield
    # Loggers created during the test: detach and close what they gained.
    for candidate in logging.Logger.manager.loggerDict.values():
        if isinstance(candidate, logging.Logger) and id(candidate) not in known_ids:
            for handler in candidate.handlers[:]:
                candidate.removeHandler(handler)
                handler.close()
            candidate.setLevel(logging.NOTSET)
    for logger, handlers, level in snapshot:
        added = [handler for handler in logger.handlers if handler not in handlers]
        logger.handlers[:] = handlers
        logger.setLevel(level)
        for handler in added:
            # Teardown must never mask a test result.
            with contextlib.suppress(Exception):
                handler.close()


def _all_loggers() -> list[logging.Logger]:
    loggers = [logging.getLogger()]
    loggers.extend(
        candidate
        for candidate in logging.Logger.manager.loggerDict.values()
        if isinstance(candidate, logging.Logger)
    )
    return loggers


def _remove_ring_buffers() -> None:
    for logger in _all_loggers():
        for handler in logger.handlers[:]:
            if isinstance(handler, LogRingBuffer):
                logger.removeHandler(handler)


class TestParseLevel:
    @pytest.mark.parametrize(
        "name,expected",
        [
            ("DEBUG", logging.DEBUG),
            ("INFO", logging.INFO),
            ("WARNING", logging.WARNING),
            ("ERROR", logging.ERROR),
            ("NONE", NONE),
        ],
    )
    def test_all_names(self, name: str, expected: int) -> None:
        assert parse_level(name) == expected

    @pytest.mark.parametrize(
        "name,expected",
        [
            ("debug", logging.DEBUG),
            ("Info", logging.INFO),
            ("warning", logging.WARNING),
            ("error", logging.ERROR),
            ("none", NONE),
            ("DeBuG", logging.DEBUG),
        ],
    )
    def test_case_insensitive(self, name: str, expected: int) -> None:
        assert parse_level(name) == expected

    @pytest.mark.parametrize(
        "name,expected",
        [
            ("  INFO  ", logging.INFO),
            ("\tDEBUG\n", logging.DEBUG),
            (" NONE ", NONE),
        ],
    )
    def test_whitespace_stripped(self, name: str, expected: int) -> None:
        assert parse_level(name) == expected

    @pytest.mark.parametrize("name", ["VERBOSE", "TRACE", "CRITICAL", "", "INFOO", "debug1"])
    def test_unknown_returns_none(self, name: str) -> None:
        assert parse_level(name) == NONE

    @pytest.mark.parametrize("value", [None, 42, 10, 0, True, 1.5, ["INFO"], {"level": "INFO"}])
    def test_non_string_returns_none(self, value: object) -> None:
        assert parse_level(value) == NONE


class TestLevelName:
    @pytest.mark.parametrize("name", list(LOG_LEVELS))
    def test_round_trip(self, name: str) -> None:
        assert level_name(parse_level(name)) == name

    @pytest.mark.parametrize(
        "value,expected",
        [
            (logging.DEBUG, "DEBUG"),
            (logging.INFO, "INFO"),
            (logging.WARNING, "WARNING"),
            (logging.ERROR, "ERROR"),
            (NONE, "NONE"),
            (100, "NONE"),
        ],
    )
    def test_known_values(self, value: int, expected: str) -> None:
        assert level_name(value) == expected

    @pytest.mark.parametrize("value", [logging.NOTSET, logging.CRITICAL, 15, 999, -1])
    def test_unknown_returns_none_name(self, value: int) -> None:
        assert level_name(value) == "NONE"


class TestLiveViewLevel:
    @pytest.mark.parametrize(
        "file_level,expected",
        [
            (logging.DEBUG, logging.DEBUG),
            (logging.INFO, logging.INFO),
            (logging.WARNING, LIVE_VIEW_LEVEL),
            (logging.ERROR, LIVE_VIEW_LEVEL),
            (NONE, LIVE_VIEW_LEVEL),
            (logging.CRITICAL, LIVE_VIEW_LEVEL),
        ],
    )
    def test_never_quieter_than_info_and_follows_debug(
        self, file_level: int, expected: int
    ) -> None:
        assert live_view_level(file_level) == expected

    def test_floor_is_info(self) -> None:
        assert LIVE_VIEW_LEVEL == logging.INFO
        assert all(live_view_level(level) <= logging.INFO for level in LOG_LEVELS.values())


class TestLoggerLevel:
    @pytest.mark.parametrize(
        "file_level,terminal,expected",
        [
            (logging.DEBUG, logging.INFO, logging.DEBUG),
            (logging.DEBUG, logging.DEBUG, logging.DEBUG),
            (logging.INFO, logging.INFO, logging.INFO),
            (logging.WARNING, logging.INFO, logging.INFO),
            (logging.ERROR, logging.INFO, logging.INFO),
            (NONE, logging.INFO, logging.INFO),
            (logging.DEBUG, logging.WARNING, logging.DEBUG),
            (logging.INFO, logging.WARNING, logging.INFO),
            (logging.WARNING, logging.DEBUG, logging.DEBUG),
            (logging.ERROR, logging.ERROR, logging.INFO),
            (NONE, logging.DEBUG, logging.DEBUG),
            (logging.DEBUG, NONE, logging.DEBUG),
        ],
    )
    def test_min_of_file_live_and_terminal(
        self, file_level: int, terminal: int, expected: int
    ) -> None:
        assert logger_level(file_level, terminal_level=terminal) == expected

    def test_default_terminal_is_live_view_floor(self) -> None:
        assert logger_level(logging.DEBUG) == logging.DEBUG
        assert logger_level(NONE) == logging.INFO


class TestRingBuffer:
    def test_finds_buffer_attached_to_root(self) -> None:
        buffer = LogRingBuffer(capacity=10)
        logging.getLogger().addHandler(buffer)
        assert ring_buffer() is buffer

    def test_finds_buffer_attached_to_named_logger(self) -> None:
        buffer = LogRingBuffer(capacity=10)
        logging.getLogger("metixel.backend.state").addHandler(buffer)
        assert ring_buffer() is buffer

    def test_returns_none_when_absent(self) -> None:
        _remove_ring_buffers()
        assert ring_buffer() is None

    def test_returns_none_after_removing_only_buffer(self) -> None:
        buffer = LogRingBuffer(capacity=10)
        logger = logging.getLogger()
        logger.addHandler(buffer)
        logger.removeHandler(buffer)
        assert ring_buffer() is None


class TestApplyLevel:
    def test_sets_metixel_logger_level(self) -> None:
        """THE key bug: the logger, not just handlers, must be opened up."""
        logging.getLogger(PACKAGE_LOGGER).setLevel(logging.INFO)
        assert apply_level(logging.DEBUG) == logging.DEBUG
        package_logger = logging.getLogger(PACKAGE_LOGGER)
        assert package_logger.level == logging.DEBUG
        assert package_logger.isEnabledFor(logging.DEBUG)

    def test_returns_effective_logger_level(self) -> None:
        assert apply_level(NONE) == logging.INFO
        assert apply_level(logging.WARNING) == logging.INFO
        assert apply_level(logging.DEBUG, terminal_level=logging.DEBUG) == logging.DEBUG

    def test_root_logger_level_untouched(self) -> None:
        root = logging.getLogger()
        root.setLevel(logging.INFO)
        apply_level(logging.DEBUG)
        assert root.level == logging.INFO

    def test_file_handler_gets_file_level(self, tmp_path) -> None:
        handler = logging.FileHandler(tmp_path / "test.log")
        logging.getLogger(PACKAGE_LOGGER).addHandler(handler)
        apply_level(logging.WARNING)
        assert handler.level == logging.WARNING

    def test_file_handler_on_root_gets_file_level(self, tmp_path) -> None:
        handler = logging.FileHandler(tmp_path / "root.log")
        logging.getLogger().addHandler(handler)
        apply_level(logging.ERROR)
        assert handler.level == logging.ERROR

    def test_file_handler_none_disables_file(self, tmp_path) -> None:
        handler = logging.FileHandler(tmp_path / "test.log")
        logging.getLogger(PACKAGE_LOGGER).addHandler(handler)
        apply_level(NONE)
        assert handler.level == NONE

    @pytest.mark.parametrize(
        "file_level,expected",
        [
            (logging.DEBUG, logging.DEBUG),
            (logging.INFO, logging.INFO),
            (logging.WARNING, logging.INFO),
            (logging.ERROR, logging.INFO),
            (NONE, logging.INFO),
        ],
    )
    def test_ring_buffer_gets_live_level(self, file_level: int, expected: int) -> None:
        buffer = LogRingBuffer(capacity=10)
        logging.getLogger().addHandler(buffer)
        apply_level(file_level)
        assert buffer.level == expected

    def test_stream_handler_untouched(self) -> None:
        handler = logging.StreamHandler(sys.stderr)
        handler.setLevel(logging.DEBUG)
        logging.getLogger(PACKAGE_LOGGER).addHandler(handler)
        apply_level(NONE)
        assert handler.level == logging.DEBUG

    def test_stream_handler_on_root_untouched(self) -> None:
        handler = logging.StreamHandler(sys.stdout)
        handler.setLevel(logging.CRITICAL)
        logging.getLogger().addHandler(handler)
        apply_level(logging.DEBUG)
        assert handler.level == logging.CRITICAL

    def test_handler_attached_via_two_paths_configured_once(self, tmp_path) -> None:
        handler = logging.FileHandler(tmp_path / "dedup.log")
        logging.getLogger().addHandler(handler)
        logging.getLogger(PACKAGE_LOGGER).addHandler(handler)

        calls: list[int] = []
        original_set_level = handler.setLevel

        def _counting(level: int | str) -> None:
            calls.append(level)  # type: ignore[arg-type]
            original_set_level(level)

        handler.setLevel = _counting  # type: ignore[method-assign]
        apply_level(logging.WARNING)
        assert calls == [logging.WARNING]
        assert handler.level == logging.WARNING

    def test_ring_buffer_attached_via_two_paths_configured_once(self) -> None:
        buffer = LogRingBuffer(capacity=10)
        logging.getLogger().addHandler(buffer)
        logging.getLogger(PACKAGE_LOGGER).addHandler(buffer)

        calls: list[int] = []
        original_set_level = buffer.setLevel

        def _counting(level: int | str) -> None:
            calls.append(level)  # type: ignore[arg-type]
            original_set_level(level)

        buffer.setLevel = _counting  # type: ignore[method-assign]
        apply_level(NONE)
        assert calls == [logging.INFO]
        assert buffer.level == logging.INFO

    def test_applies_to_handler_on_child_logger(self, tmp_path) -> None:
        handler = logging.FileHandler(tmp_path / "child.log")
        logging.getLogger("metixel.backend.state").addHandler(handler)
        apply_level(logging.DEBUG)
        assert handler.level == logging.DEBUG
