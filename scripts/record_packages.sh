#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
#
# Metixel Photoframe — record the Metixel-managed package manifest.
#
# WHY THIS EXISTS
# ---------------
# ``data/installed_packages.json`` is the record of which apt/pip packages
# METIXEL installed.  It is what lets a later update remove the ones this
# release no longer needs (scripts/update.sh step [3/8]) without touching
# anything the user or the distro installed.
#
# Two callers, one implementation:
#   * scripts/update.sh — on every install and every OTA, AFTER the obsolete
#     removal has read the previous manifest and after the swap health-checked;
#   * metixel-pi-gen (stage-metixel/01-metixel-install) — right after it runs
#     scripts/ota_install.sh inside the build chroot, so a freshly imaged frame
#     starts with the same bookkeeping a device that installed through
#     update.sh has.  Without it the image has no manifest, so the first OTA on
#     a new device has nothing to compare against: packages the image itself
#     installed are never recognised as Metixel-managed, and never cleaned up
#     when a later release drops them.
#
# ORDER MATTERS: update.sh READS the previous manifest before it records the new
# one.  This script only writes; callers decide when.
#
# Usage: bash scripts/record_packages.sh [REPO]
#   REPO  release checkout whose requirements-system.txt / requirements-pip.txt
#         describe the installed set (default: ${METIXEL_INSTALL_ROOT}/live)
#
# Writes ${METIXEL_INSTALL_ROOT}/data/installed_packages.json
# Exit codes: 0 = recorded, 1 = the manifest could not be written.

set -uo pipefail

INSTALL_ROOT="${METIXEL_INSTALL_ROOT:-/opt/metixel}"
REPO="${1:-${INSTALL_ROOT}/live}"
STATE_PATH="${INSTALL_ROOT}/data/installed_packages.json"

if [ ! -d "${REPO}" ]; then
    echo "ERROR: release checkout not found: ${REPO}" >&2
    exit 1
fi

# Refuse rather than write an empty manifest: an empty manifest is read by the
# next update as "Metixel installed nothing", which makes it purge every
# previously recorded package.  A release always ships both files; their absence
# means the wrong directory was passed, not that the release is empty.
if [ ! -f "${REPO}/requirements-system.txt" ] && [ ! -f "${REPO}/requirements-pip.txt" ]; then
    echo "ERROR: ${REPO} ships neither requirements-system.txt nor requirements-pip.txt" >&2
    echo "       Refusing to overwrite ${STATE_PATH} with an empty manifest." >&2
    exit 1
fi

python3 - "${STATE_PATH}" "${REPO}/requirements-system.txt" "${REPO}/requirements-pip.txt" <<'PYEOF'
import json, os, sys

state_path, req_sys, req_pip = sys.argv[1], sys.argv[2], sys.argv[3]

def names(path):
    out = []
    if not path or not os.path.isfile(path):
        return out
    for ln in open(path):
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        nm = ln.split(";", 1)[0].strip().split("[", 1)[0].strip()
        for ch in "=<>~! \t":
            nm = nm.split(ch, 1)[0].strip()
        if nm:
            out.append(nm)
    return out

data = {"apt": names(req_sys), "pip": names(req_pip)}
os.makedirs(os.path.dirname(state_path), exist_ok=True)
with open(state_path, "w") as f:
    json.dump(data, f, indent=2)
print("  recorded", len(data["apt"]), "apt and", len(data["pip"]), "pip packages")
PYEOF
rc=$?
if [ "${rc}" -ne 0 ]; then
    echo "ERROR: could not write ${STATE_PATH}" >&2
    exit 1
fi
exit 0
