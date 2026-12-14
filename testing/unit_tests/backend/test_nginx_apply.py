# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""``scripts/nginx_apply.sh`` — the nginx/HTTPS host-state converger.

The script's privileged paths (writing /etc/nginx, live iptables, systemctl)
cannot run in CI, so these tests drive it in ``--dry-run`` mode against a
temp install root with fake ``systemctl``/``iptables``/``netfilter-persistent``
on PATH.  Dry-run still exercises the parts that matter most:

* config.json / init.json parsing (including JSON booleans);
* the enabled/disabled branch decision;
* the redirect-on/off iptables decision;
* the missing-certificate guard;
* rejection of hostile config values (invalid ``web.port``, absolute or
  ``..``-containing ``web.ssl_*_path``) before they reach the rendered
  nginx config;
* the offline ``rules.v4`` branches via the ``METIXEL_RULES_V4`` test seam —
  dry-run must NEVER rewrite the file (the ``reconcile.sh --dry-run`` safety
  contract), and the insert/remove plans must be reported;
* the stock ``sites-enabled/default`` site via the ``METIXEL_NGINX_DIR`` seam:
  it must be unlinked on BOTH branches, offline (what a pi-gen image ships)
  included, and never restored by the ``nginx -t`` rollback;
* taking over a nginx that is running without the Metixel site (dpkg starts
  the service on install/upgrade): it is stopped before the site is installed,
  while a nginx already serving the site is reloaded, not stopped.

Not coverable without root: the real-mode mutations (site file, symlinks,
rules.v4 edits) and the start-failure redirect gate (a failed ``systemctl
start`` keeps the redirect; only dry-run previews run in CI).  The real-mode
rules.v4 code is the battle-tested logic reconcile.sh used before the
migration, moved verbatim.

The script is also checked for bash syntax and section-number conventions.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "nginx_apply.sh"


@pytest.fixture(scope="module")
def script_text() -> str:
    return SCRIPT.read_text(encoding="utf-8")


@pytest.fixture
def install_root(tmp_path: Path) -> Path:
    """A temp METIXEL_INSTALL_ROOT with an empty data dir."""
    root = tmp_path / "install"
    (root / "data").mkdir(parents=True)
    return root


@pytest.fixture
def fake_bin(tmp_path: Path) -> Path:
    """Fake systemctl/iptables/netfilter-persistent/nginx that log their calls.

    ``iptables -C`` (rule check) answers from the ``FAKE_IPTABLES_RULE_PRESENT``
    environment variable, so tests can exercise both the "ensure redirect"
    and "remove redirect" planning branches.  ``systemctl is-active`` and
    ``nginx -t`` answer from ``FAKE_SYSTEMCTL_IS_ACTIVE`` / ``FAKE_NGINX_T_EXIT``
    for the same reason (a live nginx, a rejected configuration test).
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"

    for name in ("systemctl", "netfilter-persistent", "nginx"):
        prog = bin_dir / name
        prog.write_text(
            "#!/bin/sh\n"
            f'echo "{name} $*" >> "{log}"\n'
            'if [ "$1" = "-t" ]; then exit "${FAKE_NGINX_T_EXIT:-0}"; fi\n'  # nginx -t
            # ``systemctl is-active`` reports inactive unless the test says otherwise.
            'if [ "$1" = "is-active" ]; then exit "${FAKE_SYSTEMCTL_IS_ACTIVE:-1}"; fi\n'
            "exit 0\n",
            encoding="utf-8",
        )
        prog.chmod(0o755)

    ipt = bin_dir / "iptables"
    ipt.write_text(
        "#!/bin/sh\n"
        f'echo "iptables $*" >> "{log}"\n'
        'if [ "$1" = "-t" ] && [ "$2" = "nat" ] && [ "$3" = "-C" ]; then\n'
        '    if [ "${FAKE_IPTABLES_RULE_PRESENT:-0}" = "1" ]; then exit 0; fi\n'
        "    exit 1\n"  # rule absent
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    ipt.chmod(0o755)
    return bin_dir


def _run_script(
    install_root: Path,
    fake_bin: Path,
    *,
    extra_args: list[str] | None = None,
    env_extra: dict[str, str] | None = None,
    script: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["METIXEL_INSTALL_ROOT"] = str(install_root)
    env["PATH"] = f"{fake_bin}:{env['PATH']}"
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["bash", str(script or SCRIPT), *(extra_args or [])],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


def _write_config(install_root: Path, web: dict) -> None:
    (install_root / "data" / "config.json").write_text(json.dumps({"web": web}), encoding="utf-8")


def _write_certs(install_root: Path) -> None:
    """Minimal cert/key pair so the enabled path gets past the missing-cert guard."""
    certs = install_root / "data" / "certs"
    certs.mkdir()
    (certs / "server.crt").write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    (certs / "server.key").write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")


@pytest.fixture
def nginx_tree(tmp_path: Path) -> Path:
    """A fake ``/etc/nginx`` with the package-shipped default site ENABLED.

    This is the state a fresh ``apt-get install nginx-light`` leaves behind —
    and therefore the state a pi-gen image ships, because the install runs in
    the build chroot and only the offline convergence follows it.
    """
    root = tmp_path / "nginx"
    for sub in ("sites-available", "sites-enabled"):
        (root / sub).mkdir(parents=True)
    (root / "sites-available" / "default").write_text(
        "server {\n    listen 80 default_server;\n}\n", encoding="utf-8"
    )
    (root / "sites-enabled" / "default").symlink_to(root / "sites-available" / "default")
    return root


def _nginx_env(nginx_tree: Path, fake_bin: Path, **extra: str) -> dict[str, str]:
    """Point the script's nginx tree and ``nginx`` binary at the fakes.

    Both are test seams (``METIXEL_NGINX_DIR`` / ``METIXEL_NGINX_BIN``) so the
    assertions hold on CI runners that happen to ship a real nginx, and so the
    site mutations are planned against paths the test can inspect.
    """
    env = {
        "METIXEL_NGINX_DIR": str(nginx_tree),
        "METIXEL_NGINX_BIN": str(fake_bin / "nginx"),
    }
    env.update(extra)
    return env


# ---------------------------------------------------------------------------
# Syntax / conventions
# ---------------------------------------------------------------------------


class TestScriptHygiene:
    def test_bash_syntax_check_passes(self) -> None:
        """A syntax error here would abort every install and OTA."""
        result = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr

    def test_is_executable(self) -> None:
        assert os.access(SCRIPT, os.X_OK), "nginx_apply.sh must be executable"

    def test_reconcile_delegates_to_this_script(self) -> None:
        """reconcile.sh must invoke the script, not duplicate its logic."""
        reconcile = (REPO_ROOT / "scripts" / "reconcile.sh").read_text(encoding="utf-8")
        assert "nginx_apply.sh" in reconcile
        # The old unconditional redirect block must be gone from §4.
        code = "\n".join(
            line for line in reconcile.splitlines() if not line.lstrip().startswith("#")
        )
        assert "-j REDIRECT --to-port 8080" not in code


# ---------------------------------------------------------------------------
# Disabled path (the default — every device that never touched HTTPS)
# ---------------------------------------------------------------------------


class TestDisabledPath:
    def test_dry_run_ensures_redirect_and_no_site(self, install_root: Path, fake_bin: Path) -> None:
        _write_config(install_root, {"https_enabled": False})
        result = _run_script(install_root, fake_bin, extra_args=["--dry-run"])
        assert result.returncode == 0, result.stderr
        out = result.stdout
        assert "HTTPS disabled" in out
        # The redirect must be (re-)asserted for a plain-HTTP dashboard:
        # the fake iptables reports the rule absent, so an -A is planned.
        assert "-A PREROUTING" in out
        assert "--dport 80" in out and "--to-port 8080" in out

    def test_missing_config_behaves_as_disabled(self, install_root: Path, fake_bin: Path) -> None:
        result = _run_script(install_root, fake_bin, extra_args=["--dry-run"])
        assert result.returncode == 0, result.stderr
        assert "HTTPS disabled" in result.stdout

    def test_string_false_is_disabled(self, install_root: Path, fake_bin: Path) -> None:
        # Some config writers emit "false" as a string; normalise anyway.
        (install_root / "data" / "config.json").write_text(
            json.dumps({"web": {"https_enabled": "false"}}), encoding="utf-8"
        )
        result = _run_script(install_root, fake_bin, extra_args=["--dry-run"])
        assert "HTTPS disabled" in result.stdout


# ---------------------------------------------------------------------------
# Enabled path
# ---------------------------------------------------------------------------


class TestEnabledPath:
    def test_without_certs_warns_and_keeps_redirect(
        self, install_root: Path, fake_bin: Path
    ) -> None:
        _write_config(
            install_root,
            {
                "https_enabled": True,
                "ssl_cert_path": "certs/server.crt",
                "ssl_key_path": "certs/server.key",
            },
        )
        result = _run_script(install_root, fake_bin, extra_args=["--dry-run"])
        assert result.returncode == 0, result.stderr
        # Warnings go to stderr, the change plan to stdout — check both.
        out = result.stdout + result.stderr
        assert "HTTPS enabled" in out
        assert "missing" in out
        # The dashboard must stay reachable: the redirect is ensured (-A).
        assert "-A PREROUTING" in result.stdout

    def test_with_certs_plans_site_and_redirect_removal(
        self, install_root: Path, fake_bin: Path
    ) -> None:
        _write_config(
            install_root,
            {
                "https_enabled": True,
                "redirect_http_to_https": True,
                "ssl_cert_path": "certs/server.crt",
                "ssl_key_path": "certs/server.key",
                "port": 8080,
            },
        )
        certs = install_root / "data" / "certs"
        certs.mkdir()
        (certs / "server.crt").write_text("-----BEGIN CERTIFICATE-----\n")
        (certs / "server.key").write_text("-----BEGIN PRIVATE KEY-----\n")

        # The fake iptables reports the redirect rule PRESENT, so the
        # enabled path must plan its removal (-D).
        result = _run_script(
            install_root,
            fake_bin,
            extra_args=["--dry-run"],
            env_extra={"FAKE_IPTABLES_RULE_PRESENT": "1"},
        )
        assert result.returncode == 0, result.stderr
        out = result.stdout
        assert "HTTPS enabled" in out
        # nginx service work is planned…
        assert "systemctl enable nginx" in out
        # …and the redirect removal is planned (nginx owns :80 now).
        assert "-D PREROUTING" in out

    def test_with_certs_redirect_absent_is_noop(self, install_root: Path, fake_bin: Path) -> None:
        _write_config(
            install_root,
            {
                "https_enabled": True,
                "ssl_cert_path": "certs/server.crt",
                "ssl_key_path": "certs/server.key",
            },
        )
        certs = install_root / "data" / "certs"
        certs.mkdir()
        (certs / "server.crt").write_text("x")
        (certs / "server.key").write_text("x")

        # Rule already absent (fake default) — nothing to remove.
        result = _run_script(install_root, fake_bin, extra_args=["--dry-run"])
        assert result.returncode == 0, result.stderr
        assert "-D PREROUTING" not in result.stdout
        assert "redirect absent" in result.stdout

    def test_without_redirect_plans_proxy_block(
        self, install_root: Path, fake_bin: Path, tmp_path: Path
    ) -> None:
        _write_config(
            install_root,
            {
                "https_enabled": True,
                "redirect_http_to_https": False,
                "ssl_cert_path": "certs/server.crt",
                "ssl_key_path": "certs/server.key",
            },
        )
        certs = install_root / "data" / "certs"
        certs.mkdir()
        (certs / "server.crt").write_text("x")
        (certs / "server.key").write_text("x")

        # Capture the rendered site config: dry-run renders into a mktemp file
        # and then deletes it, so hand back a symlink to a persistent capture
        # file — `rm -f` removes the link, the target survives with the
        # rendered content.
        capture = tmp_path / "rendered-site.conf"
        capture.write_text("", encoding="utf-8")
        mktemp = fake_bin / "mktemp"
        mktemp.write_text(
            "#!/bin/sh\n"
            'ln -sfn "$SITE_CAPTURE" "$SITE_CAPTURE.link"\n'
            'printf "%s\\n" "$SITE_CAPTURE.link"\n',
            encoding="utf-8",
        )
        mktemp.chmod(0o755)

        result = _run_script(
            install_root,
            fake_bin,
            extra_args=["--dry-run"],
            env_extra={"SITE_CAPTURE": str(capture)},
        )
        assert result.returncode == 0, result.stderr
        out = result.stdout
        assert "HTTPS enabled" in out

        # The proxy site IS planned, and what gets rendered is a plain-HTTP
        # proxy block — not a 308 redirect.
        assert "[dry-run] write /etc/nginx/sites-available/metixel" in out
        rendered = capture.read_text(encoding="utf-8")
        assert "listen 80;" in rendered
        assert "proxy_pass http://127.0.0.1:8080;" in rendered
        assert "return 308" not in rendered

        # …and NO redirect rule is planned: with redirect_http_to_https=false
        # the 80→8080 iptables rule must not appear in the plan at all
        # (neither ensured nor removed — the fake reports it absent).
        assert "-A PREROUTING" not in out, "redirect planned despite redirect_http_to_https=false"
        assert "-D PREROUTING" not in out

    def test_init_json_fallback(self, install_root: Path, fake_bin: Path) -> None:
        # No config.json — provisioning answers alone drive the decision.
        (install_root / "data" / "init.json").write_text(
            json.dumps({"web": {"https_enabled": True}}), encoding="utf-8"
        )
        result = _run_script(install_root, fake_bin, extra_args=["--dry-run"])
        assert result.returncode == 0, result.stderr
        assert "HTTPS enabled" in result.stdout


# ---------------------------------------------------------------------------
# Config validation (hostile / hand-edited config.json)
# ---------------------------------------------------------------------------


class TestConfigValidation:
    """``web.port`` / ``web.ssl_*_path`` land in a root-rendered nginx config
    and in file paths, so the script must reject invalid values instead of
    interpolating them."""

    @pytest.mark.parametrize(
        "port",
        [
            "8080; ssl_certificate /etc/shadow;",
            "abc",
            "0",
            "70000",
            "-1",
            "80.80",
            # Newline embedded (not trailing — $(...) strips those): the
            # classic way to inject extra nginx directives.
            "8080\n    ssl_certificate /etc/shadow;",
        ],
    )
    def test_invalid_port_aborts(self, install_root: Path, fake_bin: Path, port: str) -> None:
        _write_config(install_root, {"https_enabled": False, "port": port})
        result = _run_script(install_root, fake_bin, extra_args=["--dry-run"])
        assert result.returncode == 1
        assert "web.port" in result.stderr

    def test_absolute_cert_path_aborts(self, install_root: Path, fake_bin: Path) -> None:
        _write_config(install_root, {"https_enabled": False, "ssl_cert_path": "/etc/evil.pem"})
        result = _run_script(install_root, fake_bin, extra_args=["--dry-run"])
        assert result.returncode == 1
        assert "web.ssl_cert_path" in result.stderr

    def test_traversal_key_path_aborts(self, install_root: Path, fake_bin: Path) -> None:
        _write_config(
            install_root, {"https_enabled": False, "ssl_key_path": "certs/../../evil.key"}
        )
        result = _run_script(install_root, fake_bin, extra_args=["--dry-run"])
        assert result.returncode == 1
        assert "web.ssl_key_path" in result.stderr

    def test_valid_custom_values_accepted(self, install_root: Path, fake_bin: Path) -> None:
        _write_config(
            install_root,
            {"https_enabled": False, "port": 9443, "ssl_cert_path": "certs/custom.crt"},
        )
        result = _run_script(install_root, fake_bin, extra_args=["--dry-run"])
        assert result.returncode == 0, result.stderr
        assert "HTTPS disabled" in result.stdout


# ---------------------------------------------------------------------------
# Offline rules.v4 convergence (METIXEL_RULES_V4 test seam)
# ---------------------------------------------------------------------------

_RULES_WITH_NAT = """*nat
:PREROUTING ACCEPT [0:0]
COMMIT
*filter
:INPUT ACCEPT [0:0]
COMMIT
"""

_RULES_WITHOUT_NAT = """*filter
:INPUT ACCEPT [0:0]
COMMIT
"""

_RULE_WITH_REDIRECT = """*nat
:PREROUTING ACCEPT [0:0]
-A PREROUTING -p tcp --dport 80 -j REDIRECT --to-port 8080
COMMIT
*filter
:INPUT ACCEPT [0:0]
COMMIT
"""


class TestOfflineRulesV4:
    """The offline rules.v4 branches, exercised through the ``METIXEL_RULES_V4``
    seam.  Only dry-run runs are possible without root — but those guards are
    exactly what keeps ``reconcile.sh --dry-run`` safe: a preview must NEVER
    rewrite the rules file.  (The real-mode mutation logic is the same
    battle-tested code reconcile.sh used before the migration.)"""

    def test_dry_run_never_rewrites_existing_file(
        self, install_root: Path, fake_bin: Path, tmp_path: Path
    ) -> None:
        rules = tmp_path / "rules.v4"
        rules.write_text(_RULES_WITH_NAT, encoding="utf-8")
        before = rules.read_text(encoding="utf-8")
        _write_config(install_root, {"https_enabled": False})
        result = _run_script(
            install_root,
            fake_bin,
            extra_args=["--dry-run", "--offline"],
            env_extra={"METIXEL_RULES_V4": str(rules)},
        )
        assert result.returncode == 0, result.stderr
        assert rules.read_text(encoding="utf-8") == before, "dry-run MUTATED rules.v4"
        assert "insert 80 → 8080 redirect" in result.stdout

    def test_dry_run_without_nat_table_is_also_safe(
        self, install_root: Path, fake_bin: Path, tmp_path: Path
    ) -> None:
        rules = tmp_path / "rules.v4"
        rules.write_text(_RULES_WITHOUT_NAT, encoding="utf-8")
        before = rules.read_text(encoding="utf-8")
        _write_config(install_root, {"https_enabled": False})
        result = _run_script(
            install_root,
            fake_bin,
            extra_args=["--dry-run", "--offline"],
            env_extra={"METIXEL_RULES_V4": str(rules)},
        )
        assert result.returncode == 0, result.stderr
        assert rules.read_text(encoding="utf-8") == before, "dry-run MUTATED rules.v4"
        assert "insert 80 → 8080 redirect" in result.stdout

    def test_existing_rule_is_a_noop(
        self, install_root: Path, fake_bin: Path, tmp_path: Path
    ) -> None:
        rules = tmp_path / "rules.v4"
        rules.write_text(_RULE_WITH_REDIRECT, encoding="utf-8")
        _write_config(install_root, {"https_enabled": False})
        result = _run_script(
            install_root,
            fake_bin,
            extra_args=["--dry-run", "--offline"],
            env_extra={"METIXEL_RULES_V4": str(rules)},
        )
        assert result.returncode == 0, result.stderr
        assert "redirect absent" not in result.stdout
        assert "insert" not in result.stdout

    def test_enabled_dry_run_remove_branch_leaves_file(
        self, install_root: Path, fake_bin: Path, tmp_path: Path
    ) -> None:
        rules = tmp_path / "rules.v4"
        rules.write_text(_RULE_WITH_REDIRECT, encoding="utf-8")
        before = rules.read_text(encoding="utf-8")
        _write_config(
            install_root,
            {
                "https_enabled": True,
                "ssl_cert_path": "certs/server.crt",
                "ssl_key_path": "certs/server.key",
            },
        )
        certs = install_root / "data" / "certs"
        certs.mkdir()
        (certs / "server.crt").write_text("-----BEGIN CERTIFICATE-----\n")
        (certs / "server.key").write_text("-----BEGIN PRIVATE KEY-----\n")
        result = _run_script(
            install_root,
            fake_bin,
            extra_args=["--dry-run", "--offline"],
            env_extra={"METIXEL_RULES_V4": str(rules)},
        )
        assert result.returncode == 0, result.stderr
        assert rules.read_text(encoding="utf-8") == before, "dry-run MUTATED rules.v4"
        assert "remove redirect rule from" in result.stdout


# ---------------------------------------------------------------------------
# Redirect cacheability
# ---------------------------------------------------------------------------


class TestRedirectCacheability:
    def test_redirect_carries_no_store(self, script_text: str) -> None:
        # A cached redirect outlives the toggle that created it: a browser
        # replayed a cached 301 to https:// long after HTTPS was disabled,
        # black-holing every dashboard poll until its disk cache was cleared.
        # The redirect response must therefore never be cacheable.
        header_at = script_text.find("add_header Cache-Control")
        redirect_at = script_text.find("return 308")
        assert header_at != -1, "redirect block is missing its Cache-Control header"
        assert redirect_at != -1, "redirect block is missing its 308"
        assert header_at < redirect_at, "Cache-Control must precede the return"
        assert "no-store" in script_text[header_at:redirect_at]


# ---------------------------------------------------------------------------
# Offline mode
# ---------------------------------------------------------------------------


class TestOfflineMode:
    def test_offline_dry_run_reports(self, install_root: Path, fake_bin: Path) -> None:
        _write_config(install_root, {"https_enabled": False})
        result = _run_script(install_root, fake_bin, extra_args=["--dry-run", "--offline"])
        assert result.returncode == 0, result.stderr
        assert "HTTPS disabled" in result.stdout


# ---------------------------------------------------------------------------
# The stock `default` site — removed on BOTH paths
# ---------------------------------------------------------------------------


class TestStockDefaultSite:
    """``sites-enabled/default`` is nginx's own :80 placeholder.

    It is package-shipped, so it survives every install — including the one a
    pi-gen image performs in its build chroot, where the only convergence that
    follows is the offline one.  Left enabled it does two kinds of damage: an
    nginx that comes up for any reason serves the placeholder instead of the
    dashboard, and a later HTTPS enable ends up with two ``default_server``
    blocks on :80.  So both branches must unlink it, online or offline.
    """

    def test_disabled_path_unlinks_it(
        self, install_root: Path, fake_bin: Path, nginx_tree: Path
    ) -> None:
        _write_config(install_root, {"https_enabled": False})
        result = _run_script(
            install_root,
            fake_bin,
            extra_args=["--dry-run"],
            env_extra=_nginx_env(nginx_tree, fake_bin),
        )
        assert result.returncode == 0, result.stderr
        assert f"rm -f {nginx_tree}/sites-enabled/default (stock default site)" in result.stdout

    def test_offline_disabled_path_unlinks_it_for_the_image_build(
        self, install_root: Path, fake_bin: Path, nginx_tree: Path, tmp_path: Path
    ) -> None:
        """``--offline`` is the pi-gen path; the image must ship WITHOUT the site.

        This is the defect that made a freshly imaged frame carry a live
        ``default_server`` on :80 with ``web.https_enabled=false``: a fresh
        install of nginx-common links the stock site, the offline convergence
        symlink-disabled the service but left the site linked, and any nginx
        that later came up owned port 80 with nginx's placeholder page.
        """
        rules = tmp_path / "rules.v4"
        rules.write_text(_RULES_WITH_NAT, encoding="utf-8")
        _write_config(install_root, {"https_enabled": False})
        result = _run_script(
            install_root,
            fake_bin,
            extra_args=["--dry-run", "--offline"],
            env_extra=_nginx_env(nginx_tree, fake_bin, METIXEL_RULES_V4=str(rules)),
        )
        assert result.returncode == 0, result.stderr
        out = result.stdout
        assert f"rm -f {nginx_tree}/sites-enabled/default (stock default site)" in out
        # …and the plain-HTTP redirect is (re-)asserted alongside it.
        assert "insert 80 → 8080 redirect" in out

    def test_enabled_path_still_unlinks_it(
        self, install_root: Path, fake_bin: Path, nginx_tree: Path
    ) -> None:
        _write_config(
            install_root,
            {
                "https_enabled": True,
                "ssl_cert_path": "certs/server.crt",
                "ssl_key_path": "certs/server.key",
            },
        )
        _write_certs(install_root)
        result = _run_script(
            install_root,
            fake_bin,
            extra_args=["--dry-run"],
            env_extra=_nginx_env(nginx_tree, fake_bin),
        )
        assert result.returncode == 0, result.stderr
        out = result.stdout
        assert f"rm -f {nginx_tree}/sites-enabled/default (stock default site)" in out
        assert "systemctl enable nginx" in out

    def test_both_branches_share_one_helper_and_no_restore(self, script_text: str) -> None:
        """One helper, called from both branches, never re-linked on rollback."""
        assert script_text.count("_remove_default_site") == 3, (
            "expected the definition plus one call in each branch"
        )
        # The old rollback re-linked the stock site to "guarantee a valid :80
        # block" — that is exactly how a rollback left a placeholder server on
        # the port the dashboard needs.  Relative-path link is the signature.
        assert "../sites-available/default" not in script_text

    def test_rollback_after_a_rejected_config_test_leaves_it_gone(self, script_text: str) -> None:
        at = script_text.find("rolling back")
        assert at != -1, "the nginx -t rollback branch disappeared"
        block = script_text[at : script_text.find("exit 1", at)]
        code = "\n".join(line for line in block.splitlines() if not line.lstrip().startswith("#"))
        assert "default" not in code, "the rollback restores the stock default site"
        # Instead it re-asserts the redirect, so plain HTTP keeps working.
        assert "_iptables_ensure" in code


# ---------------------------------------------------------------------------
# Taking over a nginx that is running without the Metixel site
# ---------------------------------------------------------------------------


class TestForeignNginxTakeover:
    """A live nginx without the Metixel site is taken over, not reloaded over.

    The state is reachable — an earlier HTTPS enable that left the service
    running, a manual ``systemctl start``, or a frame whose host state was never
    re-converged — and it is broken: nginx's stock block holds :80 as
    ``default_server``, and linking the Metixel site next to it only warns
    ``conflicting server name`` while the stock block keeps answering.  Reloading
    over it therefore never puts the rendered site in charge, which is the
    ``nginx.active=true, site_enabled=false`` state that broke a rig run.  dpkg
    is NOT a source of this state (it refuses to start a disabled unit), so the
    takeover is about a nginx something else already started.
    """

    def test_stopped_before_the_site_is_installed(
        self, install_root: Path, fake_bin: Path, nginx_tree: Path
    ) -> None:
        _write_config(
            install_root,
            {
                "https_enabled": True,
                "ssl_cert_path": "certs/server.crt",
                "ssl_key_path": "certs/server.key",
            },
        )
        _write_certs(install_root)
        result = _run_script(
            install_root,
            fake_bin,
            extra_args=["--dry-run"],
            env_extra=_nginx_env(nginx_tree, fake_bin, FAKE_SYSTEMCTL_IS_ACTIVE="0"),
        )
        assert result.returncode == 0, result.stderr
        out = result.stdout
        stop_at = out.find("systemctl stop nginx (running without the Metixel site)")
        assert stop_at != -1, "a live nginx not serving the Metixel site was left running"
        # Stopping must precede both the site write and the enable/start.
        assert stop_at < out.find("systemctl enable nginx")
        assert f"rm -f {nginx_tree}/sites-enabled/default (stock default site)" in out

    def test_nginx_already_serving_the_site_is_not_stopped(
        self, install_root: Path, fake_bin: Path, nginx_tree: Path
    ) -> None:
        """A settings change on a healthy HTTPS frame must not drop connections."""
        avail = nginx_tree / "sites-available" / "metixel"
        avail.write_text("server {\n    listen 443 ssl;\n}\n", encoding="utf-8")
        (nginx_tree / "sites-enabled" / "metixel").symlink_to(avail)
        _write_config(
            install_root,
            {
                "https_enabled": True,
                "ssl_cert_path": "certs/server.crt",
                "ssl_key_path": "certs/server.key",
            },
        )
        _write_certs(install_root)
        result = _run_script(
            install_root,
            fake_bin,
            extra_args=["--dry-run"],
            env_extra=_nginx_env(nginx_tree, fake_bin, FAKE_SYSTEMCTL_IS_ACTIVE="0"),
        )
        assert result.returncode == 0, result.stderr
        out = result.stdout
        assert "systemctl stop nginx" not in out
        assert f"{nginx_tree}/sites-enabled/metixel present" in out

    def test_offline_has_no_running_nginx_to_take_over(
        self, install_root: Path, fake_bin: Path, nginx_tree: Path
    ) -> None:
        _write_config(
            install_root,
            {
                "https_enabled": True,
                "ssl_cert_path": "certs/server.crt",
                "ssl_key_path": "certs/server.key",
            },
        )
        _write_certs(install_root)
        result = _run_script(
            install_root,
            fake_bin,
            extra_args=["--dry-run", "--offline"],
            env_extra=_nginx_env(nginx_tree, fake_bin, FAKE_SYSTEMCTL_IS_ACTIVE="0"),
        )
        assert result.returncode == 0, result.stderr
        assert "systemctl stop nginx" not in result.stdout


# ---------------------------------------------------------------------------
# Reconcile integration guard
# ---------------------------------------------------------------------------


#: The durable half of the convergence: a ``disable`` only holds if systemd's preset
#: application also says ``disable``.  nginx is in no distro preset file, so without a
#: declaration its preset is systemd's default (``enabled``), and the first boot of an
#: image with an empty machine-id re-creates the wants symlink ``systemctl disable``
#: just removed.  The file itself is owned by scripts/systemd_preset.sh (shared with
#: reconcile.sh §6, which declares hostapd/dnsmasq there); its content is pinned by
#: ``test_systemd_preset.py``.  What these tests hold the converger to is asking for
#: the directive its own branch actually converged to, through that single owner.


class TestUnitPresetDeclaration:
    """The declaration systemd's preset application reads (``disable``/``enable``)."""

    def test_disabled_run_plans_the_declaration(self, install_root: Path, fake_bin: Path) -> None:
        """A plain-HTTP device must declare `disable nginx.service`."""
        _write_config(install_root, {"https_enabled": False})
        result = _run_script(install_root, fake_bin, extra_args=["--dry-run"])
        assert result.returncode == 0, result.stderr
        assert "disable nginx.service" in result.stdout

    def test_offline_disabled_run_plans_it_for_the_image_build(
        self, install_root: Path, fake_bin: Path, nginx_tree: Path
    ) -> None:
        """The pi-gen path must ship the declaration, not just apply it later.

        The first-boot preset sweep happens on the DEVICE, after the image is
        built — so the only way a fresh image survives it is by carrying the file.
        """
        _write_config(install_root, {"https_enabled": False})
        result = _run_script(
            install_root,
            fake_bin,
            extra_args=["--dry-run", "--offline"],
            env_extra=_nginx_env(nginx_tree, fake_bin),
        )
        assert result.returncode == 0, result.stderr
        assert "disable nginx.service" in result.stdout

    def test_enabled_run_plans_the_opposite_declaration(
        self, install_root: Path, fake_bin: Path, nginx_tree: Path
    ) -> None:
        """HTTPS on must declare `enable`, or a preset sweep would undo the toggle."""
        _write_config(install_root, {"https_enabled": True})
        _write_certs(install_root)
        result = _run_script(
            install_root,
            fake_bin,
            extra_args=["--dry-run"],
            env_extra=_nginx_env(nginx_tree, fake_bin),
        )
        assert result.returncode == 0, result.stderr
        assert "enable nginx.service" in result.stdout

    def test_missing_cert_declares_disable(
        self, install_root: Path, fake_bin: Path, nginx_tree: Path
    ) -> None:
        """HTTPS on without a certificate leaves nginx off, so it must declare that.

        Declaring `enable` here would let a later preset sweep start nginx with no
        certificate, on the port the redirect is holding for the dashboard.
        """
        _write_config(install_root, {"https_enabled": True})
        result = _run_script(
            install_root,
            fake_bin,
            extra_args=["--dry-run"],
            env_extra=_nginx_env(nginx_tree, fake_bin),
        )
        assert result.returncode == 0, result.stderr
        assert "disable nginx.service" in result.stdout
        assert "enable nginx.service" not in result.stdout

    @staticmethod
    def _release_with_fake_helper(
        tmp_path: Path, *, reply: str = "changed 1", exit_code: int = 0
    ) -> tuple[Path, Path]:
        """A copy of nginx_apply.sh with a stand-in ``systemd_preset.sh`` beside it.

        The converger resolves the helper as ``${SCRIPT_DIR}/systemd_preset.sh``, so
        running the copy picks up the stand-in, and the stand-in records exactly what
        was asked — the delegation contract, checked as behaviour rather than as text.
        """
        work = tmp_path / "release"
        work.mkdir()
        script = work / "nginx_apply.sh"
        script.write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
        calls = work / "preset-calls.log"
        helper = work / "systemd_preset.sh"
        helper.write_text(
            "#!/usr/bin/env bash\n"
            f'printf "%s\\n" "$*" >> "{calls}"\n'
            f'echo "{reply}"\n'
            f"exit {exit_code}\n",
            encoding="utf-8",
        )
        helper.chmod(0o755)
        return script, calls

    def test_the_declaration_goes_through_the_single_owner(
        self, tmp_path: Path, install_root: Path, fake_bin: Path, nginx_tree: Path
    ) -> None:
        """The converger asks the shared owner for the directive it converged to."""
        script, calls = self._release_with_fake_helper(tmp_path)
        _write_config(install_root, {"https_enabled": False})
        result = _run_script(
            install_root,
            fake_bin,
            extra_args=["--dry-run"],
            env_extra=_nginx_env(nginx_tree, fake_bin),
            script=script,
        )
        assert result.returncode == 0, result.stderr
        assert calls.read_text(encoding="utf-8").strip() == "--dry-run disable nginx.service"
        assert "declared 'disable nginx.service'" in result.stdout

    def test_the_enabled_branch_asks_for_enable(
        self, tmp_path: Path, install_root: Path, fake_bin: Path, nginx_tree: Path
    ) -> None:
        script, calls = self._release_with_fake_helper(tmp_path)
        _write_config(install_root, {"https_enabled": True})
        _write_certs(install_root)
        result = _run_script(
            install_root,
            fake_bin,
            extra_args=["--dry-run"],
            env_extra=_nginx_env(nginx_tree, fake_bin),
            script=script,
        )
        assert result.returncode == 0, result.stderr
        assert calls.read_text(encoding="utf-8").strip() == "--dry-run enable nginx.service"

    def test_a_failed_declaration_fails_the_convergence(
        self, tmp_path: Path, install_root: Path, fake_bin: Path, nginx_tree: Path
    ) -> None:
        """Without the declaration the disable does not survive the next first boot.

        Silently continuing would converge the device for this boot only, and an OTA
        that cannot write system state should abort before the symlink swap.
        """
        script, _calls = self._release_with_fake_helper(
            tmp_path,
            reply="ERROR: could not write /etc/systemd/system-preset/99-metixel.preset",
            exit_code=1,
        )
        _write_config(install_root, {"https_enabled": False})
        result = _run_script(
            install_root,
            fake_bin,
            extra_args=["--dry-run"],
            env_extra=_nginx_env(nginx_tree, fake_bin),
            script=script,
        )
        assert result.returncode == 1
        assert "could not declare 'disable nginx.service'" in result.stderr
        assert "failure" in result.stdout

    def test_both_branches_declare_it(self) -> None:
        """Neither branch may regress to `systemctl disable` alone."""
        script = SCRIPT.read_text(encoding="utf-8")
        assert re.search(r"^\s*_apply_preset enable$", script, flags=re.MULTILINE)
        assert re.search(r"^\s*_apply_preset disable$", script, flags=re.MULTILINE)


class TestReconcileIntegration:
    def test_reconcile_has_nginx_section(self) -> None:
        reconcile = (REPO_ROOT / "scripts" / "reconcile.sh").read_text(encoding="utf-8")
        assert re.search(r"^# 11\. nginx", reconcile, flags=re.MULTILINE), (
            "reconcile.sh must invoke nginx_apply.sh from a numbered section"
        )

    def test_reconcile_passes_offline_and_dry_run(self) -> None:
        reconcile = (REPO_ROOT / "scripts" / "reconcile.sh").read_text(encoding="utf-8")
        assert "--offline" in reconcile
        assert "--dry-run" in reconcile
