# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Standalone "cleanly shut down the rig Pi and cut its power" driver.

Shuts the Pi down cleanly over SSH (systemd syncs and unmounts the NFS root
before the rails go), waits for it to stop answering, then cuts mains power
via the Tasmota smart plug — a halted Pi keeps its power rails live, so the
plug is what actually turns it off.  The plug is MAC-verified before the cut,
the same gate every other power action passes.  Idempotent: a device already
off goes straight to the plug.

Run as a module from the repository root::

    python -m testing.pi.power_off

Rig details and credentials live in ``testing/pi/.env``.  The VS Code task
``[Pi] Shut Down + Power Off`` wraps this.  Power the rig back up with
``[Pi] Netboot Pi With Image`` — it power-cycles through the same plug, so it
also works from a powered-off state.
"""

from __future__ import annotations

import sys
from pathlib import Path

from .netboot_image import load_env
from .rig import RigError, SshTarget, shutdown_pi


def main() -> int:
    try:
        env = load_env()
        known_hosts = Path(env.known_hosts or "~/.cache/metixel-rig/known_hosts").expanduser()
        pi = SshTarget(
            env.pi_host,
            env.pi_user,
            Path(env.pi_ssh_key).expanduser(),
            password=env.pi_password,
            known_hosts=known_hosts,
        )
        print(f"=== Clean shutdown + power off: {env.pi_host} ===")
        info = shutdown_pi(pi, env, known_hosts=known_hosts)
        if info["method"] == "tasmota-plug":
            print(f"  plug:     power cut via Tasmota plug {env.tasmota_host} (MAC verified)")
        else:
            print("  plug:     TASMOTA_HOST not set — device halted but still powered")
        state = info["state"]
        if state == "down":
            print("  device:   stopped answering SSH — clean shutdown completed")
        elif state == "already-off":
            print("  device:   already off — went straight to the plug")
        else:
            print(
                "  warning:  the device kept answering SSH until the timeout — the "
                "shutdown may have hung; power was cut anyway"
            )
        print("\nDone — the Pi is off.")
    except RigError as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    try:
        _exit_code = main()
    except KeyboardInterrupt:
        print("\nAborted.", file=sys.stderr)
        _exit_code = 130
    raise SystemExit(_exit_code)
