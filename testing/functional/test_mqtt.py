# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Functional tests: MQTT / Home Assistant integration.

These run ON the Pi against the RUNNING backend.  They verify the MQTT
configuration round-trips through the API and that the broker-status endpoint
(*/system/mqtt-status*) reports a sane state for the configured broker.

The tests require MQTT credentials in ``functional/.env``:

    METIXEL_TEST_MQTT_BROKER=192.168.1.11
    METIXEL_TEST_MQTT_PORT=1883
    METIXEL_TEST_MQTT_USERNAME=
    METIXEL_TEST_MQTT_PASSWORD=

Only the broker + port are required; username/password are optional (many
local brokers run open).  If the broker is left empty the whole suite skips.

The ``/system/mqtt-status`` endpoint reflects the RUNNING backend's state.
Because the MQTT client connects only on backend start (it is started at boot
when ``config.mqtt.enabled`` is true), these tests deliberately do NOT force a
service restart.  The config-save test restores the original MQTT settings on
teardown so the frame is left unchanged.  Connectivity is verified by the test
connecting DIRECTLY to the broker itself with ``paho-mqtt`` (no service restart
or service state involved).
"""

from __future__ import annotations

import contextlib
import json
import logging
import time
import urllib.request
from collections.abc import Iterator
from typing import Any

import pytest
from conftest import _load_env, parse_json_object

# paho-mqtt is installed on the Pi (it is the real MQTT backend adapter).  We
# import it lazily only in the connectivity test so the suite can still
# collect/run on machines without it (e.g. a dev laptop pre-push).
mqtt_client: Any
_PAHO_AVAILABLE: bool
try:
    import paho.mqtt.client as mqtt_client

    _PAHO_AVAILABLE = True
except ImportError:
    mqtt_client = None
    _PAHO_AVAILABLE = False

logger = logging.getLogger(__name__)

pytestmark = pytest.mark.functional

BACKEND_PORT = 8080
BASE = f"http://127.0.0.1:{BACKEND_PORT}"

#: How long to allow the direct broker connect to settle (seconds).
_CONNECT_WAIT = 30

#: TCP-connect attempts before giving up.  A single transient timeout against
#: the broker once failed an otherwise-green functional run (the broker host
#: stopped answering SYNs for a few minutes while everything else on the LAN
#: was fine), so a small retry budget absorbs those hiccups — a genuinely dead
#: broker still fails the test after the last attempt.
_CONNECT_ATTEMPTS = 3


def _broker_connects(
    broker: str, port: int, username: str, password: str, timeout: int = _CONNECT_WAIT
) -> str:
    """Attempt a direct TCP + MQTT connect to the broker as a client.

    Returns the CONNACK result: ``'connected'`` on success, ``'auth_error'``
    when the broker rejects credentials (CONNACK 4/5), or ``'not_responding'``
    when no CONNACK arrives within *timeout*.

    A TCP-level failure (timeout/refused/unreachable) is retried up to
    ``_CONNECT_ATTEMPTS`` times before the last error is raised — the broker
    host has been observed to stop answering SYNs transiently, and one
    hiccup should not fail an otherwise-green run.  A genuinely dead broker
    still fails the test.

    This exercises the broker + credentials exactly like the real backend
    would, but from the test process — no service restart required.
    """
    if not _PAHO_AVAILABLE:
        pytest.skip("paho-mqtt not installed")

    result = ["error"]

    def _on_connect(client, userdata, flags, rc, properties=None):  # noqa: ANN001
        # paho v2 passes rc via an enum; legacy passes an int (0 = success).
        code = int(rc.value if hasattr(rc, "value") else rc)
        if code == 0:
            result[0] = "connected"
        elif code in (4, 5):
            result[0] = "auth_error"
        else:
            result[0] = f"rejected(rc={code})"

    # paho v2 requires an explicit CallbackAPIVersion; old paho ignores it.
    kwargs: dict = {}
    if hasattr(mqtt_client, "CallbackAPIVersion"):
        kwargs["callback_api_version"] = mqtt_client.CallbackAPIVersion.VERSION2

    last_error: BaseException | None = None
    for attempt in range(1, _CONNECT_ATTEMPTS + 1):
        result[0] = "error"
        client = mqtt_client.Client(**kwargs, client_id="metixel-functional-test")
        client.on_connect = _on_connect  # type: ignore[attr-defined]
        if username:
            client.username_pw_set(username, password or "")  # type: ignore[attr-defined]

        try:
            client.connect(broker, port, keepalive=15)  # type: ignore[attr-defined]
        except OSError as exc:
            # TCP-level failure (timeout/refused/unreachable): the broker or
            # the LAN path glitched.  Retry within the attempt budget before
            # giving up.
            last_error = exc
            logger.warning(
                "Broker TCP connect attempt %d/%d to %s:%s failed: %s",
                attempt,
                _CONNECT_ATTEMPTS,
                broker,
                port,
                exc,
            )
            time.sleep(2)
            continue

        client.loop_start()  # type: ignore[attr-defined]

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and result[0] == "error":
            time.sleep(0.2)

        client.loop_stop()  # type: ignore[attr-defined]
        with contextlib.suppress(Exception):
            client.disconnect()  # type: ignore[attr-defined]
        return result[0]

    # Every attempt failed at the TCP level — surface the last error so the
    # test fails exactly like a single-shot connect would have.
    assert last_error is not None  # noqa: S101  (loop always sets it before falling through)
    raise last_error


def _api_get(path: str) -> dict:
    with urllib.request.urlopen(f"{BASE}{path}", timeout=10) as resp:
        return parse_json_object(resp.read())


def _api_put(path: str, payload: dict) -> dict:
    req = urllib.request.Request(
        f"{BASE}{path}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="PUT",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return parse_json_object(resp.read())


def _mqtt_env() -> dict[str, str]:
    """The MQTT test credentials from ``functional/.env``.

    Resolved through conftest's candidate list (run dir →
    ``$METIXEL_FUNCTIONAL_ENV``/``$METIXEL_FUNCTIONAL_SSH_ENV`` → this
    file's own directory) rather than reading ``__file__``-relative
    ``.env`` directly: the harness copies the tests to a temp dir and
    pushes ``.env`` next to them, so a ``__file__`` anchor looks in the
    release tree and never finds the credentials — the exact anchoring
    bug conftest's docstring says "silently disabled every
    credential-gated test".
    """
    env = _load_env()
    return {
        "broker": env.get("METIXEL_TEST_MQTT_BROKER", "").strip(),
        "port": env.get("METIXEL_TEST_MQTT_PORT", "1883").strip(),
        "username": env.get("METIXEL_TEST_MQTT_USERNAME", "").strip(),
        "password": env.get("METIXEL_TEST_MQTT_PASSWORD", "").strip(),
    }


@pytest.fixture(scope="module")
def mqtt_creds() -> dict[str, str]:
    """The MQTT test credentials, skipping the suite if no broker is set."""
    creds = _mqtt_env()
    if not creds["broker"]:
        pytest.skip("METIXEL_TEST_MQTT_BROKER not set in functional/.env")
    return creds


@pytest.fixture(scope="module")
def mqtt_section(mqtt_creds: dict[str, str]) -> Iterator[dict]:
    """Save the original MQTT config, apply the test settings, restore after.

    Modeled on test_immich.py's ``immich_configured`` fixture: the running
    backend's ``config.mqtt`` is captured, the test broker/port/creds are
    written via ``PUT /api/config/mqtt``, and the original is restored on
    teardown so the frame is left in its prior state.
    """
    original = _api_get("/api/config/mqtt")

    # Determine the effective port (an integer, defaulting to 1883).
    try:
        port = int(mqtt_creds["port"] or 1883)
    except ValueError:
        port = 1883

    try:
        _api_put(
            "/api/config/mqtt",
            {
                "broker": mqtt_creds["broker"],
                "port": port,
                "username": mqtt_creds["username"],
                "password": mqtt_creds["password"],
            },
        )
        # Enabling requires a backend restart to actually start the client,
        # which we deliberately avoid — so yield the CONFIGURED (saved but not
        # necessarily connected) state.  MQTT `enabled` is left as-is.
        yield mqtt_creds
    finally:
        _api_put("/api/config/mqtt", original)


def test_mqtt_config_round_trips(mqtt_section: dict[str, str]) -> None:
    """The broker/port/username/password must persist through the config API.

    This is the determinisic core assertion: the settings are written then
    read back from the running config (no service restart required).
    """
    saved = _api_get("/api/config/mqtt")

    assert saved.get("broker") == mqtt_section["broker"], (
        f"broker not persisted: expected {mqtt_section['broker']!r}, got {saved.get('broker')!r}"
    )
    assert int(saved.get("port", 0)) == int(mqtt_section["port"] or 1883), (
        f"port not persisted: expected {mqtt_section['port']!r}, got {saved.get('port')!r}"
    )
    assert saved.get("username", "") == mqtt_section["username"], (
        f"username not persisted: expected {mqtt_section['username']!r}, "
        f"got {saved.get('username')!r}"
    )
    assert saved.get("password", "") == mqtt_section["password"], "password not persisted"


def test_mqtt_status_shape(mqtt_creds: dict[str, str]) -> None:
    """The MQTT status endpoint must report a well-formed, config-consistent state.

    Independently of whether a live connection is up (the client connects at
    boot), the status object must carry a boolean ``enabled``, a documented
    status string, and the broker/port from the saved config.  The enabled
    branch also pins the documented disabled-state field: when MQTT is off
    the status MUST read ``"disabled"``.

    Note the endpoint reflects the RUNNING backend: ``MQTTClient.status()``
    reports the broker it connected with at backend start, so on a device
    whose MQTT was enabled with a DIFFERENT broker than ``.env`` supplies,
    the broker/port cross-check fails — surfacing a real config/runtime
    divergence rather than hiding it behind a conditional assert.
    """
    status = _api_get("/api/system/mqtt-status")
    cfg = _api_get("/api/config/mqtt")

    assert "status" in status, f"/api/system/mqtt-status missing 'status': {status}"
    assert "enabled" in status, f"/api/system/mqtt-status missing 'enabled': {status}"
    # A real type check: `in (True, False)` passes for ANY JSON boolean but
    # also cannot distinguish the field from a missing/None value.
    assert isinstance(status["enabled"], bool), f"'enabled' is not a bool: {status}"

    # "unknown" is the route's fallback for "enabled but no client component"
    # (config toggled without a backend restart).
    documented = {
        "disabled",
        "connected",
        "connecting",
        "not_responding",
        "auth_error",
        "disconnected",
        "unknown",
    }
    assert status["status"] in documented, f"unexpected status value: {status}"

    if status["enabled"]:
        # Enabled: the client exists, so the documented statuses above are the
        # live ones — "disabled" must NOT appear.
        assert status["status"] != "disabled", f"enabled but status is 'disabled': {status}"
    else:
        # Disabled: the documented disabled-state field.
        assert status["status"] == "disabled", (
            f"disabled but status is {status['status']!r}: {status}"
        )

    # The broker/port reported must match the saved config unconditionally
    # (no conditional skips — a missing config value is itself a failure).
    assert cfg.get("broker"), f"config has no broker set: {cfg}"
    assert status.get("broker") == cfg["broker"], (
        f"status broker {status.get('broker')!r} does not match config {cfg['broker']!r}: {status}"
    )
    assert int(status.get("port", -1)) == int(cfg.get("port") or 1883), (
        f"status port {status.get('port')!r} does not match config {cfg.get('port')!r}: {status}"
    )


def test_mqtt_connectivity_direct(mqtt_section: dict[str, str]) -> None:
    """The broker must accept a direct MQTT connect using the test credentials.

    Connects to the broker from the test process (port + username/password),
    independently of the backend's own MQTT-client lifecycle — so this passes
    even when MQTT is disabled in the running config, without restarting the
    backend service.

    We assert the broker is REACHABLE and, when credentials are supplied, that
    it does NOT return an auth rejection (CONNACK 4/5).  An open broker answers
    CONNACK 0.
    """
    broker = mqtt_section["broker"]
    try:
        port = int(mqtt_section["port"] or 1883)
    except ValueError:
        port = 1883
    username = mqtt_section.get("username", "")
    password = mqtt_section.get("password", "")

    outcome = _broker_connects(broker, port, username, password)

    # auth_error means the broker is reachable but the credentials are wrong —
    # a useful signal, but it does NOT prove the config is usable.  Fail on it
    # so the developer knows the .env credentials need fixing.
    assert outcome != "auth_error", (
        f"Broker {broker}:{port} rejected credentials (username={username!r}) — "
        "fix METIXEL_TEST_MQTT_* in functional/.env"
    )
    assert outcome in ("connected",), (
        f"Broker {broker}:{port} did not answer CONNACK 0 within {_CONNECT_WAIT}s (got {outcome!r})"
    )
    logger.info("MQTT direct connect to %s:%s → %s", broker, port, outcome)
