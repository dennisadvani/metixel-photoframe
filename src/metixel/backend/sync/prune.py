# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Prune cooperation with the media pipeline — shared by the strict album syncs.

A strict sync makes the frame's copy match the remote album, which means *deleting*
media.  That is not a private act: the optimisation queue may be reading the very file
the sync is about to unlink, because the sync's own downloads are what the queue is busy
with, minutes later in the same cycle.

What the race costs depends on the storage underneath, which is why it looked for so long
like a filesystem bug rather than an ordering bug:

* On a local filesystem the unlink succeeds and the reader keeps a handle on a file that
  no longer exists.  The queue then has to report a vanished file (``[OPTQ] IMG gone``) and
  the frontend has to skip a slide that is no longer on disk.
* On a network-mounted data tree, the client renames the open file to ``.nfs<inode>``
  *inside its own directory* and only releases it when the last handle closes.  A folder
  the sync has just emptied then refuses to be removed — ``[Errno 39] Directory not
  empty`` — and the leftover is not a file either syncer recognises, so it reads as
  somebody else's data.  Measured on the frame's own storage::

      folder holds while the file is still open: ['.nfs0000000000028b5b000000d2']
      rmdir while open FAILED: [Errno 39] Directory not empty
      after the handle closes: []      → rmdir OK

Both are the same mistake, and asking first is far cheaper than cleaning up afterwards.

The rule this module enforces: **a prune never removes a file a worker is inside.**  Those
files are left for the next cycle, which runs seconds later and finds them idle.
"""

from __future__ import annotations

import logging
from pathlib import Path

from metixel.shared.ports import MediaPipeline

logger = logging.getLogger(__name__)


def defer_busy_media(
    pipeline: MediaPipeline | None,
    candidates: list[Path],
    *,
    label: str,
) -> tuple[set[Path], int]:
    """Split prune candidates into what the pipeline is reading, and what is safe to delete.

    Returns ``(busy, deferred)``: the paths to leave in place this cycle, and how many
    there were.  Everything else is handed to the queue to forget, so a pruned file does
    not sit in the optimiser until the next folder-watcher scan discovers it is gone.

    *label* names the prune in the log — "Google Photos album prune", "Immich strict sync"
    — because a deferred file is a decision worth finding later, not a detail.

    A missing *pipeline*, or one that cannot answer, is not an error: the sync deletes what
    it was going to delete, exactly as it did before this cooperation existed.  Being unable
    to ask must not stop a prune.
    """
    if pipeline is None or not candidates:
        return set(), 0
    try:
        active = pipeline.active_paths()
    except Exception:  # noqa: BLE001 — a pipeline that cannot answer must not abort a prune
        logger.debug("Could not query the optimisation pipeline", exc_info=True)
        return set(), 0

    busy = {candidate for candidate in candidates if candidate in active}
    if busy:
        logger.info(
            "Deferring %d file(s) in the %s — the frame is still processing them: %s",
            len(busy),
            label,
            ", ".join(sorted(path.name for path in busy)),
        )

    rest = [candidate for candidate in candidates if candidate not in busy]
    if rest:
        try:
            pipeline.forget_paths(rest)
        except Exception:  # noqa: BLE001 — the next folder-watcher scan is the backstop
            logger.debug("Could not clear pruned media from the optimisation queue", exc_info=True)

    return busy, len(busy)
