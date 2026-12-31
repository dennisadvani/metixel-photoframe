# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Standalone "netboot the rig Pi with a chosen image" driver.

Swaps the NAS netboot tree to one of the available pi-gen images and
power-cycles the Pi so it netboots from that image (TFTP + NFS root).  This is
the manual, single-image version of what the ``testing/pi`` suite does per
scenario — no SD card is touched.

Run as a module from the repository root::

    python -m testing.pi.netboot_image             # interactive image picker
    python -m testing.pi.netboot_image new         # newest deploy image
    python -m testing.pi.netboot_image old         # oldest deploy image
    python -m testing.pi.netboot_image vanilla     # vanilla Trixie image
    python -m testing.pi.netboot_image dce7d7b     # filename substring
    python -m testing.pi.netboot_image --health    # also wait for /api/health
    python -m testing.pi.netboot_image --pi-host 192.168.222.122 new
        # target a different Pi than PI_HOST in .env

Needs an active workstation sudo session (``sudo -v``) for loop-mounting and the
root rsync; rig details and credentials live in ``testing/pi/.env``.  ``--pi-host``
overrides ``PI_HOST`` for a single run (the VS Code task ``[Pi] Netboot Pi With
Image`` passes it from the ``piHost`` picker, as the sync tasks do).
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import sys
from pathlib import Path

from .rig import (
    ImageExtractor,
    RigEnv,
    RigError,
    SshTarget,
    boot_new_tree,
    installed_release,
    list_deploy_images,
    load_env_file,
    prepare_image_path,
    require_sudo,
    resolve_image,
    version_from_filename,
    wait_for_health,
)

_ENV_PATH = Path(__file__).parent / ".env"


def load_env(pi_host: str | None = None) -> RigEnv:
    """Load ``testing/pi/.env``, optionally overriding ``PI_HOST`` for one run.

    *pi_host* (e.g. from ``--pi-host``) replaces the ``.env`` value and also
    satisfies the ``PI_HOST`` requirement, so a run can target a Pi that is not
    the one pinned in the file without editing it.
    """
    if not _ENV_PATH.is_file():
        raise RigError(f"{_ENV_PATH} not found — copy .env.example to .env and fill it in")
    env = RigEnv.from_mapping(load_env_file(_ENV_PATH))
    missing = [
        name
        for name, value in (
            ("PI_HOST", env.pi_host),
            ("PI_SSH_KEY", env.pi_ssh_key),
            ("NAS_HOST", env.nas_host),
            ("NAS_SSH_KEY", env.nas_ssh_key),
            ("NAS_EXPORT_PATH", env.nas_export_path),
        )
        if not value and not (name == "PI_HOST" and pi_host)
    ]
    if missing:
        raise RigError(f"testing/pi/.env is missing required values: {', '.join(missing)}")
    if pi_host:
        env = dataclasses.replace(env, pi_host=pi_host.strip())
    return env


def _candidates(env: RigEnv) -> list[tuple[Path, str]]:
    """Every bootable image on this rig: the deploy-dir Metixel images
    (oldest → newest) plus the configured vanilla image, if present."""
    out: list[tuple[Path, str]] = [
        (p, version_from_filename(p.name) or p.name) for p in list_deploy_images(env)
    ]
    if env.image_vanilla:
        vanilla = Path(env.image_vanilla).expanduser()
        if vanilla.is_file():
            out.append((vanilla, "vanilla"))
    return out


def resolve_spec(env: RigEnv, spec: str) -> Path:
    """Resolve a CLI image specifier: keyword, exact path, or filename substring."""
    if spec in ("new", "old", "vanilla"):
        return resolve_image(env, spec)
    as_path = Path(spec).expanduser()
    if as_path.is_file():
        return as_path
    matches = [p for p, _ in _candidates(env) if spec.lower() in p.name.lower()]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = "\n    ".join(p.name for p in matches)
        raise RigError(f"'{spec}' matches multiple images:\n    {names}")
    raise RigError(f"no available image matches '{spec}'")


def pick_image(
    env: RigEnv,
    *,
    title: str = "Available images:",
    default_index: int | None = None,
) -> Path:
    """Interactive numbered picker over the images actually on disk.

    *default_index* (1-based) pre-selects an option; it defaults to the newest
    Metixel deploy image.  Callers pass e.g. ``1`` to default to the oldest
    image instead.  Also used by the rig-suite launcher (:mod:`run_suite`) to
    pick the scenario A/B images.
    """
    candidates = _candidates(env)
    if not candidates:
        raise RigError(
            "no images available — PIGEN_DEPLOY_DIR is empty/unset and IMAGE_VANILLA is not set"
        )
    deploy_count = len(list_deploy_images(env))
    if default_index is None:
        default_index = deploy_count if deploy_count else 1  # newest Metixel image
    default_index = max(1, min(default_index, len(candidates)))
    print(title)
    for i, (path, label) in enumerate(candidates, 1):
        mtime = datetime.datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d")
        marker = "   <- default" if i == default_index else ""
        print(f"  [{i}] {label:<16} {path.name}  ({mtime}){marker}")
    while True:
        raw = input(f"Select image [1-{len(candidates)}] (default {default_index}): ").strip()
        if not raw:
            return candidates[default_index - 1][0]
        if raw.isdigit() and 1 <= int(raw) <= len(candidates):
            return candidates[int(raw) - 1][0]
        try:
            return resolve_spec(env, raw)
        except RigError as exc:
            print(f"  {exc}")


def _make_target(env: RigEnv, *, which: str, known_hosts: Path) -> SshTarget:
    key = Path(getattr(env, f"{which}_ssh_key")).expanduser()
    password = env.pi_password if which == "pi" else ""
    user = env.pi_user if which == "pi" else env.nas_user
    host = env.pi_host if which == "pi" else env.nas_host
    return SshTarget(host, user, key, password=password, known_hosts=known_hosts)


def _run(args: argparse.Namespace) -> None:
    env = load_env(args.pi_host)
    image = resolve_spec(env, args.image) if args.image else pick_image(env)

    known_hosts = Path(env.known_hosts or "~/.cache/metixel-rig/known_hosts").expanduser()
    known_hosts.parent.mkdir(parents=True, exist_ok=True)

    key_path = Path(env.pi_ssh_key).expanduser()
    pubkey_path = key_path.with_name(key_path.name + ".pub")
    if not pubkey_path.is_file():
        raise RigError(f"workstation public key not found: {pubkey_path}")
    pubkey = pubkey_path.read_text(encoding="utf-8").strip()

    print(f"\n=== Netboot target ===\n  pi:      {env.pi_host}\n  image:   {image}")
    require_sudo()

    nas = _make_target(env, which="nas", known_hosts=known_hosts)
    pi = _make_target(env, which="pi", known_hosts=known_hosts)

    print("\n=== Tree swap (extract -> boot-sync -> rsync -> prep) ===")
    prepared = prepare_image_path(env, nas, ImageExtractor(), image, pubkey, known_hosts)
    for name, detail in prepared.changes.items():
        print(f"  prep:     {name} {detail}".rstrip())

    print("\n=== Power-cycle + boot ===")
    info = boot_new_tree(pi, env, known_hosts=known_hosts)
    print(f"  root:     {info.get('source')} ({info.get('fstype')})")
    if info.get("forced_second_reboot"):
        print("  note:     a second reboot was forced to land on the new tree")

    release = installed_release(pi)
    if release:
        print(f"  live:     /opt/metixel/live -> {release}")

    if args.health:
        print(f"  health:   {wait_for_health(pi)}")

    print("\nDone — the Pi is netbooting the selected image.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m testing.pi.netboot_image",
        description=(
            "Swap the rig's netboot tree to a chosen image and power-cycle the "
            "Pi so it netboots from it."
        ),
    )
    parser.add_argument(
        "image",
        nargs="?",
        help=(
            "image to boot: 'new' / 'old' / 'vanilla', a filename substring, or a "
            "path.  Omit to choose interactively."
        ),
    )
    parser.add_argument(
        "--health",
        action="store_true",
        help="also wait for the /api/health endpoint after the device boots",
    )
    parser.add_argument(
        "--pi-host",
        default=None,
        metavar="HOST",
        help="Pi to netboot (overrides PI_HOST in testing/pi/.env for this run)",
    )
    args = parser.parse_args(argv)

    try:
        _run(args)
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
