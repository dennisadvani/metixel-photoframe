# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Interactive launcher for the ``testing/pi`` netboot rig suite.

Prompts for the three per-run selections that decide which code the rig
exercises — the scenario A (new) image, the scenario B (old) image, and the
scenario C bootstrap channel — then runs pytest with the corresponding
overrides.  Images are picked from the ones actually present on the rig's NAS
deploy dir; the channel decides which branch/release ``bootstrap.sh``
installs: ``dev`` tracks the dev branch (unreleased fixes such as the
Mesa/EGL shim), while ``stable``/``beta`` install the newest release /
pre-release — which may predate fixes that only exist on dev.

Any selection can also be given on the command line (non-interactive), and
unrecognised arguments are passed through to pytest verbatim::

    python -m testing.pi.run_suite                            # prompt for all three
    python -m testing.pi.run_suite --bootstrap-channel dev    # skip the channel prompt
    python -m testing.pi.run_suite --image-old v1.2.6 -- -k ota
    python -m testing.pi.run_suite --pi-host 192.168.222.122  # target a different Pi
        # than PI_HOST in .env (the VS Code task passes it from the piHost picker)

Without a TTY the .env values are used instead of prompting (newest/oldest
deploy image for A/B, ``BOOTSTRAP_CHANNEL`` for C).  ``--dry-run`` prints the
resolved pytest command without running it.

After each scenario's own checks the suite also runs the two external suites
against the live device — the Playwright web-UI E2E (``testing/web-tests``) and
the on-device functional suite (``testing/functional`` via
``scripts/run_functional_tests.sh``) — so a regression only visible through the
real dashboard or the Wi-Fi/AP hardware still fails the rig run.  Pass
``--no-extra-suites`` for a quick iteration run that skips both.

The suite power-cycles the physical Pi through three scenarios (long-running,
1.5-3 h) and needs an active workstation sudo session (``sudo -v``) for the
per-scenario tree swaps; a keep-alive thread refreshes the sudo timestamp for
the duration of the run so it cannot expire between scenarios.  Full output is
also saved to ``/tmp/metixel-pi-suite.log``.  The VS Code task
``[Pi] Run Netboot Rig Suite`` wraps this.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
from pathlib import Path

from .netboot_image import load_env, pick_image, resolve_spec
from .rig import RigEnv, RigError, list_deploy_images, require_sudo, resolve_image

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LOG_PATH = Path("/tmp/metixel-pi-suite.log")

#: Channels ``bootstrap.sh --channel`` accepts, with the prompt's one-line
#: notes.  Dict order is the prompt order.
_CHANNEL_NOTES = {
    "dev": "dev branch — latest fixes, incl. unreleased ones (e.g. the Mesa/EGL shim)",
    "stable": "newest release published as stable",
    "beta": "newest release published as a pre-release",
}

#: Prompt default for the channel: a human at the prompt almost always wants
#: dev (the .env value may predate fixes that only exist on dev).  Non-
#: interactive runs keep the .env value instead.
_PROMPT_CHANNEL_DEFAULT = "dev"


def _pick_channel(env_channel: str) -> str:
    """Interactive picker over the bootstrap.sh release channels.

    The prompt always defaults to :data:`_PROMPT_CHANNEL_DEFAULT` (dev) — the
    .env value may predate fixes that only exist on dev, so a human at the
    prompt should not select it by accident.  A differing .env value is shown
    as a note for transparency.
    """
    default = _PROMPT_CHANNEL_DEFAULT
    channels = list(_CHANNEL_NOTES)
    print("Bootstrap channel (scenario C — what bootstrap.sh installs):")
    for i, ch in enumerate(channels, 1):
        marker = "   <- default" if ch == default else ""
        print(f"  [{i}] {ch:<7} {_CHANNEL_NOTES[ch]}{marker}")
    if env_channel and env_channel != default:
        print(f"  (.env currently selects: {env_channel})")
    while True:
        raw = input(f"Channel [1-{len(channels)}] (default {default}): ").strip().lower()
        if not raw:
            return default
        if raw.isdigit() and 1 <= int(raw) <= len(channels):
            return channels[int(raw) - 1]
        if raw in _CHANNEL_NOTES:
            return raw
        print(f"  Enter a number, or one of: {', '.join(channels)}")


def _select_image(
    env: RigEnv,
    spec: str | None,
    *,
    which: str,
    title: str,
    default_index: int,
    interactive: bool,
) -> Path:
    """Resolve one scenario image: CLI spec, interactive picker, or .env fallback."""
    if spec is not None:
        return resolve_spec(env, spec)
    if interactive:
        return pick_image(env, title=title, default_index=default_index)
    return resolve_image(env, which)


def _sudo_keepalive(stop: threading.Event) -> None:
    """Refresh the workstation sudo timestamp every 2 minutes until *stop* is set.

    Each scenario's tree swap needs the sudo session, and the long on-device
    phases (bootstrap/OTA) would otherwise let the timestamp expire between
    scenarios.  The loop is a no-op (and exits its wait early) when sudo is
    unavailable, so it is harmless if the caller forgot ``sudo -v``.
    """
    while not stop.is_set():
        subprocess.run(["sudo", "-n", "true"], capture_output=True, check=False)
        stop.wait(120)


def _run_suite(cmd: list[str]) -> int:
    """Run pytest, streaming its output to the terminal and :data:`_LOG_PATH`.

    Returns pytest's exit code.  Output is duplicated rather than shell-teed
    so the launcher's own exit code stays accurate (a ``| tee`` pipeline would
    report tee's status instead).  ``PYTHONUNBUFFERED`` makes pytest flush
    every result as it lands — without it the log sits at 0 bytes for the
    whole (multi-hour) run and only appears at exit.
    """
    with _LOG_PATH.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            cmd,
            cwd=str(_REPO_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        )
        assert proc.stdout is not None  # stdout=PIPE above guarantees this
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            log.write(line)
        return proc.wait()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m testing.pi.run_suite",
        description=(
            "Run the testing/pi netboot rig suite, prompting for the scenario "
            "A/B images and the scenario C bootstrap channel when not given.  "
            "Unrecognised arguments are passed through to pytest."
        ),
    )
    parser.add_argument(
        "--image-new",
        default=None,
        metavar="SPEC",
        help="scenario A image: 'new', a filename substring, or a path "
        "(default: prompt; without a TTY: IMAGE_NEW / newest deploy image)",
    )
    parser.add_argument(
        "--image-old",
        default=None,
        metavar="SPEC",
        help="scenario B image: 'old', a filename substring, or a path "
        "(default: prompt; without a TTY: IMAGE_OLD / oldest deploy image)",
    )
    parser.add_argument(
        "--bootstrap-channel",
        default=None,
        choices=list(_CHANNEL_NOTES),
        help="scenario C channel bootstrap.sh installs (default: prompt; "
        "without a TTY: BOOTSTRAP_CHANNEL)",
    )
    parser.add_argument(
        "--ota-target",
        default=None,
        metavar="REF",
        help="scenario B OTA target: a release tag, a branch (e.g. dev), or a SHA",
    )
    parser.add_argument(
        "--pi-host",
        default=None,
        metavar="HOST",
        help="Pi under test (overrides PI_HOST in testing/pi/.env for this run; "
        "forwarded to pytest as --pi-host)",
    )
    parser.add_argument(
        "--no-extra-suites",
        action="store_true",
        help="skip the web-UI (Playwright) and on-device functional suites that "
        "otherwise run after every scenario",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the resolved pytest command and exit without running it",
    )
    args, extra = parser.parse_known_args(argv)

    try:
        env = load_env(args.pi_host)
        interactive = sys.stdin.isatty()
        deploy_count = len(list_deploy_images(env))
        new_image = _select_image(
            env,
            args.image_new,
            which="new",
            title="New image (scenario A — the image under test):",
            default_index=deploy_count or 1,
            interactive=interactive,
        )
        old_image = _select_image(
            env,
            args.image_old,
            which="old",
            title="Old image (scenario B — the pre-OTA base):",
            default_index=1,
            interactive=interactive,
        )
        if args.bootstrap_channel is not None:
            channel = args.bootstrap_channel
        elif interactive:
            channel = _pick_channel(env.bootstrap_channel)
        else:
            channel = env.bootstrap_channel or _PROMPT_CHANNEL_DEFAULT

        cmd = [
            sys.executable,
            "-m",
            "pytest",
            str(_REPO_ROOT / "testing" / "pi"),
            "-v",
            "--no-cov",
            "-p",
            "no:cacheprovider",
            "--image-new",
            str(new_image),
            "--image-old",
            str(old_image),
            "--bootstrap-channel",
            channel,
        ]
        if args.ota_target:
            cmd += ["--ota-target", args.ota_target]
        if args.pi_host:
            cmd += ["--pi-host", args.pi_host]
        if args.no_extra_suites:
            cmd += ["--no-extra-suites"]
        cmd += extra

        print("=== Rig suite selection ===")
        print(f"  pi host:           {env.pi_host}")
        print(f"  new image (A):     {new_image}")
        print(f"  old image (B):     {old_image}")
        print(f"  vanilla image (C): {env.image_vanilla or '(unset)'}")
        print(f"  bootstrap channel: {channel}")
        if args.ota_target:
            print(f"  OTA target (B):    {args.ota_target}")
        print(
            "  extra suites:      "
            + (
                "disabled (--no-extra-suites)"
                if args.no_extra_suites
                else "web-UI + functional after each scenario"
            )
        )
        print(f"\n=== pytest command ===\n  {' '.join(cmd)}\n")
        if args.dry_run:
            print("(dry run — not executing)")
            return 0

        require_sudo()
        stop = threading.Event()
        keeper = threading.Thread(target=_sudo_keepalive, args=(stop,), daemon=True)
        keeper.start()
        try:
            code = _run_suite(cmd)
        finally:
            stop.set()
        print(f"\n(full output also saved to {_LOG_PATH})")
        return code
    except RigError as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    try:
        _exit_code = main()
    except KeyboardInterrupt:
        print("\nAborted.", file=sys.stderr)
        _exit_code = 130
    raise SystemExit(_exit_code)
