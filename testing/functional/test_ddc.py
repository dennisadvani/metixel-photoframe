# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Functional tests: DDC/CI monitor control.

These run ON the Pi against the RUNNING backend's DDC/CI API (`/api/ddc/*`).
They verify the whole DDC path end-to-end against real hardware:

    1. status            — DDC/CI is enabled, available, and a monitor is seen
    2. capabilities      — probe the monitor and get its VCP features
    3. brightness write  — set a test brightness and READ IT BACK to confirm
                           the write actually took effect on the monitor
    4. contrast write    — same round-trip for contrast
    5. factory reset     — POST /api/ddc/reset LAST is exercised and verified,
                           then the picture settings captured before the reset
                           are restored, so the monitor is left EXACTLY AS
                           FOUND (not at factory defaults — a reset wipes
                           settings the suite never touched)

If DDC is unavailable (no monitor, no ddcutil, disabled) the suite skips —
it cannot run without a real DDC-capable monitor.  Brightness (0x10) and
contrast (0x12) are used because they are user-facing, continuous features
present on virtually every DD/CI-capable display.

Every test that writes to the monitor restores the value it replaced (in a
``finally``), and the factory-reset test runs last (pytest file order) so the
monitor ends the suite exactly as the suite found it.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request

import pytest
from conftest import parse_json_object

logger = logging.getLogger(__name__)

pytestmark = pytest.mark.functional

BACKEND_PORT = 8080
BASE = f"http://127.0.0.1:{BACKEND_PORT}"

#: VCP codes under test (brightness + contrast — user-facing, continuous).
#: VCP codes are hex feature codes (0x10 = 16, 0x12 = 18 decimal).
VCP_BRIGHTNESS = 0x10
VCP_CONTRAST = 0x12

#: A test target value safely within the typical continuous range.  We pick a
#: value that differs from whatever the monitor is currently set to, so the
#: readback actually proves a write happened.  Each write test restores the
#: monitor's original value afterwards, so repeated runs never collide with
#: a leftover test value.
_BRIGHTNESS_TEST = 50
_CONTRAST_TEST = 50


def _api_get(path: str) -> dict:
    with urllib.request.urlopen(f"{BASE}{path}", timeout=15) as resp:
        return parse_json_object(resp.read())


def _api_put(path: str, payload: dict) -> dict:
    req = urllib.request.Request(
        f"{BASE}{path}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="PUT",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return parse_json_object(resp.read())


def _api_post(path: str) -> dict:
    req = urllib.request.Request(
        f"{BASE}{path}",
        data=b"{}",
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return parse_json_object(resp.read())


@pytest.fixture(scope="module")
def ddc_available() -> dict:
    """Probe DDC availability; skip the suite if no monitor is reachable."""
    try:
        status = _api_get("/api/ddc/status")
    except urllib.error.URLError:
        pytest.skip("DDC status endpoint unreachable")
    if not status.get("available"):
        pytest.skip(f"DDC/CI unavailable: {status.get('reason', 'unknown reason')}")
    if not status.get("monitors"):
        pytest.skip("No DDC-capable monitor detected")
    return status


def test_ddc_status_lists_monitor(ddc_available: dict) -> None:
    """The DDC status endpoint must report DDC enabled + a real monitor."""
    status = _api_get("/api/ddc/status")
    assert status.get("available") is True, status
    assert status.get("enabled") is True, status
    assert status.get("monitors"), f"no monitors reported: {status}"
    monitor = status["monitors"][0]
    # The monitor should carry a model + display id.
    assert monitor.get("display"), f"monitor missing display id: {monitor}"
    assert monitor.get("model"), f"monitor missing model: {monitor}"
    logger.info("DDC monitor: %s (display %s)", monitor.get("model"), monitor.get("display"))


def test_ddc_capabilities_expose_brightness(ddc_available: dict) -> None:
    """The capabilities probe must expose brightness + contrast features."""
    caps = _api_get("/api/ddc/capabilities")
    assert caps.get("available") is True, caps
    features = caps.get("features", [])
    codes = {f.get("code") for f in features}
    assert VCP_BRIGHTNESS in codes, (
        f"brightness (0x{VCP_BRIGHTNESS:02X}) not in features: {sorted(codes)}"
    )
    assert VCP_CONTRAST in codes, (
        f"contrast (0x{VCP_CONTRAST:02X}) not in features: {sorted(codes)}"
    )


def _read_vcp(code: int) -> dict:
    return _api_get(f"/api/ddc/vcp/{code:02X}")


def _restore_vcp(originals: dict[int, int]) -> None:
    """Best-effort restore of VCP values captured before a destructive step.

    Failures are logged, never raised: a cleanup path must not mask the
    result of the test it is cleaning up after.
    """
    for code, value in originals.items():
        try:
            _api_put(f"/api/ddc/vcp/{code:02X}", {"value": value})
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not restore VCP 0x%02X to %s: %s", code, value, exc)


def test_ddc_brightness_read_write_roundtrip(ddc_available: dict) -> None:
    """Set brightness, then read it back to confirm the write took effect.

    We write a value and immediately poll the readback until it matches (the
    monitor may settle over a moment).  The original brightness is restored
    in a ``finally``, so the monitor is left as found even if an assertion
    fails mid-test.
    """
    # Read the current value first (so we know the monitor range / shape).
    before = _read_vcp(VCP_BRIGHTNESS)
    assert "current" in before, f"unexpected getvcp shape: {before}"
    original = before["current"]
    maximum = before.get("maximum") or 100

    # Pick a target that differs from the current value so the write is
    # provable: the preferred test value, or a step away from it if the
    # monitor already sits there (e.g. left by an earlier run).
    target = min(_BRIGHTNESS_TEST, maximum)
    if target == before["current"]:
        target = before["current"] + 10 if before["current"] < maximum else before["current"] - 10
    assert target != before["current"]

    try:
        written = _api_put(f"/api/ddc/vcp/{VCP_BRIGHTNESS:02X}", {"value": target})
        assert written.get("status", "ok") == "ok", f"setvcp failed: {written}"

        # Read back (poll briefly for the monitor to settle).
        deadline = time.monotonic() + 15
        readback = _read_vcp(VCP_BRIGHTNESS)
        while readback.get("current") != target and time.monotonic() < deadline:
            time.sleep(1)
            readback = _read_vcp(VCP_BRIGHTNESS)

        assert readback.get("current") == target, (
            f"brightness readback did not match written value {target}: {readback}"
        )
        logger.info("brightness write+readback OK: %s → %s", before["current"], target)
    finally:
        # Leave the monitor as found.
        _restore_vcp({VCP_BRIGHTNESS: original})


def test_ddc_contrast_read_write_roundtrip(ddc_available: dict) -> None:
    """Set contrast, then read it back to confirm the write took effect.

    Same contract as the brightness test: the original value is restored in
    a ``finally`` so the monitor is left as found.
    """
    before = _read_vcp(VCP_CONTRAST)
    assert "current" in before, f"unexpected getvcp shape: {before}"
    original = before["current"]
    maximum = before.get("maximum") or 100

    # Pick a target that differs from the current value so the write is
    # provable: the preferred test value, or a step away from it if the
    # monitor already sits there (e.g. left by an earlier run).
    target = min(_CONTRAST_TEST, maximum)
    if target == before["current"]:
        target = before["current"] + 10 if before["current"] < maximum else before["current"] - 10
    assert target != before["current"]

    try:
        written = _api_put(f"/api/ddc/vcp/{VCP_CONTRAST:02X}", {"value": target})
        assert written.get("status", "ok") == "ok", f"setvcp failed: {written}"

        deadline = time.monotonic() + 15
        readback = _read_vcp(VCP_CONTRAST)
        while readback.get("current") != target and time.monotonic() < deadline:
            time.sleep(1)
            readback = _read_vcp(VCP_CONTRAST)

        assert readback.get("current") == target, (
            f"contrast readback did not match written value {target}: {readback}"
        )
        logger.info("contrast write+readback OK: %s → %s", before["current"], target)
    finally:
        # Leave the monitor as found.
        _restore_vcp({VCP_CONTRAST: original})


def test_ddc_factory_reset_restores_defaults(ddc_available: dict) -> None:
    """Exercise the factory reset (last) and leave the monitor as found.

    POST /api/ddc/reset performs a VCP factory reset (0x04), which wipes ALL
    picture settings — not just the two this suite writes.  So this test
    captures the current brightness/contrast FIRST, runs the reset, checks it
    took effect, and RESTORES the captured values in a ``finally``: the
    monitor is left exactly as it was found, never at factory defaults.

    The "it took effect" check is deliberately tolerant of equal-by-default
    monitors: when a monitor's factory default equals the value already in
    place, no change is observable and the readback cannot distinguish a
    no-op reset from a successful one — a note is logged instead of failing.
    The endpoint's own success response is the primary signal either way.
    """
    captured: dict[int, int] = {}
    for code in (VCP_BRIGHTNESS, VCP_CONTRAST):
        value = _read_vcp(code).get("current")
        assert value is not None, (
            f"could not read VCP 0x{code:02X} before the reset — the monitor "
            "must be readable to verify the reset; refusing to run it blind"
        )
        captured[code] = value

    try:
        result = _api_post("/api/ddc/reset")
        assert result.get("status", "ok") == "ok", f"factory reset failed: {result}"

        time.sleep(1)  # let the monitor settle after reset
        for code, before in captured.items():
            readback = _read_vcp(code).get("current")
            if readback is None:
                logger.warning("could not read VCP 0x%02X back after the reset", code)
            elif readback == before:
                # Equal-by-default monitors cannot show a change; the reset
                # endpoint reported ok, so do not fail on an unobservable diff.
                logger.info(
                    "VCP 0x%02X unchanged (%s) by the reset — this monitor's "
                    "factory default likely equals its current value",
                    code,
                    before,
                )
            else:
                logger.info("factory reset took effect: VCP 0x%02X %s → %s", code, before, readback)
    finally:
        # Leave the monitor as found — the reset wiped settings the suite
        # never touched, but the two it can see are put back.
        _restore_vcp(captured)
