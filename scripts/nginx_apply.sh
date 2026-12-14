#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
#
# Metixel Photoframe — nginx / HTTPS reverse-proxy host state.
#
# WHY THIS EXISTS
# ---------------
# This is the SINGLE definition of the nginx host state for the dashboard's
# HTTPS support (System → Security → HTTPS in the web UI).  Two callers, one
# implementation:
#
#   * scripts/reconcile.sh — on every fresh install AND every OTA, as root,
#     so a device always converges to what its config.json says;
#   * the backend at runtime (metixel.backend.ssl_manager.apply_host_state)
#     via `sudo -n systemd-run`, the moment the user toggles HTTPS, uploads
#     a certificate or changes the redirect setting.
#
# Do NOT duplicate any of this logic elsewhere (AGENTS.md rule 16).  The
# iptables 80→8080 redirect used to live in reconcile.sh §4; it moved here
# because its presence is now conditional on web.https_enabled — nginx owns
# port 80 when HTTPS is on, and the redirect owns it when HTTPS is off.
#
# WHAT IT CONVERGES (from ${DATA_DIR}/config.json, section "web")
# ---------------------------------------------------------------
#   web.https_enabled          — master switch (default false)
#   web.redirect_http_to_https — port 80 → 301 to 443 (default false; both
#                                ports stay open simultaneously)
#   web.ssl_cert_path          — server certificate (relative → under DATA_DIR)
#   web.ssl_key_path           — server private key
#   web.port                   — Flask backend port the proxy targets (8080)
#
#   Enabled:   render /etc/nginx/sites-available/metixel, enable the site,
#              remove the stock `default` site, stop any nginx that is running
#              WITHOUT the Metixel site (so the site rendered here is the one
#              that actually comes up), enable + start/reload nginx, and REMOVE
#              the iptables 80→8080 redirect.
#   Disabled:  remove the site symlink, remove the stock `default` site, stop +
#              disable nginx, and ENSURE the iptables 80→8080 redirect (the
#              pre-HTTPS behaviour).
#
# THE STOCK `default` SITE IS REMOVED ON EVERY RUN
# ------------------------------------------------
# nginx ships sites-enabled/default claiming :80 as default_server, and a FRESH
# install of the package links it — nginx-common's postinst does that under
# `[ -z $2 ]`, i.e. only when the package was not already installed (an image
# build, or a device where the package was removed and later reinstalled).
# A Metixel host therefore has two live failure modes if `default` survives:
#
#   1. nginx is running (HTTPS was enabled earlier, someone ran `systemctl
#      start`) while web.https_enabled is false: nginx holds :80 and LAN
#      clients get nginx's placeholder page instead of the dashboard.  Measured
#      on a rig frame in exactly that state: `Server: nginx` on
#      `http://<frame>/`, and the dashboard only came back after nginx was
#      stopped and the stock site unlinked.
#   2. HTTPS is enabled with `default` still linked: nginx ACCEPTS the config
#      (it warns `conflicting server name "_" on 0.0.0.0:80, ignored`), the
#      stock default_server block wins :80, and the Metixel proxy block is
#      shadowed — port 80 serves nginx instead of the dashboard.
#
# Both are prevented the same way: this script unlinks `default` on every run,
# enabled OR disabled.  The package's file in sites-available is left alone —
# only its enablement is Metixel-owned state.
#
# THE UNIT PRESET DECLARATION (why `disable` alone is not enough)
# ---------------------------------------------------------------
# A disabled nginx can come back enabled with no package transaction and no
# operator involved, on the FIRST BOOT of a freshly written image.  systemd
# detects an empty /etc/machine-id (every pi-gen image ships one) and, before it
# builds the boot transaction, populates /etc from the unit PRESETS — journal:
#
#     systemd[1]: Detected first boot.
#     systemd[1]: Populated /etc with preset unit settings.
#
# Presets say nothing about nginx, so its DEFAULT preset applies, and systemd's
# default is `enabled` (`systemctl show nginx -p UnitFilePreset` says exactly
# that).  So the sweep re-creates `multi-user.target.wants/nginx.service` and
# nginx starts in that same boot, even though the image shipped it disabled.
# Measured on a rig frame in exactly that state: the exported tree had no nginx
# wants link and an absent dpkg stamp, yet 4 s into its first boot nginx.service
# was `enabled` + `active`, with wants links for a batch of preset-default units
# (nginx, hostapd, dnsmasq, rsync, systemd-networkd, rpi-usb-gadget-ics,
# systemd-pcrlock-*, systemd-confext) created in the same 16 ms — one sweep, not
# a series of transactions.  A reboot does NOT reproduce it (machine-id is no
# longer empty), which is what made it look like a first-boot-only curiosity.
# It is not: every real frame's very first boot runs this sweep.
#
# Fix: declare the intent where the sweep reads it, in
# /etc/systemd/system-preset/99-metixel.preset — `disable nginx.service` with
# HTTPS off, `enable nginx.service` with HTTPS on — so a preset application
# converges nginx to the config instead of to systemd's default.  Verified on
# the same frame with the file present: `systemctl preset nginx` REMOVED the
# wants link and left the unit disabled, and so did `systemctl preset-all`.  The
# declaration mirrors the state this run actually converged, so a run that
# degrades (cert missing → nginx stays off) declares `disable`.
#
# The file is written by scripts/systemd_preset.sh, not by this script, because
# it is not nginx's alone: the same sweep re-armed hostapd and dnsmasq, which
# reconcile.sh §6 disables because the backend starts the AP fallback itself
# (the rig frame booted with `wlan0: AP-ENABLED` on a frame that had never been
# asked for a hotspot).  Two owners, one file, per-unit updates only — a writer
# that rewrote the whole file would erase the other owner's declarations.
#
# `systemctl disable` is still needed, and the dpkg stamps still must NOT be
# deleted.  Both facts were measured on-device:
#   * `deb-systemd-helper enable` (which would re-create the wants symlink) only
#     runs when `was-enabled` is true, and `was_enabled` returns false as soon as
#     any link recorded in the unit's `.dsh-also` state file is missing —
#     `systemctl disable` removes exactly that link, so a later configure takes
#     the `update-state` path instead.
#   * `deb-systemd-invoke start|restart` and `invoke-rc.d` refuse a disabled
#     unit: "nginx.service is a disabled or a static unit not running, not
#     starting it."  Two `apt-get install --reinstall nginx[-common]` runs left
#     the unit disabled, inactive, and did NOT re-link `default`.
# Deleting the stamps is what would let a package transaction re-apply the distro
# preset.  The preset file is what makes the preset itself say `disable`.
# What neither covers is a nginx that is ALREADY running — that is why the
# convergence here always ends with nginx stopped AND the stock site unlinked,
# and why the enabled path takes over a running foreign nginx instead of
# reloading over it.
#
# OFFLINE MODE (--offline)
# ------------------------
# Same contract as reconcile.sh: converge a non-running root filesystem.
# Runtime systemctl calls become symlink-only enable/disable; iptables
# changes are written to /etc/iptables/rules.v4 (replayed at boot) instead
# of touching the live netfilter.  `nginx -t` is skipped (the chroot's
# kernel/binary pairing is meaningless there).
#
# Certificate files are NOT created here — key generation needs the
# `cryptography` package and lives in the app (backend/ssl_manager.py).
# When HTTPS is enabled but no certificate exists yet, this script warns
# and leaves the redirect in place (the dashboard stays reachable over
# HTTP); the backend generates the pair the moment the user enables HTTPS
# through the UI, and re-runs this script.
#
# Usage:
#   sudo bash scripts/nginx_apply.sh [--dry-run] [--offline]
#
# Exit codes: 0 = converged (warnings included), 1 = a change failed.

set -uo pipefail

INSTALL_ROOT="${METIXEL_INSTALL_ROOT:-/opt/metixel}"
DATA_DIR="${INSTALL_ROOT}/data"

DRY_RUN="no"
OFFLINE="no"
for arg in "$@"; do
    case "${arg}" in
        --dry-run) DRY_RUN="yes" ;;
        --offline) OFFLINE="yes" ;;
        -h|--help)
            sed -n '2,/^# Exit codes:/p' "$0"
            exit 0
            ;;
        *)
            echo "ERROR: unknown argument: ${arg}" >&2
            exit 1
            ;;
    esac
done

if [ "$(id -u)" -ne 0 ] && [ "${DRY_RUN}" = "no" ]; then
    echo "ERROR: this script must run as root (use sudo)" >&2
    exit 1
fi

CHANGES=0
FAILURES=0

_say()  { printf '  %s\n' "$*"; }
_plus() { CHANGES=$((CHANGES + 1)); printf '  + %s\n' "$*"; }
_same() { printf '  = %s\n' "$*"; }
_warn() { printf '  ! %s\n' "$*" >&2; }
_fail() { FAILURES=$((FAILURES + 1)); printf '  ! FAILED: %s\n' "$*" >&2; }

# Echo the command instead of running it while in dry-run mode.
_run() {
    if [ "${DRY_RUN}" = "yes" ]; then
        printf '      [dry-run] %s\n' "$*"
        return 0
    fi
    "$@"
}

# True when the step should be executed (i.e. we are NOT offline).
_online() { [ "${OFFLINE}" != "yes" ]; }

# ── Desired state, from the device's OWN configuration ─────────────────────
# Source precedence mirrors reconcile.sh §8: config.json is authoritative
# once the app has written it; init.json (provisioning answers) is the
# fallback for a device that has not run yet.  Reading init.json is
# READ-ONLY — the app owns consuming it.
_json_get() {
    local file="$1" path="$2"
    [ -f "${file}" ] || return 0
    python3 - "${file}" "${path}" <<'PY' 2>/dev/null || true
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        node = json.load(fh)
except Exception:
    sys.exit(0)
for part in sys.argv[2].split("."):
    if isinstance(node, dict) and part in node:
        node = node[part]
    else:
        sys.exit(0)
if node is None or isinstance(node, (dict, list)):
    sys.exit(0)
# Booleans print as JSON literals so bash can normalise them uniformly.
print("true" if node is True else "false" if node is False else node)
PY
}

_desired() {
    local path="$1" value
    value="$(_json_get "${DATA_DIR}/config.json" "${path}")"
    if [ -z "${value}" ]; then
        value="$(_json_get "${DATA_DIR}/init.json" "${path}")"
    fi
    printf '%s' "${value}"
}

# Normalise a config value to true/false (accepts JSON + YAML-ish spellings).
_is_true() {
    case "$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')" in
        true|1|yes|on) return 0 ;;
        *) return 1 ;;
    esac
}

HTTPS_ENABLED="$(_desired web.https_enabled)"
REDIRECT_HTTPS="$(_desired web.redirect_http_to_https)"
CERT_REL="$(_desired web.ssl_cert_path)"
KEY_REL="$(_desired web.ssl_key_path)"
BACKEND_PORT="$(_desired web.port)"

[ -n "${CERT_REL}" ] || CERT_REL="certs/server.crt"
[ -n "${KEY_REL}" ] || KEY_REL="certs/server.key"
[ -n "${BACKEND_PORT}" ] || BACKEND_PORT="8080"

# ── Validate config-derived values ─────────────────────────────────────────
# config.json is normally written by the app, which sanitises these keys
# (Config.update → _sanitise_web_section) — but it can also be hand-edited,
# and these values land in a ROOT-executed nginx config and in file paths.
# Anything suspicious is rejected here rather than interpolated.
case "${BACKEND_PORT}" in
    ''|*[!0-9]*)
        echo "ERROR: web.port is not a valid integer: '${BACKEND_PORT}'" >&2
        exit 1
        ;;
esac
if [ "${BACKEND_PORT}" -lt 1 ] || [ "${BACKEND_PORT}" -gt 65535 ]; then
    echo "ERROR: web.port is out of range (1-65535): ${BACKEND_PORT}" >&2
    exit 1
fi
for _cfg_pair in "web.ssl_cert_path:${CERT_REL}" "web.ssl_key_path:${KEY_REL}"; do
    _cfg_key="${_cfg_pair%%:*}"
    _cfg_val="${_cfg_pair#*:}"
    case "${_cfg_val}" in
        /*)
            echo "ERROR: ${_cfg_key} must be a relative path under the data directory (got absolute '${_cfg_val}')" >&2
            exit 1
            ;;
        *".."*)
            echo "ERROR: ${_cfg_key} must not contain '..' (got '${_cfg_val}')" >&2
            exit 1
            ;;
    esac
done

# Validation above guarantees relative, traversal-free paths, so both always
# resolve under the data dir.
CERT_PATH="${DATA_DIR}/${CERT_REL}"
KEY_PATH="${DATA_DIR}/${KEY_REL}"

# ── Paths ───────────────────────────────────────────────────────────────────
# Test seam (same idea as RULES_V4 below): the unit tests point the whole nginx
# tree at a temp directory so the site/symlink mutations can be asserted without
# root and without depending on whether the CI runner happens to ship /etc/nginx.
# Production never sets it, and the default is the real path.
NGINX_DIR="${METIXEL_NGINX_DIR:-/etc/nginx}"
NGINX_SITE_AVAIL="${NGINX_DIR}/sites-available/metixel"
NGINX_SITE_LINK="${NGINX_DIR}/sites-enabled/metixel"
NGINX_DEFAULT_LINK="${NGINX_DIR}/sites-enabled/default"
# Test seam: unit tests point this at a temp file so the offline rules.v4
# branches can be exercised without root.  Production never sets it.
RULES_V4="${METIXEL_RULES_V4:-/etc/iptables/rules.v4}"
IPTABLES_RULE="-A PREROUTING -p tcp --dport 80 -j REDIRECT --to-port 8080"
# Test seam (same pattern): unit tests point the systemd preset directory at a
# temp dir.  Production never sets it.  The file itself is owned by
# scripts/systemd_preset.sh (see the header note), which reads the same variable;
# this script only asks it for one unit.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PRESET_HELPER="${SCRIPT_DIR}/systemd_preset.sh"
NGINX_BIN=""
# Test seam: the unit tests point this at a fake `nginx` on a temp PATH so the
# online nginx -t / start / reload branches are deterministic on machines that
# happen to ship a real nginx.  Production never sets it.
if [ -n "${METIXEL_NGINX_BIN:-}" ]; then
    NGINX_BIN="${METIXEL_NGINX_BIN}"
elif [ -x /usr/sbin/nginx ]; then
    # /usr/sbin is not on PATH under systemd (see reconcile.sh §6) — probe
    # the canonical location first, then PATH.
    NGINX_BIN="/usr/sbin/nginx"
elif command -v nginx >/dev/null 2>&1; then
    NGINX_BIN="$(command -v nginx)"
fi

# ── Site config rendering ───────────────────────────────────────────────────
# The port-80 server block is either a 301 redirect or a straight proxy,
# depending on web.redirect_http_to_https.  Everything else is identical.
_render_site() {
    local out="$1"
    {
        printf '%s\n' \
            "# Metixel Photoframe — dashboard reverse proxy." \
            "# GENERATED FILE — owned by scripts/nginx_apply.sh. Do not edit." \
            "# Regenerated from config.json on every update and whenever the" \
            "# HTTPS settings change in the web UI (System → Security)." \
            "# Listens on IPv4 only, matching Flask's 0.0.0.0 bind — IPv6-only" \
            "# LAN clients are out of scope." \
            "" \
            "server {" \
            "    listen 80;" \
            "    server_name _;"
        if _is_true "${REDIRECT_HTTPS}"; then
            printf '%s\n' \
                "" \
                "    # web.redirect_http_to_https = true — send all HTTP to HTTPS." \
                "    # 308 (not 301): browsers/fetch downgrade POST to GET on 301/302," \
                "    # which would break every dashboard POST while the redirect is on." \
                "    # no-store: a cached redirect outlives the toggle that created it." \
                "    # Chrome replayed a cached 301 to https:// long after HTTPS was" \
                "    # disabled, black-holing every dashboard poll until its disk" \
                "    # cache was cleared — the redirect must never be cacheable." \
                "    add_header Cache-Control \"no-store\" always;" \
                "    return 308 https://\$host\$request_uri;"
        else
            printf '%s\n' \
                "" \
                "    # web.redirect_http_to_https = false — port 80 stays open as plain" \
                "    # HTTP alongside HTTPS (no redirect)." \
                "    client_max_body_size 2g;" \
                "" \
                "    location / {" \
                "        proxy_pass http://127.0.0.1:${BACKEND_PORT};" \
                "        proxy_set_header Host              \$host;" \
                "        proxy_set_header X-Real-IP         \$remote_addr;" \
                "        proxy_set_header X-Forwarded-For   \$proxy_add_x_forwarded_for;" \
                "        proxy_set_header X-Forwarded-Proto \$scheme;" \
                "        proxy_read_timeout 600s;" \
                "        proxy_send_timeout 600s;" \
                "        client_body_timeout 600s;" \
                "    }"
        fi
        printf '%s\n' \
            "}" \
            "" \
            "server {" \
            "    listen 443 ssl;" \
            "    server_name _;" \
            "" \
            "    ssl_certificate     ${CERT_PATH};" \
            "    ssl_certificate_key ${KEY_PATH};" \
            "    ssl_protocols       TLSv1.2 TLSv1.3;" \
            "    ssl_session_cache   shared:SSL:1m;" \
            "    ssl_session_timeout 1h;" \
            "" \
            "    # Media uploads are large — keep in step with MAX_UPLOAD_BYTES" \
            "    # (backend/web/media_service.py)." \
            "    client_max_body_size 2g;" \
            "" \
            "    location / {" \
            "        proxy_pass http://127.0.0.1:${BACKEND_PORT};" \
            "        proxy_set_header Host              \$host;" \
            "        proxy_set_header X-Real-IP         \$remote_addr;" \
            "        proxy_set_header X-Forwarded-For   \$proxy_add_x_forwarded_for;" \
            "        proxy_set_header X-Forwarded-Proto \$scheme;" \
            "        proxy_read_timeout 600s;" \
            "        proxy_send_timeout 600s;" \
            "        client_body_timeout 600s;" \
            "    }" \
            "}"
    } > "${out}"
}

# ── Site enablement helpers ─────────────────────────────────────────────────
# Whether the Metixel site is currently enabled.  Checked BEFORE this run
# touches anything, so "nginx is running but not serving us" is distinguishable
# from "nginx is running our site".
_site_link_present() {
    [ -L "${NGINX_SITE_LINK}" ] || [ -e "${NGINX_SITE_LINK}" ]
}

# Unlink the package-shipped default site.  Runs on BOTH paths (see the header
# note) and is idempotent: an already-unlinked site reports `=`, which is what
# makes it safe to call from the offline image build and from every OTA alike.
# The rollback never restores it: `default` is not part of the Metixel host model.
_remove_default_site() {
    if [ -L "${NGINX_DEFAULT_LINK}" ] || [ -e "${NGINX_DEFAULT_LINK}" ]; then
        if [ "${DRY_RUN}" = "yes" ]; then
            printf '      [dry-run] rm -f %s (stock default site)\n' "${NGINX_DEFAULT_LINK}"
            CHANGES=$((CHANGES + 1))
        elif rm -f "${NGINX_DEFAULT_LINK}"; then
            _plus "removed stock ${NGINX_DEFAULT_LINK}"
        else
            _warn "could not remove ${NGINX_DEFAULT_LINK}"
        fi
    else
        _same "stock default site already absent"
    fi
}

# ── Unit preset (the durable half of enable/disable) ─────────────────────────
# systemd applies unit PRESETS when it populates /etc: on the first boot of an
# image with an empty machine-id (every freshly written Metixel image), and by
# any later `systemctl preset-all`.  nginx appears in no distro preset file, so
# its preset is systemd's default — `enabled` — and that sweep re-creates the
# wants symlink `systemctl disable` just removed.  The declaration is written by
# scripts/systemd_preset.sh (shared with reconcile.sh §6 — see the header note),
# per unit, so this run only ever changes nginx's own line.  `enable`/`disable`
# mirrors whatever this run converged, so a preset application can only ever agree
# with config.json.  Applied in both online and offline mode (it is a plain file),
# including --dry-run reporting.
_apply_preset() {
    local verb="$1" # enable | disable
    if [ ! -f "${PRESET_HELPER}" ]; then
        _fail "${PRESET_HELPER} not shipped by this release — cannot declare the nginx unit preset"
        return 0
    fi
    local _args=() _out _status
    [ "${DRY_RUN}" = "yes" ] && _args+=("--dry-run")
    _out="$(bash "${PRESET_HELPER}" ${_args[@]+"${_args[@]}"} "${verb}" nginx.service 2>&1)"
    _status=$?
    if [ "${_status}" -ne 0 ]; then
        _fail "could not declare '${verb} nginx.service': ${_out}"
        return 0
    fi
    case "${_out}" in
        changed*) _plus "declared '${verb} nginx.service' in the systemd unit preset" ;;
        *) _same "unit preset already declares '${verb} nginx.service'" ;;
    esac
}

# ── iptables: the 80→8080 redirect ──────────────────────────────────────────
# Present when HTTPS is DISABLED (Flask is reached directly on :80); absent
# when ENABLED (nginx owns :80).  Online: live iptables + netfilter-persistent
# save.  Offline: /etc/iptables/rules.v4, the file the target replays at boot
# — same persistent-equivalent contract as reconcile.sh.

_iptables_rule_present() {
    iptables -t nat -C PREROUTING -p tcp --dport 80 -j REDIRECT --to-port 8080 2>/dev/null
}

_iptables_remove() {
    # $1: "offline" to edit rules.v4, anything else for live iptables.
    if [ "$1" = "offline" ]; then
        _rules_v4_remove_redirect
        return 0
    fi
    if _iptables_rule_present; then
        if [ "${DRY_RUN}" = "yes" ]; then
            printf '      [dry-run] iptables -t nat -D PREROUTING ... --dport 80 -j REDIRECT --to-port 8080\n'
            CHANGES=$((CHANGES + 1))
        else
            if iptables -t nat -D PREROUTING -p tcp --dport 80 -j REDIRECT --to-port 8080; then
                _plus "removed iptables 80 → 8080 redirect (nginx owns port 80)"
                netfilter-persistent save >/dev/null 2>&1 \
                    || _warn "could not persist iptables change (netfilter-persistent)"
            else
                _fail "could not remove iptables 80 → 8080 redirect"
            fi
        fi
    else
        _same "iptables 80 → 8080 redirect absent"
    fi
}

_iptables_ensure() {
    if [ "$1" = "offline" ]; then
        _rules_v4_ensure_redirect
        return 0
    fi
    if _iptables_rule_present; then
        _same "iptables 80 → 8080 redirect"
        return 0
    fi
    if [ "${DRY_RUN}" = "yes" ]; then
        printf '      [dry-run] iptables -t nat -A PREROUTING ... --dport 80 -j REDIRECT --to-port 8080\n'
        CHANGES=$((CHANGES + 1))
        return 0
    fi
    if iptables -t nat -A PREROUTING -p tcp --dport 80 -j REDIRECT --to-port 8080; then
        _plus "added iptables 80 → 8080 redirect"
        netfilter-persistent save >/dev/null 2>&1 \
            || _warn "could not persist iptables rule (netfilter-persistent)"
    else
        _fail "could not add iptables 80 → 8080 redirect"
    fi
}

# Remove the redirect rule from /etc/iptables/rules.v4 (offline convergence).
# Pure bash (read/printf) — awk is not guaranteed in a provisioning chroot.
_rules_v4_remove_redirect() {
    local rules="${RULES_V4}"
    if [ ! -f "${rules}" ]; then
        _same "no ${rules} — nothing to remove"
        return 0
    fi
    if ! grep -qF -- "${IPTABLES_RULE}" "${rules}"; then
        _same "iptables 80 → 8080 redirect absent (${rules})"
        return 0
    fi
    if [ "${DRY_RUN}" = "yes" ]; then
        printf '      [dry-run] remove redirect rule from %s\n' "${rules}"
        CHANGES=$((CHANGES + 1))
        return 0
    fi
    local tmp line removed=0
    tmp="$(mktemp)"
    while IFS= read -r line || [ -n "${line}" ]; do
        if [ "${line}" = "${IPTABLES_RULE}" ]; then
            removed=1
            continue
        fi
        printf '%s\n' "${line}" >> "${tmp}"
    done < "${rules}"
    if [ "${removed}" = "1" ] && install -m 0644 "${tmp}" "${rules}"; then
        _plus "removed iptables 80 → 8080 redirect from ${rules}"
    else
        _fail "could not update ${rules}"
    fi
    rm -f "${tmp}"
}

# Ensure the redirect rule exists in /etc/iptables/rules.v4 (offline).
# Non-destructive, matching reconcile.sh's rule #2:
#   * no file            → write the stock tables (fresh image)
#   * file has the rule  → no-op
#   * file lacks it      → INSERT after the `*nat` header, preserving any
#                          other rules the device already had.
_rules_v4_ensure_redirect() {
    local rules="${RULES_V4}"
    if [ -f "${rules}" ] && grep -qF -- "${IPTABLES_RULE}" "${rules}"; then
        _same "iptables 80 → 8080 redirect (in ${rules})"
        return 0
    fi
    _run mkdir -p /etc/iptables
    if [ ! -f "${rules}" ]; then
        if [ "${DRY_RUN}" = "yes" ]; then
            printf '      [dry-run] write %s with 80 → 8080 redirect\n' "${rules}"
            CHANGES=$((CHANGES + 1))
            return 0
        fi
        cat > "${rules}" <<'IPTEOF'
*nat
:PREROUTING ACCEPT [0:0]
:INPUT ACCEPT [0:0]
:OUTPUT ACCEPT [0:0]
:POSTROUTING ACCEPT [0:0]
-A PREROUTING -p tcp --dport 80 -j REDIRECT --to-port 8080
COMMIT
*filter
:INPUT ACCEPT [0:0]
:FORWARD ACCEPT [0:0]
:OUTPUT ACCEPT [0:0]
COMMIT
IPTEOF
        chmod 0644 "${rules}"
        _plus "wrote ${rules} (80 → 8080 redirect)"
        return 0
    fi
    # File exists without the rule — insert into the existing nat table,
    # immediately before its COMMIT (chain declarations must precede rules).
    # The file exists without the rule.  Both mutations below must honour
    # dry-run BEFORE touching anything — a preview that rewrites
    # /etc/iptables/rules.v4 would make `reconcile.sh --dry-run` destructive.
    if [ "${DRY_RUN}" = "yes" ]; then
        printf '      [dry-run] insert 80 → 8080 redirect into %s (existing rules preserved)\n' "${rules}"
        CHANGES=$((CHANGES + 1))
        return 0
    fi
    if grep -q '^\*nat' "${rules}"; then
        local in_nat=0 inserted=0 line
        : > "${rules}.metixel-new"
        while IFS= read -r line || [ -n "${line}" ]; do
            case "${line}" in
                '*nat') in_nat=1 ;;
                'COMMIT')
                    if [ "${in_nat}" = "1" ] && [ "${inserted}" = "0" ]; then
                        printf '%s\n' "${IPTABLES_RULE}" >> "${rules}.metixel-new"
                        inserted=1
                    fi
                    in_nat=0
                    ;;
            esac
            printf '%s\n' "${line}" >> "${rules}.metixel-new"
        done < "${rules}"
        mv -f "${rules}.metixel-new" "${rules}" \
            && _plus "inserted 80 → 8080 redirect into ${rules} (existing rules preserved)"
    else
        cat >> "${rules}" <<'IPTEOF'

*nat
:PREROUTING ACCEPT [0:0]
:INPUT ACCEPT [0:0]
:OUTPUT ACCEPT [0:0]
:POSTROUTING ACCEPT [0:0]
-A PREROUTING -p tcp --dport 80 -j REDIRECT --to-port 8080
COMMIT
IPTEOF
        _plus "appended nat table with 80 → 8080 redirect to ${rules}"
    fi
}

# ── Convergence ─────────────────────────────────────────────────────────────

if _is_true "${HTTPS_ENABLED}"; then
    echo "== nginx (HTTPS enabled) =="

    # 1. Certificate must exist — generated by the app (ssl_manager), never
    #    here.  Missing cert = the user flipped config.json by hand or an
    #    upload was lost; keep the dashboard reachable over HTTP and say so.
    if [ ! -f "${CERT_PATH}" ] || [ ! -f "${KEY_PATH}" ]; then
        _warn "web.https_enabled is true but ${CERT_PATH}/${KEY_PATH} missing —"
        _warn "leaving nginx off and the 80→8080 redirect in place."
        _warn "The backend generates a self-signed pair when HTTPS is enabled via the UI."
        if _online; then
            _iptables_ensure online
        else
            _iptables_ensure offline
        fi
        # What this run actually converged is plain HTTP, so that is what the
        # preset must declare — a later first-boot sweep then cannot put nginx on
        # port 80 while the certificate is still missing.
        _apply_preset disable
        if [ "${FAILURES}" -eq 0 ]; then
            echo "  (warning only — not a failure)"
            exit 0
        fi
        exit 1
    fi

    # 2. nginx must be installed (requirements-system.txt → nginx-light).
    if [ -z "${NGINX_BIN}" ]; then
        _fail "nginx is not installed — it ships with this release (nginx-light)."
        _fail "Run an update, or: sudo apt-get install -y nginx-light"
        exit 1
    fi

    # 3. Adopt any nginx that is running WITHOUT the Metixel site.
    #    The state is reachable without dpkg (which refuses to start a disabled
    #    unit): an earlier HTTPS enable that left the service live, a manual
    #    `systemctl start`, or a frame whose host state was never re-converged.
    #    Reloading such a nginx keeps its foreign config live on :80; stopping
    #    it first makes the site rendered below the one that actually comes up.
    #    A Metixel nginx that already serves our site is reloaded instead
    #    (step 6), so a settings change never drops in-flight requests.
    _foreign_nginx="no"
    if _online && ! _site_link_present && systemctl is-active --quiet nginx; then
        _foreign_nginx="yes"
        if [ "${DRY_RUN}" = "yes" ]; then
            printf '      [dry-run] systemctl stop nginx (running without the Metixel site)\n'
            CHANGES=$((CHANGES + 1))
        elif systemctl stop nginx >/dev/null 2>&1; then
            _plus "stopped nginx — it was running without the Metixel site"
        else
            _fail "could not stop the nginx that is running without the Metixel site"
        fi
    fi

    # 4. Render the site config; install only when it differs.
    _tmp_site="$(mktemp)"
    _render_site "${_tmp_site}"
    if [ -f "${NGINX_SITE_AVAIL}" ] && cmp -s "${_tmp_site}" "${NGINX_SITE_AVAIL}"; then
        _same "${NGINX_SITE_AVAIL} already current"
    else
        if [ "${DRY_RUN}" = "yes" ]; then
            printf '      [dry-run] write %s\n' "${NGINX_SITE_AVAIL}"
            CHANGES=$((CHANGES + 1))
        else
            mkdir -p "${NGINX_DIR}/sites-available" "${NGINX_DIR}/sites-enabled" 2>/dev/null || true
            # Keep the previous version so a failed `nginx -t` can roll back.
            [ -f "${NGINX_SITE_AVAIL}" ] && cp -a "${NGINX_SITE_AVAIL}" "${NGINX_SITE_AVAIL}.prev"
            if install -m 0644 "${_tmp_site}" "${NGINX_SITE_AVAIL}.metixel-new" \
                && mv -f "${NGINX_SITE_AVAIL}.metixel-new" "${NGINX_SITE_AVAIL}"; then
                _plus "wrote ${NGINX_SITE_AVAIL}"
            else
                _fail "could not write ${NGINX_SITE_AVAIL}"
                rm -f "${_tmp_site}"
                exit 1
            fi
        fi
    fi
    rm -f "${_tmp_site}"

    # 5. Enable the Metixel site, then retire the stock default site (its
    #    package-shipped block claims :80 as default_server, so it wins the port
    #    and shadows the Metixel proxy block — see the header note).
    _link_created="no"
    if _site_link_present; then
        _same "${NGINX_SITE_LINK} present"
    else
        if [ "${DRY_RUN}" = "yes" ]; then
            printf '      [dry-run] ln -sfn %s %s\n' "${NGINX_SITE_AVAIL}" "${NGINX_SITE_LINK}"
            CHANGES=$((CHANGES + 1))
        else
            if ln -sfn "${NGINX_SITE_AVAIL}" "${NGINX_SITE_LINK}"; then
                _plus "enabled ${NGINX_SITE_LINK}"
                _link_created="yes"
            else
                _fail "could not create ${NGINX_SITE_LINK}"
            fi
        fi
    fi
    _remove_default_site

    # 5b. Declare the preset BEFORE enabling the unit, so a preset application
    #     that this script does not control (systemd's first-boot population, a
    #     package transaction re-applying presets) can only ever re-affirm what
    #     config.json asks for.  See the header note: nginx's preset would
    #     otherwise be systemd's default, `enabled`.
    _apply_preset enable

    # 6. Validate + (re)start nginx.  Offline there is no running systemd:
    #    `enable` (symlinks) is the persistent change, start happens at boot.
    #    _nginx_serving tracks whether nginx is actually listening after the
    #    attempt — step 7 only removes the redirect when it is.  A nginx stopped
    #    in step 3 is stopped here too, so this is the start path, not a reload.
    _nginx_serving="yes"
    if _online; then
        if [ "${DRY_RUN}" = "yes" ]; then
            printf '      [dry-run] %s -t\n' "${NGINX_BIN}"
        elif ! "${NGINX_BIN}" -t >/dev/null 2>&1; then
            _fail "nginx -t rejected the rendered configuration — rolling back"
            # Only remove the symlink if THIS run created it — a pre-existing
            # link points at sites-available/metixel, which the .prev restore
            # below makes valid again.
            if [ "${_link_created}" = "yes" ]; then
                rm -f "${NGINX_SITE_LINK}"
            fi
            if [ -f "${NGINX_SITE_AVAIL}.prev" ]; then
                mv -f "${NGINX_SITE_AVAIL}.prev" "${NGINX_SITE_AVAIL}"
            fi
            # The stock default site is deliberately NOT restored here.  It is
            # not part of the Metixel host model (see the header note), and
            # putting it back is precisely how a rollback leaves a placeholder
            # server living on :80.  If this run stopped a foreign nginx, the
            # plain-HTTP path is guaranteed instead.
            if [ "${_foreign_nginx}" = "yes" ] && _online; then
                _iptables_ensure online
            fi
            exit 1
        else
            _same "nginx -t"
            rm -f "${NGINX_SITE_AVAIL}.prev"
        fi
    else
        rm -f "${NGINX_SITE_AVAIL}.prev" 2>/dev/null || true
    fi

    if [ "${DRY_RUN}" = "yes" ]; then
        printf '      [dry-run] systemctl enable nginx (+ start/reload)\n'
        CHANGES=$((CHANGES + 1))
    else
        systemctl enable nginx >/dev/null 2>&1 || _warn "could not enable nginx.service"
        if _online; then
            if systemctl is-active --quiet nginx; then
                # Site or cert changed — reload picks it up without dropping
                # in-flight requests.
                systemctl reload nginx >/dev/null 2>&1 \
                    && _plus "reloaded nginx" \
                    || { _fail "could not reload nginx"; }
            else
                if systemctl start nginx >/dev/null 2>&1; then
                    _plus "started nginx"
                else
                    _fail "could not start nginx"
                    _nginx_serving="no"
                fi
            fi
        fi
    fi

    # 7. nginx owns port 80 now — the redirect must NOT be present.  Unless
    #    it failed to START: a failed reload still serves (old config), but a
    #    failed start leaves nothing listening, and removing the redirect
    #    then would take the dashboard's only port-80 path with it.  Put it
    #    back instead — graceful degradation; the status card reports nginx
    #    as inactive so the user can see and fix the problem.
    if [ "${_nginx_serving}" = "yes" ]; then
        if _online; then
            _iptables_remove online
        else
            _iptables_remove offline
        fi
    else
        _warn "nginx is not serving — keeping the 80→8080 redirect so the dashboard stays reachable"
        if _online; then
            _iptables_ensure online
        else
            _iptables_ensure offline
        fi
    fi
else
    echo "== nginx (HTTPS disabled) =="

    # 1. Remove the site symlink (the sites-available file is harmless and
    #    speeds up re-enabling).
    if [ -L "${NGINX_SITE_LINK}" ] || [ -e "${NGINX_SITE_LINK}" ]; then
        if [ "${DRY_RUN}" = "yes" ]; then
            printf '      [dry-run] rm -f %s\n' "${NGINX_SITE_LINK}"
            CHANGES=$((CHANGES + 1))
        else
            rm -f "${NGINX_SITE_LINK}" \
                && _plus "removed ${NGINX_SITE_LINK}" \
                || _fail "could not remove ${NGINX_SITE_LINK}"
        fi
    else
        _same "${NGINX_SITE_LINK} absent"
    fi

    # 2. Stop + disable nginx (no reason to run when nothing uses it).
    #    Only when the binary exists — a device that never installed nginx
    #    needs no service work.
    if [ -n "${NGINX_BIN}" ]; then
        if [ "${DRY_RUN}" = "yes" ]; then
            printf '      [dry-run] systemctl disable --now nginx\n'
            CHANGES=$((CHANGES + 1))
        else
            if _online && systemctl is-active --quiet nginx; then
                systemctl stop nginx >/dev/null 2>&1 \
                    && _plus "stopped nginx" \
                    || _warn "could not stop nginx"
            fi
            systemctl disable nginx >/dev/null 2>&1 \
                && _plus "disabled nginx.service" \
                || _same "nginx.service already disabled"
        fi
    else
        _same "nginx not installed — nothing to stop"
    fi

    # 2b. Declare the preset.  This is the part `systemctl disable` cannot do:
    #     systemd populates /etc from presets on the first boot of a fresh image
    #     (empty machine-id), and nginx's preset is its default, `enabled`, which
    #     re-creates the wants symlink the disable just removed.  Measured on a
    #     rig frame: the exported tree shipped nginx disabled with no dpkg stamp,
    #     and 4 s into its first boot the unit was `enabled` + `active`.
    _apply_preset disable

    # 3. Remove the stock default site.  It is not only an HTTPS-on concern:
    #    while it stays enabled, any nginx that is up — from an earlier HTTPS
    #    enable, or a manual `systemctl start` — serves nginx's placeholder page
    #    on :80 instead of the dashboard, and a later enable would leave the
    #    Metixel proxy block shadowed by nginx's default_server block (nginx
    #    accepts that config and only warns `conflicting server name`).
    _remove_default_site

    # 4. Flask is reached directly on :80 again — ensure the redirect.
    if _online; then
        _iptables_ensure online
    else
        _iptables_ensure offline
    fi
fi

# ── Summary ─────────────────────────────────────────────────────────────────
# A dry-run still runs the child scripts it delegates to (with --dry-run), so a
# failure there is a real failure and must not be reported as a clean preview.
if [ "${DRY_RUN}" = "yes" ]; then
    if [ "${FAILURES}" -gt 0 ]; then
        echo "=== nginx_apply.sh dry-run: ${FAILURES} failure(s), ${CHANGES} change(s) planned ==="
        exit 1
    fi
    echo "=== nginx_apply.sh dry-run: ${CHANGES} change(s) would be applied ==="
    exit 0
fi
if [ "${FAILURES}" -gt 0 ]; then
    echo "=== nginx_apply.sh finished with ${FAILURES} failure(s) (${CHANGES} change(s) applied) ==="
    exit 1
fi
if [ "${CHANGES}" -eq 0 ]; then
    echo "=== nginx_apply.sh: host already converged (no changes) ==="
else
    echo "=== nginx_apply.sh: ${CHANGES} change(s) applied ==="
fi
exit 0