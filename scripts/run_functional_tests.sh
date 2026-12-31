#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
#
# Run the on-Pi functional (hardware) test suite against a Raspberry Pi.
#
# The suite exercises the real Wi-Fi/AP stack (nmcli, hostapd, dnsmasq) and
# passwordless sudo, so it must run ON the Pi as the `pi` user — not in CI.
#
# Usage:
#   scripts/run_functional_tests.sh <pi-host> [<pi-user>] [--wifi-only] [--allow-skips]
#
#   <pi-host>    IP or hostname of the Pi (e.g. 192.168.222.122)
#   <pi-user>    SSH user (default: pi)
#   --wifi-only  Skip the AP test (run only Wi-Fi + sudo in test mode)
#   --allow-skips  Accept suites where tests SKIPPED (default: a skip fails the
#                  run).  Only for hardware that cannot support a test.
#
# EXIT STATUS: non-zero if ANY suite failed, skipped anything, or collected no
# tests.  A skip is a failure by default because a skipped functional test
# proves nothing about the device — treating skips as success is what let a
# completely dead AP/DHCP stack report a green run.
#
# Prerequisites on the Pi:
#   * wlan0 Wi-Fi radio + an Ethernet uplink for control
#   * passwordless sudo for the user (pi ALL=(ALL) NOPASSWD: ALL)
#   * the backend/frontend services running (the tests hit the live API)
#   * testing/functional/.env with METIXEL_TEST_WIFI_SSID/PASSWORD
#
# The LATEST local tests are copied to a fresh tmp dir on the Pi and run from
# there — so you can iterate on the tests without syncing the whole repo.  Most
# tests talk to the RUNNING backend over HTTP (:8080) and read /run/metixel
# state files.  The Wi-Fi + AP tests additionally import `metixel.*` directly,
# so they run with PYTHONPATH=${METIXEL_SRC} pointing at the live checkout the
# services run from (the pip editable install's .pth can go stale after a
# Blue/Green release swap, since old release dirs are deleted).
#
# The Wi-Fi tests run with METIXEL_NETWORK_TEST_MODE=1 so Ethernet is ignored
# for connectivity (the Pi stays reachable over SSH).  The AP test runs in a
# SEPARATE invocation because starting hostapd takes wlan0 out of client mode.
set -euo pipefail

PI_HOST=""
PI_USER="pi"
WIFI_ONLY=0
#: Filesystem path to the metixel source package ON the Pi (the wifi/AP tests
#: import `metixel.*` directly).  Defaults to the canonical live checkout the
#: systemd services run from; override with METIXEL_SRC if the layout differs.
METIXEL_SRC="${METIXEL_SRC:-/opt/metixel/live/src}"
for arg in "$@"; do
    case "${arg}" in
        --wifi-only)
            WIFI_ONLY=1
            ;;
        --allow-skips)
            # Accept a suite where some tests skipped.  Only for hardware that
            # genuinely cannot support a test (no wlan0, no monitor on DDC);
            # otherwise a skip means the suite did not actually check anything.
            ALLOW_SKIPS=1
            ;;
        *)
            if [[ -z "${PI_HOST}" ]]; then
                PI_HOST="${arg}"
            elif [[ "${PI_USER}" == "pi" ]]; then
                PI_USER="${arg}"
            fi
            ;;
    esac
done
if [[ -z "${PI_HOST}" ]]; then
    echo "usage: run_functional_tests.sh <pi-host> [<pi-user>] [--wifi-only] [--allow-skips]" >&2
    exit 1
fi

# Local functional-test dir (the source of truth for the latest tests).
LOCAL_FUNC="$(cd "$(dirname "${BASH_SOURCE[0]}")/../testing/functional" && pwd)"
LOCAL_ENV="${LOCAL_FUNC}/.env"

# Fresh tmp dir on the Pi to hold the copied tests.
REMOTE_TMP="/tmp/metixel-functional-$(date +%s)"
REMOTE_FUNC="${REMOTE_TMP}"

#: Keepalives for every ssh/scp in this script.
#:
#: Several suites deliberately churn the network (the Wi-Fi tests disconnect
#: wlan0 and raise an AP), and OpenSSH drops a session that has had no traffic
#: for a minute or so — it reports "Timeout, server … not responding" and the
#: suite dies mid-run with rc=255, having proved nothing.  A 5s probe with 12
#: missed probes tolerated (60s) rides out the flap.  Without an explicit
#: ServerAliveInterval there is NO keepalive at all, so the client gives up on
#: its own idle timer instead of the tests finishing.
SSH_OPTS=(-o ServerAliveInterval=5 -o ServerAliveCountMax=12)

#: Frontend unit.  `metixel-cage.service` declares `Requires=metixel-backend.service`,
#: so anything that stops the backend stops the display too (see backend_pause).
FRONTEND_UNIT="metixel-cage.service"

#: systemd drop-in that puts the RUNNING BACKEND into network test mode.
#:
#: METIXEL_NETWORK_TEST_MODE only affects a process it is exported into.  The
#: Wi-Fi tests set it for their own pytest process, but the AP/captive-portal
#: tests talk to the BACKEND over HTTP — and that backend is a systemd service
#: that never sees the variable.  Without this drop-in its NetworkController
#: treats the Ethernet uplink as "connected" and correctly refuses to raise the
#: AP, so every captive-portal test skipped.
#:
#: A drop-in (not the unit) keeps the shipped unit untouched, and `systemctl
#: revert` removes it cleanly even if this script is interrupted.
TESTMODE_DROPIN="/etc/systemd/system/metixel-backend.service.d/zz-functional-test-mode.conf"


echo "==> Copying latest functional tests to ${PI_USER}@${PI_HOST}:${REMOTE_FUNC}"
ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" "mkdir -p ${REMOTE_FUNC}"

# Copy the latest local test files + conftest to the tmp dir.
scp "${SSH_OPTS[@]}" "${LOCAL_FUNC}"/*.py "${PI_USER}@${PI_HOST}:${REMOTE_FUNC}/"

# Push the gitignored .env credentials if a local one exists (the tests need
# it, but it is not part of the git clone).
if [[ -f "${LOCAL_ENV}" ]]; then
    echo "==> Pushing local .env credentials"
    scp "${SSH_OPTS[@]}" "${LOCAL_ENV}" "${PI_USER}@${PI_HOST}:${REMOTE_FUNC}/.env"
else
    echo "==> No local .env found — using the Pi's existing one (if any)"
fi

#: Restart both Metixel services as ONE transaction.
#:
#: `metixel-cage.service` declares `Requires=metixel-backend.service`, so restarting the
#: backend on its own takes the frontend down and does NOT bring it back: a later plain
#: `systemctl start metixel-backend` leaves the frame black, with a healthy-looking API
#: and no heartbeat.  Every step that restarts the backend must name both units and let
#: systemd order them (frontend down first, backend up first).
restart_services() {
    ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" \
        "sudo -n systemctl restart ${FRONTEND_UNIT} metixel-backend"
}

#: Shared readiness wait: the STRICT health gate, then the monitor boot window.
#:
#: Plain /api/health answers 200 the moment Flask binds — before anything is rendering,
#: and before the network monitor has finished its boot sequence.  That sequence sleeps
#: ~10 s and then ticks, and a tick that still sees an upstream connection reverts
#: AP_ACTIVE -> CLIENT_CONNECTED and clears the portal PIN; a suite that starts inside
#: that window has its AP torn down mid-run, so the first captive-portal test passes and
#: the rest fail with "No PIN active".  `require=render` is what proves the frontend is
#: back, which matters because a backend restart took it down on purpose.
wait_ready() {
    local timeout="${1:-60}"
    local settle="${2:-20}"
    local waited=0
    while [[ "${waited}" -lt "${timeout}" ]]; do
        if ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" \
            "curl -fsS --max-time 3 'http://127.0.0.1:8080/api/health?require=render' >/dev/null 2>&1"; then
            echo "    backend serving with a beating frontend after ${waited}s"
            if [[ "${settle}" -gt 0 ]]; then
                echo "    waiting ${settle}s for the network monitor to settle"
                sleep "${settle}"
            fi
            return 0
        fi
        sleep 2
        waited=$((waited + 2))
    done
    echo "    ! services were not both healthy within ${timeout}s" >&2
    return 1
}

#: Pre-flight: put the frame in the state the suites assume.
#:
#: Several suites assert device state, so state left behind by an interrupted
#: run (a test-mode drop-in, a hot AP, a stopped frontend) makes the NEXT run
#: fail for reasons that have nothing to do with the code under test — the same
#: lesson already learned in the Playwright global-setup.  Normalise first, and
#: say out loud what was normalised.
preflight_host() {
    echo ""
    echo "==> Pre-flight: verifying the frame is in a testable state"

    if ! ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" \
        "systemctl is-active --quiet metixel-backend && systemctl is-active --quiet ${FRONTEND_UNIT}"; then
        echo "    ! metixel-backend or ${FRONTEND_UNIT} is not running — starting them before anything else"
        restart_services >/dev/null 2>&1
        sleep 15
    fi

    if ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" "test -f ${TESTMODE_DROPIN}"; then
        echo "    ! leftover network test-mode drop-in from an interrupted run — removing it"
        ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" \
            "sudo -n rm -f ${TESTMODE_DROPIN}; sudo -n systemctl daemon-reload" >/dev/null 2>&1
        restart_services >/dev/null 2>&1
        sleep 15
    fi

    if ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" "systemctl is-active --quiet hostapd"; then
        echo "    ! captive-portal AP still broadcasting from an interrupted run — stopping it"
        ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" \
            "sudo -n systemctl stop hostapd dnsmasq; sudo -n ip addr del 192.168.42.1/24 dev wlan0 2>/dev/null; sudo -n nmcli device set wlan0 managed yes" \
            >/dev/null 2>&1
    fi

    # The heartbeat is the frontend proving it is actually rendering: without it
    # the media/slideshow suites have no baseline and fail as "no current media".
    if ! ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" \
        "f=/run/metixel/frontend_heartbeat.json; [ -f \"\$f\" ] && [ \"\$(( \$(date +%s) - \$(stat -c %Y \"\$f\") ))\" -lt 120 ]"; then
        echo "    ! frontend heartbeat is missing or stale — restarting the frontend"
        ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" "sudo -n systemctl restart ${FRONTEND_UNIT}" >/dev/null 2>&1
        sleep 20
    fi

    echo "    frame ready"
}

#: Report (and repair) what the run leaves the device running with.
#:
#: The suites deliberately raise hotspots and restart services, so a finished
#: run can leave the frame broadcasting a setup AP with nothing connected to it,
#: or with the frontend mid-restart.  Both look like a broken device to whoever
#: picks it up next — and the AP one is silently corrected by the NEXT run's
#: pre-flight instead of being noticed here.
report_host_state() {
    echo ""
    echo "==> Frame state after the run"

    if ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" "systemctl is-active --quiet hostapd"; then
        echo "    ! a captive-portal AP is still broadcasting — stopping it"
        ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" \
            "sudo -n systemctl stop hostapd dnsmasq; sudo -n ip addr del 192.168.42.1/24 dev wlan0 2>/dev/null; sudo -n nmcli device set wlan0 managed yes" \
            >/dev/null 2>&1
    fi

    if ! ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" "systemctl is-active --quiet ${FRONTEND_UNIT}"; then
        echo "    ! ${FRONTEND_UNIT} is down — restarting it so the frame is left displaying"
        ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" "sudo -n systemctl restart ${FRONTEND_UNIT}" >/dev/null 2>&1
    fi

    # The frontend writes its heartbeat once the render loop starts, which is a
    # few seconds after a restart: wait once before judging it, otherwise every
    # run ends with a false alarm.
    ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" \
        "for i in \$(seq 1 15); do f=/run/metixel/frontend_heartbeat.json; [ -f \"\$f\" ] && exit 0; sleep 2; done; exit 0" \
        >/dev/null 2>&1

    ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" \
        "for u in metixel-backend ${FRONTEND_UNIT} hostapd dnsmasq; do printf '    %-18s %s\n' \"\$u\" \"\$(systemctl is-active \"\$u\" 2>/dev/null || echo inactive)\"; done; \
         f=/run/metixel/frontend_heartbeat.json; if [ -f \"\$f\" ]; then printf '    %-18s %ss old\n' heartbeat \"\$(( \$(date +%s) - \$(stat -c %Y \"\$f\") ))\"; else printf '    %-18s MISSING (frontend not rendering)\n' heartbeat; fi"
}

# ── Test invocations ───────────────────────────────────────────────────────
#
# Each suite runs in its own ssh session, and a FAILURE must fail this script.
#
# Why `run_suite` exists rather than a bare `ssh … pytest`:
#   * `set -e` DOES abort on a non-zero ssh, and ssh DOES propagate pytest's
#     exit code when it is the last command.  So a plain failure was never the
#     problem.
#   * The problem is SKIPS.  pytest exits 0 when every test in a suite was
#     skipped, so a suite that never ran (missing .env, missing smbclient, no
#     wlan0) reported exactly like a passing one.  That is how 50 skipped tests
#     looked like a green run while the AP/DHCP stack was broken.
#   * A whole-suite skip is therefore treated as a FAILURE by default.  Pass
#     --allow-skips (or set METIXEL_ALLOW_SKIPS=1) for the one legitimate case:
#     exercising a suite on hardware that genuinely cannot support it.
#
# `-p no:cacheprovider` keeps pytest from writing .pytest_cache into the tmp
# dir, and `-rs` prints the skip reasons so a skip is never silent.
ALLOW_SKIPS="${METIXEL_ALLOW_SKIPS:-0}"
FAILED_SUITES=()

# Run one suite over ssh.  Usage: run_suite <label> <remote-pytest-args…>
#
# Captures the output so an all-skipped suite can be detected: pytest exits 0
# whether every test PASSED or every test was SKIPPED, and only the output
# distinguishes them.  Every suite here is small, so buffering the text is
# cheaper than the alternative (misreading a dead suite as a healthy one).
run_suite() {
    local label="$1"
    shift
    echo ""
    echo "==> ${label}"

    local rc=0 out="" attempt=0
    # The remote exit code IS pytest's: it is the last command, and nothing
    # follows it in the compound command.  Do not append an echo — that would
    # mask pytest's status with the echo's own 0.
    while :; do
        out="$(ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" \
            "cd ${REMOTE_FUNC} && ${REMOTE_PYTEST_PREFIX} python3 -m pytest $* -m functional -v --no-cov -rs -p no:cacheprovider" 2>&1)" \
            || rc=$?
        # rc=255 is not a pytest status (pytest tops out at 5): it is ssh's own
        # transport failure, so nothing in the suite was judged.  Wi-Fi/AP suites
        # knock the network over on purpose, and a suite that died of a dropped
        # session has proved nothing either way — run it once more.  Any other
        # non-zero status is a real test result and is never retried.
        if [[ "${rc}" -eq 255 && "${attempt}" -eq 0 ]]; then
            echo "    ! ${label}: ssh session died mid-run (rc=255) — retrying once"
            attempt=1
            rc=0
            sleep 15
            continue
        fi
        break
    done
    printf '%s\n' "${out}"

    if [[ "${rc}" -eq 5 ]]; then
        echo "    ! ${label}: NO TESTS COLLECTED (rc=5)"
        FAILED_SUITES+=("${label} — no tests collected")
        return 1
    fi
    if [[ "${rc}" -ne 0 ]]; then
        echo "    ! ${label}: pytest exited ${rc}"
        FAILED_SUITES+=("${label} — rc=${rc}")
        return 1
    fi

    # rc=0.  Distinguish "passed" from "everything skipped": pytest's summary
    # line is the only signal it gives us.  "N passed" with no "skipped" is a
    # real run; anything else means tests were silently inert.
    if [[ "${ALLOW_SKIPS}" == "1" ]]; then
        return 0
    fi
    local passed skipped
    passed="$(grep -oE '[0-9]+ passed' <<<"${out}" | tail -1 | grep -oE '[0-9]+' || echo 0)"
    skipped="$(grep -oE '[0-9]+ skipped' <<<"${out}" | tail -1 | grep -oE '[0-9]+' || echo 0)"
    if [[ "${skipped}" -gt 0 ]]; then
        echo "    ! ${label}: ${skipped} test(s) SKIPPED, ${passed} passed."
        echo "      A skipped functional test proves nothing about the device."
        echo "      Fix the prerequisite above, or pass --allow-skips to accept it."
        FAILED_SUITES+=("${label} — ${skipped} skipped, ${passed} passed")
        return 1
    fi
    if [[ "${passed}" -eq 0 ]]; then
        echo "    ! ${label}: no tests ran (summary had no 'passed' count)"
        FAILED_SUITES+=("${label} — nothing ran")
        return 1
    fi
    return 0
}

REMOTE_PYTEST_PREFIX=""

preflight_host

# NOTE: every call is suffixed with `|| true`.  run_suite deliberately returns
# non-zero for a failed/skipped suite, and under `set -e` an unchecked non-zero
# return would abort the WHOLE script — skipping the summary and the `exit 1`
# below, so the run would report success by dying quietly.  The failure is
# recorded in FAILED_SUITES instead; the exit status is decided at the end.
run_suite "Smoke test (running backend/frontend stack)" \
    test_smoke.py || true
run_suite "QML renderer features (Qt stack, ambient round-trip, test patterns, screenshots)" \
    test_qml_features.py || true
run_suite "Display rotation (panel rotation applies after restart)" \
    test_display_rotation.py || true
run_suite "Core-experience tests (media scan, slideshow advance, rotate/show-now, config persistence)" \
    test_media.py test_rotate_show.py test_config.py || true
run_suite "Immich sync test" \
    test_immich.py || true
run_suite "Google Photos sync test" \
    test_google_photos.py || true
run_suite "MQTT / Home Assistant test" \
    test_mqtt.py || true

# Put the backend into network test mode (Ethernet ignored for connectivity, so
# the AP can be exercised while the Pi stays reachable over SSH).  Restores the
# previous state on exit, including on Ctrl-C.
#
# This doubles as the reset that the network suites need: restarting the backend builds
# a NEW NetworkController, and that is the only reliable way out of a state machine left
# wherever an earlier run stopped.  `AP_EXHAUSTED` in particular is intentional terminal
# behaviour — a disconnected frame does not broadcast a setup hotspot forever — and the
# only things that leave it are a live connection, `POST /api/network/ap-start`, or a
# fresh process.  A fresh process also self-cleans: the controller stops a stale AP it
# finds at init.
backend_test_mode_on() {
    echo "==> Enabling backend network test mode + resetting the controller"
    ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" "sudo -n mkdir -p \"\$(dirname ${TESTMODE_DROPIN})\" && \
        printf '[Service]\nEnvironment=METIXEL_NETWORK_TEST_MODE=1\n' | sudo -n tee ${TESTMODE_DROPIN} >/dev/null && \
        sudo -n systemctl daemon-reload && sudo -n systemctl restart ${FRONTEND_UNIT} metixel-backend" || {
        echo "    ! could not enable backend test mode — AP/portal tests will skip" >&2
        return 1
    }
    if ! wait_ready 60; then
        echo "    ! backend did not come back healthy in test mode" >&2
        return 1
    fi
    return 0
}

backend_test_mode_off() {
    echo ""
    echo "==> Disabling backend network test mode (restoring the shipped unit)"
    ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" "sudo -n rm -f ${TESTMODE_DROPIN}; \
        sudo -n systemctl daemon-reload; sudo -n systemctl restart ${FRONTEND_UNIT} metixel-backend" 2>/dev/null \
        || echo "    ! could not restore the backend — check it manually" >&2
}

run_suite "DDC/CI monitor control test" \
    test_ddc.py || true
run_suite "Device-password test (console + Samba password sync)" \
    test_device_password.py || true
run_suite "HTTPS / certificate tests (nginx proxy + CA trust store)" \
    test_ssl.py || true

#: Pause the RUNNING backend for the Wi-Fi suite — and the frontend with it.
#:
#: test_wifi.py builds its OWN NetworkController and drives nmcli/hostapd
#: directly, while the daemon's controller does the same on its own schedule.
#: They act on one hostapd unit and one wlan0, so they race: the daemon tears
#: down an AP the test just raised (it sees Ethernet as "connected" unless a
#: leftover test-mode drop-in says otherwise), or raises one while the test is
#: mid-scan — and a scan in AP mode is illegal by design, so it comes back
#: empty.  Whether that race bit a run therefore depended on drop-in state left
#: behind by an earlier run.
#:
#: Neither test_sudo.py nor test_wifi.py talks to the backend over HTTP, so
#: stopping it for this suite removes the race without removing any coverage
#: (both drive the controller in-process).  The AP/captive-portal suite below
#: DOES query the backend, so it brings the backend back in test mode.
#:
#: The drop-in is removed here as well: a leftover one from an interrupted run
#: silently changes what the Wi-Fi suite measures.
#:
#: metixel-cage `Requires=metixel-backend.service`, so stopping the backend
#: stops the frontend too — and a later plain `start` of the backend does NOT
#: bring the frontend back.  Cage must therefore be stopped here and explicitly
#: started again in backend_resume, or every suite after this one runs against a
#: black screen (no heartbeat, no current_media) and fails for the wrong reason.
backend_pause() {
    echo ""
    echo "==> Pausing the backend for the Wi-Fi suite (one controller at a time)"
    ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" \
        "sudo -n rm -f ${TESTMODE_DROPIN}; sudo -n systemctl daemon-reload; sudo -n systemctl stop ${FRONTEND_UNIT} metixel-backend" \
        >/dev/null 2>&1 || echo "    ! could not pause the backend — the suite may race the daemon's controller" >&2
}

backend_resume() {
    restart_services >/dev/null 2>&1 \
        || echo "    ! could not restart the backend/frontend — check them manually" >&2
    # No settle here: the AP suite that follows restarts the backend again (in test
    # mode) and waits out the monitor boot window itself.
    wait_ready 60 0 || echo "    ! backend/frontend did not come back healthy" >&2
}

# test_sudo/test_wifi need the network test mode flag and the source on the
# import path.
REMOTE_PYTEST_PREFIX="METIXEL_NETWORK_TEST_MODE=1 PYTHONPATH=${METIXEL_SRC}"
backend_pause
run_suite "Wi-Fi + sudo + network-message tests (test mode)" \
    test_sudo.py test_wifi.py || true
backend_resume
REMOTE_PYTEST_PREFIX=""

if [[ "${WIFI_ONLY}" -eq 1 ]]; then
    echo ""
    echo "==> Skipping AP tests (--wifi-only)"
else
    # test_ap.py asserts the AP is UP; test_ap_dhcp.py asserts a client can
    # actually USE it.  Both are needed: the 1.2.4/1.2.5 bug passed every
    # "is it up?" assertion while handing out no addresses at all.
    #
    # test_captive_portal.py lives HERE because its PIN tests require an ACTIVE
    # captive portal.  All three files raise the AP through the BACKEND
    # (POST /api/network/ap-start) rather than calling start_ap_mode() in their own
    # process: the daemon's NetworkController polls `systemctl is-active hostapd`
    # every 5s and reads out-of-band churn as "AP died unexpectedly" -> AP_EXHAUSTED,
    # so a second controller ends up tearing down the very AP the suite is asserting
    # on.  Going through the API also mints the portal PIN, which the portal tests
    # need.  Either way the backend itself must be in test mode — hence the drop-in.
    REMOTE_PYTEST_PREFIX="PYTHONPATH=${METIXEL_SRC}"

    BACKEND_TEST_MODE_ON=0
    if backend_test_mode_on; then
        BACKEND_TEST_MODE_ON=1
        # Restore the backend even if the suite errors or the user hits Ctrl-C.
        trap 'backend_test_mode_off' EXIT INT TERM
    fi

    run_suite "AP functional tests (broadcast + DHCP lease + captive portal)" \
        test_ap.py test_ap_dhcp.py test_captive_portal.py || true

    if [[ "${BACKEND_TEST_MODE_ON}" -eq 1 ]]; then
        backend_test_mode_off
        trap - EXIT INT TERM
    fi
    REMOTE_PYTEST_PREFIX=""
fi

report_host_state

# Clean up the tmp dir on the Pi.
echo ""
echo "==> Cleaning up ${REMOTE_FUNC}"
ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" "rm -rf ${REMOTE_FUNC}"

# ── Result ─────────────────────────────────────────────────────────────────
echo ""
if [[ "${#FAILED_SUITES[@]}" -gt 0 ]]; then
    echo "==> Functional tests FAILED (${#FAILED_SUITES[@]} suite(s)):"
    printf '      - %s\n' "${FAILED_SUITES[@]}"
    #: The network suites act on real radio state, so a failure there can leave the frame
    #: mid-transition: a hotspot still broadcasting, wlan0 still released from
    #: NetworkManager, or a controller sitting in `AP_EXHAUSTED`.  That last one is
    #: INTENTIONAL terminal behaviour — a disconnected frame must not broadcast a setup
    #: hotspot forever — so the fix is never to change the product: it is to hand the
    #: device back in a known state, because a leftover is what makes the NEXT run fail
    #: for a reason that has nothing to do with the code under test.
    if printf '%s\n' "${FAILED_SUITES[@]}" | grep -qiE 'wi-fi|ap functional|portal'; then
        echo "    network suites failed — recovery ladder for the frame:"
        echo "      1. ssh ${PI_USER}@${PI_HOST} \"sudo systemctl restart ${FRONTEND_UNIT} metixel-backend\""
        echo "         (a fresh process builds a fresh NetworkController, and stops a stale AP at init)"
        echo "      2. if wlan0 is still an access point:"
        echo "         sudo systemctl stop hostapd dnsmasq; sudo nmcli device set wlan0 managed yes"
        echo "      3. last resort, only if the radio itself is wedged: sudo reboot"
    fi
    echo "==> Functional tests complete"
    exit 1
fi

echo "==> Functional tests complete — all suites passed"