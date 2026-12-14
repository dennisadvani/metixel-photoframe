# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Scenario A — boot the newest pi-gen image over netboot and verify the stack.

Swaps the NAS export to the image resolved from ``IMAGE_NEW`` (or the newest
``image_*.img[.xz]`` in ``PIGEN_DEPLOY_DIR``), reboots the Pi onto it, and
asserts the full Metixel stack comes up healthy — including the display path
that the Dec-2026 Mesa/pi3d EGL regression used to crash-loop.
"""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import Any

import pytest

from .rig import (
    BOOT_ENABLED_STATES,
    PreparedImage,
    RigEnv,
    SshTarget,
    ap_host_state,
    boot_new_tree,
    collect_findings,
    journal_gate_problems,
    nginx_host_state,
    prepare_image,
    run_functional_tests,
    run_web_tests,
    unit_enable_trace,
    unit_journal_tail,
    verify_stack,
    wait_for_processing_complete,
    wait_for_slideshow_evidence,
)

pytestmark = pytest.mark.pi


@pytest.fixture(scope="module")
def scenario(
    rig_env: RigEnv,
    sudo_session: None,
    pi: SshTarget,
    nas: SshTarget,
    extractor,
    workstation_pubkey: str,
    rig_known_hosts,
) -> dict[str, Any]:
    prepared: PreparedImage = prepare_image(
        rig_env, nas, extractor, "new", workstation_pubkey, rig_known_hosts
    )
    boot = boot_new_tree(pi, rig_env, known_hosts=rig_known_hosts)
    report = verify_stack(pi, timeout=rig_env.service_timeout)
    # Let the device finish first-boot media processing before any test runs —
    # otherwise tests race the optimisation queue (the display stays on the boot
    # screen until the playlist fills).
    wait_for_processing_complete(pi)
    return {"prepared": prepared, "boot": boot, "report": report}


def test_boots_from_nfs_root(scenario: dict[str, Any], rig_env: RigEnv) -> None:
    boot = scenario["boot"]
    assert boot["nfs"] is True, f"device did not netboot: {boot}"
    assert rig_env.nas_export_path in str(boot["source"]), (
        f"NFS source {boot['source']!r} does not reference export {rig_env.nas_export_path!r}"
    )


def test_services_healthy(scenario: dict[str, Any]) -> None:
    report = scenario["report"]
    bad_units = {unit: state for unit, state in report["units"].items() if state != "active"}
    assert not bad_units, f"units not active: {bad_units}"
    assert report["health"], "health endpoint returned nothing"
    assert report["frontend_pid"], "frontend process is not running"
    assert report["cage_restarts"] == 0, (
        f"metixel-cage restarted {report['cage_restarts']}x — display stack is crash-looping"
    )


def test_version_matches_image(scenario: dict[str, Any]) -> None:
    prepared: PreparedImage = scenario["prepared"]
    if prepared.version is None:
        warnings.warn(
            f"could not parse a version tag or commit hash from {prepared.image.name}; "
            "cannot compare",
            stacklevel=1,
        )
        return
    assert scenario["report"]["version"] == prepared.version, (
        f"live release {scenario['report']['version']!r} != image version {prepared.version!r}"
    )


def test_display_reaches_slideshow(scenario: dict[str, Any], pi: SshTarget) -> None:
    """The frontend reached the slideshow (boot-screen-dismissed evidence in the journal).

    Polls rather than greps once: on a first boot the backend optimises the
    shipped sample media before the playlist fills, so the evidence can appear
    minutes after the health endpoint already answers.
    """
    count = wait_for_slideshow_evidence(pi)
    if count < 1:
        # Surface the known Mesa/pi3d EGL crash signature if present, so a
        # failed run says WHY the display never came up.
        crash = pi.run(
            "journalctl -u metixel-cage -b --no-pager -o cat 2>/dev/null "
            "| grep -m2 -E \"AttributeError|eglChooseConfig|no attribute 'context'\" || true",
            timeout=30,
        )
        detail = f"; journal shows:\n{crash.out.strip()}" if crash.out.strip() else ""
        pytest.fail(
            "no evidence in the cage journal that the slideshow reached the display "
            "within the wait window" + detail
        )


def test_no_journal_errors(scenario: dict[str, Any], pi: SshTarget) -> None:
    """Error gate: no error-level app output or kernel errors during this boot."""
    problems = journal_gate_problems(pi)
    assert not problems, "journal error gate:\n  " + "\n  ".join(problems)


def test_image_health_findings(scenario: dict[str, Any], pi: SshTarget) -> None:
    """Report-only: surface known image defects without failing the run."""
    findings = collect_findings(pi)
    if findings:
        warnings.warn("image health findings:\n  - " + "\n  - ".join(findings), stacklevel=1)


def test_ships_plain_http_host_state(scenario: dict[str, Any], pi: SshTarget) -> None:
    """A fresh image must SHIP plain-HTTP host state, not merely configure it.

    Every web-UI test navigates ``http://<frame>/`` (port 80).  That works only
    while nginx is off and the 80→8080 redirect is in place — the state a fresh
    ``config.json`` asks for.  Asking is not the same as having, and a Dec-2026
    rig run proved how far apart they can be.  Two separate defects were caught
    here, both real, both product-visible:

    1. **The stock ``default`` site.** A fresh install of nginx-common links
       ``sites-enabled/default`` (its postinst does that under ``[ -z $2 ]``, i.e.
       only when the package was not already installed — an image build), and that
       block holds :80 as ``default_server``.  While nginx held the port the web
       suite aborted in global setup (HTTPS could not be "disabled" — the helper
       returned early on ``https_enabled=false`` and never re-applied host state)
       and the HTTPS enable cycle failed its ``site_enabled`` assertion, because it
       waited for *nginx to be active* — already true of that leftover process —
       and read the status before the deferred host-state apply had run.  Both cost
       a full suite each.
    2. **The preset sweep.** systemd detects an empty ``/etc/machine-id``
       (``Detected first boot``) and populates /etc from unit presets before it
       queues the boot transaction (``Populated /etc with preset unit settings``).
       nginx is in no distro preset file, so its preset is systemd's default,
       ``enabled`` — so the FIRST BOOT of a freshly exported tree re-armed a service
       the image build had correctly disabled: nginx was ``active`` + ``enabled``,
       with wants links for a batch of preset-default units created in the same
       16 ms.  A reboot did not reproduce it (machine-id is no longer empty), and
       ``verify-image.sh`` passed the very same image, because the divergence is
       created during the boot rather than shipped.  The durable fix is the unit
       preset declaration ``nginx_apply.sh`` writes, so the guard asserts it.

    When it trips, the failing message carries the nginx unit's journal plus
    :func:`~testing.pi.rig.unit_enable_trace`: symlink timestamps (a shared one
    across units means one batch actor), the ``comm=`` audit field (systemd's own
    transaction vs an explicit request), and the dpkg stamps — enough to tell
    "shipped wrong" from "converged wrong" from "re-armed at boot".
    """
    state = nginx_host_state(pi)
    assert state, "could not read the nginx host state from the device at all"

    problems: list[str] = []
    active = state.get("active", "unknown")
    if active != "inactive":
        hint = (
            " ('unknown'/'not-found' means nginx-light is not installed, which "
            "requirements-system.txt says it must be)"
            if active in ("unknown", "not-found")
            else ""
        )
        problems.append(
            f"nginx.service is {active!r}{hint} while the shipped config asks for plain HTTP — "
            "port 80 is nginx's, not the dashboard's"
        )
    if state.get("enabled") in BOOT_ENABLED_STATES:
        problems.append(
            f"nginx.service is {state.get('enabled', 'unknown')!r} — it will come back at boot"
        )
    if state.get("default_site") != "absent":
        problems.append(
            "nginx's stock /etc/nginx/sites-enabled/default is still enabled: whichever nginx is "
            "up serves nginx's placeholder page on :80, and with HTTPS enabled its default_server "
            "block shadows the Metixel proxy block (nginx accepts that config and only warns "
            "'conflicting server name')"
        )
    if state.get("metixel_site") != "absent":
        problems.append(
            "the Metixel nginx site is enabled on a frame whose shipped config has HTTPS off"
        )
    if state.get("redirect") != "present":
        problems.append(
            "the 80→8080 redirect is not in the live netfilter — port 80 answers nothing, so the "
            "web-UI suite would time out instead of reporting a host-state defect"
        )
    if state.get("preset_declaration") != "disable":
        declaration = state.get("preset_declaration", "unreadable")
        problems.append(
            "nginx.service carries no `disable` unit preset "
            f"(/etc/systemd/system-preset/99-metixel.preset reads {declaration!r}): systemd "
            "populates /etc from unit presets on the first boot of an image with an empty "
            "machine-id, nginx's preset is its default `enabled`, and the sweep re-creates the "
            "wants symlink the install removed — so this boot passing says nothing about the "
            "next fresh boot"
        )
    if problems:
        message = (
            f"{scenario['prepared'].image.name} ships host state that is not plain HTTP:\n  - "
            + "\n  - ".join(problems)
        )
        if active != "inactive":
            journal = unit_journal_tail(pi, "nginx")
            if journal:
                evidence = "\n".join(f"  {line}" for line in journal.splitlines())
                message += f"\n\nnginx.service journal this boot (what put it on :80):\n{evidence}"
        trace = unit_enable_trace(pi, "nginx")
        if trace:
            evidence = "\n".join(f"  {line}" for line in trace.splitlines())
            message += f"\n\nhow nginx.service came to be enabled on this tree:\n{evidence}"
        pytest.fail(message)


def test_ships_no_autostart_access_point(scenario: dict[str, Any], pi: SshTarget) -> None:
    """hostapd/dnsmasq must not auto-start — and the preset must say why not.

    ``reconcile.sh`` §6 unmasks and disables both units because the backend's
    ``NetworkMonitor`` starts them itself: only when the frame has lost its network,
    and only after a grace period.  An auto-starting hostapd is not cosmetic.  The
    frame joins the user's network on wlan0, and hostapd takes that same interface
    into AP mode inside the boot — a hotspot nobody asked for, up before the backend
    has evaluated anything.

    The Dec-2026 rig run caught the durable version of this on an image whose
    exported tree had both units correctly disabled: systemd's first-boot preset
    population re-armed them in the same batch that re-armed nginx, and the journal
    logged ``wlan0: AP-ENABLED``.  The live state alone cannot prove the fix —
    ``NetworkMonitor`` stops the AP later, so a frame can read clean and still boot
    the next image into a hotspot — so this asserts the declarations too.
    """
    state = ap_host_state(pi)
    assert state, "could not read the AP host state from the device at all"

    problems: list[str] = []
    for unit in ("hostapd", "dnsmasq"):
        enabled = state.get(f"{unit}_enabled", "unknown")
        if enabled in BOOT_ENABLED_STATES:
            problems.append(
                f"{unit} is {enabled!r} — it auto-starts at boot, which reconcile.sh §6 disables "
                "because NetworkMonitor owns the AP fallback"
            )
        declaration = state.get(f"preset_{unit}", "unreadable")
        if declaration != "disable":
            problems.append(
                f"{unit} carries no `disable` unit preset (reads {declaration!r}): the sweep "
                "systemd runs on the first boot of a fresh image re-arms it, because its "
                "preset is systemd's default `enabled`"
            )
    # The durable assertions: what the unit files declare.  The live state is reported
    # as evidence rather than asserted, because NetworkMonitor stops the AP later and a
    # frame can read clean while its next boot still raises a hotspot.
    evidence: list[str] = []
    if state.get("hostapd_active") == "active":
        evidence.append("hostapd is running right now")
    ap_events = state.get("ap_enabled_events", "0")
    if ap_events.isdigit() and int(ap_events) > 0:
        evidence.append(f"the journal logged {ap_events} 'wlan0: AP-ENABLED' event(s) this boot")
    processes = state.get("hostapd_processes", "0")
    if processes.isdigit() and int(processes) > 0:
        evidence.append(f"{processes} hostapd process(es) are alive")

    if problems:
        message = (
            f"{scenario['prepared'].image.name} ships an auto-starting captive portal:\n  - "
            + "\n  - ".join(problems)
        )
        if evidence:
            message += "\n\n  live state (evidence, not the assertion: the AP fallback waits a "
            message += "grace period after a network failure, so a hotspot up this early was "
            message += "started by the boot, not by the app):\n  - " + "\n  - ".join(evidence)
        journal = unit_journal_tail(pi, "hostapd", lines=12)
        if journal:
            message += "\n\nhostapd journal this boot (what put wlan0 in AP mode):\n"
            message += "\n".join(f"  {line}" for line in journal.splitlines())
        trace = unit_enable_trace(pi, "hostapd")
        if trace:
            message += "\n\nhow hostapd came to be enabled on this tree:\n"
            message += "\n".join(f"  {line}" for line in trace.splitlines())
        pytest.fail(message)


# The two external suites run LAST in every scenario module (definition order
# is run order), so the journal gate above only ever scans the scenario's own
# era — never the service restarts / AP churn these suites deliberately cause.


def test_web_ui_suite(
    extra_suites: None,
    rig_env: RigEnv,
    rig_known_hosts: Path,
    scenario: dict[str, Any],
) -> None:
    """The Playwright web-UI suite passes against the device in this scenario's state."""
    problems = run_web_tests(rig_env, rig_known_hosts, label="new-image")
    assert not problems, problems


def test_functional_suite(
    extra_suites: None,
    rig_env: RigEnv,
    rig_known_hosts: Path,
    scenario: dict[str, Any],
) -> None:
    """The on-device functional suite passes against the device in this scenario's state."""
    problems = run_functional_tests(rig_env, rig_known_hosts, label="new-image")
    assert not problems, problems
