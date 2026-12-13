# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for how ``ImageProcessor`` reports a file it could not process.

The distinction that matters is which kind of absence is being reported.  A corrupt image
is a fault in the media and deserves an ERROR.  A file that was deleted after the folder
watcher queued it — by a strict Google Photos sync pruning an album, by the Media page, or
over the Samba share — is not a fault at all, and the queue only discovers it by looking.
Reporting the second like the first is what put a traceback per pruned photo into the log
of a frame that was working correctly.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from metixel.backend.processing.image import ImageProcessor


class TestVanishedSource:
    def test_process_of_a_missing_file_returns_none_without_an_error(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        proc = ImageProcessor(tmp_path / "cache")
        gone = tmp_path / "album_OLDKEY123" / "gphoto_gone.jpg"

        with caplog.at_level(logging.DEBUG, logger="metixel.backend.processing.image"):
            assert proc.process(gone) is None

        assert not [r for r in caplog.records if r.levelno >= logging.ERROR], (
            "a file that is simply gone must not be reported as a processing failure"
        )
        assert any("removed before it could be processed" in r.getMessage() for r in caplog.records)

    def test_a_real_failure_is_still_reported_as_one(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The quiet path must not swallow the genuine fault it sits next to."""
        from metixel.backend.processing import image as image_mod

        src = tmp_path / "album_x" / "broken.jpg"
        src.parent.mkdir(parents=True)
        src.write_bytes(b"not an image")
        proc = ImageProcessor(tmp_path / "cache")

        def _explode(*a, **kw):  # noqa: ANN002, ANN003 - stand-in for the worker spawn
            raise RuntimeError("worker crashed")

        monkeypatch.setattr(image_mod.ImageProcessor, "_hash_file", _explode)

        with caplog.at_level(logging.DEBUG, logger="metixel.backend.processing.image"):
            assert proc.process(src) is None

        assert any(
            r.levelno >= logging.ERROR and "Failed to process image" in r.getMessage()
            for r in caplog.records
        ), "a genuine processing failure must still be logged as one"
