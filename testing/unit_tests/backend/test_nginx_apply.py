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
  contract), and the insert/remove plans must be reported.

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
    and "remove redirect" planning branches.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"

    for name in ("systemctl", "netfilter-persistent", "nginx"):
        prog = bin_dir / name
        prog.write_text(
            "#!/bin/sh\n"
            f'echo "{name} $*" >> "{log}"\n'
            'if [ "$1" = "-t" ]; then exit 0; fi\n'  # nginx -t
            'if [ "$1" = "is-active" ]; then exit 1; fi\n'  # nothing active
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
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["METIXEL_INSTALL_ROOT"] = str(install_root)
    env["PATH"] = f"{fake_bin}:{env['PATH']}"
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["bash", str(SCRIPT), *(extra_args or [])],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


def _write_config(install_root: Path, web: dict) -> None:
    (install_root / "data" / "config.json").write_text(json.dumps({"web": web}), encoding="utf-8")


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
# Reconcile integration guard
# ---------------------------------------------------------------------------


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
