# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Prune cooperation with the pipeline — the rule both strict album syncs share.

The mechanism (and the NFS silly-rename evidence behind it) is documented in
:mod:`metixel.backend.sync.prune`.  These tests pin the rule itself: a prune never removes
a file a worker is inside, it forgets from the queue what it did remove, and a pipeline it
cannot ask is not a reason to stop pruning.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from metixel.backend.sync.prune import defer_busy_media
from metixel.shared.ports import MediaPipeline


class _Pipeline:
    """``MediaPipeline`` fake."""

    def __init__(self, active: tuple[Path, ...] = (), *, broken: bool = False) -> None:
        self.active = set(active)
        self.broken = broken
        self.forgotten: list[list[Path]] = []

    def active_paths(self) -> set[Path]:
        if self.broken:
            raise RuntimeError("pipeline is not answering")
        return set(self.active)

    def forget_paths(self, paths: object) -> int:
        batch = list(paths)  # type: ignore[call-overload]
        self.forgotten.append(batch)
        return len(batch)


def test_the_file_a_worker_is_inside_is_deferred_and_the_rest_goes(tmp_path: Path) -> None:
    held = tmp_path / "held.jpg"
    free = tmp_path / "free.jpg"
    pipeline = _Pipeline(active=(held,))

    busy, deferred = defer_busy_media(pipeline, [held, free], label="test prune")

    assert busy == {held}
    assert deferred == 1
    assert pipeline.forgotten == [[free]], "the queue must not keep optimising a doomed file"


def test_nothing_busy_means_nothing_deferred(tmp_path: Path) -> None:
    a = tmp_path / "a.jpg"
    b = tmp_path / "b.jpg"
    pipeline = _Pipeline()

    busy, deferred = defer_busy_media(pipeline, [a, b], label="test prune")

    assert busy == set()
    assert deferred == 0
    assert pipeline.forgotten == [[a, b]]


def test_the_log_line_names_the_prune_that_deferred_the_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A deferred file is a decision somebody has to be able to find again in the journal."""
    held = tmp_path / "held.jpg"
    pipeline = _Pipeline(active=(held,))

    with caplog.at_level(logging.INFO, logger="metixel.backend.sync.prune"):
        defer_busy_media(pipeline, [held], label="Immich strict sync")

    messages = [rec.getMessage() for rec in caplog.records]
    assert any("Immich strict sync" in m and "held.jpg" in m for m in messages)


def test_a_pipeline_that_cannot_answer_does_not_stop_the_prune(tmp_path: Path) -> None:
    held = tmp_path / "held.jpg"
    pipeline = _Pipeline(active=(held,), broken=True)

    busy, deferred = defer_busy_media(pipeline, [held], label="test prune")

    assert busy == set(), "an unanswerable pipeline must not strand media on the frame"
    assert deferred == 0
    assert pipeline.forgotten == []


def test_no_pipeline_means_the_prune_deletes_what_it_finds(tmp_path: Path) -> None:
    a = tmp_path / "a.jpg"

    busy, deferred = defer_busy_media(None, [a], label="test prune")

    assert busy == set()
    assert deferred == 0


def test_an_empty_candidate_list_asks_nothing(tmp_path: Path) -> None:
    pipeline = _Pipeline()

    busy, deferred = defer_busy_media(pipeline, [], label="test prune")

    assert busy == set()
    assert deferred == 0
    assert pipeline.forgotten == [], "no work to do, so no question to ask"


def test_the_port_is_structural_so_a_syncer_need_not_import_the_queue() -> None:
    assert isinstance(_Pipeline(), MediaPipeline)
