#!/usr/bin/env bash
# sync-to-pi.sh
# Efficiently syncs the metixel package (src/metixel) to a dev Pi.
# Workflow: rsync local src/metixel -> /tmp/metixel-sync/ on the Pi
#           (excluding caches) -> sudo rsync into <RemotePath>/metixel.
# The sudo rsync step is required because some installed files under
# /opt/metixel are root-owned; the pi user cannot overwrite them directly.
# (Requires passwordless sudo on the Pi — the default for the pi user.)
#
# This is the Linux/macOS equivalent of sync-to-pi.ps1 (the Windows version).
#
# Usage: .vscode/sync-to-pi.sh [PiHost]
# Env overrides: PI_USER (default: pi), REMOTE_PATH (default: /opt/metixel/live/src/)

set -euo pipefail

# --- Arguments & defaults ---------------------------------------------------
PI_HOST="${1:-192.168.222.122}"
PI_USER="${PI_USER:-pi}"
REMOTE_PATH="${REMOTE_PATH:-/opt/metixel/live/src/}"
REMOTE_TEMP="/tmp/metixel-sync"

# Resolve the package path relative to the repo root (script lives in .vscode/).
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
LOCAL_METIXEL="${REPO_ROOT}/src/metixel"

# SSH options shared by every remote call (mirrors the .ps1):
#   - StrictHostKeyChecking=accept-new: no interactive host-key prompt
#   - ConnectTimeout: bounds the TCP handshake
#   - ServerAliveInterval/CountMax: detect a dead connection and fail rather
#     than hanging forever on a dropped link.
SSH_OPTS=(
    -o StrictHostKeyChecking=accept-new
    -o ConnectTimeout=10
    -o ServerAliveInterval=15
    -o ServerAliveCountMax=4
)
REMOTE="${PI_USER}@${PI_HOST}"

# Coloured output helpers (fall back to plain text if not a tty).
if [ -t 1 ]; then
    C_CYAN=$'\033[36m'; C_GRAY=$'\033[90m'; C_RED=$'\033[31m'; C_GREEN=$'\033[32m'; C_OFF=$'\033[0m'
else
    C_CYAN=""; C_GRAY=""; C_RED=""; C_GREEN=""; C_OFF=""
fi
info() { printf '%s[info]%s %s\n' "$C_GRAY" "$C_OFF" "$*"; }
step() { printf '%s[step]%s %s\n' "$C_CYAN" "$C_OFF" "$*"; }
ok()   { printf '%s[ ok ]%s %s\n' "$C_GREEN" "$C_OFF" "$*"; }
err()  { printf '%s[err ]%s %s\n' "$C_RED" "$C_OFF" "$*" >&2; }

# Cache/build artifacts to exclude from the sync (mirrors the .ps1 robocopy list).
RSYNC_EXCLUDES=(
    --exclude '__pycache__/'
    --exclude '*.pyc'
    --exclude '*.pyo'
    --exclude '.mypy_cache/'
    --exclude '.ruff_cache/'
    --exclude '*.egg-info/'
    --exclude '.pytest_cache/'
)

echo "${C_CYAN}=== Syncing metixel/ to ${REMOTE}:${REMOTE_PATH} ===${C_OFF}"

if [ ! -d "$LOCAL_METIXEL" ]; then
    err "Local package not found: ${LOCAL_METIXEL}"
    exit 1
fi

# --- [0/4] Pre-flight: SSH connectivity + passwordless sudo -----------------
step "[0/4] Checking SSH connectivity..."
if ! ssh "${SSH_OPTS[@]}" -o ConnectTimeout=5 "$REMOTE" "echo ok" >/dev/null 2>&1; then
    err "Cannot SSH to ${REMOTE}. Is the Pi online and is key auth / password set up?"
    exit 1
fi
ok "SSH connection OK."

info "Verifying passwordless sudo on the Pi..."
if ! ssh "${SSH_OPTS[@]}" "$REMOTE" "sudo -n true" >/dev/null 2>&1; then
    err "Passwordless sudo is required on the Pi (sudo -n true failed)."
    err "The pi user on Raspberry Pi OS has this by default. Fix with: sudo visudo"
    exit 1
fi

# Prepare the remote staging dir (pi-writable; cleaned before each sync).
if ! ssh "${SSH_OPTS[@]}" "$REMOTE" "rm -rf ${REMOTE_TEMP} && mkdir -p ${REMOTE_TEMP}" >/dev/null 2>&1; then
    err "Could not prepare remote staging dir ${REMOTE_TEMP}."
    exit 1
fi

# --- [1/4] Mirror local src/metixel -> remote staging dir -------------------
step "[1/4] Syncing src/metixel/ to Pi staging dir (excluding caches)..."
# -a archive (recursive, preserve perms/times/symlinks), -z compress, --delete
# mirror the tree. Excluded files on the receiver are protected from deletion
# (rsync default), so remote caches are left untouched.
if ! rsync -az --delete --human-readable "${RSYNC_EXCLUDES[@]}" \
        -e "ssh ${SSH_OPTS[*]}" \
        "${LOCAL_METIXEL}/" "${REMOTE}:${REMOTE_TEMP}/metixel/"; then
    err "rsync to Pi staging dir failed."
    exit 1
fi
ok "Staged on Pi at ${REMOTE_TEMP}/metixel/."

# --- [2/4] Install staging -> root-owned install dir (sudo rsync) -----------
step "[2/4] Installing to ${REMOTE_PATH}metixel/ (sudo rsync)..."
# rsync 3.5+ refuses to follow a destination-path symlink owned by another
# user ("untrusted"), and /opt/metixel/live is deliberately pi:pi-owned
# (update.sh chowns it after every swap).  Resolve the symlink to its real
# release path on the Pi and rsync there instead — same files, no symlink
# traversal, works with any rsync version.
REMOTE_REAL="$(ssh "${SSH_OPTS[@]}" "$REMOTE" "readlink -f '${REMOTE_PATH}' 2>/dev/null || true")"
if [ -z "${REMOTE_REAL}" ]; then
    err "Could not resolve ${REMOTE_PATH} on the Pi — is Metixel installed there?"
    exit 1
fi
if [ "${REMOTE_REAL}" != "${REMOTE_PATH%/}" ]; then
    info "Resolved ${REMOTE_PATH} -> ${REMOTE_REAL}/ (rsync symlink safety)"
fi
# Ensure the destination parent exists (rsync creates the final dir but not
# intermediate parents), then install. Output is streamed (not silenced) so
# progress is visible.
if ! ssh "${SSH_OPTS[@]}" "$REMOTE" \
        "sudo mkdir -p ${REMOTE_REAL} && sudo rsync -a --delete --human-readable ${REMOTE_TEMP}/metixel/ ${REMOTE_REAL}/metixel/"; then
    err "Remote sudo rsync into the install dir failed."
    exit 1
fi

# --- [3/4] Cleanup remote staging dir ---------------------------------------
step "[3/4] Cleaning up remote staging dir..."
ssh "${SSH_OPTS[@]}" "$REMOTE" "rm -rf ${REMOTE_TEMP}" >/dev/null 2>&1 || true

# --- [4/4] Done -------------------------------------------------------------
step "[4/4] Sync complete!"
ok "metixel/ is now installed at ${REMOTE_PATH}metixel/ on ${PI_HOST}."