# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Slideshow scheduling, timing and control (next/prev/pause/resume)."""

from __future__ import annotations

import logging
import os
import signal
import time
from pathlib import Path

from metixel.frontend.presentation.base import BaseEngineState
from metixel.frontend.presentation.video_state import _VIDEO_IDLE
from metixel.shared.models import MediaItem, MediaType

logger = logging.getLogger(__name__)

# SIGSTOP/SIGCONT are Unix-only — Windows builds fall back to no-op.
_SIGSTOP: int | None = getattr(signal, "SIGSTOP", None)
_SIGCONT: int | None = getattr(signal, "SIGCONT", None)


class SlideshowSchedulerMixin(BaseEngineState):
    """Slideshow scheduling, timing and control (next/prev/pause/resume)."""

    def reset_slide_timer(self) -> None:
        """Reset the current slide's display timer to now.

        Called when the boot screen finishes fading out, so the first
        slide gets its full configured display duration rather than
        being partially elapsed from loading behind the boot layer.
        """
        if self._current_idx >= 0 and self._queue:
            self._item_start_time = time.monotonic()
            logger.debug("Slide timer reset for first visible slide")

    def _advance(self) -> None:
        """Move to the next item in the queue.

        Swaps active ↔ inactive slots: the preloaded texture becomes the
        displayed one, and the old displayed texture is freed.
        """
        if not self._queue:
            return

        # Never land on a slide whose file has been deleted.  Media leaves the playlist
        # from underneath the slideshow — the Media page deletes it, the Samba share, a
        # strict album sync — and an advance that lands on one draws a black frame at the
        # boundary before the render loop can react.  Walk past the missing slides instead;
        # the walk is bounded by the queue, because a playlist can be entirely stale.
        target = (self._current_idx + 1) % len(self._queue)
        skipped: list[MediaItem] = []
        for _ in range(len(self._queue)):
            candidate = self._queue[target]
            if not self._slide_is_off_disk(candidate):
                break
            skipped.append(candidate)
            target = (target + 1) % len(self._queue)
        else:
            # Nothing in the queue is on disk any more.  There is nothing better to land
            # on; the backend rebuilds the playlist on its next scan.
            target = (self._current_idx + 1) % len(self._queue)
            skipped = []
        for item in skipped:
            self._note_off_disk_slide(item)

        logger.debug(
            "advance: %d → %d  active_slot=%d→%d",
            self._current_idx,
            target,
            self._active,
            self._inactive,
        )
        self._unload_texture(self._tex[self._active])
        self._tex[self._active] = None
        self._tex_item[self._active] = None
        self._active = self._inactive
        self._current_idx = target
        self._item_start_time = time.monotonic()
        self._transition_stall_logged = False  # reset for new slide

        # If the new active slot (old inactive) has no texture, the
        # preload either failed or hasn't completed — screen will be
        # blank until the next texture loads.
        if self._tex[self._active] is None and self._current_idx >= 0:
            logger.warning(
                "Active slot %d has no texture after advance "
                "(item=%s, idx=%d) — preload may have failed or not completed. "
                "Screen will be blank until next texture loads.",
                self._active,
                getattr(self._queue[self._current_idx], "original_path", "?"),
                self._current_idx,
            )
        with self._preload_lock:
            self._preload_array = None
            self._preload_cache_key = ""
        self._preload_into_inactive()
        self._write_current_media()

    def next_item(self) -> None:
        """Skip to the next item in the queue.

        If a video is playing, the VLC process is killed and the
        preloaded next item is promoted immediately.  Implicitly
        resumes if the slideshow was paused.
        """
        if not self._queue:
            return

        # If a video is playing, stop it first.
        if self._video_state != _VIDEO_IDLE:
            logger.info("next_item: stopping video to advance")
            self._video_stop()

        self._paused = False
        self._advance()

        # If the new item is a video, launch it immediately instead of
        # waiting for the slide timer to expire.  Without this, the
        # video sits on its first frame for its full duration because
        # _advance() resets _item_start_time and the render loop won't
        # trigger video launch until elapsed >= duration.
        if self._current_idx >= 0 and self._current_idx < len(self._queue):
            new_item = self._queue[self._current_idx]
            if new_item.media_type == MediaType.VIDEO:
                self._video_launch(new_item)

    def prev_item(self) -> None:
        """Go back to the previous item in the queue.

        If a video is playing, the VLC process is killed.  The previous
        item is loaded directly into the active slot for an immediate
        cut (no transition animation — the user asked to jump).
        Implicitly resumes if the slideshow was paused.
        """
        if not self._queue:
            return
        self._jump_to((self._current_idx - 1) % len(self._queue))

    def show_item(self, item_id: str, path: str = "") -> bool:
        """Jump straight to one queued item (the web UI's "Show now").

        Matches by media id first, then by original path (the id changes
        if the file was re-processed since the backend looked it up).
        Videos start playing immediately.  The slideshow then continues
        from that item; an active pause is lifted, like next/prev.

        Returns ``False`` when the item is not in the queue — e.g. a video
        filtered out by the playback guardrails.
        """
        if not self._queue:
            return False
        idx = next((i for i, it in enumerate(self._queue) if it.id == item_id), -1)
        if idx < 0 and path:
            idx = next(
                (i for i, it in enumerate(self._queue) if str(it.original_path) == path),
                -1,
            )
        if idx < 0:
            logger.info("show_item: %s is not in the queue", path or item_id)
            return False

        # _jump_to starts a video itself (via _load_texture_for_slot).
        self._jump_to(idx)
        logger.info("show_item: jumped to %s", self._queue[idx].original_path.name)
        return True

    def _jump_to(self, idx: int) -> None:
        """Hard-cut to ``self._queue[idx]`` (no transition — the user asked).

        Stops a playing video, lifts any pause, loads the target straight
        into the active slot and restarts the preload for its successor.
        """
        # If a video is playing, stop it first.
        if self._video_state != _VIDEO_IDLE:
            logger.info("jump: stopping video")
            self._video_stop()

        self._paused = False

        target = self._queue[idx]

        # Unload both slots — we're doing a hard jump.
        for slot in (0, 1):
            self._unload_texture(self._tex[slot])
            self._tex[slot] = None
            self._tex_item[slot] = None

        self._current_idx = idx
        self._item_start_time = time.monotonic()
        self._transition_stall_logged = False

        # Load the target directly into the active slot.
        if target.media_type == MediaType.VIDEO:
            self._load_texture_for_slot(self._active, target)
        else:
            self._tex[self._active] = self._load_texture_for_item(target)
            self._tex_item[self._active] = target

        # Preload the item that follows the new current position.
        with self._preload_lock:
            self._preload_array = None
            self._preload_cache_key = ""
        self._preload_into_inactive()
        self._write_current_media()

    def switch_album(self, album_id: str) -> None:
        logger.info("Album switch requested: %s (handled by backend)", album_id)

    def _vlc_running(self) -> bool:
        """True while a VLC subprocess is alive in any playback state.

        VLC keeps running through WAITING → PLAYING → SWAPPED (the last
        state covers the whole second half of the clip, after the
        last-frame swap), so pause/resume must act on every non-IDLE
        state — not just PLAYING.
        """
        return (
            self._video_state != _VIDEO_IDLE
            and self._video_proc is not None
            and self._video_proc.poll() is None
        )

    def pause(self) -> None:
        """Pause the slideshow.

        If a video is playing, the VLC process is paused via SIGSTOP
        so playback freezes in place.
        """
        self._paused = True
        if self._vlc_running() and not self._video_paused and self._video_proc is not None:
            try:
                if _SIGSTOP is not None:
                    os.kill(self._video_proc.pid, _SIGSTOP)
                self._video_paused = True
                logger.info("VLC paused via SIGSTOP (pid=%d)", self._video_proc.pid)
            except OSError:
                logger.warning("Failed to SIGSTOP VLC", exc_info=True)
        self._write_current_media()

    def resume(self) -> None:
        """Resume the slideshow.

        If a video was paused, the VLC process is resumed via SIGCONT
        and the slide timer is reset.
        """
        self._paused = False
        if self._video_paused and self._video_state != _VIDEO_IDLE and self._video_proc is not None:
            try:
                if _SIGCONT is not None:
                    os.kill(self._video_proc.pid, _SIGCONT)
                logger.info("VLC resumed via SIGCONT (pid=%d)", self._video_proc.pid)
            except OSError:
                logger.warning("Failed to SIGCONT VLC", exc_info=True)
            finally:
                # Either way the state machine must poll VLC again — a
                # process that ignored SIGCONT has exited and is reaped.
                self._video_paused = False
        self._item_start_time = time.monotonic()
        self._write_current_media()

    def render(self) -> None:
        if not self._queue or self._current_idx < 0:
            return

        self._upload_pending_preload()

        # --- A slide deleted out from under the slideshow ----------------------
        # Media leaves while it is still in the playlist: the Media page deletes it,
        # someone deletes it over Samba, a strict album sync prunes an album the frame no
        # longer mirrors.  The backend drops it on its next scan, but this loop only
        # learns by looking — and until it looks it holds a slide whose texture can never
        # load.  On a live frame that meant a black screen retried at render rate, each
        # retry writing its own traceback.  Step past it instead.
        if self._video_state == _VIDEO_IDLE and self._tex[self._active] is None:
            stuck = self._queue[self._current_idx]
            if self._slide_is_off_disk(stuck):
                self._skip_off_disk_slide(stuck)
                return

        # --- Non-blocking video tick -----------------------------------
        # Drive the video state machine each frame so the render loop
        # stays responsive to IPC control commands even during playback.
        if self._video_state != _VIDEO_IDLE:
            self._video_tick()
            # Still render the underlying frame (first/last frame of
            # video) at full opacity — VLC's window covers it.
            current_item = self._queue[self._current_idx]
            self._render_item(current_item, 1.0)
            return

        current_item = self._queue[self._current_idx]
        elapsed = time.monotonic() - self._item_start_time
        duration = self._get_item_duration(current_item)
        transition_style = self._config.slideshow.get("transition_style", "crossfade")
        transition_ms = self._config.slideshow.get("transition_duration_ms", 1500)
        # When transition style is "none", the slide cuts immediately
        # with no animation — treat the transition duration as zero.
        transition_s = 0.0 if transition_style == "none" else transition_ms / 1000.0

        if self._paused:
            self._render_item(current_item, 1.0)
            return

        # If the inactive slot finally got its texture after a stall,
        # give the crossfade transition time to run from this point.
        next_tex = self._tex[self._inactive]
        if elapsed >= duration and next_tex is not None and self._transition_stall_logged:
            # Reset the clock so the crossfade gets its full duration
            # instead of jump-cutting.
            self._item_start_time = time.monotonic() - duration
            elapsed = duration  # transition starts now
            self._transition_stall_logged = False
            logger.debug(
                "Transition unstalled — crossfading to %s",
                getattr(
                    self._queue[(self._current_idx + 1) % len(self._queue)]
                    if self._queue
                    else None,
                    "original_path",
                    "?",
                ),
            )

        if elapsed >= (duration + transition_s):
            # If the inactive slot has no texture and the preload thread
            # is still running (e.g. video first-frame extraction), don't
            # jump-cut — wait for the preload to finish.  Cap at 30s to
            # prevent infinite stall on genuinely broken files.
            if (
                next_tex is None
                and self._preload_thread is not None
                and self._preload_thread.is_alive()
            ):
                stall_elapsed = elapsed - (duration + transition_s)
                if stall_elapsed < 30.0:
                    if not self._transition_stall_logged:
                        self._transition_stall_logged = True
                        logger.warning(
                            "Transition stalled: waiting for preload "
                            "(%.1fs past deadline) — holding current slide.",
                            stall_elapsed,
                        )
                    self._render_item(current_item, 1.0)
                    return
                else:
                    logger.warning(
                        "Preload timed out after %.1fs — advancing anyway",
                        stall_elapsed,
                    )
            self._advance()
            if self._current_idx >= 0:
                new_item = self._queue[self._current_idx]
                if self._slide_is_off_disk(new_item):
                    # Do not draw it, not even once.  Advancing onto a slide whose file is
                    # gone and *then* noticing produced a single black frame at every slide
                    # boundary, which is exactly the flicker the skip exists to avoid.
                    self._skip_off_disk_slide(new_item)
                    return
                if new_item.media_type == MediaType.VIDEO:
                    # Transition just completed — the video's first
                    # frame is now in the active slot.  Launch VLC
                    # via the non-blocking state machine.
                    self._video_launch(new_item)
                else:
                    self._render_item(new_item, 1.0)
            return

        # During transition, crossfade between the two slots.
        next_tex = self._tex[self._inactive]
        if elapsed >= duration and next_tex is not None:
            progress = (elapsed - duration) / transition_s
            self._render_transition(current_item, progress, next_tex)
        elif elapsed >= duration and next_tex is None and self._current_idx >= 0:
            # Preload hasn't finished — log once per slide, not every frame.
            if not self._transition_stall_logged:
                self._transition_stall_logged = True
                next_idx = (self._current_idx + 1) % len(self._queue)
                next_item = self._queue[next_idx]
                logger.warning(
                    "Transition stalled: inactive slot %d has no texture "
                    "(next item=%s, elapsed=%.1fs, slide_duration=%.1fs). "
                    "Preload likely still in progress — holding current slide.",
                    self._inactive,
                    getattr(next_item, "original_path", next_item),
                    elapsed,
                    duration,
                )
            self._render_item(current_item, 1.0)
        else:
            self._render_item(current_item, 1.0)

    # -- Slides whose file is gone ---------------------------------------------

    def _slide_is_off_disk(self, item: MediaItem) -> bool:
        """True when neither the file the renderer loads nor its original survives.

        Both are checked because a queued item can play from either: an optimised item
        plays its cached copy, an item that needed no optimisation plays the original.
        The renderer discovers a deletion by looking — the playlist is the backend's, and
        the backend only rewrites it after its own scan notices the file is missing.
        """
        for path in (item.cached_path, item.original_path):
            if path and Path(str(path)).is_file():
                return False
        return True

    def _note_off_disk_slide(self, item: MediaItem) -> None:
        """Report a slide that is no longer on disk — once per file, not once per frame."""
        shown = str(item.cached_path or item.original_path)
        if shown in self._off_disk_slides:
            return
        self._off_disk_slides.add(shown)
        logger.info(
            "Slide is no longer on disk — skipping it: %s (idx=%d of %d)",
            shown,
            self._current_idx,
            len(self._queue),
        )

    def _skip_off_disk_slide(self, item: MediaItem) -> None:
        """Advance past a slide that is no longer on disk.

        Skipping is the difference between a frame that carries on playing and one that
        sits black on a deleted photo until the next playlist reload — and one line per
        file instead of a traceback every frame.
        """
        self._note_off_disk_slide(item)
        if len(self._queue) <= 1:
            # Nothing else to show.  Holding is better than advancing onto the same
            # missing slide at render rate; the backend's next scan rebuilds the playlist.
            return
        self.next_item()
