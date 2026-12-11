# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Scenario C — fresh vanilla Trixie Lite image installed via bootstrap.sh.

Swaps the NAS export to the vanilla Raspberry Pi OS Trixie Lite image from
``IMAGE_VANILLA`` (``pi`` user created offline if the image ships without
one), proves the device boots bare, then runs the real one-line installer
exactly as documented in ``docs/INSTALLATION.md`` (Path B): download
``scripts/bootstrap.sh`` from the repo's main branch and run it with
``--channel``/``--wifi-country`` flags.  bootstrap.sh delegates to update.sh,
so this exercises the same Blue/Green install path as an OTA — on a device
that starts from nothing.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from .rig import (
    PreparedImage,
    RigEnv,
    SshTarget,
    assert_bare,
    boot_new_tree,
    is_commit_dir,
    journal_gate_problems,
    prepare_image,
    run_bootstrap_install,
    run_functional_tests,
    run_web_tests,
    verify_stack,
    wait_for_boot,
    wait_for_bootstrap,
    wait_for_processing_complete,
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
    if not rig_env.image_vanilla:
        pytest.skip("IMAGE_VANILLA is not set in .env — provide the vanilla Trixie Lite image path")
    prepared: PreparedImage = prepare_image(
        rig_env, nas, extractor, "vanilla", workstation_pubkey, rig_known_hosts
    )
    boot_new_tree(pi, rig_env, known_hosts=rig_known_hosts)
    bare = assert_bare(pi)

    run_bootstrap_install(pi, rig_env)
    installed_version = wait_for_bootstrap(pi, rig_env)
    # The installer reboots the device itself (headless branch); make sure we
    # are looking at a freshly booted system before verifying.
    wait_for_boot(pi, rig_env)
    report = verify_stack(pi, timeout=rig_env.service_timeout)
    # Let the freshly installed stack finish any first-boot media processing
    # before the tests run.  A vanilla install has no sample media, so this
    # resolves via the no-media grace path rather than hanging.
    wait_for_processing_complete(pi)
    return {
        "prepared": prepared,
        "bare": bare,
        "installed_version": installed_version,
        "report": report,
    }


def test_vanilla_booted_bare(scenario: dict[str, Any]) -> None:
    bare = scenario["bare"]
    assert bare["opt_metixel"] == "absent", bare
    assert bare["metixel_units"] == 0, bare
    assert bare["port_8080_listeners"] == 0, bare


def test_bootstrap_installed_release(scenario: dict[str, Any]) -> None:
    reported = scenario["installed_version"]
    assert reported, "bootstrap.sh did not report an installed version"
    live = scenario["report"]["version"]
    assert live, "live symlink does not resolve to a release after bootstrap"
    # A dev (or other non-tag) channel lands in a release folder named after the
    # resolved commit hash, so the reported ref ("dev") legitimately differs from
    # the live folder name ("0e867e4").  Accept an exact match (tagged release)
    # or a live commit-hash folder (dev/branch install).
    if live != reported:
        assert is_commit_dir(live), (
            f"live release {live!r} matches neither the reported version "
            f"{reported!r} nor a commit-hash folder name"
        )


def test_bootstrap_stack_healthy(scenario: dict[str, Any]) -> None:
    report = scenario["report"]
    bad_units = {unit: state for unit, state in report["units"].items() if state != "active"}
    assert not bad_units, f"units not active after bootstrap install: {bad_units}"
    assert report["health"], "health endpoint returned nothing after bootstrap install"
    assert report["frontend_pid"], "frontend process is not running after bootstrap install"


def test_no_journal_errors(scenario: dict[str, Any], pi: SshTarget) -> None:
    """Error gate: the installer reboots the device, so the whole boot journal
    is post-install — no time window needed."""
    problems = journal_gate_problems(pi)
    assert not problems, "journal error gate:\n  " + "\n  ".join(problems)


def test_bootstrap_layout(pi: SshTarget, scenario: dict[str, Any]) -> None:
    """The install produced the documented Blue/Green layout on the device."""
    # Check the ACTUAL live release folder (the live symlink's target), not the
    # bootstrap-reported ref: a dev install reports "dev" but lands in
    # releases/<commit-hash>, so the reported string is not a folder name.
    version = scenario["report"]["version"]
    assert version, "live symlink did not resolve to a release folder"
    checks = pi.run(
        f"test -d /opt/metixel/releases/{version} && echo RELEASE_OK || echo RELEASE_MISSING; "
        "test -L /opt/metixel/live && echo LINK_OK || echo LINK_MISSING; "
        "test -d /opt/metixel/data && echo DATA_OK || echo DATA_MISSING; "
        "systemctl is-enabled metixel-backend.service 2>/dev/null || true",
        timeout=30,
    )
    out = checks.out
    assert "RELEASE_OK" in out, f"releases/{version} missing:\n{out}"
    assert "LINK_OK" in out, f"live symlink missing:\n{out}"
    assert "DATA_OK" in out, f"data directory missing:\n{out}"
    assert "enabled" in out, f"metixel-backend not enabled:\n{out}"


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
    problems = run_web_tests(rig_env, rig_known_hosts, label="bootstrap")
    assert not problems, problems


def test_functional_suite(
    extra_suites: None,
    rig_env: RigEnv,
    rig_known_hosts: Path,
    scenario: dict[str, Any],
) -> None:
    """The on-device functional suite passes against the device in this scenario's state."""
    problems = run_functional_tests(rig_env, rig_known_hosts, label="bootstrap")
    assert not problems, problems
