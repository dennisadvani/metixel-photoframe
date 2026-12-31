# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""The Test Patterns card on the Playback page, end to end.

Three halves, because a pattern only reaches the panel if all of them agree:

* the control route accepts the pattern commands and rejects unknown keys
  before they leave the backend;
* the template offers exactly the canonical patterns, in a Playback card,
  and the JS module sends those keys over ``/api/control``;
* the card beside it is named what it contains — "Time and Display Sleep",
  not just "Time" (it also holds the display power-save schedule).
"""

from __future__ import annotations

import re
from pathlib import Path

from metixel.shared.test_patterns import TEST_PATTERN_LABELS, TEST_PATTERN_NAMES

_WEB = Path(__file__).resolve().parents[4] / "src" / "metixel" / "backend" / "web"
_TEMPLATE = _WEB / "templates" / "index.html"
_PATTERNS_JS = _WEB / "static" / "js" / "test-patterns.js"
_SETTINGS_JS = _WEB / "static" / "js" / "settings-page.js"


def _html() -> str:
    return _TEMPLATE.read_text(encoding="utf-8")


def _patterns_js() -> str:
    return _PATTERNS_JS.read_text(encoding="utf-8")


class TestTheControlRoute:
    def test_show_test_pattern_is_forwarded_over_ipc(self, client, mock_ipc) -> None:
        resp = client.post(
            "/api/control",
            json={"cmd": "show_test_pattern", "args": {"pattern": "grid"}},
        )
        assert resp.status_code == 200
        assert resp.get_json()["cmd"] == "show_test_pattern"
        sent = mock_ipc.send.call_args.args[0]
        assert sent.cmd == "show_test_pattern"
        assert sent.args == {"pattern": "grid"}

    def test_every_canonical_pattern_is_accepted(self, client) -> None:
        for name in TEST_PATTERN_NAMES:
            resp = client.post(
                "/api/control",
                json={"cmd": "show_test_pattern", "args": {"pattern": name}},
            )
            assert resp.status_code == 200, name

    def test_unknown_pattern_is_rejected_before_ipc(self, client, mock_ipc) -> None:
        resp = client.post(
            "/api/control",
            json={"cmd": "show_test_pattern", "args": {"pattern": "plaid"}},
        )
        assert resp.status_code == 400
        assert "plaid" in resp.get_json()["error"]
        mock_ipc.send.assert_not_called()

    def test_missing_pattern_is_rejected(self, client) -> None:
        assert client.post("/api/control", json={"cmd": "show_test_pattern"}).status_code == 400

    def test_clear_test_pattern_is_forwarded(self, client, mock_ipc) -> None:
        resp = client.post("/api/control", json={"cmd": "clear_test_pattern"})
        assert resp.status_code == 200
        assert mock_ipc.send.call_args.args[0].cmd == "clear_test_pattern"


class TestTheCardInTheTemplate:
    def test_the_card_lives_on_the_playback_page(self) -> None:
        html = _html()
        playback = html[html.index('id="page-playback"') : html.index('id="page-optimisation"')]
        assert 'id="card-test-patterns"' in playback
        assert ">Test Patterns<" in playback

    def test_every_canonical_pattern_has_a_tile(self) -> None:
        html = _html()
        for name in TEST_PATTERN_NAMES:
            assert f'data-pattern="{name}"' in html, name

    def test_tile_labels_match_the_canonical_labels(self) -> None:
        html = _html()
        for label in TEST_PATTERN_LABELS.values():
            assert f">{label}<" in html, label

    def test_the_card_has_a_resume_button(self) -> None:
        assert 'id="btn-clear-test-pattern"' in _html()

    def test_the_time_card_is_named_time_and_display_sleep(self) -> None:
        html = _html()
        playback = html[html.index('id="page-playback"') : html.index('id="page-optimisation"')]
        assert ">Time and Display Sleep<" in playback
        assert ">Time<" not in playback

    def test_the_card_comes_after_the_monitor_control_card(self) -> None:
        """Display diagnostics sit together, before the clock card."""
        html = _html()
        assert html.index('id="card-monitor-control"') < html.index('id="card-test-patterns"')
        assert html.index('id="card-test-patterns"') < html.index('id="card-time"')


class TestTheModuleSendsWhatTheTemplateOffers:
    def test_the_module_is_bound_from_the_settings_page(self) -> None:
        js = _SETTINGS_JS.read_text(encoding="utf-8")
        assert 'from "./test-patterns.js"' in js
        assert "bindTestPatterns()" in js

    def test_the_module_posts_show_and_clear(self) -> None:
        js = _patterns_js()
        assert 'cmd: "show_test_pattern"' in js
        assert 'cmd: "clear_test_pattern"' in js
        assert 'apiPost("/control"' in js

    def test_the_module_reads_the_pattern_from_the_tile(self) -> None:
        assert "tile.dataset.pattern" in _patterns_js()

    def test_the_module_does_not_restate_pattern_keys(self) -> None:
        """Keys come from the tile's data-pattern; a restated list drifts."""
        js = _patterns_js()
        for name in TEST_PATTERN_NAMES:
            assert f'"{name}"' not in js, name

    def test_the_cache_busters_were_bumped(self) -> None:
        html = _html()
        assert re.search(r'src="/static/js/main\.js\?v=\d+"', html)
        assert re.search(r'href="/static/css/dashboard\.css\?v=\d+"', html)
