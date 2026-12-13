# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Subprocess helpers — unified ``subprocess.run`` and delayed-sudo.

Centralises the ``subprocess.run(capture_output, text, timeout)`` and the
``sudo`` + delayed-restart patterns that were previously hand-rolled (with
divergent timeout handling and error shapes) across ``network_manager``,
``dispmanx_backend``, ``state``, ``update_manager``, ``time.py``,
``system.py`` and ``media.py``.
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from collections.abc import Sequence
from typing import Any

logger = logging.getLogger(__name__)


def run_cmd(
    cmd: Sequence[str],
    *,
    timeout: float | None = None,
    check: bool = False,
    env: dict[str, str] | None = None,
    input: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a command, returning a text ``CompletedProcess``.

    Captures stdout/stderr as text (never blocks on pipes).  When
    ``check`` is True a non-zero exit raises ``subprocess.CalledProcessError``
    (with ``output``/``stderr`` populated for diagnostics); otherwise a
    non-zero exit is returned normally and callers inspect ``returncode``.
    ``input`` is written to the child's stdin (e.g. for ``chpasswd`` /
    ``smbpasswd -s`` which read the new password from stdin).
    """
    return subprocess.run(
        list(cmd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
        env=env,
        input=input,
    )


def run_sudo(
    cmd: Sequence[str],
    *,
    timeout: float | None = None,
    check: bool = False,
    input: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``sudo -n <cmd>`` with the same contract as :func:`run_cmd`.

    Requires a NOPASSWD sudoers entry (the default for the Pi ``pi`` user).
    ``input`` is forwarded to :func:`run_cmd`.
    """
    return run_cmd(["sudo", "-n", *cmd], timeout=timeout, check=check, input=input)


# ---------------------------------------------------------------------------
# Pending service restarts — the "has it settled yet?" signal
# ---------------------------------------------------------------------------

#: The unit whose restart means "this backend is about to go away".
BACKEND_UNIT = "metixel-backend"

#: How long a scheduled restart stays reportable past its due time.  The restart
#: either happens (and this process dies along with the marker) or it failed;
#: beyond this window the marker is stale and must not be reported.
RESTART_MARKER_TTL_SECONDS = 90.0

_pending_lock = threading.Lock()
_pending_restart: dict[str, Any] | None = None


def _targets_backend(cmd: Sequence[str]) -> bool:
    """Whether *cmd* restarts a Metixel service this process belongs to."""
    return any(BACKEND_UNIT in str(part) for part in cmd)


def _mark_pending_restart(cmd: Sequence[str], thread_name: str, delay: float) -> None:
    global _pending_restart
    units = [str(part) for part in cmd if str(part).startswith("metixel-")]
    with _pending_lock:
        _pending_restart = {
            "units": units or [BACKEND_UNIT],
            "reason": thread_name,
            "due_in_seconds": delay,
            "due_at": time.monotonic() + delay,
        }


def pending_service_restart() -> dict[str, Any] | None:
    """Describe a Metixel service restart this process has scheduled, else None.

    Saving certain settings restarts the backend a couple of seconds AFTER the
    HTTP response has already returned (see :func:`schedule_sudo`), which leaves
    every API client — the web UI, the functional suite, the OTA health gate —
    racing a service that is about to disappear.  Publishing the schedule turns
    "wait until it has settled" from a guessed sleep into a check.

    Only the scheduling process can answer, which is the right scope: the
    restart kills that process, so the replacement backend reports ``None`` —
    exactly the settled answer a caller is waiting for.  A restart that failed
    stops being reported after :data:`RESTART_MARKER_TTL_SECONDS`, so a stuck
    marker can never make a healthy device look pending forever.
    """
    global _pending_restart
    with _pending_lock:
        if _pending_restart is None:
            return None
        if time.monotonic() > _pending_restart["due_at"] + RESTART_MARKER_TTL_SECONDS:
            # The restart either happened (this process is gone) or it failed.
            _pending_restart = None
            return None
        snapshot = dict(_pending_restart)
    snapshot["due_in_seconds"] = max(0.0, round(snapshot["due_at"] - time.monotonic(), 2))
    snapshot.pop("due_at", None)
    return snapshot


def mark_service_restart_scheduled(cmd: Sequence[str], *, reason: str, delay: float = 0.0) -> None:
    """Publish a Metixel service restart scheduled by some other mechanism.

    Most self-restarts go through :func:`schedule_sudo`.  A detached subprocess
    (used where the restart must survive the backend's own shutdown) bypasses it,
    so it must report itself here — otherwise clients read a healthy
    :data:`pending_service_restart` from a backend that is about to vanish.
    """
    if not _targets_backend(cmd):
        return
    _mark_pending_restart(cmd, reason, delay)


def schedule_sudo(
    cmd: Sequence[str],
    *,
    ok_message: str,
    fail_message: str,
    thread_name: str,
    delay: float = 2.0,
    timeout: float = 15.0,
) -> None:
    """Run ``sudo -n <cmd>`` in a background thread after a short delay.

    The delay lets an HTTP response flush before the service restarts or
    the system reboots/shuts down.  Failures are logged (never raised) so
    the endpoint returns immediately and errors surface in the journal.

    Args:
        cmd: The command and its arguments (without ``sudo``).
        ok_message: Logged on success.
        fail_message: Logged (with detail) on failure.
        thread_name: Name for the background thread.
        delay: Seconds to sleep before running the command.
        timeout: Subprocess timeout in seconds.
    """

    if _targets_backend(cmd):
        # Recorded before the thread starts, so a client that re-reads
        # /api/health immediately can already see that this process is about to
        # be restarted (see :func:`pending_service_restart`).
        _mark_pending_restart(cmd, thread_name, delay)

    def _run() -> None:
        time.sleep(delay)
        try:
            result = run_sudo(cmd, timeout=timeout)
            if result.returncode != 0:
                # Restarting our own unit stops this process, and the sudo child
                # dies inside the same cgroup: a negative return code (killed by
                # a signal, normally SIGTERM = -15) means the restart is already
                # underway.  Logging it as an error puts a false ERROR in the
                # journal on every pipeline-affecting settings save.
                if result.returncode < 0 and _targets_backend(cmd):
                    logger.info("%s (this process is inside the unit being restarted)", ok_message)
                    return
                tail = (result.stderr or result.stdout or "").strip()[-300:]
                logger.error(
                    "%s failed (rc=%d): %s",
                    fail_message,
                    result.returncode,
                    tail,
                )
            else:
                logger.info("%s", ok_message)
        except subprocess.TimeoutExpired:
            logger.error("%s timed out after %.0fs", fail_message, timeout)
        except FileNotFoundError:
            logger.error("%s: command not found", fail_message)
        except Exception as exc:  # noqa: BLE001
            logger.error("%s failed: %s", fail_message, exc)

    thread = threading.Thread(target=_run, daemon=True, name=thread_name)
    thread.start()
