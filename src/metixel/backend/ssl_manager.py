# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""SSL/TLS management — dashboard certificates, outbound trust, nginx state.

Everything here is owned by the web UI (System → Security → HTTPS).  Three
responsibilities:

1. **Server certificate lifecycle** — the cert/key pair nginx presents for
   the dashboard (``data/certs/server.crt`` / ``server.key``).  Auto-generated
   as a self-signed certificate (CN from ``web.ssl_cert_cn``, default
   ``metixel.local``) when HTTPS is enabled and no certificate exists; users
   may upload their own pair instead (file upload or pasted PEM).  Uploads
   are validated: the pair must match, and expiry / self-signed status are
   reported as warnings rather than blocking the upload.

2. **Trusted CA certificates** — user-uploaded CA certs (``data/certs/ca/``)
   that outbound sync sources can be told to trust, so a self-signed Immich
   server (or any private-CA HTTPS endpoint) verifies cleanly.  Each source
   selects one CA by name in its own UI section; the selection is resolved to
   a filesystem path at request time via :func:`resolve_ca_path`.

3. **nginx reverse-proxy host state** — when ``web.https_enabled`` is set,
   nginx-light terminates TLS on port 443 (and serves port 80, redirecting
   or proxying per ``web.redirect_http_to_https``) in front of Flask.  The
   host-side convergence (site file, symlinks, service state, the 80→8080
   iptables rule) lives in ONE place — ``scripts/nginx_apply.sh`` — which
   this module invokes as root (via ``systemd-run`` when called from the
   hardened backend service) and ``scripts/reconcile.sh`` invokes on every
   install/update through :func:`main`.  Nothing in this module writes to
   ``/etc`` directly.

Certificate crypto (``cryptography``) is imported lazily: a missing install
degrades the feature with a clear error (raised as :class:`SSLManagerError`)
instead of crashing the backend at import time.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from metixel.shared.paths import data_dir, install_root
from metixel.shared.subprocess import run_cmd

if TYPE_CHECKING:
    from metixel.backend.state import StateManager

logger = logging.getLogger(__name__)


#: Raised for user-facing failures (bad upload, missing dependency, …).
#: Routes translate this into a 400 with the message intact.
class SSLManagerError(RuntimeError):
    """A recoverable, user-facing SSL/TLS configuration error."""


#: Accepted shape of a CA certificate name (also the on-disk stem).
#: Excludes path separators and ``..`` by construction — names build file
#: paths under the CA directory.
_CA_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

#: Subdirectory (under the data dir) holding uploaded CA certificates.
_CA_SUBDIR = Path("certs") / "ca"

#: Validity of an auto-generated self-signed certificate (days).  Long on
#: purpose: a LAN frame cert that expires mid-slideshow is a support call.
_SELF_SIGNED_VALIDITY_DAYS = 3650

#: Warn when a certificate expires within this many days.
_EXPIRY_WARNING_DAYS = 30

#: Serialises ``apply_host_state`` calls so two concurrent API requests
#: cannot race the same ``metixel-ssl-apply`` systemd transient unit.
_apply_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Module-level helpers (used by the syncers — no StateManager required)
# ---------------------------------------------------------------------------


def ca_dir() -> Path:
    """Return the directory holding uploaded CA certificates."""
    return data_dir() / _CA_SUBDIR


def sanitize_ca_name(raw: str) -> str | None:
    """Normalise a user-supplied CA name, returning ``None`` if unusable.

    Strips any directory component and file extension, replaces characters
    outside ``[A-Za-z0-9._-]`` with ``-``, and enforces :data:`_CA_NAME_RE`.
    """
    stem = Path(str(raw).replace("\\", "/")).stem
    stem = re.sub(r"[^A-Za-z0-9._-]", "-", stem).strip("-") or ""
    if not _CA_NAME_RE.match(stem):
        return None
    return stem


def resolve_ca_path(name: str | None) -> str | None:
    """Resolve a CA certificate *name* (sync config value) to a file path.

    Returns ``None`` when no name is set, the name is invalid, or the file
    is missing — callers then fall back to system trust verification.
    """
    if not name or not isinstance(name, str):
        return None
    if not _CA_NAME_RE.match(name):
        return None
    path = ca_dir() / f"{name}.pem"
    return str(path) if path.is_file() else None


def _crypto() -> tuple[Any, ...]:
    """Import the ``cryptography`` pieces used here, or raise clearly.

    Lazy on purpose: the backend must boot (and reconcile must be able to
    import this module) even where the pip dependency is momentarily absent
    — only certificate operations need it.
    """
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
    except ImportError as exc:  # pragma: no cover - depends on env
        raise SSLManagerError(
            "The 'cryptography' package is required for certificate operations. "
            "It installs automatically with the next update "
            "(requirements-pip.txt) — or run: pip install cryptography"
        ) from exc
    return x509, hashes, serialization, ec, NameOID


def _as_utc(dt: datetime) -> datetime:
    """Normalise a certificate datetime to aware UTC (older cryptography
    returns naive values; >= 42 returns aware ones)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _lan_ip() -> str | None:
    """Best-effort primary LAN IPv4 address, for the certificate SANs.

    Uses a connected UDP socket (no packet is sent — the kernel just picks
    the route), so it works offline-free and never touches the network.
    """
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(0.5)
        sock.connect(("8.8.8.8", 80))
        return str(sock.getsockname()[0])
    except OSError:
        return None
    finally:
        if sock is not None:
            sock.close()


# ---------------------------------------------------------------------------
# SSLManager
# ---------------------------------------------------------------------------


class SSLManager:
    """Certificate lifecycle, CA trust store and nginx host-state control.

    Args:
        state: The shared StateManager (web-API path).  ``None`` is allowed
            for the root/reconcile path (:func:`main`), which reads
            ``config.json`` directly and never writes through the state
            manager.
    """

    def __init__(self, state: StateManager | None = None) -> None:
        self._state = state
        # Async host-state application (see apply_host_state_async): the
        # toggling HTTP request must be answered BEFORE /etc and iptables move
        # underneath it, so applies run on a background thread — serialised
        # (the systemd-run unit name is fixed) and joinable for tests.
        self._apply_lock = threading.Lock()
        self._apply_threads: list[threading.Thread] = []
        self._apply_threads_lock = threading.Lock()

    # -- Config access -------------------------------------------------------

    def _web(self) -> dict[str, Any]:
        """Return the ``web`` config section (defaults-filled)."""
        if self._state is not None:
            return self._state.config.web
        # Root / reconcile path: read the file directly, read-only.
        path = data_dir() / "config.json"
        defaults = {
            "https_enabled": False,
            "redirect_http_to_https": False,
            "ssl_cert_path": "certs/server.crt",
            "ssl_key_path": "certs/server.key",
            "ssl_cert_cn": "metixel.local",
            "port": 8080,
        }
        try:
            with open(path, encoding="utf-8") as fh:
                loaded = json.load(fh)
            web = loaded.get("web") if isinstance(loaded, dict) else None
            if isinstance(web, dict):
                defaults.update({k: v for k, v in web.items() if v is not None})
        except (OSError, json.JSONDecodeError):
            pass
        return defaults

    # -- Paths ---------------------------------------------------------------

    def cert_path(self) -> Path:
        """Absolute path of the dashboard server certificate.

        The configured value is re-validated here even though
        ``Config.update`` already sanitises it: ``config.json`` can also be
        hand-edited, and this path feeds filesystem writes — anything
        absolute or containing ``..`` falls back to the default.
        """
        return self._safe_cert_key_path(self._web().get("ssl_cert_path"), "certs/server.crt")

    def key_path(self) -> Path:
        """Absolute path of the dashboard server private key (see :meth:`cert_path`)."""
        return self._safe_cert_key_path(self._web().get("ssl_key_path"), "certs/server.key")

    @staticmethod
    def _safe_cert_key_path(raw: Any, default: str) -> Path:
        """Resolve a configured cert/key path, rejecting anything escaping the data dir.

        Same conservative test as ``Config._valid_rel_path`` and
        ``scripts/nginx_apply.sh``: absolute paths and any ``..`` are
        refused, so a hand-edited config.json cannot redirect the cert/key
        writes outside the data directory.
        """
        raw_s = raw.strip() if isinstance(raw, str) else ""
        if not raw_s or raw_s.startswith("/") or ".." in raw_s:
            if raw_s:
                logger.warning("Ignoring unsafe ssl path %r — falling back to %s", raw, default)
            return data_dir() / Path(default)
        return data_dir() / Path(raw_s)

    # -- Certificate inspection ----------------------------------------------

    def server_cert_info(self) -> dict[str, Any] | None:
        """Parsed information about the configured server certificate.

        Returns ``None`` when the certificate file does not exist.  Never
        raises for a present-but-unparseable cert (reports ``error``).
        """
        path = self.cert_path()
        if not path.is_file():
            return None
        try:
            return self.inspect_cert_file(path)
        except SSLManagerError as exc:
            return {"exists": True, "path": str(path), "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - defensive, UI must not 500
            return {"exists": True, "path": str(path), "error": f"Unparseable certificate: {exc}"}

    def inspect_cert_file(self, path: Path) -> dict[str, Any]:
        """Parse a PEM certificate file into an info dict."""
        x509, _hashes, serialization, _ec, _name_oid = _crypto()
        pem = path.read_bytes()
        cert = x509.load_pem_x509_certificate(pem)
        info = self._cert_info(cert)
        info["exists"] = True
        info["path"] = str(path)
        # Best-effort: does the configured key match?
        key_file = self.key_path()
        if key_file.is_file() and path == self.cert_path():
            info["key_matches"] = self._key_matches(cert, key_file)
        return info

    @staticmethod
    def _cert_info(cert: Any) -> dict[str, Any]:
        """Shared certificate → info-dict conversion."""
        x509, _hashes, _serialization, _ec, name_oid = _crypto()
        # ``*_utc`` properties exist on cryptography >= 42; older releases
        # only have the (naive) ``not_valid_*`` ones — normalise either way.
        not_before = getattr(cert, "not_valid_before_utc", None)
        if not_before is None:
            not_before = _as_utc(cert.not_valid_before)
        not_after = getattr(cert, "not_valid_after_utc", None)
        if not_after is None:
            not_after = _as_utc(cert.not_valid_after)
        now = datetime.now(UTC)
        days_left = (not_after - now).days

        # Self-signed = subject == issuer AND the signature verifies against
        # the certificate's own public key.
        self_signed = False
        if cert.subject == cert.issuer:
            try:
                cert.verify_directly_issued_by(cert)
                self_signed = True
            except Exception:  # noqa: BLE001 - any failure means "not self-signed"
                self_signed = False

        san: list[str] = []
        try:
            ext = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
            san.extend(ext.value.get_values_for_type(x509.DNSName))
            san.extend(str(ip) for ip in ext.value.get_values_for_type(x509.IPAddress))
        except x509.ExtensionNotFound:
            pass

        warnings: list[str] = []
        if days_left < 0:
            warnings.append("Certificate has EXPIRED")
        elif days_left <= _EXPIRY_WARNING_DAYS:
            warnings.append(f"Certificate expires in {days_left} day(s)")
        if self_signed:
            warnings.append("Self-signed certificate — browsers will show a warning")

        cn = ""
        with contextlib.suppress(IndexError):
            cn = cert.subject.get_attributes_for_oid(name_oid.COMMON_NAME)[0].value

        return {
            "subject": cert.subject.rfc4514_string(),
            "common_name": cn,
            "issuer": cert.issuer.rfc4514_string(),
            "not_before": not_before.isoformat(),
            "not_after": not_after.isoformat(),
            "days_left": days_left,
            "expired": days_left < 0,
            "self_signed": self_signed,
            "san": san,
            "warnings": warnings,
        }

    @staticmethod
    def _key_matches(cert: Any, key_file: Path) -> bool:
        """Whether *key_file* is the private key belonging to *cert*."""
        _x509, _hashes, serialization, _ec, _oid = _crypto()
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

        try:
            key = serialization.load_pem_private_key(key_file.read_bytes(), password=None)
            cert_der = cert.public_key().public_bytes(
                Encoding.DER, PublicFormat.SubjectPublicKeyInfo
            )
            key_der = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
            return bool(cert_der == key_der)
        except Exception:  # noqa: BLE001 - unreadable/mismatched key
            return False

    # -- Certificate generation ----------------------------------------------

    def ensure_server_cert(self) -> dict[str, Any]:
        """Generate the self-signed server certificate if it is missing.

        Called by ``POST /api/ssl/enable`` before the nginx state is applied
        (nginx cannot start without a cert/key pair).  A VALID existing pair
        is never touched — use :meth:`generate_self_signed` to replace.  A
        half-installed or unparseable pair is unusable, so it is replaced,
        but loudly logged (the explicit generate button confirms first; this
        path cannot).
        """
        cert_exists = self.cert_path().is_file()
        key_exists = self.key_path().is_file()
        if cert_exists and key_exists:
            info = self.server_cert_info() or {}
            if "error" not in info:
                return info
            logger.warning(
                "Server certificate pair at %s failed validation (%s) — "
                "replacing with a fresh self-signed pair",
                self.cert_path(),
                info.get("error", "unknown error"),
            )
        elif cert_exists or key_exists:
            logger.warning(
                "Server certificate pair is incomplete (%s present, %s missing) — "
                "generating a fresh pair",
                "cert" if cert_exists else "key",
                "key" if cert_exists else "cert",
            )
        return self.generate_self_signed()

    def generate_self_signed(self, cn: str | None = None) -> dict[str, Any]:
        """Generate a fresh self-signed certificate + key and install them.

        SANs cover the CN (when it is a DNS name), ``localhost``, the
        loopback addresses, the device hostname (bare and ``.local``) and
        the current LAN address, so the cert stays valid however the frame
        is reached.  Existing files are replaced atomically.
        """
        x509, hashes, serialization, ec, name_oid = _crypto()

        cn = (cn or self._web().get("ssl_cert_cn") or "metixel.local").strip()
        if not cn:
            cn = "metixel.local"

        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(name_oid.COMMON_NAME, cn)])

        dns_names: list[str] = []
        ip_names: list[Any] = []
        try:
            ip_names.append(ipaddress.ip_address(cn))
        except ValueError:
            dns_names.append(cn)
        for extra in ("localhost", socket.gethostname(), f"{socket.gethostname()}.local"):
            if extra and extra not in dns_names:
                dns_names.append(extra)
        for ip_str in ("127.0.0.1", "::1"):
            ip_names.append(ipaddress.ip_address(ip_str))
        lan = _lan_ip()
        if lan:
            with contextlib.suppress(ValueError):
                ip_names.append(ipaddress.ip_address(lan))

        now = datetime.now(UTC)
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=_SELF_SIGNED_VALIDITY_DAYS))
            .add_extension(
                x509.SubjectAlternativeName(
                    [x509.DNSName(n) for n in dns_names] + [x509.IPAddress(i) for i in ip_names]
                ),
                critical=False,
            )
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(key, hashes.SHA256())
        )

        cert_pem = cert.public_bytes(serialization.Encoding.PEM)
        key_pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
        self._write_cert_pair(cert_pem, key_pem)
        logger.info(
            "Generated self-signed certificate (CN=%s, %d days)",
            cn,
            _SELF_SIGNED_VALIDITY_DAYS,
        )
        info = self.server_cert_info() or {}
        info.pop("error", None)
        return info

    def validate_cert_pair(self, cert_pem: bytes, key_pem: bytes) -> dict[str, Any]:
        """Validate an uploaded certificate/key pair.

        Returns ``{"valid": bool, "errors": [...], "warnings": [...],
        "info": {...}}``.  Errors are fatal (the upload is rejected);
        warnings (expired, self-signed, expiring soon) are informational.
        """
        x509, _hashes, serialization, _ec, _oid = _crypto()

        errors: list[str] = []
        warnings: list[str] = []

        try:
            cert = x509.load_pem_x509_certificate(cert_pem)
        except Exception as exc:  # noqa: BLE001
            raise SSLManagerError(f"Could not parse the certificate PEM: {exc}") from exc

        try:
            key = serialization.load_pem_private_key(key_pem, password=None)
        except Exception as exc:  # noqa: BLE001
            raise SSLManagerError(
                f"Could not parse the private key PEM (encrypted keys are not supported): {exc}"
            ) from exc

        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

        try:
            cert_der = cert.public_key().public_bytes(
                Encoding.DER, PublicFormat.SubjectPublicKeyInfo
            )
            key_der = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
        except Exception as exc:  # noqa: BLE001
            raise SSLManagerError(f"Could not compare certificate and key: {exc}") from exc
        if cert_der != key_der:
            errors.append("The certificate and private key do not match")

        info = self._cert_info(cert)
        warnings.extend(info.pop("warnings", []))

        return {
            "valid": not errors,
            "errors": errors,
            "warnings": warnings,
            "info": info,
        }

    def install_server_cert(self, cert_pem: bytes, key_pem: bytes) -> dict[str, Any]:
        """Write an uploaded cert/key pair to the configured paths (atomic).

        The private key is written mode 0600 owned by the service user; the
        certificate 0644.  nginx's master process reads the key as root
        before dropping privileges, so 0600 is sufficient.
        """
        result = self.validate_cert_pair(cert_pem, key_pem)
        if not result["valid"]:
            raise SSLManagerError("; ".join(result["errors"]))
        self._write_cert_pair(cert_pem, key_pem)
        logger.info(
            "Installed uploaded server certificate (CN=%s)", result["info"].get("common_name")
        )
        return result

    def _write_cert_pair(self, cert_pem: bytes, key_pem: bytes) -> None:
        """Atomically write the cert/key pair with safe permissions."""
        cert_path = self.cert_path()
        key_path = self.key_path()
        cert_path.parent.mkdir(parents=True, exist_ok=True)
        key_path.parent.mkdir(parents=True, exist_ok=True)

        tmp_cert = cert_path.with_name(cert_path.name + ".tmp")
        tmp_key = key_path.with_name(key_path.name + ".tmp")
        try:
            tmp_cert.write_bytes(cert_pem)
            os.chmod(tmp_cert, 0o644)
            tmp_key.write_bytes(key_pem)
            os.chmod(tmp_key, 0o600)
            os.replace(tmp_cert, cert_path)
            os.replace(tmp_key, key_path)
        finally:
            for tmp in (tmp_cert, tmp_key):
                with contextlib.suppress(OSError):
                    tmp.unlink(missing_ok=True)

    # -- CA certificate store --------------------------------------------------

    def list_ca_certs(self) -> list[dict[str, Any]]:
        """Return info dicts for every uploaded CA certificate, sorted by name."""
        directory = ca_dir()
        if not directory.is_dir():
            return []
        out: list[dict[str, Any]] = []
        for path in sorted(directory.glob("*.pem")):
            entry: dict[str, Any] = {"name": path.stem, "file": str(path)}
            try:
                info = self.inspect_cert_file(path)
                entry.update({k: v for k, v in info.items() if k not in ("path", "key_matches")})
            except Exception as exc:  # noqa: BLE001 - keep listing usable
                entry["error"] = f"Unparseable certificate: {exc}"
            out.append(entry)
        return out

    def add_ca_cert(self, name: str, pem: bytes) -> dict[str, Any]:
        """Validate and store an uploaded CA certificate under *name*.

        Replaces any existing CA with the same name.  Returns the stored
        cert's info dict.
        """
        x509, _hashes, _serialization, _ec, _oid = _crypto()
        # Path separators and leading dots are rejected outright — a name
        # builds a file path under the CA directory, so "../etc" must never
        # reach the filesystem even after sanitising.  Everything else is
        # normalised (spaces etc. become dashes).
        raw = str(name)
        if not raw or "/" in raw or "\\" in raw or raw.startswith("."):
            raise SSLManagerError(
                "Invalid certificate name — use letters, numbers, dots, dashes or underscores"
            )
        clean = sanitize_ca_name(raw)
        if not clean:
            raise SSLManagerError(
                "Invalid certificate name — use letters, numbers, dots, dashes or underscores"
            )
        try:
            cert = x509.load_pem_x509_certificate(pem)
        except Exception as exc:  # noqa: BLE001
            raise SSLManagerError(f"Could not parse the CA certificate PEM: {exc}") from exc

        directory = ca_dir()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{clean}.pem"
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(pem)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)

        info = self._cert_info(cert)
        info["name"] = clean
        info["file"] = str(path)
        logger.info("Stored CA certificate '%s' (subject=%s)", clean, info.get("subject"))
        return info

    def remove_ca_cert(self, name: str) -> bool:
        """Delete the CA certificate *name*; returns whether a file was removed.

        Any sync source still selecting this CA is reset to system-default
        verification (reported by the route so the UI can say so).
        """
        if not name or not _CA_NAME_RE.match(name):
            return False
        path = ca_dir() / f"{name}.pem"
        try:
            path.unlink()
        except OSError:
            return False
        logger.info("Removed CA certificate '%s'", name)
        return True

    def ca_references(self, name: str) -> list[str]:
        """Return the sync sources whose config currently selects CA *name*."""
        if self._state is None:
            return []
        refs: list[str] = []
        sync = self._state.config.sync
        if sync.get("immich", {}).get("ssl_ca_cert") == name:
            refs.append("immich")
        if sync.get("google_photos", {}).get("ssl_ca_cert") == name:
            refs.append("google_photos")
        return refs

    def clear_ca_references(self, name: str) -> list[str]:
        """Reset every sync source selecting CA *name* to system default."""
        refs = self.ca_references(name)
        if self._state is None or not refs:
            return refs
        if "immich" in refs:
            self._state.update_config("sync", {"immich": {"ssl_ca_cert": ""}})
        if "google_photos" in refs:
            self._state.update_config("sync", {"google_photos": {"ssl_ca_cert": ""}})
        return refs

    # -- nginx status (read-only) ------------------------------------------------

    def nginx_status(self) -> dict[str, Any]:
        """Read-only nginx state for the dashboard (never raises)."""
        # /usr/sbin is not on PATH under systemd (see reconcile.sh §6), so
        # probe the binary file directly as well as PATH.
        installed = bool(shutil.which("nginx")) or Path("/usr/sbin/nginx").is_file()
        active = False
        site_enabled = False
        # Status must never raise — a missing systemctl is just "inactive".
        with contextlib.suppress(Exception):  # noqa: BLE001
            active = run_cmd(["systemctl", "is-active", "nginx"], timeout=10).returncode == 0
        with contextlib.suppress(OSError):
            site_enabled = Path("/etc/nginx/sites-enabled/metixel").exists()
        return {"installed": installed, "active": active, "site_enabled": site_enabled}

    # -- Host-state convergence ---------------------------------------------------

    @staticmethod
    def nginx_apply_script() -> Path:
        """Path to ``scripts/nginx_apply.sh`` inside the running release.

        ``ssl_manager.py`` lives at ``<release>/src/metixel/backend/``, so
        the release root is three parents up — which resolves through the
        ``live`` symlink exactly like the rest of the app's code.
        """
        return Path(__file__).resolve().parents[3] / "scripts" / "nginx_apply.sh"

    def apply_host_state(self, *, dry_run: bool = False, offline: bool = False) -> dict[str, Any]:
        """Converge nginx + iptables host state to ``config.json``.

        Delegates everything to ``scripts/nginx_apply.sh`` — the single
        definition of the nginx host state (also invoked by
        ``scripts/reconcile.sh`` on every install/update).  From the backend
        service this must escape the hardened mount namespace
        (``ProtectSystem=full`` → ``/etc`` read-only), so it runs through
        ``sudo -n systemd-run`` — the same mechanism the device-password and
        dependency self-heal paths use.  When this process is ALREADY root
        (the ``python3 -m metixel.backend.ssl_manager`` entry point invoked
        by reconcile.sh), the script runs directly.

        Returns ``{"ok": bool, "output": str}``.
        """
        script = self.nginx_apply_script()
        if not script.is_file():
            return {"ok": False, "output": "", "error": f"nginx_apply.sh not found at {script}"}

        cmd: list[str] = ["/bin/bash", str(script)]
        if dry_run:
            cmd.append("--dry-run")
        if offline:
            cmd.append("--offline")

        env = dict(os.environ)
        env["METIXEL_INSTALL_ROOT"] = str(install_root())

        with _apply_lock:
            if os.geteuid() == 0:
                result = run_cmd(cmd, timeout=120, env=env)
            else:
                result = run_cmd(
                    [
                        "sudo",
                        "-n",
                        "systemd-run",
                        "--wait",
                        "--collect",
                        "--pipe",
                        "--unit=metixel-ssl-apply",
                        f"--setenv=METIXEL_INSTALL_ROOT={install_root()}",
                        *cmd,
                    ],
                    timeout=150,
                )

        output = (result.stdout or "") + (result.stderr or "")
        ok = result.returncode == 0
        if not ok:
            logger.error(
                "nginx_apply.sh failed (rc=%d): %s",
                result.returncode,
                output.strip()[-400:],
            )
        return {"ok": ok, "output": output, "returncode": result.returncode}

    #: Grace period (seconds) before an ASYNC apply touches host state.  The
    #: HTTP response that triggered a toggle is flushed on the very connection
    #: the toggle is about to reconfigure — port 80 is either the DNAT redirect
    #: (HTTPS off) or the nginx listener (HTTPS on), and the apply deletes /
    #: stops exactly one of them.  Tearing that path down while the response is
    #: still in flight black-holes the reply (verified on-device: an enable
    #: POST over :80 hung until timeout while the server had already converged).
    #: The delay guarantees the response has left before /etc and iptables
    #: move underneath it.
    _APPLY_START_DELAY_S = 1.0

    def apply_host_state_async(self, *, dry_run: bool = False, offline: bool = False) -> None:
        """Schedule :meth:`apply_host_state` on a daemon thread.

        Routes use this so the HTTP response is flushed BEFORE the host state
        moves — see :attr:`_APPLY_START_DELAY_S`.  Applies are serialised by
        ``_apply_lock`` (the systemd-run unit name is fixed, so two concurrent
        applies would collide), and :meth:`wait_for_pending_applies` lets
        tests join them.  A failed or raising apply is logged, never re-raised.
        """

        def _run() -> None:
            try:
                time.sleep(self._APPLY_START_DELAY_S)
                with self._apply_lock:
                    result = self.apply_host_state(dry_run=dry_run, offline=offline)
                    if not result.get("ok"):
                        logger.error(
                            "Async nginx/HTTPS apply failed (rc=%s): %s",
                            result.get("returncode"),
                            (result.get("output") or "").strip()[-400:],
                        )
            except Exception:  # noqa: BLE001 - a background apply must never kill the process
                logger.exception("Async nginx/HTTPS apply raised")
            finally:
                with self._apply_threads_lock:
                    current = threading.current_thread()
                    if current in self._apply_threads:
                        self._apply_threads.remove(current)

        thread = threading.Thread(target=_run, name="metixel-nginx-apply", daemon=True)
        with self._apply_threads_lock:
            self._apply_threads.append(thread)
        thread.start()

    def wait_for_pending_applies(self, timeout: float = 20.0) -> bool:
        """Join every in-flight async apply; ``False`` if one outlived *timeout*.

        Test seam: the routes answer before the apply runs, so assertions about
        converged host state need to wait for it.
        """
        deadline = time.monotonic() + timeout
        with self._apply_threads_lock:
            threads = list(self._apply_threads)
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                return False
        return True


# ---------------------------------------------------------------------------
# Manual diagnostic entry point
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """Print the nginx/HTTPS host-state convergence report — run as root.

    Manual diagnostic entry point for on-device debugging:

        PYTHONPATH=<release>/src sudo python3 -m metixel.backend.ssl_manager

    Nothing in the normal flow calls this: ``scripts/reconcile.sh`` §11
    invokes ``scripts/nginx_apply.sh`` directly (no Python needed during
    provisioning), and the backend applies host state through
    :meth:`SSLManager.apply_host_state`.  This exists so an operator can see
    exactly what the converger would do — or did — from a shell.

    Prints the underlying script's change report (``+``/``=``/``!`` lines).
    Exit 0 = converged (warnings included), 1 = a change could not be
    applied.
    """
    args = list(argv if argv is not None else sys.argv[1:])
    dry_run = "--dry-run" in args
    offline = "--offline" in args

    manager = SSLManager(state=None)
    result = manager.apply_host_state(dry_run=dry_run, offline=offline)
    output = (result.get("output") or "").strip()
    if output:
        for line in output.splitlines():
            print(f"  {line}")
    if not result.get("ok"):
        print("  ! FAILED: nginx/HTTPS host state could not be applied", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
