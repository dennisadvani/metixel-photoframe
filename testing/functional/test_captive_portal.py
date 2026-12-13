# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Functional tests: captive portal PIN validation.

These run ON the Pi against the RUNNING backend.  They verify the PIN
validation endpoint used by the captive portal: a 4-digit PIN is required,
wrong PINs are rejected with a countdown, and after 3 wrong attempts the
PIN is locked for a cooldown period.

The tests are conditional: they only run when the AP/captive portal is
active (a PIN is set).  When no PIN is active they skip, because there is
nothing to validate.
"""

from __future__ import annotations

import contextlib
import json
import logging
import time
import urllib.error
import urllib.request
from collections.abc import Iterator

import pytest
from conftest import parse_json_object

logger = logging.getLogger(__name__)

pytestmark = pytest.mark.functional

BACKEND_PORT = 8080
BASE = f"http://127.0.0.1:{BACKEND_PORT}"


def _api_get(path: str) -> dict:
    with urllib.request.urlopen(f"{BASE}{path}", timeout=10) as resp:
        return parse_json_object(resp.read())


def _api_post(path: str, payload: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"{BASE}{path}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        try:
            return e.code, json.loads(body)
        except ValueError:
            return e.code, {"message": body}


def _ap_active() -> bool:
    """Check whether the AP/captive portal is currently active."""
    try:
        data = _api_get("/api/network/ap-status")
        return bool(data.get("active"))
    except Exception:
        return False


def _pin_active() -> bool:
    """Whether the portal can actually be USED: a PIN is live.

    ``active`` only says a hotspot is broadcasting.  hostapd can be up without
    the controller having generated a PIN — a restart that tore down a stale AP,
    or another module raising the hotspot through ``start_ap_mode()`` directly —
    and such a portal rejects every code.  Validating PINs against it produces
    "No PIN active", which looks exactly like a test bug.

    Newer backends answer this directly with ``pin_active``.  Older ones do not,
    so fall back to probing validation: a PIN-less portal says "No PIN active",
    a PIN-holding one says the attempt failed (or that it is locked).
    """
    try:
        data = _api_get("/api/network/ap-status")
    except Exception:
        return False
    if "pin_active" in data:
        return bool(data["pin_active"])
    try:
        _status, body = _api_post("/api/network/validate-pin", {"pin": "1111"})
    except Exception:
        return False
    return "no pin active" not in str(body.get("message", "")).lower()


def _wait_for_pin(timeout: int = 90) -> bool:
    """Poll until the controller holds a PIN, re-asking it to get there."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _pin_active():
            return True
        with contextlib.suppress(Exception):
            _api_post("/api/network/ap-start", {})
        time.sleep(3)
    return False


@pytest.fixture(scope="module")
def ap_active() -> Iterator[bool]:
    """Ensure the captive portal is UP (with a PIN) for this module.

    These tests used to read the AP state passively and skip when it was down —
    which it always was, for three independent reasons:

      1. ``test_ap.py::test_ap_stop_cleans_up`` runs earlier in the same pytest
         invocation and stops the AP, so by the time these ran there was no
         portal to validate.  Relying on another module's ordering was the bug.
      2. ``/api/network/ap-status`` used a bare ``is_connected()``, which counts
         the Ethernet uplink, so it reported ``active: false`` even with the AP
         genuinely up under ``METIXEL_NETWORK_TEST_MODE`` (fixed in the route).
      3. ``POST /api/network/ap-start`` used to call the module-level
         ``start_ap_mode()`` directly, which raised hostapd but bypassed
         ``NetworkController._transition_to(AP_ACTIVE)`` — and the PIN is only
         generated *there*.  A portal with no PIN has nothing to validate, so
         driving the AP through that route could never satisfy these tests.
         The route now delegates to ``controller.force_ap_active()`` (the bare
         start remains only as a fallback when no controller exists), so the
         AP is raised through the controller's own state machine — the only
         path that both raises the AP *and* generates the PIN, which is what
         this fixture relies on.  Under test mode the Ethernet uplink is
         ignored, so the controller will actually sit in ``AP_ACTIVE`` rather
         than immediately falling back to ``CLIENT_CONNECTED``.

      4. ``test_ap.py`` used to raise hostapd through ``start_ap_mode()`` directly,
         so when this module started the hotspot could be up while the controller was
         nowhere near ``AP_ACTIVE`` and held **no** PIN.  ``ap-status`` then
         reports ``active: true`` (it is broadcasting) and the old fixture
         happily ran the PIN tests against a portal that rejects everything —
         failing with "No PIN active — network may have reconnected".  The
         fixture now requires ``pin_active``, and drops a PIN-less hotspot before
         asking the controller to raise its own.  ``test_ap.py`` now raises the AP
         through the same endpoint, so the daemon is the only controller in the run.

     Skips only when the controller cannot reach ``AP_ACTIVE`` with a PIN at all
     (e.g. no wlan0, or the backend is not in network test mode so its monitor
     reverts the AP the moment it sees the Ethernet uplink) — a genuine "cannot
     test on this device" condition.
    """
    started_by_us = False
    if not _pin_active():
        if _ap_active():
            # Broadcasting, but nobody owns it: take it down so the controller
            # can raise (and PIN) its own.
            with contextlib.suppress(Exception):
                _api_post("/api/network/ap-stop", {})
        with contextlib.suppress(Exception):
            _api_post("/api/network/ap-start", {})
        started_by_us = _wait_for_pin()

    usable = _pin_active()

    if not usable:
        pytest.skip(
            "captive portal has no live PIN on this device — the controller could "
            "not hold AP_ACTIVE (is the backend running with METIXEL_NETWORK_TEST_MODE=1?)"
        )

    yield usable

    if started_by_us:
        # Best-effort: leave the device as we found it.
        with contextlib.suppress(Exception):
            _api_post("/api/network/ap-stop", {})


@pytest.fixture
def clear_pin_lockout() -> Iterator[None]:
    """Clear the PIN lockout after the test, so a failed run leaves no portal locked.

    The lockout lives only in the controller's memory (``_pin_locked_until``)
    and is cleared when the controller (re-)enters ``AP_ACTIVE`` — which also
    generates a fresh PIN.  So: stop the AP, start it again through the
    controller, and poll until a wrong-PIN response no longer reports the
    lockout.  The stop/start cycle is needed because the controller only
    leaves ``AP_ACTIVE`` once its monitor thread notices hostapd is down
    (~5s tick); re-entering ``AP_ACTIVE`` without that transition would not
    clear anything.  Runs as a fixture finalizer so it also fires when the
    test itself FAILS midway — a partial run must not leave the portal
    locked for the full cooldown.  Best-effort: failures are logged, never
    raised, so cleanup cannot mask the test's own result.
    """
    yield

    deadline = time.monotonic() + 60
    with contextlib.suppress(Exception):
        _api_post("/api/network/ap-stop", {})
    while time.monotonic() < deadline:
        with contextlib.suppress(Exception):
            _api_post("/api/network/ap-start", {})
        try:
            status, body = _api_post("/api/network/validate-pin", {"pin": "0000"})
        except Exception:
            time.sleep(5)
            continue
        message = str(body.get("message", "")).lower()
        if status != 403 or "too many attempts" not in message:
            # Not locked any more (or the probe PIN happened to be correct,
            # or the controller holds no PIN at all) — lockout is cleared.
            return
        time.sleep(5)
    logger.warning(
        "PIN lockout cleanup: still locked after 60s of ap-stop/ap-start "
        "cycles — the portal may reject the real PIN until the cooldown "
        "expires or the backend restarts"
    )


def test_pin_requires_4_digits(ap_active: bool) -> None:
    """A non-4-digit PIN must be rejected with a 400.

    ``ap_active`` is requested for its side effect: the fixture raises the AP
    (generating a PIN) before this runs.  It is not an unused argument.
    """
    del ap_active  # fixture is the precondition; the value itself is unused
    status, body = _api_post("/api/network/validate-pin", {"pin": "12"})
    assert status == 400, f"expected 400 for short PIN, got {status}: {body}"
    assert body.get("valid") is False


def test_wrong_pin_rejected(ap_active: bool) -> None:
    """A wrong PIN must be rejected with a 403 and a message."""
    del ap_active  # requested for the fixture's AP-start side effect
    status, body = _api_post("/api/network/validate-pin", {"pin": "0000"})
    assert status == 403, f"expected 403 for wrong PIN, got {status}: {body}"
    assert body.get("valid") is False
    assert "attempt" in body.get("message", "").lower() or "lock" in body.get("message", "").lower()


def test_pin_locks_after_three_attempts(ap_active: bool) -> None:
    """After 3 wrong attempts the PIN must be locked for a cooldown."""
    del ap_active  # requested for the fixture's AP-start side effect
    # Three wrong attempts.
    for _ in range(3):
        status, body = _api_post("/api/network/validate-pin", {"pin": "0000"})
        assert status == 403, f"expected 403, got {status}: {body}"

    # The 4th attempt must report a lockout.  The message on this path comes
    # from the pre-check that runs *before* the attempt counter, so it reads
    # "Too many attempts. Try again in Ns." (the in-band failure that arms the
    # lock says "Locked.").  Assert the meaning — a lockout with a countdown —
    # rather than a specific word, so the test tracks behaviour not phrasing.
    status, body = _api_post("/api/network/validate-pin", {"pin": "0000"})
    assert status == 403, f"expected 403 on locked PIN, got {status}: {body}"
    message = body.get("message", "").lower()
    assert "too many attempts" in message or "locked" in message, (
        f"expected a lockout message, got: {body}"
    )
    assert "try again in" in message, f"expected a cooldown countdown, got: {body}"
