# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for ``metixel.backend.processing.image._parse_worker_output``.

The image worker runs under ``cpulimit``/``nice``, whose console output
("Process NNNN detected" before, "Exiting..." after) shares stdout with
the worker's JSON result.  The parser must find the JSON line regardless
of where cpulimit's noise lands — taking the first or last line failed
in practice (both orderings were observed on a live frame).
"""

from __future__ import annotations

import pytest

from metixel.backend.processing.image import _parse_worker_output

JSON_LINE = '{"status": "ok", "width": 1920, "height": 1200}'


def test_json_only() -> None:
    assert _parse_worker_output(JSON_LINE) == {"status": "ok", "width": 1920, "height": 1200}


def test_cpulimit_noise_before_json() -> None:
    stdout = f"Process 40115 detected\n{JSON_LINE}\n"
    assert _parse_worker_output(stdout) == {"status": "ok", "width": 1920, "height": 1200}


def test_cpulimit_noise_after_json() -> None:
    stdout = f"{JSON_LINE}\nExiting...\n"
    assert _parse_worker_output(stdout) == {"status": "ok", "width": 1920, "height": 1200}


def test_noise_on_both_sides() -> None:
    stdout = f"Process 40115 detected\n{JSON_LINE}\nExiting...\n"
    assert _parse_worker_output(stdout) == {"status": "ok", "width": 1920, "height": 1200}


def test_noise_only_is_none() -> None:
    # Worker killed before printing (e.g. backend restart mid-processing).
    assert _parse_worker_output("Process 40115 detected\nExiting...\n") is None


def test_empty_output_is_none() -> None:
    assert _parse_worker_output("") is None
    assert _parse_worker_output("\n\n") is None


def test_malformed_json_line_is_skipped() -> None:
    stdout = "{not json\n" + JSON_LINE + "\n"
    assert _parse_worker_output(stdout) == {"status": "ok", "width": 1920, "height": 1200}


def test_non_object_json_line_is_not_accepted() -> None:
    # A bare array line is not a worker result; keep looking for an object.
    stdout = "[1, 2, 3]\n" + JSON_LINE + "\n"
    assert _parse_worker_output(stdout) == {"status": "ok", "width": 1920, "height": 1200}


@pytest.mark.parametrize("bad", ["[1, 2, 3]", '"just a string"', "42"])
def test_non_object_only_is_none(bad: str) -> None:
    assert _parse_worker_output(bad) is None
