# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Functional (hardware) test harness for the Metixel network stack.

These tests run ON a Raspberry Pi as the ``pi`` user and exercise the real
Wi-Fi/AP stack (nmcli, hostapd, dnsmasq) plus passwordless sudo.  They are
deliberately excluded from the default ``tests/`` run (``testpaths`` points at
``tests/``) and are gated behind the ``functional`` pytest marker.

Prerequisites (see CONTRIBUTING.md):
    * A Pi with a Wi-Fi radio (wlan0) and an Ethernet uplink for control.
    * Passwordless sudo for the ``pi`` user (``pi ALL=(ALL) NOPASSWD: ALL``).
    * A ``functional/.env`` file with the test network credentials.

The harness loads ``functional/.env`` (dependency-free) and skips the whole
suite if the credentials are missing or the host is not a Pi.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

#: Marker used to gate all functional tests.
pytestmark = pytest.mark.functional

logger = logging.getLogger(__name__)


def _run_dir() -> Path:
    """Directory the suite is actually being run from.

    ``run_functional_tests.sh`` copies the tests to a temp dir on the Pi and
    runs pytest there, so the credentials it pushes land next to the tests
    that *run*, not next to this file in the installed release tree.  Anchoring
    ``.env`` to ``__file__`` looked in the release tree and never found it,
    which silently disabled every credential-gated test.
    """
    return Path.cwd()


def _env_candidates() -> list[Path]:
    """Every place a ``.env`` is legitimately found, most specific first.

    Order matters: the run directory wins (that is the copy the harness
    pushes), then ``$METIXEL_FUNCTIONAL_ENV`` if set, then this file's own
    directory for the in-repo case (``pytest testing/functional``).
    """
    here = Path(__file__).resolve().parent
    candidates = [_run_dir() / ".env", here / ".env"]
    override = os.environ.get("METIXEL_FUNCTIONAL_SSH_ENV") or os.environ.get(
        "METIXEL_FUNCTIONAL_ENV"
    )
    if override:
        candidates.insert(0, Path(override).expanduser())
    # De-duplicate while preserving order.
    seen: list[Path] = []
    for path in candidates:
        if path not in seen:
            seen.append(path)
    return seen


#: Backwards-compatible alias — the first place a ``.env`` would live.
_ENV_FILE = _env_candidates()[0]

#: Backend HTTP port (Flask serves here; nginx proxies :80 → :8080).
BACKEND_PORT = 8080
BASE = f"http://127.0.0.1:{BACKEND_PORT}"


def parse_json_object(raw: bytes | str, *, context: str = "") -> dict:
    """Parse a JSON **object** from an API response body.

    ``json.loads()`` returns ``Any``, so returning it directly from a function
    annotated ``-> dict`` trips mypy's ``no-any-return`` on every API helper in
    the functional suite.  Parsing through this helper keeps the annotation
    honest AND asserts the shape we actually expect, so a response that is a
    list or a bare scalar fails loudly here rather than confusingly further
    down a test.
    """
    data = json.loads(raw)
    if not isinstance(data, dict):
        where = f" for {context}" if context else ""
        raise AssertionError(f"expected a JSON object{where}, got {type(data).__name__}")
    return data


def parse_json_array(raw: bytes | str, *, context: str = "") -> list:
    """Parse a JSON **array** from an API response body.

    Companion to :func:`parse_json_object` for the handful of endpoints whose
    top level is a list (e.g. ``GET /api/immich/albums`` returns an array of
    ``{id, name, assetCount}``).  Keeping the two helpers separate — rather
    than one helper returning ``dict | list`` — means each call site states
    which shape it expects, so a route changing from one to the other is a
    loud, localised failure instead of a confusing ``TypeError`` further down.
    """
    data = json.loads(raw)
    if not isinstance(data, list):
        where = f" for {context}" if context else ""
        raise AssertionError(f"expected a JSON array{where}, got {type(data).__name__}")
    return data


def pytest_configure(config: pytest.Config) -> None:
    """Register the ``functional`` marker.

    The functional suite is copied to a tmp dir on the Pi and run from there,
    so there is no ``pyproject.toml`` to register the marker.  Registering it
    here (instead of relying on the project config) silences the
    ``PytestUnknownMarkWarning`` and enables ``-m functional`` selection.
    """
    config.addinivalue_line("markers", "functional: on-Pi hardware/integration tests")


def wait_for_pipeline_idle(timeout: int = 300) -> bool:
    """Wait until the media pipeline is genuinely idle — nothing queued, nothing open.

    Two different things are reported by this endpoint and both have to be quiet:

    * ``active`` is the boot progress bar.  It describes the batch in hand and reads
      ``complete`` in the gap *between* batches, so on its own it only proves "the last
      batch finished".
    * ``pipeline`` is the live queue (``busy`` / ``pending`` / ``processing``): whether a
      worker is inside a file right now.  That is the state to be in before deleting media
      out from under the optimiser — unlinking a file a worker has open does not remove it on
      this device, it leaves it behind renamed inside its own folder until the handle closes
      (see ``metixel/backend/sync/prune.py``), which is how the stale album folders were
      being created.

    The answer must hold for two consecutive reads: the folder watcher polls every 30s, so a
    single idle reading can sit immediately before a scan hands the queue the media a test has
    just dropped.  An older backend reports no ``pipeline`` at all; that falls back to the
    progress-bar check instead of being read as "idle".
    """
    deadline = time.monotonic() + timeout
    streak = 0
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{BASE}/api/health/processing-status", timeout=5) as resp:
                data = json.loads(resp.read().decode())
        except Exception:
            streak = 0
            time.sleep(3)
            continue

        bar_idle = data.get("active") in ("complete", None, "")
        live = data.get("pipeline")
        if live is None:
            queue_idle = bar_idle  # older backend: the progress bar is all it can say
        else:
            queue_idle = (
                not live.get("busy") and live.get("pending", 0) == 0 and not live.get("processing")
            )

        if bar_idle and queue_idle:
            streak += 1
            if streak >= 2:
                return True
        else:
            streak = 0
        time.sleep(2)
    return False


def wait_for_frontend_alive(timeout: int = 90) -> bool:
    """Wait until the STRICT health gate passes — the frontend is beating.

    ``metixel-cage.service`` declares ``Requires=metixel-backend.service``, so
    anything that restarts the backend restarts the frontend with it.  Plain
    ``/api/health`` answers 200 the moment Flask binds, even with no renderer, so
    a test that only waits for the backend hands the next test a frame that is
    still drawing its first frame — which shows up as "no current media" in a
    suite that had nothing to do with the restart.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{BASE}/api/health?require=render", timeout=5) as resp:
                if resp.status == 200:
                    return True
        except urllib.error.HTTPError:
            # 503 means the backend is serving and the frontend is not alive
            # yet — which is the case this wait exists for.
            pass
        except Exception:
            pass
        time.sleep(2)
    return False


def wait_for_backend_settled(timeout: int = 90) -> bool:
    """Wait until the backend answers AND has no restart still scheduled.

    Saving pipeline-affecting settings restarts the backend about two seconds
    AFTER the save's HTTP response has flushed.  A test that starts immediately
    after another test saved such a setting therefore sees a perfectly healthy
    ``/api/health`` now and a connection refused two seconds later — the failure
    lands in an unrelated test, which is the single most confusing shape a
    functional failure can take.

    Newer backends publish ``restart_pending`` on ``/api/health`` for exactly
    this reason; an older one does not, so the fallback is simply to require the
    endpoint to answer twice in a row (a restart in flight breaks the streak).
    """
    deadline = time.monotonic() + timeout
    streak = 0
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{BASE}/api/health", timeout=5) as resp:
                data = json.loads(resp.read().decode())
        except Exception:
            streak = 0
            time.sleep(2)
            continue
        if data.get("restart_pending"):
            streak = 0
            time.sleep(2)
            continue
        streak += 1
        if streak >= 2:
            return True
        time.sleep(1)
    return False


#: ``iw`` is package-installed in /usr/sbin, which is NOT on the PATH of a plain
#: ssh session (the way these tests run) or of the backend's own service.
_IW_BIN = "/usr/sbin/iw"


def _api_post_json(path: str, payload: dict) -> tuple[int, dict]:
    """POST JSON to the local backend and return ``(status_code, body)``.

    A non-2xx is returned rather than raised: several AP operations answer 500 with
    a message that explains the failure, and that message is the useful part.
    """
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        f"{BASE}{path}", data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status, raw = resp.status, resp.read().decode(errors="replace")
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read().decode(errors="replace")
    except Exception as exc:
        return 0, {"message": f"backend unreachable: {exc}"}
    try:
        parsed = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return status, {"message": f"non-JSON response from {path}: {raw[:200]}"}
    if not isinstance(parsed, dict):
        return status, {"message": f"unexpected payload from {path}: {raw[:200]}"}
    return status, parsed


def ap_interface_state() -> tuple[bool, str] | None:
    """Read wlan0's mode off the radio: ``(in_ap_mode, ssid)``, or None if unreadable.

    Deliberately a direct ``iw`` call rather than the backend's API: the point is an
    independent witness.  ``/api/network/ap-status`` and ``systemctl is-active`` both
    report what hostapd CLAIMS, and hostapd claims success even when the driver left
    the interface in managed mode.
    """
    try:
        result = subprocess.run(
            [_IW_BIN, "dev", "wlan0", "info"], capture_output=True, text=True, timeout=10
        )
    except Exception:
        return None
    if result.returncode != 0 and not result.stdout.strip():
        return None
    in_ap = "type AP" in result.stdout or "type master" in result.stdout
    match = re.search(r"^\s*ssid\s+(.+)$", result.stdout, re.MULTILINE)
    return in_ap, (match.group(1).strip() if match else "")


def wait_ap_broadcast(timeout: int = 40) -> tuple[bool, str] | None:
    """Poll until wlan0 is observably in AP mode.

    ``systemctl is-active hostapd`` going green is not the end of the sequence: the
    driver still has to switch the interface into AP mode, and until it has, the
    SSID is not on the air.  Reading it too early returns "" — which is how these
    tests came to fail as "hostapd broadcasts ''" on a device that was fine a second
    later.
    """
    deadline = time.monotonic() + timeout
    observed: tuple[bool, str] | None = None
    while True:
        observed = ap_interface_state()
        if observed is not None and observed[0]:
            return observed
        if time.monotonic() >= deadline:
            return observed
        time.sleep(2)


def _ap_status() -> dict | None:
    """The backend's AP status payload, or None when the backend is not answering."""
    try:
        with urllib.request.urlopen(f"{BASE}/api/network/ap-status", timeout=5) as resp:
            payload = json.loads(resp.read().decode())
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def _hostapd_unit_state() -> str:
    """systemd's state for hostapd ("active", "inactive", ...)."""
    try:
        result = subprocess.run(
            ["systemctl", "is-active", "hostapd.service"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception:
        return "unknown"
    return result.stdout.strip()


def _pin_is_live(status: dict) -> bool:
    """Whether the portal has a live PIN, tolerating backends that don't report one.

    ``pin_active`` is the truthful answer, but it is newer than the device this suite is
    pointed at: a deployed frame predates the field, and requiring it made the harness
    fail on a frame that genuinely had a PIN (``ap-start`` only ever answers ``ok`` when
    the controller reached ``AP_ACTIVE`` **with** a PIN, since ``force_ap_active()``
    checks the PIN before returning).  Absent the field, that contract is the best
    available evidence — and the portal module, which genuinely needs a PIN, probes
    ``validate-pin`` instead.
    """
    if "pin_active" in status:
        return bool(status["pin_active"])
    return bool(status.get("active"))


#: Whether the captive portal was live at any point in THIS pytest session.  Drives the
#: session-scoped cleanup below; see ``ap_left_clean``.
_AP_LIVE_IN_SESSION = False


def ap_is_healthy() -> bool:
    """Whether the captive portal is genuinely usable RIGHT NOW: a real AP with a live PIN.

    Used to decide whether the AP has to be torn down before being raised again.  Both
    halves need their own witness:

      * ``active`` is derived from the hostapd UNIT, and hostapd reports success even
        when the driver left wlan0 in managed mode — so the radio is asked directly.
      * the PIN matters because a hotspot the controller does not hold a PIN for rejects
        every code, which is exactly the state the portal tests would then run against.

    ``AP_EXHAUSTED`` being terminal is intended behaviour, so a stale hotspot is worth
    re-raising; a healthy one is not worth tearing down just to prove it can be raised,
    because that teardown is what writes "AP died unexpectedly" into a real device's log.
    """
    status = _ap_status()
    if status is None or not status.get("active") or not _pin_is_live(status):
        return False

    observed = ap_interface_state()
    if observed is not None:
        return observed[0]
    # No local witness (no `iw` on this host): fall back on the backend's own read, and
    # treat "the backend could not read it either" as NOT proven healthy.  An unproven AP
    # gets the teardown-and-re-raise path, which is the safe one.
    return status.get("interface_ap_mode") is True


def _controller_journal(lines: int = 40) -> str:
    """The backend's own network transitions, for a failure message.

    "The AP never came up" is nearly unactionable on its own.  The daemon logs every
    state change, so the last few of them say whether `ap_exhausted -> ap_active` never
    ran, or the AP auto-stopped after ``ap_max_duration_seconds``, or the start itself
    failed.
    """
    try:
        result = subprocess.run(
            [
                "sudo",
                "-n",
                "journalctl",
                "-u",
                "metixel-backend",
                "-n",
                str(lines),
                "--no-pager",
                "-o",
                "short-iso",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except Exception as exc:
        return f"(backend journal unavailable: {exc})"
    kept = [
        line
        for line in result.stdout.splitlines()
        if "network_controller" in line or "network_manager" in line
    ]
    if not kept:
        return "(no network state transitions in the backend journal)"
    return "\n".join(kept[-12:])


def raise_ap_through_backend(timeout: int = 90) -> tuple[bool, str]:
    """Bring the captive-portal AP up THROUGH the backend, and wait for it.

    The backend's NetworkController is the only thing that both raises hostapd *and*
    holds the portal PIN — and it is also the only thing that tears the AP down on
    purpose.  Its monitor polls ``systemctl is-active hostapd`` every 5s and treats a
    unit disappearing unexpectedly as "AP died unexpectedly" → AP_EXHAUSTED, a terminal
    state that leaves the device with no setup path.  A test that called
    ``start_ap_mode()`` in its own process was therefore a second controller on one
    hostapd unit: its churn read as a crash, the daemon tore the AP down mid-suite,
    and the failure landed on whichever test happened to be running.

    A portal that is already genuinely usable (see :func:`ap_is_healthy`) is used as it
    stands.  Otherwise it is taken down FIRST and the daemon is made to notice before it
    is raised again, which is what makes the rest deterministic:

      * ``force_ap_active()`` is a no-op while the controller still *believes* it is in
        AP_ACTIVE with a PIN — stopping first, and waiting for the daemon to clear that
        PIN, is the only way to be sure the start below really starts something;
      * the controller's AP_ACTIVE clock (``ap_max_duration_seconds``) restarts, so a
        long suite cannot have the AP auto-stop halfway through it.

    Tearing down a HEALTHY portal is not free: it is what writes "AP died unexpectedly ->
    AP_EXHAUSTED" into the log of a device that is working perfectly.  That state is
    intended terminal behaviour, and the re-ask below is what recovers from it, so the
    cost is only a misleading log line — on a real frame, that is exactly the line that
    sends the next person debugging the wrong thing.

    Returns ``(ok, detail)``.  ``detail`` is the backend's own explanation on failure.
    """
    global _AP_LIVE_IN_SESSION

    if ap_is_healthy():
        logger.debug("captive portal is already usable — skipping the teardown/re-raise cycle")
    else:
        stopped, why = stop_ap_through_backend()
        if not stopped:
            logger.debug("ap-stop pre-flight failed — continuing: %s", why)

        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            status = _ap_status()
            gone = status is not None and not _pin_is_live(status)
            if gone and _hostapd_unit_state() != "active":
                break
            time.sleep(2)

    status_code, body = _api_post_json("/api/network/ap-start", {})
    if status_code == 0:
        return False, str(body.get("message", "backend unreachable"))
    if status_code >= 400:
        return False, str(body.get("message", f"ap-start returned HTTP {status_code}"))

    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        last = _ap_status() or last
        if last.get("active") and _pin_is_live(last):
            _AP_LIVE_IN_SESSION = True
            return True, str(last.get("ssid", ""))
        # Ask again rather than only polling.  When the pre-flight stopped the AP, the
        # controller notices ~5 s later and marks itself exhausted; an ap-start that
        # lands in the window BEFORE it notices is answered as a no-op ("already
        # AP_ACTIVE, still holding the old PIN") for an interface that is already down.
        # One ask therefore cannot tell "still starting" from "will never start", and the
        # suite used to sit in this poll for its whole timeout.  Re-asking gets a real
        # transition once the controller has caught up — the same reason the
        # captive-portal fixture re-posts.
        code, retry_body = _api_post_json("/api/network/ap-start", {})
        if code >= 400:
            logger.debug("ap-start retry returned HTTP %s: %s", code, retry_body.get("message"))
        time.sleep(5)
    return False, (
        "the AP never came up as an active portal with a live PIN "
        f"(last ap-status: {last})\nbackend network transitions:\n{_controller_journal()}"
    )


def stop_ap_through_backend() -> tuple[bool, str]:
    """Take the captive-portal AP down THROUGH the backend.

    Same single-controller reason as :func:`raise_ap_through_backend`: the daemon's
    monitor reads an unexplained hostapd disappearance as a crash.  The route now stops
    the AP through ``NetworkController.stop_ap()``, so a deliberate stop is the
    controller's own exit from ``AP_ACTIVE`` — the harness never has to un-learn a false
    ``AP died unexpectedly`` state that its own teardown created.
    """
    status_code, body = _api_post_json("/api/network/ap-stop", {})
    if status_code == 0:
        return False, str(body.get("message", "backend unreachable"))
    if status_code >= 400:
        return False, str(body.get("message", f"ap-stop returned HTTP {status_code}"))
    return True, str(body.get("message", ""))


@pytest.fixture(autouse=True, scope="session")
def ap_left_clean() -> Iterator[None]:
    """Do not leave a captive-portal AP broadcasting after the invocation.

    The AP modules deliberately leave the hotspot up between themselves — the
    captive-portal tests in the same invocation need it — but the run as a whole must
    not end with wlan0 as an access point: the runner's post-run report has to stop it,
    and a hot AP at the START of the next run changes what the Wi-Fi suite measures
    (a live scan is illegal in AP mode, so it would come back empty for a reason that
    has nothing to do with the test).

    Only acts when the portal was live during this invocation, so the Wi-Fi invocation —
    which runs with the backend deliberately paused and never touches the AP — does not
    try to call an API that is not there.
    """
    yield

    if not _AP_LIVE_IN_SESSION:
        return
    ok, why = stop_ap_through_backend()
    if not ok:
        logger.warning("could not stop the AP at session end: %s", why)


@pytest.fixture(autouse=True, scope="module")
def backend_settled() -> Iterator[None]:
    """Start each test module on a backend that is not about to disappear.

    Module-scoped on purpose: the race this catches is the handover between
    suites (the previous module saved a setting that restarts the backend), and
    waiting before every one of ~70 tests would add minutes to a run that mostly
    has nothing to wait for.

    Deliberately forgiving: some suites (Wi-Fi, sudo) run with the backend PAUSED
    on purpose, and a test that genuinely needs the API fails on its own request
    with a message that names the request.  This fixture exists to absorb a
    restart scheduled by the PREVIOUS suite, not to police service state — so an
    unreachable backend is given a short grace (a real restart is up again within
    a few seconds; a paused one stays down) and then left alone.
    """
    settled = wait_for_backend_settled(timeout=20)
    if not settled:
        # Either the backend is deliberately stopped, or it is really down and
        # the tests that need it will say so.  Waiting longer here only makes
        # every suite slower without making any failure clearer.
        logger.debug("backend not settled within 20s — continuing (may be intentionally stopped)")
    yield


def _load_env_file(path: Path) -> dict[str, str]:
    """Parse a minimal ``KEY=VALUE`` .env file without any dependencies.

    Supports blank lines, ``#`` comments, and optional surrounding quotes.
    Values are returned as strings (empty string for a blank value).
    """
    env: dict[str, str] = {}
    if not path.is_file():
        return env
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        env[key] = value
    return env


def _load_env() -> dict[str, str]:
    """Merge every candidate ``.env``, most specific first.

    Earlier files win, so a ``.env`` in the run directory (pushed by the
    harness) overrides the in-repo one.  Returns ``{}`` when none exist.
    """
    merged: dict[str, str] = {}
    for path in _env_candidates():
        for key, value in _load_env_file(path).items():
            merged.setdefault(key, value)
    return merged


def _env_file_used() -> Path | None:
    """The first candidate ``.env`` that actually exists, for diagnostics."""
    for path in _env_candidates():
        if path.is_file():
            return path
    return None


def _is_raspberry_pi() -> bool:
    """Return whether the host looks like a Raspberry Pi."""
    try:
        with open("/proc/device-tree/model", encoding="utf-8", errors="ignore") as f:
            return "raspberry pi" in f.read().lower()
    except OSError:
        return False


def _has_wlan0() -> bool:
    """Return whether a wlan0 interface exists."""
    try:
        result = subprocess.run(
            ["ip", "link", "show", "wlan0"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return "wlan0:" in result.stdout
    except Exception:
        return False


def _sudo_ok() -> bool:
    """Return whether passwordless sudo works (``sudo -n true``)."""
    try:
        result = subprocess.run(
            ["sudo", "-n", "true"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return result.returncode == 0
    except Exception:
        return False


@pytest.fixture(scope="session")
def wifi_creds() -> dict[str, str]:
    """The test-network credentials from ``functional/.env``."""
    env = _load_env()
    return {
        "ssid": env.get("METIXEL_TEST_WIFI_SSID", ""),
        "password": env.get("METIXEL_TEST_WIFI_PASSWORD", ""),
    }


@pytest.fixture(scope="session")
def immich_creds() -> dict[str, str]:
    """The Immich sync-test credentials + album names from ``functional/.env``."""
    env = _load_env()
    return {
        "url": env.get("METIXEL_TEST_IMMICH_URL", "").rstrip("/"),
        "api_key": env.get("METIXEL_TEST_IMMICH_API_KEY", ""),
        "album_1": env.get("METIXEL_TEST_IMMICH_ALBUM_1", ""),
        "album_2": env.get("METIXEL_TEST_IMMICH_ALBUM_2", ""),
    }


@pytest.fixture(scope="session")
def gphotos_creds() -> dict[str, str]:
    """The Google Photos shared-album links from ``functional/.env``.

    ``url`` is the primary test album; ``url_2`` is optional and enables the
    strict-sync mirror test (switch albums → the first album's files must be
    deleted).
    """
    env = _load_env()
    return {
        "url": env.get("METIXEL_TEST_GPHOTOS_ALBUM_URL", "").strip(),
        "url_2": env.get("METIXEL_TEST_GPHOTOS_ALBUM_URL_2", "").strip(),
    }


@pytest.fixture(scope="session")
def sudo_ok() -> bool:
    """Whether passwordless sudo is available on this host."""
    return _sudo_ok()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip the whole functional suite when prerequisites are missing.

    The suite needs a Pi with wlan0, passwordless sudo, and a configured
    ``functional/.env``.  If any is missing we skip rather than fail so the
    suite can be collected on a dev machine without erroring.

    Two classes of prerequisite are treated differently, because conflating
    them hid a real device fault:

    * **Cannot run here at all** (not a Pi, no wlan0) — skip.  Running on a
      workstation is expected and must stay quiet.
    * **Correct host, broken prerequisite** (a Pi whose passwordless sudo is
      missing, or whose ``.env`` was not pushed) — skip everything EXCEPT
      :mod:`test_sudo`, which is left to run so it can *fail* with a clear
      message.

    That last point matters: ``test_sudo_nopasswd_works`` used to be gated
    behind the very ``sudo -n`` check it exists to verify, so on a device with
    no NOPASSWD entry it skipped — the one test that should have shouted was
    silenced, and 50 tests reported green-ish "skipped" instead of a failure.
    Never gate a test behind the condition it asserts.
    """
    env = _load_env()
    env_file = _env_file_used()
    reasons: list[str] = []
    if not _is_raspberry_pi():
        reasons.append("not a Raspberry Pi")
    if not _has_wlan0():
        reasons.append("no wlan0 interface")

    # Prerequisites that mean "this host is not a Metixel device" — skip all.
    if reasons:
        skip = pytest.mark.skip(reason="functional suite skipped: " + "; ".join(reasons))
        for item in items:
            item.add_marker(skip)
        return

    # The host is a Pi.  From here, a missing prerequisite is a *device* fault
    # and must be visible, so we only skip the tests that genuinely cannot run.
    device_faults: list[str] = []
    if not _sudo_ok():
        device_faults.append("passwordless sudo unavailable (need `pi ALL=(ALL) NOPASSWD: ALL`)")
    if not env.get("METIXEL_TEST_WIFI_SSID"):
        where = (
            str(env_file)
            if env_file
            else "no .env found (looked in: " + ", ".join(str(p) for p in _env_candidates()) + ")"
        )
        device_faults.append(f"METIXEL_TEST_WIFI_SSID not set — {where}")

    if not device_faults:
        return

    detail = "; ".join(device_faults)
    # A banner the operator cannot miss, before the skip markers hide the
    # detail in the default output.
    terminal = config.pluginmanager.get_plugin("terminalreporter")
    if terminal is not None:
        terminal.write_line("")
        terminal.write_line("!" * 78)
        terminal.write_line("METIXEL FUNCTIONAL SUITE — DEVICE PREREQUISITE FAILED")
        for fault in device_faults:
            terminal.write_line(f"  * {fault}")
        terminal.write_line(
            "The suite cannot exercise the device until this is fixed. "
            "Tests that verify it are left running so they FAIL rather than skip."
        )
        terminal.write_line("!" * 78)
        terminal.write_line("")

    skip = pytest.mark.skip(reason="functional suite skipped (device fault): " + detail)
    for item in items:
        # test_sudo exists precisely to assert the sudo prerequisite — leaving
        # it unskipped turns a silent skip into a loud, actionable failure.
        if item.fspath.basename == "test_sudo.py":
            continue
        item.add_marker(skip)
