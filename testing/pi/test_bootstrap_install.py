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

from typing import Any

import pytest

from .rig import (
    PreparedImage,
    RigEnv,
    SshTarget,
    assert_bare,
    boot_new_tree,
    journal_gate_problems,
    prepare_image,
    run_bootstrap_install,
    verify_stack,
    wait_for_boot,
    wait_for_bootstrap,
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
    version = scenario["installed_version"]
    assert version, "bootstrap.sh did not report an installed version"
    live = scenario["report"]["version"]
    assert live == version, f"live symlink {live!r} != bootstrap-reported version {version!r}"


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
    version = scenario["installed_version"]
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
