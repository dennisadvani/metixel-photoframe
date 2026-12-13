# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for the OptimisationQueue two-phase video pipeline.

Verifies the orchestration only — the ``VideoProcessor`` is mocked so no
ffmpeg/ffprobe runs.  Phase A scans every queued video (streaming non-transcode
videos into the playlist immediately); Phase B transcodes the subset only after
all scanning is done.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest

from metixel.backend.processing.journal import STATE_FAILED, STATE_READY
from metixel.backend.processing.optimisation_queue import OptimisationQueue
from metixel.backend.processing.video import VideoScan
from metixel.backend.state import StateManager
from metixel.shared.models import MediaItem, MediaType, TranscodeStatus


@pytest.fixture
def state(tmp_path: Path) -> StateManager:
    """A real StateManager with a temp cache dir (journal lands in tmp)."""
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps({"system": {"cache_dir": str(tmp_path / "cache")}}),
        encoding="utf-8",
    )
    return StateManager(config_path, run_dir=tmp_path / "run")


@pytest.fixture
def queue(state: StateManager) -> OptimisationQueue:
    q = OptimisationQueue(state)
    q._video_processor = mock.MagicMock()
    q._image_processor = mock.MagicMock()
    q._video_processor.is_transcoding.return_value = False
    return q


def _scan(path: Path, file_hash: str, needs_transcode: bool, frames: bool = True) -> VideoScan:
    ff = (Path("/tmp/f1.jpg"), Path("/tmp/f2.jpg")) if frames else (None, None)
    return VideoScan(
        source_path=path,
        source="local",
        file_hash=file_hash,
        info={"codec_name": "h264"},
        thumbnail_path=Path("/tmp/t.jpg"),
        first_frame_path=ff[0],
        last_frame_path=ff[1],
        needs_transcode=needs_transcode,
        errors=[] if frames else ["Frame extraction failed (first/last frame missing)"],
    )


def _item(path: Path, file_hash: str) -> MediaItem:
    return MediaItem(
        id=file_hash,
        original_path=path,
        cached_path=path,
        media_type=MediaType.VIDEO,
    )


def _build_media(scan: VideoScan) -> MediaItem:
    """Mock processor.transcode(): build the item a real transcode() would."""
    status = TranscodeStatus.TRANSCODED if scan.needs_transcode else TranscodeStatus.NOT_TRANSCODED
    return MediaItem(
        id=scan.file_hash,
        original_path=scan.source_path,
        cached_path=scan.source_path,
        media_type=MediaType.VIDEO,
        first_frame_path=scan.first_frame_path,
        last_frame_path=scan.last_frame_path,
        transcode_status=status,
    )


class TestTwoPhaseVideoPipeline:
    def test_scan_all_then_transcode_subset(self, queue, tmp_path) -> None:
        """Non-transcode videos stream in during scan; transcode videos only after."""
        v_play = tmp_path / "plays.mp4"
        v_enc = tmp_path / "encodes.mp4"
        for p in (v_play, v_enc):
            p.write_bytes(b"x" * 1024)

        queue._video_processor.scan = mock.Mock(
            side_effect=[
                _scan(v_play, "hash-play", needs_transcode=False),
                _scan(v_enc, "hash-enc", needs_transcode=True),
            ]
        )
        queue._video_processor.transcode = mock.Mock(side_effect=_build_media)
        # the encode video has no valid cache → real encode needed
        queue._video_processor.requires_encode = mock.Mock(
            side_effect=lambda s: s.file_hash == "hash-enc"
        )
        queue._video_queue = [_item(v_play, "hash-play"), _item(v_enc, "hash-enc")]

        queue._process_video_queue()

        ids = {m.id for m in queue._state.get_playlist()}
        assert "hash-play" in ids  # streamed in during scanning
        assert "hash-enc" in ids  # added after Phase B

        # The transcode step ran only for the video that needs it
        transcode_calls = queue._video_processor.transcode.call_args_list
        assert len(transcode_calls) == 2  # 1 build-NOT_TRANSCODED + 1 encode
        encoded_hashes = [c.args[0].file_hash for c in transcode_calls if c.args[0].needs_transcode]
        assert encoded_hashes == ["hash-enc"]

        # Journal: both end up ready
        assert queue._state.journal.get(v_play)["state"] == STATE_READY
        assert queue._state.journal.get(v_enc)["state"] == STATE_READY
        assert queue._vid_scanned == 2
        assert queue._vid_transcoded == 1
        assert queue._video_processing is False

    def test_cache_reuse_skips_transcode_bar(self, queue, tmp_path) -> None:
        """A video needing transcode but with a valid cache is reused, not counted."""
        v = tmp_path / "cached.mp4"
        v.write_bytes(b"x" * 1024)
        scan = _scan(v, "hash-cached", needs_transcode=True)
        queue._video_processor.scan = mock.Mock(return_value=scan)
        queue._video_processor.transcode = mock.Mock(side_effect=_build_media)
        queue._video_processor.requires_encode = mock.Mock(return_value=False)
        queue._video_queue = [_item(v, "hash-cached")]

        queue._process_video_queue()

        assert {m.id for m in queue._state.get_playlist()} == {"hash-cached"}
        assert queue._vid_scanned == 1
        assert queue._vid_transcoded == 0  # cache reuse is NOT counted in the bar
        # transcode was called once (to finalise/reuse), not to encode
        assert queue._video_processor.transcode.call_count == 1

    def test_scan_failure_marks_failed_and_excludes(self, queue, tmp_path) -> None:
        v = tmp_path / "bad.mp4"
        v.write_bytes(b"x" * 1024)
        queue._video_processor.scan = mock.Mock(return_value=None)
        queue._video_queue = [_item(v, "hash-bad")]

        queue._process_video_queue()

        assert queue._state.get_playlist() == []
        assert queue._state.journal.get(v)["state"] == STATE_FAILED
        assert queue._vid_scanned == 1
        assert queue._vid_transcoded == 0

    def test_missing_frames_marks_failed_and_excludes(self, queue, tmp_path) -> None:
        v = tmp_path / "noframes.mp4"
        v.write_bytes(b"x" * 1024)
        scan = _scan(v, "hash-nf", needs_transcode=False, frames=False)
        queue._video_processor.scan = mock.Mock(return_value=scan)
        queue._video_queue = [_item(v, "hash-nf")]

        queue._process_video_queue()

        assert queue._state.get_playlist() == []
        assert queue._state.journal.get(v)["state"] == STATE_FAILED

    def test_transcode_failure_marks_failed_not_playlist(self, queue, tmp_path) -> None:
        v = tmp_path / "fails.mp4"
        v.write_bytes(b"x" * 1024)
        scan = _scan(v, "hash-fail", needs_transcode=True)

        def _failed(scan):
            return MediaItem(
                id=scan.file_hash,
                original_path=scan.source_path,
                cached_path=scan.source_path,
                media_type=MediaType.VIDEO,
                first_frame_path=scan.first_frame_path,
                last_frame_path=scan.last_frame_path,
                transcode_status=TranscodeStatus.FAILED,
                failure_reason="encoder crashed",
            )

        queue._video_processor.scan = mock.Mock(return_value=scan)
        queue._video_processor.transcode = mock.Mock(side_effect=_failed)
        queue._video_processor.requires_encode = mock.Mock(return_value=True)
        queue._video_queue = [_item(v, "hash-fail")]

        queue._process_video_queue()

        assert queue._state.get_playlist() == []
        assert queue._state.journal.get(v)["state"] == STATE_FAILED
        assert "encoder crashed" in queue._state.journal.get(v)["reason"]


class TestWorkerLoopResilience:
    """One exception inside an iteration must not kill the worker thread —
    otherwise ``is_busy`` stays True forever and the FolderWatcher stalls."""

    def test_exception_in_one_iteration_does_not_stop_loop(
        self, queue, tmp_path, monkeypatch, caplog
    ) -> None:
        import logging

        import metixel.backend.processing.optimisation_queue as oq

        monkeypatch.setenv("METIXEL_RUN_DIR", str(tmp_path / "run"))
        monkeypatch.setattr(oq.time, "sleep", lambda _s: None)
        monkeypatch.setattr(queue, "_init_processors", lambda: None)
        monkeypatch.setattr(queue, "_cleanup_partial_transcodes", lambda: None)
        monkeypatch.setattr(queue, "reload_config", lambda: None)
        monkeypatch.setattr(queue, "_log_resources", lambda: None)

        calls: list[int] = []

        def classify():
            calls.append(len(calls))
            queue._wake.set()  # don't block in _wake.wait()
            if len(calls) == 1:
                raise FileNotFoundError("cache file vanished mid-check")
            if len(calls) >= 3:
                queue.stop()

        monkeypatch.setattr(queue, "_classify_incoming", classify)

        with caplog.at_level(logging.ERROR, logger="metixel.backend.processing.optimisation_queue"):
            queue.run()

        assert len(calls) == 3, "the loop must continue after the failed iteration"
        assert "OptimisationQueue worker error" in caplog.text
        assert queue._running is False

    def test_image_requires_optimisation_tolerates_vanishing_cache(
        self, queue, tmp_path, monkeypatch
    ) -> None:
        cached = tmp_path / "cache" / "images" / "abc.jpg"
        cached.parent.mkdir(parents=True)
        cached.write_bytes(b"x" * 2048)
        item = MediaItem(
            id="abc",
            original_path=tmp_path / "a.jpg",
            cached_path=cached,
            media_type=MediaType.IMAGE,
        )
        assert queue._image_requires_optimisation(item) is False

        # Simulate "Clear cache" racing between is_file() and stat().
        real_stat = Path.stat

        def racing_stat(self, *a, **kw):
            if self == cached:
                raise FileNotFoundError(str(self))
            return real_stat(self, *a, **kw)

        monkeypatch.setattr(Path, "stat", racing_stat)
        assert queue._image_requires_optimisation(item) is True

    def test_progress_file_honours_run_dir(self, tmp_path, monkeypatch) -> None:
        from metixel.backend.processing.optimisation_queue import _write_progress

        run_dir = tmp_path / "rd"
        run_dir.mkdir()
        monkeypatch.setenv("METIXEL_RUN_DIR", str(run_dir))
        _write_progress("transcoding", 2, 1, "v.mp4")
        data = json.loads((run_dir / "processing_status.json").read_text())
        assert data["active"] == "transcoding"


class TestVanishedFiles:
    """A queued file that has since been deleted is not a processing failure.

    Media is removed from under the queue routinely: a strict Google Photos sync pruning an
    album it no longer mirrors, the Media page deleting a file, someone deleting it over
    Samba.  On a live frame that used to arrive as a burst of
    ``[ERROR] Failed to process image … FileNotFoundError`` with a traceback per file, plus
    a ``failed`` entry in the processing journal for a file that does not exist — offering
    the user a Retry that can never do anything, and making a healthy device look faulty in
    the log for the length of every sync.
    """

    def test_a_gone_image_is_never_handed_to_the_processor(
        self, queue, tmp_path, caplog: pytest.LogCaptureFixture
    ) -> None:
        gone = tmp_path / "album_OLDKEY123" / "gphoto_gone.jpg"
        item = MediaItem(
            id="gone", original_path=gone, cached_path=gone, media_type=MediaType.IMAGE
        )

        queue._process_image_batch([item], 0)

        queue._image_processor.process.assert_not_called()
        # No journal entry at all: not failed, not pending, nothing to retry.
        assert queue._state.journal.get(gone) is None
        assert not [r for r in caplog.records if r.levelname in ("ERROR", "WARNING")]

    def test_an_image_deleted_mid_batch_is_not_marked_failed(
        self, queue, tmp_path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The delete can land after the queue has already picked the file up."""
        live = tmp_path / "album_OLDKEY123" / "gphoto_live.jpg"
        live.parent.mkdir(parents=True)
        live.write_bytes(b"x")

        def pruned_while_processing(path, source=None):  # noqa: ANN001 - processor stand-in
            Path(path).unlink()  # a strict album sync pruned it while this batch ran
            return None

        queue._image_processor.process = mock.Mock(side_effect=pruned_while_processing)
        item = MediaItem(id="mid", original_path=live, cached_path=live, media_type=MediaType.IMAGE)

        queue._process_image_batch([item], 0)

        assert not any("IMG failed" in r.getMessage() for r in caplog.records)
        assert queue._state.journal.get(live) is None

    def test_a_gone_video_is_neither_scanned_nor_transcoded(self, queue, tmp_path) -> None:
        gone = tmp_path / "album_OLDKEY123" / "gphoto_gone.mp4"

        queue._scan_video(_item(gone, "gone-vid"), [], 1)
        queue._video_processor.scan.assert_not_called()
        assert queue._state.journal.get(gone) is None

        queue._transcode_video(_scan(gone, "gone-vid", needs_transcode=True), 1)
        queue._video_processor.transcode.assert_not_called()


class TestWhatThePipelineIsHolding:
    """The queue has to be able to say what it is reading.

    Everything else that removes media — the strict album syncs, the Media page, a cache
    clear — needs that answer *before* it unlinks a file, because an unlink under a live
    reader is not a clean delete (see :mod:`metixel.backend.sync.prune`).
    """

    def test_a_file_in_a_worker_is_busy_even_though_the_queues_are_empty(
        self, queue, tmp_path
    ) -> None:
        """A batch is drained out of the queue before it runs.

        Queue lengths alone therefore read zero while the *last* file is still being
        resized — which is exactly the gap a prune falls into.
        """
        live = tmp_path / "album" / "photo.jpg"
        live.parent.mkdir(parents=True)
        live.write_bytes(b"x")
        item = MediaItem(id="img", original_path=live, cached_path=live, media_type=MediaType.IMAGE)

        seen: list[dict] = []

        def _processing(path, source=None):  # noqa: ANN001 - processor stand-in
            seen.append({"busy": queue.is_busy, "status": queue.pipeline_status()})
            return item

        queue._image_processor.process = mock.Mock(side_effect=_processing)

        queue._process_image_batch([item], 1)

        assert seen, "the stand-in never ran"
        assert seen[0]["busy"] is True, "a file being resized is the frame being busy"
        assert seen[0]["status"]["processing"] == ["photo.jpg"]
        assert seen[0]["status"]["pending"] == 0

    def test_the_worker_releases_the_file_whether_the_job_succeeded_or_not(
        self, queue, tmp_path
    ) -> None:
        live = tmp_path / "photo.jpg"
        live.write_bytes(b"x")
        item = MediaItem(id="img", original_path=live, cached_path=live, media_type=MediaType.IMAGE)

        queue._image_processor.process = mock.Mock(side_effect=RuntimeError("decoder blew up"))
        queue._process_image_batch([item], 1)
        assert queue.active_paths() == set()

        queue._image_processor.process = mock.Mock(side_effect=RuntimeError("again"))
        queue._process_image_batch([item], 1)
        assert queue.pipeline_status() == {"busy": False, "pending": 0, "processing": []}

    def test_a_video_batch_in_flight_is_busy_with_no_queue_left(self, queue, tmp_path) -> None:
        """``_video_processing`` covers the ffmpeg run, which outlives the queue it came from."""
        queue._video_processing = True
        assert queue.is_busy is True
        assert queue.pipeline_status()["busy"] is True

    def test_forget_paths_drops_queued_work_by_path(self, queue, tmp_path) -> None:
        """A prune knows which *files* it is deleting; the queue is keyed by content hash."""
        a = tmp_path / "a.jpg"
        b = tmp_path / "b.jpg"
        for path in (a, b):
            path.write_bytes(b"x")
        queue._image_queue = [
            MediaItem(id="ha", original_path=a, cached_path=a, media_type=MediaType.IMAGE),
            MediaItem(id="hb", original_path=b, cached_path=b, media_type=MediaType.IMAGE),
        ]
        queue._incoming = [
            MediaItem(id="ha", original_path=a, cached_path=a, media_type=MediaType.IMAGE)
        ]

        removed = queue.forget_paths([a])

        assert removed == 2
        assert [item.original_path for item in queue._image_queue] == [b]
        assert queue._incoming == []

    def test_forget_paths_does_not_claim_to_have_stopped_a_running_job(
        self, queue, tmp_path
    ) -> None:
        """The file a worker is inside is not in a queue, and forgetting it is not possible."""
        live = tmp_path / "live.jpg"
        live.write_bytes(b"x")
        queue._mark_active(live)

        assert queue.forget_paths([live]) == 0
        assert queue.active_paths() == {live}, "the honest answer is: it is still running"
