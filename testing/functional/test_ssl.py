# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Functional tests: HTTPS for the dashboard + the outbound CA trust store.

Runs ON the Pi (localhost API + passwordless sudo) and exercises the real
nginx reverse proxy end to end: certificate generation, the HTTPS enable /
redirect / disable cycle (including the live iptables hand-off and a TLS
handshake against the served certificate), the CA certificate store, and the
per-source CA selection wiring in the sync config.

Everything is reversible: a module fixture records the device's pre-test
state (HTTPS flag, cert-file presence, CA list) and restores it after the
suite, and each test cleans up after itself.  A device that already has
HTTPS enabled is left enabled — the suite never silently turns a user's
HTTPS off.

Verification deliberately uses the real host state — iptables via
``sudo -n``, nginx via systemd, the certificate via an actual TLS handshake
(``ssl`` + ``curl -k``), and the unit preset declaration in
``/etc/systemd/system-preset/99-metixel.preset`` — not just the API's own
reports.  The preset is re-applied during the suite (what a fresh image's first
boot does) to prove the declaration, not just ``systemctl disable``, is what
keeps a plain-HTTP frame off port 80.
"""

from __future__ import annotations

import json
import socket
import ssl
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

import pytest

pytestmark = pytest.mark.functional

#: Backend HTTP port (Flask serves here; nginx proxies :80 → :8080 when
#: HTTPS is enabled).
BACKEND_PORT = 8080
BASE = f"http://127.0.0.1:{BACKEND_PORT}"
HTTPS_PORT = 443

#: The CN the suite generates its throwaway certificate with.
TEST_CN = "metixel-functional.test"

#: A CA name the suite uploads and (normally) removes again.
TEST_CA_NAME = "metixel-functional-ca"

#: The 80→8080 redirect rule, as iptables spells it in ``-S`` output.
_REDIRECT_RULE = "-A PREROUTING -p tcp -m tcp --dport 80 -j REDIRECT --to-ports 8080"


# ---------------------------------------------------------------------------
# Small helpers (urllib + subprocess only — the suite must not add dependencies)
# ---------------------------------------------------------------------------


def _api(method: str, path: str, body: dict | None = None, timeout: int = 130) -> tuple[int, dict]:
    """Call the local API; return ``(status_code, parsed_json_object)``.

    Non-JSON or transport failures raise — a functional test should see the
    raw problem, not a swallowed one.
    """
    url = f"{BASE}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode()
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode(errors="replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {"error": raw[:200]}
        if not isinstance(parsed, dict):
            parsed = {"error": raw[:200]}
        return exc.code, parsed


def _curl(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["curl", "-sS", "--max-time", str(timeout), *args],
        capture_output=True,
        text=True,
        timeout=timeout + 10,
    )


def _sudo(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sudo", "-n", *args],
        capture_output=True,
        text=True,
        timeout=30,
    )


def _redirect_present() -> bool:
    """Whether the live iptables 80→8080 redirect rule exists."""
    result = _sudo(["iptables", "-t", "nat", "-S", "PREROUTING"])
    return "--dport 80" in result.stdout and "REDIRECT" in result.stdout


def _nginx_active() -> bool:
    result = _run(["systemctl", "is-active", "nginx"])
    return result.stdout.strip() == "active"


#: The unit preset ``scripts/nginx_apply.sh`` owns.  systemd applies presets when
#: it populates /etc — on the first boot of an image with an empty machine-id, and
#: on any ``systemctl preset-all`` — and nginx's preset would otherwise be
#: systemd's default (``enabled``), which re-arms a service the install disabled.
PRESET_FILE = Path("/etc/systemd/system-preset/99-metixel.preset")


def _preset_declaration() -> str | None:
    """The ``enable``/``disable`` directive the host declares for nginx.service."""
    if not PRESET_FILE.is_file():
        return None
    for line in PRESET_FILE.read_text(encoding="utf-8").splitlines():
        if line in ("enable nginx.service", "disable nginx.service"):
            return line
    return None


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30)


def _wait_for(predicate: Callable[[], bool], timeout: float = 30.0, interval: float = 1.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _cert_paths() -> tuple[Path, Path]:
    """The server cert/key locations under the data dir (defaults)."""
    data = Path("/opt/metixel/data")
    return data / "certs" / "server.crt", data / "certs" / "server.key"


def _ca_dir() -> Path:
    return Path("/opt/metixel/data/certs/ca")


def _tls_certificate_cn(host: str = "127.0.0.1", port: int = HTTPS_PORT) -> str:
    """Perform a real TLS handshake and return the served certificate's CN.

    Uses the stdlib ``ssl`` module with verification disabled (the whole
    point is the self-signed cert), then parses the DER with ``cryptography``
    — a runtime dependency that is present on every Metixel device.
    """
    from cryptography import x509  # noqa: PLC0415 - runtime dep, present on device
    from cryptography.x509.oid import NameOID  # noqa: PLC0415

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with (
        socket.create_connection((host, port), timeout=10) as sock,
        context.wrap_socket(sock, server_hostname=host) as tls,
    ):
        der = tls.getpeercert(binary_form=True)
    assert der, "TLS handshake produced no peer certificate"
    cert = x509.load_der_x509_certificate(der)
    for attr in cert.subject:
        if attr.oid == NameOID.COMMON_NAME:
            # NameAttribute.value may be bytes for some string types.
            value = attr.value
            return value.decode("utf-8", "replace") if isinstance(value, bytes) else value
    raise AssertionError("served certificate has no Common Name")


# ---------------------------------------------------------------------------
# State capture / restoration
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def pre_state() -> dict:
    """Record the device's HTTPS-related state BEFORE any test mutates it."""
    status, payload = _api("GET", "/api/ssl/status")
    assert status == 200, "GET /api/ssl/status failed — is the backend running the SSL-aware build?"
    cert, key = _cert_paths()
    cas = sorted(p.stem for p in _ca_dir().glob("*.pem")) if _ca_dir().is_dir() else []
    _, web = _api("GET", "/api/config/web")
    return {
        "https_enabled": bool(payload.get("https_enabled", False)),
        "ssl_cert_cn": web.get("ssl_cert_cn", "metixel.local"),
        "cert_exists": cert.is_file(),
        "key_exists": key.is_file(),
        "ca_names": set(cas),
    }


@pytest.fixture(autouse=True)
def restore_state(pre_state: dict):
    """Best-effort restoration after EVERY test.

    The suite's promise: the device is left the way it was found.  HTTPS is
    returned to its pre-test flag (via the API, so nginx/iptables converge
    properly), any CA the tests uploaded is removed, and ``ssl_cert_cn`` is
    put back.  Certificate FILES are left in place — their content cannot be
    restored, and a pair sitting in the data dir while HTTPS is disabled is
    inert.
    """
    yield
    status, payload = _api("GET", "/api/ssl/status")
    if status != 200:
        return
    now_enabled = bool(payload.get("https_enabled"))
    if now_enabled != pre_state["https_enabled"]:
        if now_enabled:
            _api("POST", "/api/ssl/disable")
        else:
            _api("POST", "/api/ssl/enable", {})
    # Remove any CA the tests added.
    _, listing = _api("GET", "/api/ssl/ca-list")
    for ca in listing.get("ca_certs", []):
        if ca["name"] not in pre_state["ca_names"]:
            _api("DELETE", f"/api/ssl/ca/{ca['name']}")
    # Restore the configured CN (the tests regenerate with throwaway CNs).
    _, web = _api("GET", "/api/config/web")
    if web.get("ssl_cert_cn") != pre_state["ssl_cert_cn"]:
        _api("PUT", "/api/config/web", {"ssl_cert_cn": pre_state["ssl_cert_cn"]})


# ---------------------------------------------------------------------------
# Prerequisites
# ---------------------------------------------------------------------------


def test_backend_has_ssl_routes(pre_state: dict) -> None:
    """The running backend must be the SSL-aware build (pre_state probe)."""
    status, payload = _api("GET", "/api/ssl/status")
    assert status == 200, payload
    for key in ("https_enabled", "redirect_http_to_https", "cert_cn", "nginx", "cert"):
        assert key in payload, f"/api/ssl/status missing {key!r}"
    nginx = payload["nginx"]
    assert "installed" in nginx and "active" in nginx and "site_enabled" in nginx


def test_nginx_light_installed() -> None:
    """requirements-system.txt ships nginx-light; the toggle needs it present."""
    result = _run(["bash", "-lc", "command -v nginx || true"])
    # /usr/sbin may be off PATH in a non-login shell; check the canonical path.
    if not result.stdout.strip():
        result = _run(["bash", "-c", "test -x /usr/sbin/nginx && echo /usr/sbin/nginx"])
    assert result.stdout.strip(), (
        "nginx is not installed — the device needs an update (or "
        "`sudo apt-get install -y nginx-light`) before HTTPS can be enabled"
    )


# ---------------------------------------------------------------------------
# Certificate lifecycle
# ---------------------------------------------------------------------------


def test_generate_self_signed_cert(pre_state: dict) -> None:
    """POST /api/ssl/generate produces a usable self-signed pair."""
    status, payload = _api("POST", "/api/ssl/generate", {"cn": TEST_CN})
    assert status == 200, payload
    cert = payload.get("cert") or {}
    assert cert.get("common_name") == TEST_CN
    assert cert.get("self_signed") is True
    assert cert.get("expired") is False
    assert cert.get("key_matches") is not False
    assert cert.get("san"), "generated certificate should carry SANs"
    # The CN was persisted for the next auto-generation.
    _, web = _api("GET", "/api/config/web")
    assert web.get("ssl_cert_cn") == TEST_CN


def test_upload_cert_rejects_mismatched_pair(pre_state: dict) -> None:
    """A cert + a DIFFERENT key must be rejected (pair validation)."""
    # Generate a fresh pair server-side, then swap in a new key for the cert.
    _api("POST", "/api/ssl/generate", {"cn": TEST_CN})
    cert, key = _cert_paths()
    cert_pem = cert.read_text()
    from cryptography.hazmat.primitives import serialization  # noqa: PLC0415
    from cryptography.hazmat.primitives.asymmetric import ec  # noqa: PLC0415

    other_key = (
        ec.generate_private_key(ec.SECP256R1())
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
        .decode()
    )
    status, payload = _api(
        "POST", "/api/ssl/upload-cert", {"cert_pem": cert_pem, "key_pem": other_key}
    )
    assert status == 400, payload
    assert "match" in json.dumps(payload).lower()
    # The installed pair must be untouched.
    assert key.read_text() != other_key


def test_upload_cert_roundtrip(pre_state: dict) -> None:
    """A valid pasted PEM pair installs, with the self-signed warning."""
    from datetime import UTC, datetime, timedelta  # noqa: PLC0415

    from cryptography import x509  # noqa: PLC0415
    from cryptography.hazmat.primitives import hashes, serialization  # noqa: PLC0415
    from cryptography.hazmat.primitives.asymmetric import ec  # noqa: PLC0415
    from cryptography.x509.oid import NameOID  # noqa: PLC0415

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "upload.test")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=365))
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode()
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode()

    status, payload = _api(
        "POST", "/api/ssl/upload-cert", {"cert_pem": cert_pem, "key_pem": key_pem}
    )
    assert status == 200, payload
    assert payload["cert"]["common_name"] == "upload.test"
    assert any("Self-signed" in w for w in payload.get("warnings", []))

    # And the status endpoint reports the installed pair.
    _, status_payload = _api("GET", "/api/ssl/status")
    assert (status_payload.get("cert") or {}).get("common_name") == "upload.test"


# ---------------------------------------------------------------------------
# CA trust store (outbound TLS)
# ---------------------------------------------------------------------------


def test_ca_upload_list_delete(pre_state: dict) -> None:
    """Upload a CA, see it listed with its subject, delete it again."""
    # Any valid self-signed cert works as a stand-in CA payload.
    _api("POST", "/api/ssl/generate", {"cn": "ca-standin.test"})
    pem = _cert_paths()[0].read_text()

    status, payload = _api("POST", "/api/ssl/ca-upload", {"name": TEST_CA_NAME, "pem": pem})
    assert status == 200, payload
    assert payload["ca_cert"]["name"] == TEST_CA_NAME

    _, listing = _api("GET", "/api/ssl/ca-list")
    names = [c["name"] for c in listing.get("ca_certs", [])]
    assert TEST_CA_NAME in names

    status, payload = _api("DELETE", f"/api/ssl/ca/{TEST_CA_NAME}")
    assert status == 200, payload
    _, listing = _api("GET", "/api/ssl/ca-list")
    assert TEST_CA_NAME not in [c["name"] for c in listing.get("ca_certs", [])]
    assert not (_ca_dir() / f"{TEST_CA_NAME}.pem").exists()


def test_ca_rejects_garbage(pre_state: dict) -> None:
    """A non-certificate PEM payload is refused with 400."""
    status, payload = _api(
        "POST", "/api/ssl/ca-upload", {"name": "garbage-ca", "pem": "not a certificate"}
    )
    assert status == 400, payload


# ---------------------------------------------------------------------------
# The enable / redirect / disable cycle (the real nginx + iptables hand-off)
# ---------------------------------------------------------------------------


def test_https_enable_cycle(pre_state: dict) -> None:
    """Enable HTTPS on the live device and verify every promised behaviour.

    Checks, in order: the API says ok; nginx is active and the site is
    enabled; port 80 serves the dashboard THROUGH nginx (no redirect rule);
    port 443 completes a TLS handshake whose certificate is the generated
    one; ``curl -k`` gets a real response over HTTPS; the redirect toggle
    flips port 80 to a 308 and back; disabling stops nginx and restores the
    iptables redirect.
    """
    if pre_state["https_enabled"]:
        pytest.skip("device already has HTTPS enabled — cycle test would fight the user")

    # Install a KNOWN certificate first: enable() reuses a valid existing
    # pair, and an earlier test may have left a different one installed.
    status, payload = _api("POST", "/api/ssl/generate", {"cn": TEST_CN})
    assert status == 200, payload

    # -- Enable ---------------------------------------------------------------
    status, payload = _api("POST", "/api/ssl/enable", {"redirect_http_to_https": False})
    assert status == 200, payload
    assert payload.get("status") == "ok", payload.get("message")

    # The host-state apply is deliberately deferred (the route answers before
    # /etc and netfilter move — see ``SSLManager._APPLY_START_DELAY_S``), so the
    # gate has to be the CONVERGED state, not one half of it.  Waiting for
    # "nginx active" alone is satisfied instantly by a nginx that was already
    # running when the test started, and the status read that follows then sees
    # the pre-apply filesystem: `active=true, site_enabled=false` — the false
    # failure a Dec-2026 rig run spent two suites on.
    def _https_host_converged() -> bool:
        return _nginx_active() and Path("/etc/nginx/sites-enabled/metixel").is_symlink()

    assert _wait_for(_https_host_converged, timeout=25), (
        "nginx did not come up serving the Metixel site after enable"
    )
    _, status_payload = _api("GET", "/api/ssl/status")
    assert status_payload["https_enabled"] is True
    assert status_payload["nginx"]["active"] is True
    assert status_payload["nginx"]["site_enabled"] is True
    assert Path("/etc/nginx/sites-enabled/metixel").is_symlink()
    assert not Path("/etc/nginx/sites-enabled/default").exists(), (
        "nginx's stock default site survived the enable — its default_server block shadows "
        "the Metixel proxy on :80"
    )
    assert _preset_declaration() == "enable nginx.service", (
        "the enable did not declare its intent in the unit preset: systemd applies presets when it "
        "populates /etc (first boot of a fresh image, any `preset-all`), and without this line "
        "nginx's preset is systemd's default `enabled` — which is what re-armed a disabled nginx "
        "on a Dec-2026 rig run"
    )

    # -- Port 80: nginx proxies to Flask (redirect rule must be GONE) --------
    assert not _redirect_present(), "80→8080 redirect still present while nginx owns :80"
    result = _curl([f"http://127.0.0.1:{BACKEND_PORT}/api/health"])
    assert result.returncode == 0 and "cache_size_bytes" in result.stdout

    def _port80_proxies() -> bool:
        result = _curl(["http://127.0.0.1/api/health"])
        return result.returncode == 0 and "cache_size_bytes" in result.stdout

    # Through port 80 (nginx) as well — polled: nginx may still be finishing
    # its start/reload when the enable response lands.
    assert _wait_for(_port80_proxies, timeout=15), "port 80 (nginx) did not proxy to Flask"

    # -- Port 443: real TLS handshake with the generated certificate ---------
    cn = _tls_certificate_cn()
    assert cn == TEST_CN, f"served certificate CN is {cn!r}, expected {TEST_CN!r}"
    result = _curl(["-k", f"https://127.0.0.1:{HTTPS_PORT}/api/health"])
    assert result.returncode == 0, result.stderr
    assert "cache_size_bytes" in result.stdout, "HTTPS request through nginx failed"

    # -- Redirect toggle: 308 while on, plain proxy while off ----------------
    # nginx's reload is graceful: `systemctl reload` returns as soon as the
    # HUP is sent, and the master needs a moment to spawn workers serving the
    # new config — poll instead of racing it (verified live: ~1 s).
    status, payload = _api("POST", "/api/ssl/redirect", {"enabled": True})
    assert status == 200, payload

    def _port80_redirects() -> bool:
        result = _curl(
            [
                "-o",
                "/dev/null",
                "-w",
                "%{http_code} %{redirect_url}",
                "http://127.0.0.1/api/health",
            ]
        )
        return result.stdout.startswith("308") and "https://" in result.stdout

    assert _wait_for(_port80_redirects, timeout=15), "port 80 never started redirecting"

    status, payload = _api("POST", "/api/ssl/redirect", {"enabled": False})
    assert status == 200, payload
    assert _wait_for(_port80_proxies, timeout=15), "port 80 never went back to plain proxying"

    # -- Disable: nginx stops, redirect returns -------------------------------
    status, payload = _api("POST", "/api/ssl/disable", {})
    assert status == 200, payload
    assert payload.get("status") == "ok", payload.get("message")
    assert _wait_for(lambda: not _nginx_active(), timeout=20), "nginx still active after disable"
    assert _wait_for(_redirect_present, timeout=20), "80→8080 redirect not restored after disable"
    # Port 80 for NETWORK clients: the redirect DNATs ARRIVING :80 traffic to
    # :8080 in PREROUTING.  Locally-generated traffic (this suite runs ON the
    # Pi) never traverses PREROUTING — verified on-device: even the box's own
    # LAN IP is refused on :80 while HTTPS is off.  So from here we verify the
    # rule plus its target; the arriving-traffic path is proven by the web
    # suite (which browses http://<frame>/ from a workstation) and by hand.
    assert _redirect_present()
    result = _curl([f"http://127.0.0.1:{BACKEND_PORT}/api/health"])
    assert result.returncode == 0 and "cache_size_bytes" in result.stdout
    _, status_payload = _api("GET", "/api/ssl/status")
    assert status_payload["https_enabled"] is False
    assert status_payload["nginx"]["active"] is False
    assert _preset_declaration() == "disable nginx.service", (
        "the disable left the host declaring `enable` (or nothing): the next preset application "
        "would start nginx on a frame configured for plain HTTP"
    )


def test_nginx_survives_a_preset_application(pre_state: dict) -> None:
    """What the first boot of a fresh image does must not re-arm nginx.

    systemd detects an empty ``/etc/machine-id`` (``Detected first boot``) and, before it queues the
    boot transaction, populates /etc from unit presets — the same per-unit operation as
    ``systemctl preset nginx``.  A Dec-2026 rig run caught the consequence: an image whose tree
    shipped nginx correctly disabled booted with it ``enabled`` + ``active``, holding port 80 with
    nginx's placeholder, because nginx is named in no distro preset file and so takes systemd's
    default preset (``enabled``).  Re-running the sweep here proves the declaration the converger
    writes is what the sweep reads.
    """
    if pre_state["https_enabled"]:
        pytest.skip("device has HTTPS enabled — re-arming nginx would be correct for this frame")

    assert _preset_declaration() == "disable nginx.service", (
        "no preset declaration to apply — the sweep would fall back to systemd's default"
    )
    result = _sudo(["systemctl", "preset", "nginx"])
    assert result.returncode == 0, result.stderr
    assert _run(["systemctl", "is-enabled", "nginx"]).stdout.strip() == "disabled", (
        "the preset application enabled nginx.service on a frame configured for plain HTTP"
    )
    assert _run(["systemctl", "is-active", "nginx"]).stdout.strip() != "active", (
        "nginx answered on :80 after a preset application"
    )


def test_source_ca_selection_roundtrip(pre_state: dict) -> None:
    """A CA selected in the sync config persists and resolves to a real file.

    This is the outbound-trust wiring: upload a CA, select it for Immich,
    verify the config kept the name, then clean up (delete the CA — the API
    clears the reference — and verify the config fell back to "").
    """
    _api("POST", "/api/ssl/generate", {"cn": "ca-source.test"})
    pem = _cert_paths()[0].read_text()
    status, payload = _api("POST", "/api/ssl/ca-upload", {"name": TEST_CA_NAME, "pem": pem})
    assert status == 200, payload

    # Remember the Immich section so the suite can restore it exactly.
    _, sync_before = _api("GET", "/api/config/sync")
    immich_before = dict(sync_before.get("immich") or {})

    try:
        status, _ = _api("PUT", "/api/config/sync", {"immich": {"ssl_ca_cert": TEST_CA_NAME}})
        assert status == 200
        _, sync_after = _api("GET", "/api/config/sync")
        assert (sync_after.get("immich") or {}).get("ssl_ca_cert") == TEST_CA_NAME

        # The CA file the selection points at really exists.
        assert (_ca_dir() / f"{TEST_CA_NAME}.pem").is_file()
    finally:
        # Restore the Immich section verbatim (also clears the CA selection).
        _api("PUT", "/api/config/sync", {"immich": immich_before})
        _api("DELETE", f"/api/ssl/ca/{TEST_CA_NAME}")

    _, sync_end = _api("GET", "/api/config/sync")
    assert (sync_end.get("immich") or {}).get("ssl_ca_cert", "") == immich_before.get(
        "ssl_ca_cert", ""
    )


def test_source_ssl_relaxed_roundtrip() -> None:
    """The per-source TLS "relax" opt-in persists on the device.

    Verifies the config wiring end-to-end on real hardware: flip
    ``ssl_relaxed`` on for both sources through the API, confirm the saved
    config carries it, and check the Google test-connection route accepts
    the flag.  No outbound network is touched (the probe short-circuits on a
    non-share URL).  Both source sections are restored verbatim afterwards.
    """
    # Remember both sections so the suite can restore them exactly.
    _, sync_before = _api("GET", "/api/config/sync")
    immich_before = dict(sync_before.get("immich") or {})
    gphotos_before = dict(sync_before.get("google_photos") or {})

    try:
        status, _ = _api(
            "PUT",
            "/api/config/sync",
            {"immich": {"ssl_relaxed": True}, "google_photos": {"ssl_relaxed": True}},
        )
        assert status == 200
        _, sync_after = _api("GET", "/api/config/sync")
        assert (sync_after.get("immich") or {}).get("ssl_relaxed") is True
        assert (sync_after.get("google_photos") or {}).get("ssl_relaxed") is True

        # The test-connection route accepts the flag (an invalid share URL
        # makes the probe answer without any network call).
        status, payload = _api(
            "POST",
            "/api/google-photos/test-connection",
            {"shared_album_url": "not-a-share-link", "ssl_relaxed": True},
        )
        assert status == 200, payload
        assert payload.get("ok") is False  # invalid URL — but the route ran
    finally:
        _api("PUT", "/api/config/sync", {"immich": immich_before})
        _api("PUT", "/api/config/sync", {"google_photos": gphotos_before})

    _, sync_end = _api("GET", "/api/config/sync")
    assert (sync_end.get("immich") or {}).get("ssl_relaxed", False) == immich_before.get(
        "ssl_relaxed", False
    )
    assert (sync_end.get("google_photos") or {}).get("ssl_relaxed", False) == (
        gphotos_before.get("ssl_relaxed", False)
    )
