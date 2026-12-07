# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""HTTPS / certificate endpoints for the web dashboard.

Owned by System → Security → HTTPS.  Two flavours of TLS live here:

* **Inbound** — the dashboard's own server certificate + the nginx reverse
  proxy that presents it (``web.https_enabled`` and friends).  Enabling
  auto-generates a self-signed certificate when none exists; users may
  upload their own pair (file or pasted PEM) instead.
* **Outbound** — user-uploaded CA certificates that sync sources (Immich,
  Google Photos) can select to trust a self-signed / private-CA server.

Host-side effects (nginx site, symlinks, service, the 80→8080 iptables
redirect) are delegated to ``scripts/nginx_apply.sh`` through
:class:`metixel.backend.ssl_manager.SSLManager` — the single owner of that
state, also invoked by ``scripts/reconcile.sh`` on every update.

Every route here sits behind the standard web-password auth gate (none of
these paths are auth-exempt).
"""

from __future__ import annotations

import logging

from flask import Blueprint, current_app, jsonify, request

from metixel.backend.ssl_manager import SSLManager, SSLManagerError
from metixel.backend.web.helpers import get_body, jsonify_error

logger = logging.getLogger(__name__)

ssl_bp = Blueprint("ssl", __name__)

# Certificates, keys, and CA bundles are small by nature (a full chain is a
# few KiB).  The global MAX_CONTENT_LENGTH is far larger because of media
# uploads, so without this cap a huge body would be buffered into RAM before
# any X.509 parsing rejects it.
_MAX_PEM_UPLOAD_BYTES = 256 * 1024


def _pem_body_too_large() -> bool:
    length = request.content_length
    return length is not None and length > _MAX_PEM_UPLOAD_BYTES


def _manager() -> SSLManager:
    """Return the shared SSLManager for the current Flask app."""
    manager = current_app.config.get("METIXEL_SSL")
    if manager is None:
        manager = SSLManager(current_app.config["METIXEL_STATE"])
        current_app.config["METIXEL_SSL"] = manager
    return manager


def _status_payload() -> dict:
    """Build the ``/api/ssl/status`` response."""
    state = current_app.config["METIXEL_STATE"]
    manager = _manager()
    web = state.config.web
    nginx = manager.nginx_status()
    cert = manager.server_cert_info()
    return {
        "https_enabled": bool(web.get("https_enabled", False)),
        "redirect_http_to_https": bool(web.get("redirect_http_to_https", False)),
        "cert_cn": web.get("ssl_cert_cn", "metixel.local"),
        "nginx": nginx,
        "cert": cert,
    }


def _pem_from_request(field_name: str) -> bytes | None:
    """Extract PEM bytes from a multipart file field or a JSON body field.

    The UI offers both upload modes (answer to "file upload or paste PEM"):
    ``multipart/form-data`` with a file part, or ``application/json`` with
    ``<field_name>_pem`` / ``<field_name>`` holding the pasted text.
    """
    file = request.files.get(field_name)
    if file is not None and file.filename:
        data = file.read()
        if data:
            return bytes(data)
    body = request.get_json(silent=True)
    if isinstance(body, dict):
        for key in (f"{field_name}_pem", field_name):
            value = body.get(key)
            if isinstance(value, str) and value.strip():
                return value.encode("utf-8")
    return None


# ── Status ───────────────────────────────────────────────────────────────────


@ssl_bp.route("/status", methods=["GET"])
def ssl_status():
    """Current HTTPS state: enabled flag, nginx state, server cert info."""
    try:
        return jsonify(_status_payload())
    except SSLManagerError as exc:
        return jsonify_error(str(exc), 500)


# ── Enable / disable / redirect ──────────────────────────────────────────────


@ssl_bp.route("/enable", methods=["POST"])
def enable_https():
    """Enable HTTPS: ensure a certificate exists, then converge nginx.

    Body (optional JSON): ``{"redirect_http_to_https": bool}``.

    Order matters: the certificate is generated BEFORE the config is saved
    and the host state applied — nginx cannot start without a cert/key pair,
    and a failed generation must not leave ``https_enabled=true`` behind.
    """
    state = current_app.config["METIXEL_STATE"]
    manager = _manager()
    body = get_body()
    redirect = body.get("redirect_http_to_https")
    if redirect is None:
        redirect = bool(state.config.web.get("redirect_http_to_https", False))
    if not isinstance(redirect, bool):
        return jsonify_error("'redirect_http_to_https' must be a boolean", 400)

    try:
        # Generates a self-signed pair when none exists — nginx cannot start
        # without one, and a failed generation must not save the config.
        manager.ensure_server_cert()
    except SSLManagerError as exc:
        return jsonify_error(str(exc), 500)

    state.update_config("web", {"https_enabled": True, "redirect_http_to_https": redirect})

    result = manager.apply_host_state()
    if not result.get("ok"):
        return (
            jsonify(
                {
                    "status": "partial",
                    "message": (
                        "HTTPS is configured, but the nginx proxy could not be applied. "
                        "Check that nginx-light is installed (System → Updates installs "
                        "it on the next update)."
                    ),
                    "detail": (result.get("output") or "").strip()[-500:],
                }
            ),
            500,
        )
    logger.info("HTTPS enabled (redirect=%s)", redirect)
    return jsonify({"status": "ok", **_status_payload(), "apply_output": result.get("output", "")})


@ssl_bp.route("/disable", methods=["POST"])
def disable_https():
    """Disable HTTPS: stop nginx and restore the plain 80→8080 redirect."""
    state = current_app.config["METIXEL_STATE"]
    manager = _manager()

    state.update_config("web", {"https_enabled": False})
    result = manager.apply_host_state()
    if not result.get("ok"):
        return (
            jsonify(
                {
                    "status": "partial",
                    "message": (
                        "HTTPS was disabled in the configuration, but the host state "
                        "could not be fully converged (nginx may still be running)."
                    ),
                    "detail": (result.get("output") or "").strip()[-500:],
                }
            ),
            500,
        )
    logger.info("HTTPS disabled")
    return jsonify({"status": "ok", **_status_payload(), "apply_output": result.get("output", "")})


@ssl_bp.route("/redirect", methods=["POST"])
def set_redirect():
    """Toggle the HTTP→HTTPS redirect (both ports stay open either way).

    Body (JSON): ``{"enabled": bool}``.  Requires HTTPS to be enabled.
    """
    state = current_app.config["METIXEL_STATE"]
    manager = _manager()
    body = get_body()
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        return jsonify_error("'enabled' must be a boolean", 400)
    if not state.config.web.get("https_enabled", False):
        return jsonify_error("Enable HTTPS before changing the redirect", 400)

    state.update_config("web", {"redirect_http_to_https": enabled})
    result = manager.apply_host_state()
    if not result.get("ok"):
        return (
            jsonify(
                {
                    "status": "partial",
                    "message": "Redirect saved, but nginx could not be reloaded.",
                    "detail": (result.get("output") or "").strip()[-500:],
                }
            ),
            500,
        )
    logger.info("HTTP→HTTPS redirect set to %s", enabled)
    return jsonify({"status": "ok", **_status_payload()})


# ── Server certificate management ────────────────────────────────────────────


@ssl_bp.route("/generate", methods=["POST"])
def generate_cert():
    """(Re)generate the self-signed server certificate.

    Body (optional JSON): ``{"cn": "metixel.local"}`` — the Common Name;
    defaults to ``web.ssl_cert_cn``.  Replaces any existing pair (the UI
    confirms first).  If HTTPS is enabled, nginx is reloaded afterwards.
    """
    state = current_app.config["METIXEL_STATE"]
    manager = _manager()
    body = get_body()
    cn = body.get("cn")
    if cn is not None and (not isinstance(cn, str) or not cn.strip()):
        return jsonify_error("'cn' must be a non-empty string", 400)

    try:
        cert = manager.generate_self_signed(cn=cn.strip() if isinstance(cn, str) else None)
    except SSLManagerError as exc:
        return jsonify_error(str(exc), 400)

    # Persist the CN so the next auto-generation uses it too.
    if isinstance(cn, str) and cn.strip():
        state.update_config("web", {"ssl_cert_cn": cn.strip()})

    if state.config.web.get("https_enabled", False):
        manager.apply_host_state()
    logger.info("Regenerated self-signed certificate (CN=%s)", cert.get("common_name"))
    return jsonify({"status": "ok", "cert": cert, **_status_payload()})


@ssl_bp.route("/upload-cert", methods=["POST"])
def upload_cert():
    """Upload a server certificate + private key (file or pasted PEM).

    Multipart: ``cert`` + ``key`` file parts.  JSON: ``cert_pem`` + ``key_pem``.
    The pair is validated (must match; encrypted keys rejected); expiry and
    self-signed status come back as non-fatal warnings.  Replaces the current
    pair and reloads nginx when HTTPS is enabled.
    """
    if _pem_body_too_large():
        return jsonify_error("Certificate upload too large (max 256 KiB)", 413)

    state = current_app.config["METIXEL_STATE"]
    manager = _manager()
    cert_pem = _pem_from_request("cert")
    key_pem = _pem_from_request("key")
    if cert_pem is None or key_pem is None:
        return jsonify_error(
            "Provide both the certificate and the private key "
            "(files 'cert' + 'key', or JSON 'cert_pem' + 'key_pem')",
            400,
        )

    try:
        result = manager.install_server_cert(cert_pem, key_pem)
    except SSLManagerError as exc:
        return jsonify_error(str(exc), 400)

    if state.config.web.get("https_enabled", False):
        manager.apply_host_state()
    logger.info("Uploaded server certificate (CN=%s)", result["info"].get("common_name"))
    return jsonify(
        {
            "status": "ok",
            "cert": result["info"],
            "warnings": result["warnings"],
            **_status_payload(),
        }
    )


# ── Trusted CA certificates (outbound TLS) ───────────────────────────────────


@ssl_bp.route("/ca-list", methods=["GET"])
def ca_list():
    """List uploaded CA certificates (name, subject, expiry)."""
    try:
        return jsonify({"ca_certs": _manager().list_ca_certs()})
    except SSLManagerError as exc:
        return jsonify_error(str(exc), 500)


@ssl_bp.route("/ca-upload", methods=["POST"])
def ca_upload():
    """Upload a CA certificate to trust for outbound HTTPS sources.

    Multipart: ``file`` part + optional ``name`` form field.  JSON:
    ``{"name": "...", "pem": "..."}``.  The name defaults to the file's
    stem; it identifies the cert in the per-source dropdowns (Immich /
    Google Photos).  Re-uploading the same name replaces the certificate.
    """
    if _pem_body_too_large():
        return jsonify_error("CA certificate upload too large (max 256 KiB)", 413)

    manager = _manager()
    name: str | None = None
    pem: bytes | None = None

    file = request.files.get("file")
    if file is not None and file.filename:
        pem = file.read() or None
        form_name = request.form.get("name", "")
        name = form_name if isinstance(form_name, str) and form_name.strip() else file.filename
    body = request.get_json(silent=True)
    if isinstance(body, dict):
        raw_name = body.get("name")
        raw_pem = body.get("pem")
        if isinstance(raw_name, str) and raw_name.strip():
            name = raw_name.strip()
        if isinstance(raw_pem, str) and raw_pem.strip():
            pem = raw_pem.encode("utf-8")

    if pem is None:
        return jsonify_error("Provide the certificate (file part 'file', or JSON 'pem')", 400)
    if not name:
        return jsonify_error("Provide a name for the certificate", 400)

    try:
        info = manager.add_ca_cert(name, pem)
    except SSLManagerError as exc:
        return jsonify_error(str(exc), 400)
    logger.info("Uploaded CA certificate '%s'", info.get("name"))
    return jsonify({"status": "ok", "ca_cert": info})


@ssl_bp.route("/ca/<name>", methods=["DELETE"])
def ca_delete(name: str):
    """Delete an uploaded CA certificate.

    Sources still selecting it fall back to system-default verification —
    the sources that were reset are reported so the UI can say so.
    """
    manager = _manager()
    if not manager.remove_ca_cert(name):
        return jsonify_error(f"No CA certificate named '{name}'", 404)
    cleared = manager.clear_ca_references(name)
    return jsonify({"status": "ok", "cleared_references": cleared})
