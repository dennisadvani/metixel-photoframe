# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Scenario B — boot an older image, then upgrade it through the real OTA path.

Swaps the NAS export to the image resolved from ``IMAGE_OLD`` (or the oldest
in ``PIGEN_DEPLOY_DIR``), verifies the old release is healthy, then fires
``POST /api/updates/apply`` — the same endpoint the web UI uses, which
delegates to ``scripts/update.sh`` (clone → strict install → Blue/Green swap →
health-check → rollback-on-failure).  Completion is proven by the installed
version changing and the stack coming back healthy on the new release.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from .rig import (
    PreparedImage,
    RigEnv,
    SshTarget,
    boot_new_tree,
    installed_release,
    is_version_folder,
    journal_gate_problems,
    ota_apply,
    prepare_image,
    resolve_ota_target,
    run_functional_tests,
    run_web_tests,
    update_status,
    verify_stack,
    wait_for_processing_complete,
    wait_for_update,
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
        rig_env, nas, extractor, "old", workstation_pubkey, rig_known_hosts
    )
    boot_new_tree(pi, rig_env, known_hosts=rig_known_hosts)
    # The OLD image is allowed to have a broken frontend (older images may
    # carry the Mesa/pi3d EGL regression — the very defect this suite exists
    # to catch).  Scenario B's contract is only: the old image boots and
    # serves the health API, which is all the OTA path needs.  The FULL
    # health bar applies to the release the OTA lands on.
    old_report = verify_stack(pi, timeout=rig_env.service_timeout, require_units_active=False)
    old_version = str(old_report["version"] or "")
    old_release = installed_release(pi)

    # Resolve the OTA target: pinned in .env, else discovered from the channel.
    status = update_status(pi, rig_env)
    if not rig_env.ota_target_version and not status:
        pytest.skip("device update status unavailable — cannot resolve an OTA target")
    target = resolve_ota_target(rig_env, status)
    if target is None:
        pytest.skip(
            "nothing newer than the installed release on any channel — "
            "pin OTA_TARGET_VERSION in .env (tag, branch or SHA)"
        )

    ota_apply(rig_env, target)
    final_status = wait_for_update(pi, rig_env, previous=old_version, timeout=rig_env.ota_timeout)
    new_report = verify_stack(pi, timeout=rig_env.service_timeout)
    # The post-OTA release gets a fresh first-boot processing pass on the
    # preserved data tree; let it settle before the new-release tests run.
    # (Deliberately NOT gated on the old side above — an old image may
    # crash-loop its frontend and never fill a playlist.)
    wait_for_processing_complete(pi)
    # The error gate scans only the post-OTA era: the OLD image's journal
    # legitimately contains crash-loop noise (the EGL defect), and the boot
    # journal is cumulative across both eras.  The backend's main-process
    # start timestamp marks the swap — update.sh restarts it as part of the
    # Blue/Green hand-off.
    era_res = pi.run(
        "systemctl show metixel-backend.service -p ExecMainStartTimestamp --value "
        "2>/dev/null || true",
        timeout=15,
    )
    era = era_res.out.strip()
    new_era_since = "" if era in ("", "[not set]") else era
    return {
        "prepared": prepared,
        "old_version": old_version,
        "old_release": old_release,
        "target": target,
        "final_status": final_status,
        "new_report": new_report,
        "new_release": installed_release(pi),
        "new_era_since": new_era_since,
    }


def test_ota_installed_new_version(scenario: dict[str, Any]) -> None:
    new_release = scenario["new_release"]
    assert new_release, "live symlink is gone after the update"
    # A dev/branch OTA lands in releases/<commit-hash>; a tagged one in
    # releases/<tag>.  Both are valid release folders — recognise whichever the
    # update targeted rather than assuming a tag.
    assert is_version_folder(new_release), (
        f"live release {new_release!r} is neither a tagged version nor a dev commit hash"
    )
    assert new_release != scenario["old_release"], (
        f"live release did not change ({scenario['old_release']!r} → {new_release!r}); "
        "the update may have rolled back"
    )


def test_ota_stack_healthy(scenario: dict[str, Any]) -> None:
    report = scenario["new_report"]
    bad_units = {unit: state for unit, state in report["units"].items() if state != "active"}
    assert not bad_units, f"units not active after OTA: {bad_units}"
    assert report["health"], "health endpoint returned nothing after OTA"
    assert report["frontend_pid"], "frontend process is not running after OTA"


def test_ota_reports_no_error(scenario: dict[str, Any]) -> None:
    status = scenario["final_status"]
    assert not status.get("last_error"), (
        f"update manager reported an error: {status.get('last_error')}"
    )
    assert not status.get("update_in_progress"), "update still marked in progress after completion"


def test_ota_version_advanced(scenario: dict[str, Any]) -> None:
    final = str(scenario["final_status"].get("installed_version") or "")
    old = scenario["old_version"]
    assert final, "installed_version missing from the final update status"
    assert final != old, f"installed_version did not change ({old!r} → {final!r})"


def test_ota_journal_clean(scenario: dict[str, Any], pi: SshTarget) -> None:
    """Error gate, post-OTA era only: the OLD image's journal legitimately
    contains crash-loop noise (the EGL defect), so the scan starts at the
    backend's post-swap restart timestamp."""
    problems = journal_gate_problems(pi, since=scenario["new_era_since"])
    assert not problems, "journal error gate (post-OTA):\n  " + "\n  ".join(problems)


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
    problems = run_web_tests(rig_env, rig_known_hosts, label="ota-upgrade")
    assert not problems, problems


def test_functional_suite(
    extra_suites: None,
    rig_env: RigEnv,
    rig_known_hosts: Path,
    scenario: dict[str, Any],
) -> None:
    """The on-device functional suite passes against the device in this scenario's state."""
    problems = run_functional_tests(rig_env, rig_known_hosts, label="ota-upgrade")
    assert not problems, problems
