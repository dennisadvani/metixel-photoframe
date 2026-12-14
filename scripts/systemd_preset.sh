#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
#
# Metixel Photoframe — systemd unit preset declarations.
#
# WHY THIS EXISTS
# ---------------
# `systemctl disable` removes a symlink; a preset application puts it back.
#
# systemd applies unit PRESETS whenever it populates /etc:
#   * on the FIRST BOOT of an image whose /etc/machine-id is empty — PID 1 logs
#     "Detected first boot" and, before it queues the boot transaction,
#     "Populated /etc with preset unit settings";
#   * by any `systemctl preset-all`, or `systemctl preset UNIT`.
# A unit named in no preset file takes systemd's DEFAULT preset, which is
# `enable`.  Every freshly written Metixel image ships an empty machine-id, so
# every real frame runs that sweep exactly once — and it silently undoes whatever
# the install disabled.  Measured on a rig frame from an image that had passed
# every verify-image.sh check: the exported tree carried no wants links, yet 4 s
# into its first boot nginx.service, hostapd.service and dnsmasq.service were all
# `enabled`, links stamped inside the same 16 ms.  nginx then held port 80 with
# its own placeholder page instead of the dashboard, and hostapd put wlan0 into
# AP mode on a frame that had never been asked to run a hotspot
# (journal: "wlan0: AP-ENABLED").  A reboot does not repeat the sweep, which is
# what made the first reading look unexplainable.
#
# So every disable has to be DECLARED where the sweep reads it.  This script owns
# that file and updates it PER UNIT, because the units have different owners:
#
#   * nginx.service     — scripts/nginx_apply.sh, follows web.https_enabled
#   * hostapd, dnsmasq  — scripts/reconcile.sh §6: the backend's NetworkMonitor
#                         starts them explicitly for AP fallback, so they must
#                         never auto-start.
#
# Do NOT hand-write the file elsewhere (AGENTS.md rule 16): a second writer that
# rewrites it wholesale erases the other owner's declarations.
#
# WHAT IT DOES
# ------------
# Ensures /etc/systemd/system-preset/99-metixel.preset carries exactly one
# `<verb> <unit>` directive for each named unit, leaving every other line —
# comments, and the other owner's directives — untouched.  A changed directive is
# replaced in place rather than appended: systemd takes the LAST match in a
# preset file, so a stale opposite line is a live defect.
#
# 99- sorts after Debian's own 90-systemd.preset, and /etc/systemd/system-preset
# is the highest-priority preset directory, so nothing overrides what is written
# here.
#
# Usage:
#   sudo bash scripts/systemd_preset.sh [--dry-run] <enable|disable> UNIT [UNIT ...]
#
# Bare unit names are accepted (`hostapd`): `.service` is appended, because
# presets are matched on the full unit name.  One verb per invocation.
#
# Output: exactly one line on stdout on success, so a caller can report the
# change instead of re-deriving it:
#     unchanged      every requested declaration was already current
#     changed <n>    <n> directive(s) written (or planned, with --dry-run)
# Errors go to stderr.
#
# Exit codes: 0 = declaration ensured, 1 = bad usage or a write failure.

set -uo pipefail

# Test seam (same pattern as nginx_apply.sh's METIXEL_NGINX_DIR): unit tests point
# the preset directory at a temp dir.  Production never sets it.
PRESET_DIR="${METIXEL_SYSTEMD_PRESET_DIR:-/etc/systemd/system-preset}"
# The single Metixel-owned preset file.  Shared by its owners through THIS script.
PRESET_FILE="${PRESET_DIR}/99-metixel.preset"

DRY_RUN="no"
VERB=""
UNITS=()

_usage() { sed -n '2,/^# Exit codes:/p' "$0"; }

for _arg in "$@"; do
    case "${_arg}" in
        --dry-run) DRY_RUN="yes" ;;
        -h|--help)
            _usage
            exit 0
            ;;
        enable|disable)
            if [ -n "${VERB}" ]; then
                echo "ERROR: two verbs given ('${VERB}' and '${_arg}') — one verb per invocation" >&2
                exit 1
            fi
            VERB="${_arg}"
            ;;
        -*)
            echo "ERROR: unknown argument: ${_arg}" >&2
            exit 1
            ;;
        *)
            case "${_arg}" in
                *[!A-Za-z0-9:@._-]*)
                    echo "ERROR: unacceptable unit name: '${_arg}'" >&2
                    exit 1
                    ;;
            esac
            UNITS+=("${_arg}")
            ;;
    esac
done

if [ -z "${VERB}" ]; then
    echo "ERROR: no verb — expected 'enable' or 'disable'" >&2
    _usage >&2
    exit 1
fi
if [ "${#UNITS[@]}" -eq 0 ]; then
    echo "ERROR: no units given" >&2
    _usage >&2
    exit 1
fi
# No euid check: the script writes system state, and a non-root invocation fails
# at the write with an explicit message (see the failure path below).  That also
# lets the unit tests exercise the real write path through the seam instead of
# only the dry-run preview.

# ── Requested declarations ────────────────────────────────────────────────────
# Preset files are matched on the FULL unit name, so a bare name is normalised.
declare -A WANT=()
ORDERED=()
for _unit in "${UNITS[@]}"; do
    case "${_unit}" in
        *.*) : ;;
        *) _unit="${_unit}.service" ;;
    esac
    if [ -n "${WANT[${_unit}]+x}" ]; then
        continue # same unit named twice — one directive
    fi
    WANT["${_unit}"]="${VERB} ${_unit}"
    ORDERED+=("${_unit}")
done

_write_header() {
    printf '%s\n' \
        "# Metixel Photoframe — systemd unit preset declarations." \
        "# GENERATED FILE — owned by scripts/systemd_preset.sh. Do not edit." \
        "# systemd applies unit presets when it populates /etc: the first boot of" \
        "# an image with an empty machine-id, and any \`preset-all\`.  A unit named" \
        "# nowhere takes systemd's default preset (enable), which re-arms services" \
        "# the install disabled.  nginx.service follows web.https_enabled" \
        "# (scripts/nginx_apply.sh); hostapd/dnsmasq follow scripts/reconcile.sh" \
        "# §6 (AP fallback is started by the backend, never at boot)." \
        ""
}

# ── Rewrite, preserving every line this script does not own ───────────────────
# Built in memory, not in a temp file: the callers run this on every update, and an
# unchanged file must cost nothing (AGENTS.md rule 9 — no flash writes for nothing).
OUT=()
CHANGED=0
declare -A SEEN=()

if [ -f "${PRESET_FILE}" ]; then
    while IFS= read -r _line || [ -n "${_line}" ]; do
        _unit=""
        case "${_line}" in
            'enable '*) _unit="${_line#enable }" ;;
            'disable '*) _unit="${_line#disable }" ;;
        esac
        if [ -n "${_unit}" ] && [ -n "${WANT[${_unit}]+x}" ]; then
            if [ -n "${SEEN[${_unit}]+x}" ]; then
                # A duplicate directive for a unit we own: dropping it IS a change
                # (systemd takes the last match, so two lines are two chances to
                # disagree with config.json).
                CHANGED=$((CHANGED + 1))
                continue
            fi
            SEEN["${_unit}"]=1
            OUT+=("${WANT[${_unit}]}")
            [ "${_line}" != "${WANT[${_unit}]}" ] && CHANGED=$((CHANGED + 1))
            continue
        fi
        OUT+=("${_line}")
    done <"${PRESET_FILE}"
else
    # No pipeline: a pipeline would run the loop in a subshell and lose OUT.
    while IFS= read -r _line; do
        OUT+=("${_line}")
    done < <(_write_header)
fi

for _unit in "${ORDERED[@]}"; do
    if [ -z "${SEEN[${_unit}]+x}" ]; then
        OUT+=("${WANT[${_unit}]}")
        SEEN["${_unit}"]=1
        CHANGED=$((CHANGED + 1))
    fi
done

if [ "${CHANGED}" -eq 0 ]; then
    # Nothing to write: not a byte, not an mtime bump.
    echo "unchanged"
    exit 0
fi
if [ "${DRY_RUN}" = "yes" ]; then
    echo "changed ${CHANGED}"
    exit 0
fi

if ! mkdir -p "${PRESET_DIR}" 2>/dev/null; then
    echo "ERROR: could not create ${PRESET_DIR} (system state — run with sudo)" >&2
    exit 1
fi
if printf '%s\n' "${OUT[@]}" >"${PRESET_FILE}.metixel-new" \
    && chmod 0644 "${PRESET_FILE}.metixel-new" \
    && mv -f "${PRESET_FILE}.metixel-new" "${PRESET_FILE}"; then
    echo "changed ${CHANGED}"
    exit 0
fi
echo "ERROR: could not write ${PRESET_FILE} (system state — run with sudo)" >&2
rm -f "${PRESET_FILE}.metixel-new"
exit 1
