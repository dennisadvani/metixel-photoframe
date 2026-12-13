#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
#
# Run the on-frame functional gate several times in a row, and judge each run by the
# frame's own log as well as by its assertions.
#
# Why this exists: one green run is not repeatability.  The interesting failure is the one
# a run LEAVES BEHIND — radio state, a playlist entry, or a sync folder that makes the NEXT
# run fail for a reason that has nothing to do with the code under test.  So this gate:
#
#   * runs the suites SEQUENTIALLY, never in parallel — every suite acts on one wlan0, one
#     hostapd unit, one slideshow playlist and one config file;
#   * requires the runs to be CONSECUTIVE: the first failing run stops the gate, because
#     the point is a frame that stays good, not a suite that passes once in three tries;
#   * reads the backend/frontend journals for each run's window, because a run that passes
#     while writing tracebacks into a healthy device's log has a real problem that no
#     assertion noticed (that is how the queue-processing-deleted-media and the
#     deleted-slide-black-screen defects were found);
#   * hands the frame back in a known state — `run_functional_tests.sh` already reports and
#     repairs the leftover state at the end of every run.
#
# Usage:
#   scripts/run_functional_gate.sh <pi-host> [<pi-user>] [options]
#
# Options:
#   --runs N        consecutive runs required (default 3)
#   --log-dir DIR   where each run's full output is written
#                   (default: /tmp/metixel-gate-<host>-<timestamp>)
#   --with-web      run the Playwright suite against the same frame afterwards
#   --web-only      skip the functional runs and judge only the Playwright suite, with the
#                   same journal window and the same counters.  Use it when the functional
#                   gate has already passed on this host and the thing under investigation is
#                   the dashboard: a full gate is ~45 minutes, most of it functional.
#   --keep-going    keep running after a failure (diagnostics only — the gate still fails)
#
# Any other option is passed through to run_functional_tests.sh (for example
# --allow-skips, or --wifi-only for a fast network-only pass).
#
# Exit status: 0 only if every run passed AND every must-be-zero journal counter was zero
# (and, with --with-web or --web-only, the same for the web suite's window).  A suite that
# passes while the frame writes ERROR/Traceback lines into its log has a defect no assertion
# noticed, and that is what this gate is for.

set -uo pipefail

usage() {
    # Print the header comment block itself, so the usage text cannot drift from the
    # file it lives in: everything from line 3 up to the first non-comment line.
    awk 'NR > 2 && /^#/ { sub(/^# ?/, ""); print; next } NR > 2 { exit }' "${BASH_SOURCE[0]}"
}

PI_HOST=""
PI_USER="pi"
RUNS=3
LOG_DIR=""
WITH_WEB=0
WEB_ONLY=0
KEEP_GOING=0
PASSTHROUGH=()

#: Positional loop rather than `for arg in "$@"`, so `--runs 5` can consume its value.
args=("$@")
i=0
while [[ "${i}" -lt "${#args[@]}" ]]; do
    arg="${args[${i}]}"
    case "${arg}" in
        --runs)
            i=$((i + 1))
            RUNS="${args[${i}]:-}"
            ;;
        --runs=*)
            RUNS="${arg#--runs=}"
            ;;
        --log-dir)
            i=$((i + 1))
            LOG_DIR="${args[${i}]:-}"
            ;;
        --log-dir=*)
            LOG_DIR="${arg#--log-dir=}"
            ;;
        --with-web)
            WITH_WEB=1
            ;;
        --web-only)
            WEB_ONLY=1
            WITH_WEB=1
            ;;
        --keep-going)
            KEEP_GOING=1
            ;;
        -h | --help)
            usage
            exit 0
            ;;
        *)
            if [[ -z "${PI_HOST}" ]]; then
                PI_HOST="${arg}"
            elif [[ "${PI_USER}" == "pi" ]]; then
                PI_USER="${arg}"
            else
                PASSTHROUGH+=("${arg}")
            fi
            ;;
    esac
    i=$((i + 1))
done

if [[ "${WEB_ONLY}" -eq 1 ]]; then
    #: Web-only means web-only: the functional runs are what --web-only exists to skip.
    RUNS=0
fi

if [[ -z "${PI_HOST}" || ! "${RUNS}" =~ ^[0-9]+$ || ( "${RUNS}" -lt 1 && "${WEB_ONLY}" -ne 1 ) ]]; then
    echo "usage: run_functional_gate.sh <pi-host> [<pi-user>] [--runs N] [--with-web] [--web-only]" >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
LOG_DIR="${LOG_DIR:-/tmp/metixel-gate-${PI_HOST}-$(date +%Y%m%d-%H%M%S)}"
mkdir -p "${LOG_DIR}"

#: Keepalives must match the runner's: the Wi-Fi/AP suites knock the network over on
#: purpose, and a dropped session here would look like a failed run.
SSH_OPTS=(-o ServerAliveInterval=5 -o ServerAliveCountMax=12)

#: Journal noise that must stay at zero for the gate to mean anything.  Each of these was
#: once a real defect that no test assertion could see.
NOISE_PATTERNS=(
    'AP died unexpectedly'
    'Failed to process image|Failed to scan video|IMG failed|Could not read video'
    'Album folder .* is still in place'
    'rendering blank frame'
    '\[ERROR\]|Traceback'
)

#: Informational counters: expected to appear, and worth watching, but not failures.
#: A strict album sync deletes media the queue has already picked up, so "gone" lines are
#: the honest version of what used to be a traceback per file.  "too small for the GPU" is
#: the frame upsampling a 1px image instead of going black on it, and "still being processed"
#: is a prune deferring a file the optimiser has open to the next cycle.
INFO_PATTERNS=(
    '\[OPTQ\] (IMG|VID) gone'
    'State: '
    'Slide is no longer on disk'
    'too small for the GPU'
    'Deferring .* still being processed'
)

#: Host noise that is not Metixel's, excluded from the ERROR counter but still counted.
#:
#: ``[ERROR] [libinput] … client bug: event processing lagging behind by 21ms`` comes from
#: cage's libinput, about the cursor-hider's virtual mouse while the machine is loaded (a
#: backend restart plus ffmpeg).  Metixel's own ERROR rule stays absolute; this is a
#: compositor complaining about scheduling, and it must not be able to mask or manufacture a
#: Metixel failure.  If it starts appearing on a quiet frame, the cursor hider's rate is the
#: thing to look at.
HOST_NOISE_EXCLUDE='\[ERROR\] \[libinput\].*lagging behind'
INFO_PATTERNS+=(
    '\[ERROR\] \[libinput\].*lagging behind'
)

#: Count journal lines for a unit inside one run's window.
#:
#: The window is measured on the FRAME's clock: journalctl selects by the journal's
#: timestamps, and a workstation a few seconds off either cuts the start of the run or
#: includes the previous one.  `journalctl | grep -c` exits 1 when the answer is 0, which
#: IS the answer we want, so the exit status is not useful here.
journal_count() {
    local unit="$1" since="$2" pattern="$3" exclude="${4:-}" kind="${5:-noise}" n drop=""
    if [[ -n "${exclude}" ]]; then
        drop="grep -vE '${exclude}' | "
    fi
    n=$(ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" \
        "sudo journalctl -u ${unit} --since '${since}' --no-pager 2>/dev/null | ${drop}grep -cE '${pattern}'")
    printf '      %-58s %s\n' "${unit} ${pattern}:" "${n:-0}"
    #: A must-be-zero counter is a verdict, not a reading.  Printing it and moving on is how a
    #: run gets called clean while the frame wrote an ERROR into its log.
    if [[ "${kind}" == "noise" && "${n:-0}" -gt 0 ]]; then
        NOISE_TOTAL=$((NOISE_TOTAL + n))
        NOISE_HITS+=("${unit}: ${pattern} = ${n}")
    fi
}

#: One line of the frame's own view of itself at the end of a run.
host_state() {
    ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" "
        for u in metixel-backend metixel-cage.service hostapd dnsmasq; do
            # is-active prints the state AND exits non-zero for an inactive unit: capturing
            # its output is the answer, and adding \`|| echo inactive\` on top of it prints
            # the word twice, on two lines.
            printf '      %-18s %s\n' \"\$u\" \"\$(systemctl is-active \"\$u\" 2>/dev/null)\";
        done
        # iw lives in /usr/sbin, which is not on the ssh or systemd PATH — a bare \`iw\`
        # failing here must never be read as 'there is no AP'.
        /usr/sbin/iw dev wlan0 info 2>/dev/null | grep -E 'type' | sed 's/^/      wlan0: /'
        f=/run/metixel/frontend_heartbeat.json
        if [ -f \"\$f\" ]; then
            printf '      %-18s %ss old\n' heartbeat \"\$(( \$(date +%s) - \$(stat -c %Y \"\$f\") ))\"
        else
            printf '      %-18s MISSING (frontend not rendering)\n' heartbeat
        fi
    "
}

overall=0
web_rc=0

for run in $(seq 1 "${RUNS}"); do
    echo "############### FUNCTIONAL RUN ${run}/${RUNS} against ${PI_HOST}"
    # The frame's clock, in the form journalctl --since accepts.
    since=$(ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" "date +%Y-%m-%dT%H:%M:%S")
    t0=${SECONDS}
    "${REPO_ROOT}/scripts/run_functional_tests.sh" "${PI_HOST}" "${PI_USER}" \
        ${PASSTHROUGH+"${PASSTHROUGH[@]}"} >"${LOG_DIR}/functional-${run}.log" 2>&1
    rc=$?
    dur=$((SECONDS - t0))

    echo "    rc=${rc} in ${dur}s   log: ${LOG_DIR}/functional-${run}.log"
    grep -E "^==> Functional tests (FAILED|complete)" "${LOG_DIR}/functional-${run}.log" |
        sed 's/^/      /'
    echo "    suites:"
    grep -E "^=+ [0-9]+ (passed|failed)" "${LOG_DIR}/functional-${run}.log" |
        sed -E 's/^=+ /      /; s/ =+$//'
    grep -E "^      - " "${LOG_DIR}/functional-${run}.log" | sed 's/^/      failed suite:/'

    NOISE_TOTAL=0
    NOISE_HITS=()
    echo "    journal for this run (noise that must stay at zero):"
    for pat in "${NOISE_PATTERNS[@]}"; do
        excl=""
        if [[ "${pat}" == *'Traceback'* ]]; then
            excl="${HOST_NOISE_EXCLUDE}"
        fi
        journal_count metixel-backend "${since}" "${pat}" "${excl}"
        journal_count metixel-cage.service "${since}" "${pat}" "${excl}"
    done
    echo "    journal for this run (informational):"
    for pat in "${INFO_PATTERNS[@]}"; do
        journal_count metixel-backend "${since}" "${pat}" "" info
        journal_count metixel-cage.service "${since}" "${pat}" "" info
    done
    if [[ "${NOISE_TOTAL}" -gt 0 ]]; then
        #: Even if pytest was green: the frame wrote something a healthy device must not write.
        overall=1
        echo "    RUN ${run} JOURNAL NOISE (${NOISE_TOTAL} line(s)):"
        for hit in "${NOISE_HITS[@]}"; do
            echo "      ${hit}"
        done
    fi

    echo "    frame state at the end of the run:"
    host_state

    if [[ "${rc}" -ne 0 ]]; then
        overall=1
        echo "    RUN ${run} FAILED — the failing lines:"
        grep -E "^(FAILED|E  |assert)" "${LOG_DIR}/functional-${run}.log" | head -20 |
            sed 's/^/      /'
        if [[ "${KEEP_GOING}" -eq 0 ]]; then
            echo ""
            echo "    Stopping: the gate asks for ${RUNS} CONSECUTIVE passes. A run that"
            echo "    leaves the frame in a bad state is the failure this gate exists to"
            echo "    catch, so running on would judge a different frame."
            echo "    Recovery ladder for the frame: see docs/testing.md."
            break
        fi
    fi
done

if [[ "${WITH_WEB}" -eq 1 && "${overall}" -eq 0 ]]; then
    echo ""
    echo "############### WEB SUITE (Playwright) against http://${PI_HOST}"
    web_since=$(ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" "date +%Y-%m-%dT%H:%M:%S")
    (cd "${REPO_ROOT}/testing/web-tests" && METIXEL_URL="http://${PI_HOST}" \
        npx playwright test) >"${LOG_DIR}/web.log" 2>&1
    web_rc=$?
    echo "    rc=${web_rc}   log: ${LOG_DIR}/web.log"
    tail -15 "${LOG_DIR}/web.log" | sed 's/^/      /'
    # The web suite uploads and deletes real media through the dashboard, so the frame's
    # log during it is part of the gate: the 1x1 fixtures and the delete-and-reload cycles
    # are exactly the paths the functional suites cannot reach.
    NOISE_TOTAL=0
    NOISE_HITS=()
    echo "    journal for the web run (noise that must stay at zero):"
    for pat in "${NOISE_PATTERNS[@]}"; do
        excl=""
        if [[ "${pat}" == *'Traceback'* ]]; then
            excl="${HOST_NOISE_EXCLUDE}"
        fi
        journal_count metixel-backend "${web_since}" "${pat}" "${excl}"
        journal_count metixel-cage.service "${web_since}" "${pat}" "${excl}"
    done
    echo "    journal for the web run (informational):"
    for pat in "${INFO_PATTERNS[@]}"; do
        journal_count metixel-backend "${web_since}" "${pat}" "" info
        journal_count metixel-cage.service "${web_since}" "${pat}" "" info
    done
    if [[ "${NOISE_TOTAL}" -gt 0 ]]; then
        #: The web suite uploaded and deleted real media on a healthy frame.  If the frame wrote
        #: an ERROR while every assertion passed, the assertion missed the defect.
        overall=1
        echo "    WEB RUN JOURNAL NOISE (${NOISE_TOTAL} line(s)):"
        for hit in "${NOISE_HITS[@]}"; do
            echo "      ${hit}"
        done
    fi
    if [[ "${web_rc}" -ne 0 ]]; then
        overall=1
    fi
fi

echo ""
if [[ "${overall}" -eq 0 ]]; then
    if [[ "${WEB_ONLY}" -eq 1 ]]; then
        echo "############### GATE PASSED: web suite clean, journal clean"
        echo "                     (functional runs skipped — --web-only)"
    else
        echo "############### GATE PASSED: ${RUNS} consecutive functional run(s) clean"
        [[ "${WITH_WEB}" -eq 1 ]] && echo "                     web suite clean, journal clean"
    fi
else
    echo "############### GATE FAILED — logs in ${LOG_DIR}"
fi
exit "${overall}"
