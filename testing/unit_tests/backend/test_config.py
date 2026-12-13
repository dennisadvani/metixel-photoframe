# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for the shared config module."""

from __future__ import annotations

from pathlib import Path

import pytest


def test_default_config():
    """Verify default config can be created."""
    from metixel.shared.config import Config

    config = Config()
    assert config.display["width"] == 0
    assert config.slideshow["image_duration_seconds"] == 15


def test_config_update():
    """Verify config section updates work."""
    from metixel.shared.config import Config

    config = Config()
    config.update("display", {"width": 1280, "height": 720})
    assert config.display["width"] == 1280
    assert config.display["height"] == 720


def test_config_save_load(tmp_path):
    """Verify atomic config save and load."""
    from metixel.shared.config import Config

    config = Config()
    config.update("slideshow", {"image_duration_seconds": 10})

    config_path = tmp_path / "config.json"
    config.save(config_path)

    loaded = Config.load(config_path)
    assert loaded.slideshow["image_duration_seconds"] == 10


def test_config_missing_file_uses_defaults(tmp_path):
    """Verify loading a non-existent file returns defaults."""
    from metixel.shared.config import Config

    path = tmp_path / "nonexistent.json"
    config = Config.load(path)
    assert config.display["width"] == 0


def test_first_boot_randomises_auto_update_schedule(tmp_path):
    """A fresh config gets a randomised weekly auto-update window.

    The day must be 0–6 and the time must fall within the 03:00–06:00 window.
    """
    from metixel.shared.config import Config

    path = tmp_path / "fresh.json"
    config = Config.load(path)
    day = config.updates["auto_update_day"]
    time_str = config.updates["auto_update_time"]
    assert 0 <= day <= 6
    hour = int(time_str.split(":")[0])
    assert 3 <= hour < 6


def test_existing_config_keeps_auto_update_schedule(tmp_path):
    """Loading an existing config must NOT re-randomise the schedule."""
    from metixel.shared.config import Config

    path = tmp_path / "existing.json"
    config = Config.load(path)
    config.update("update", {"auto_update_day": 2, "auto_update_time": "05:00"})
    config.save(path)

    loaded = Config.load(path)
    assert loaded.updates["auto_update_day"] == 2
    assert loaded.updates["auto_update_time"] == "05:00"


class TestInitOverlay:
    """Installer answers arrive as a partial init.json overlay.

    The application owns the config schema, so the installer never writes
    config.json itself — it writes ``init.json`` beside it, which the app
    merges and consumes exactly once.
    """

    def _write_init(self, tmp_path: Path, payload: str) -> Path:
        init = tmp_path / "init.json"
        init.write_text(payload, encoding="utf-8")
        return init

    def test_overlay_applied_and_consumed_once(self, tmp_path: Path) -> None:
        from metixel.shared.config import Config

        init = self._write_init(
            tmp_path, '{"network": {"wifi_country": "AU"}, "update": {"channel": "beta"}}'
        )
        config_path = tmp_path / "config.json"

        config = Config.load(config_path)
        assert config.network["wifi_country"] == "AU"
        assert config.updates["channel"] == "beta"

        # Consumed: renamed, not deleted, so there is an audit trail.
        assert not init.exists()
        applied = tmp_path / "init.json.applied"
        assert applied.is_file()
        assert "AU" in applied.read_text(encoding="utf-8")

        # The merged values are persisted to config.json.
        assert config_path.is_file()

    def test_overlay_is_partial_and_keeps_defaults(self, tmp_path: Path) -> None:
        """An overlay must not wipe sections it does not mention."""
        from metixel.shared.config import Config

        self._write_init(tmp_path, '{"network": {"wifi_country": "GB"}}')
        config = Config.load(tmp_path / "config.json")

        assert config.network["wifi_country"] == "GB"
        # Untouched sections still hold their defaults.
        assert config.slideshow["image_duration_seconds"] == 15
        assert config.display["rotation"] == 0

    def test_second_load_does_not_reapply(self, tmp_path: Path) -> None:
        """Presence is the 'not yet applied' signal — a user editing the value
        afterwards must not have it silently reverted on the next start."""
        from metixel.shared.config import Config

        self._write_init(tmp_path, '{"network": {"wifi_country": "AU"}}')
        config_path = tmp_path / "config.json"

        Config.load(config_path)

        # User changes it via the web UI.
        config = Config.load(config_path)
        config.update("network", {"wifi_country": "US"})
        config.save(config_path)

        # The consumed init.json must NOT override the user's choice.
        reloaded = Config.load(config_path)
        assert reloaded.network["wifi_country"] == "US"

    def test_overlay_survives_a_crash_before_merge(self, tmp_path: Path) -> None:
        """If the app started before the merge (defaults-only config left
        behind), a pending init.json must still apply on the next start."""
        from metixel.shared.config import Config

        config_path = tmp_path / "config.json"
        # Simulate an earlier start that created defaults but never consumed.
        Config().save(config_path)
        assert not (tmp_path / "init.json").exists()

        self._write_init(tmp_path, '{"network": {"wifi_country": "NZ"}}')
        reloaded = Config.load(config_path)
        assert reloaded.network["wifi_country"] == "NZ"

    def test_malformed_overlay_does_not_crash(self, tmp_path: Path) -> None:
        """A bad answers file must not crash-loop the daemon."""
        from metixel.shared.config import Config

        init = self._write_init(tmp_path, "{ not valid json")
        config = Config.load(tmp_path / "config.json")

        assert config.display["width"] == 0  # defaults still loaded
        assert init.exists(), "an unreadable overlay is left for inspection"

    def test_non_object_overlay_ignored(self, tmp_path: Path) -> None:
        from metixel.shared.config import Config

        self._write_init(tmp_path, '["not", "an", "object"]')
        config = Config.load(tmp_path / "config.json")
        assert config.display["width"] == 0

    def test_init_overlay_property_exposes_applied_values(self, tmp_path: Path) -> None:
        """reconcile.sh's contract: the applied overlay is readable, and empty
        when there was nothing pending."""
        from metixel.shared.config import Config

        assert Config().init_overlay == {}

        self._write_init(tmp_path, '{"network": {"wifi_country": "DE"}}')
        config = Config.load(tmp_path / "config.json")
        assert config.init_overlay["network"]["wifi_country"] == "DE"


def test_video_playback_enabled_persists(tmp_path):
    """Verify video_playback_enabled saves and loads back correctly.

    Regression test: the web UI checkbox must survive a page refresh.
    """
    from metixel.shared.config import Config

    config = Config()
    config_path = tmp_path / "config.json"

    # Default is True
    assert config.slideshow["video_playback_enabled"] is True
    assert config.slideshow["video_max_duration_seconds"] == 0

    # Simulate user unchecking the box and saving
    config.update("slideshow", {"video_playback_enabled": False})
    config.save(config_path)

    # Simulate page refresh — reload from disk
    loaded = Config.load(config_path)
    assert loaded.slideshow["video_playback_enabled"] is False

    # Simulate user checking the box and saving
    loaded.update("slideshow", {"video_playback_enabled": True})
    loaded.save(config_path)

    # Refresh again
    loaded2 = Config.load(config_path)
    assert loaded2.slideshow["video_playback_enabled"] is True


def test_video_max_duration_persists(tmp_path):
    """Verify video_max_duration_seconds saves and loads back correctly."""
    from metixel.shared.config import Config

    config = Config()
    config_path = tmp_path / "config.json"

    config.update("slideshow", {"video_max_duration_seconds": 300})
    config.save(config_path)

    loaded = Config.load(config_path)
    assert loaded.slideshow["video_max_duration_seconds"] == 300

    # Setting to 0 (unlimited) should also persist
    loaded.update("slideshow", {"video_max_duration_seconds": 0})
    loaded.save(config_path)

    loaded2 = Config.load(config_path)
    assert loaded2.slideshow["video_max_duration_seconds"] == 0


def test_config_update_boolean_false_values(tmp_path):
    """Verify that boolean false values are correctly set, not skipped.

    The _deep_merge function must not treat False as "no value to set".
    """
    from metixel.shared.config import Config

    config = Config()
    config_path = tmp_path / "config.json"

    # Start with True (default)
    assert config.slideshow["shuffle"] is True

    # Set to False and persist
    config.update("slideshow", {"shuffle": False, "video_playback_enabled": False})
    config.save(config_path)

    loaded = Config.load(config_path)
    assert loaded.slideshow["shuffle"] is False
    assert loaded.slideshow["video_playback_enabled"] is False


def test_video_player_backend_persists(tmp_path):
    """Verify video_player_backend saves and loads back correctly."""
    from metixel.shared.config import Config

    config = Config()
    config_path = tmp_path / "config.json"

    # Default is "auto"
    assert config.slideshow["video_player_backend"] == "auto"

    # Switch to vlc
    config.update("slideshow", {"video_player_backend": "vlc"})
    config.save(config_path)

    loaded = Config.load(config_path)
    assert loaded.slideshow["video_player_backend"] == "vlc"

    # Switch to ffmpeg
    loaded.update("slideshow", {"video_player_backend": "ffmpeg"})
    loaded.save(config_path)

    loaded2 = Config.load(config_path)
    assert loaded2.slideshow["video_player_backend"] == "ffmpeg"


# ── New video config section tests ──────────────────────────────────────


def test_video_section_defaults():
    """Verify the new video section has sensible defaults."""
    from metixel.shared.config import Config

    config = Config()
    v = config.video
    assert v["playback_enabled"] is True
    assert v["player_backend"] == "auto"
    assert v["max_duration_seconds"] == 0  # unlimited
    assert v["transcoding_enabled"] is True
    assert v["transcode_max_width"] == 0  # use display width
    assert v["transcode_max_height"] == 0  # use display height
    assert v["transcode_quality"] == 23
    assert v["cpu_throttle_enabled"] is True
    assert v["cpu_throttle_percent"] == 100


def test_video_section_save_load(tmp_path):
    """Verify the video section persists atomically."""
    from metixel.shared.config import Config

    config = Config()
    config_path = tmp_path / "config.json"

    config.update(
        "video",
        {
            "playback_enabled": False,
            "max_duration_seconds": 300,
            "transcoding_enabled": False,
            "transcode_quality": 18,
            "cpu_throttle_percent": 30,
        },
    )
    config.save(config_path)

    loaded = Config.load(config_path)
    v = loaded.video
    assert v["playback_enabled"] is False
    assert v["max_duration_seconds"] == 300
    assert v["transcoding_enabled"] is False
    assert v["transcode_quality"] == 18
    assert v["cpu_throttle_percent"] == 30


def test_video_section_legacy_fallback():
    """Verify the video section synthesises values from legacy slideshow keys."""
    import copy

    from metixel.shared.config import DEFAULT_CONFIG, Config

    old_data = copy.deepcopy(DEFAULT_CONFIG)
    old_data["slideshow"]["video_playback_enabled"] = False
    old_data["slideshow"]["video_max_duration_seconds"] = 60
    del old_data["video"]  # Remove the new section entirely

    config = Config(old_data)
    v = config.video
    # Should have picked up legacy values
    assert v["playback_enabled"] is False
    assert v["player_backend"] == "auto"
    assert v["max_duration_seconds"] == 60
    # New keys should have defaults
    assert v["transcoding_enabled"] is True
    assert v["transcode_quality"] == 23


# ── Parametrized default-value verification (all 79 keys) ──────────────

# Every key in DEFAULT_CONFIG with its expected default value.
# Flat keys use dotted-path notation: "section.key" or "section.sub.key".
ALL_DEFAULTS: list[tuple[str, object]] = [
    # display
    ("display.width", 0),
    ("display.height", 0),
    ("display.fullscreen", True),
    ("display.fps_limit", 30),
    ("display.hide_cursor", True),
    ("display.schedule_enabled", False),
    ("display.schedule_on_time", "07:00"),
    ("display.schedule_off_time", "22:00"),
    # slideshow
    ("slideshow.image_duration_seconds", 15),
    ("slideshow.video_playback_enabled", True),
    ("slideshow.video_player_backend", "auto"),
    ("slideshow.video_max_duration_seconds", 0),
    ("slideshow.transition_duration_ms", 2500),
    ("slideshow.transition_style", "crossfade"),
    ("slideshow.fit_mode", "cover"),
    ("slideshow.smart_cover", True),
    ("slideshow.matte_color", [0, 0, 0]),
    ("slideshow.shuffle", True),
    # image
    ("image.optimisation_enabled", True),
    ("image.optimise_max_width", 0),
    ("image.optimise_max_height", 0),
    # video (subset — remainder in video section defaults test)
    ("video.playback_enabled", True),
    ("video.player_backend", "auto"),
    ("video.max_duration_seconds", 0),
    ("video.transcoding_enabled", True),
    ("video.transcoding_profile", ""),
    ("video.keep_audio", False),
    ("video.transcode_max_width", 0),
    ("video.transcode_max_height", 0),
    ("video.transcode_quality", 23),
    ("video.transcode_use_software_encoder", True),
    ("video.transcode_timeout_seconds", 7200),
    ("video.cpu_throttle_enabled", True),
    ("video.cpu_throttle_percent", 100),
    # sync.immich
    ("sync.immich.enabled", False),
    ("sync.immich.server_url", "https://immich.example.com"),
    ("sync.immich.api_key", ""),
    ("sync.immich.albums", []),
    ("sync.immich.strict_sync", False),
    ("sync.immich.sync_dir", "media/sync/immich/"),
    ("sync.immich.poll_interval_seconds", 3600),
    # sync.local
    ("sync.local.enabled", True),
    ("sync.local.poll_interval_seconds", 30),
    # web
    ("web.host", "0.0.0.0"),
    ("web.port", 8080),
    ("web.debug", False),
    # mqtt
    ("mqtt.enabled", False),
    ("mqtt.broker", "localhost"),
    ("mqtt.port", 1883),
    ("mqtt.username", ""),
    ("mqtt.password", ""),
    # ddc
    ("ddc.enabled", True),
    ("ddc.display", 1),
    ("ddc.poll_seconds", 0),
    ("ddc.timeout_seconds", 15.0),
    # input
    ("input.cec_enabled", False),
    ("input.ir_enabled", False),
    ("input.ir_device", "/dev/lirc0"),
    ("input.keyboard_enabled", True),
    ("input.keyboard_map", {}),
    # messages
    ("messages.enabled", True),
    ("messages.default_duration", 5.0),
    ("messages.max_visible", 5),
    ("messages.persistent", []),
    # network
    ("network.wifi_country", ""),
    ("network.wifi_radio_first_run_done", False),
    ("network.ap_fallback_enabled", True),
    ("network.ap_timeout_seconds", 60),
    ("network.ap_grace_period_seconds", 300),
    ("network.ap_max_duration_seconds", 600),
    ("network.connection_check_url", "http://connectivity-check.ubuntu.com"),
    # system
    ("system.cache_dir", "cache/"),
    ("system.upload_dir", ""),
    ("system.log_level", "NONE"),
    ("system.quiet_boot", False),
    ("system.first_run", True),
    ("system.timezone", ""),
    ("system.ntp_enabled", True),
    ("system.ntp_servers", [""]),
    ("system.db_path", "cache/metixel.db"),
    # update
    ("update.channel", "stable"),
    ("update.auto_check", True),
    ("update.auto_update", True),
    ("update.auto_update_day", 0),
    ("update.auto_update_time", "04:30"),
    ("update.check_interval_hours", 6),
    ("update.github_repo", "dennisadvani/metixel-photoframe"),
    # NOTE: `last_check` is NOT in config.json — it lives in tmpfs
    # (metixel.shared.runtime_state) so frequent checks don't wear the SD card.
    # `last_update` and `last_rollback` were removed entirely: nothing read them.
    ("update.last_auto_update", None),
    # timeouts
    ("timeouts.ffprobe_probe", 120),
    ("timeouts.ffprobe_validate", 60),
    ("timeouts.folder_watcher_probe", 120),
    ("timeouts.hw_codec_detect", 30),
    ("timeouts.thumbnail_extract", 300),
    ("timeouts.frame_extract_first", 180),
    ("timeouts.frame_extract_last", 120),
    ("timeouts.image_process", 120),
    ("timeouts.transcode", 7200),
    ("timeouts.vlc_start", 30),
]


def _get_nested(d: dict, dotted_key: str) -> object:
    """Resolve 'section.sub.key' → d['section']['sub']['key']."""
    parts = dotted_key.split(".")
    current: object = d
    for part in parts:
        assert isinstance(current, dict), f"Expected dict at {part!r} in {dotted_key}"
        current = current[part]
    return current


@pytest.mark.parametrize("dotted_key,expected", ALL_DEFAULTS)
def test_all_config_defaults(dotted_key: str, expected: object) -> None:
    """Every key in DEFAULT_CONFIG has its documented default value."""
    from metixel.shared.config import DEFAULT_CONFIG

    actual = _get_nested(DEFAULT_CONFIG, dotted_key)
    assert actual == expected, (
        f"DEFAULT_CONFIG key {dotted_key!r}: expected {expected!r}, got {actual!r}"
    )


# ── Config.timeout() tests ─────────────────────────────────────────────


class TestConfigTimeout:
    """Tests for the Config.timeout() helper."""

    def test_known_key_returns_value(self) -> None:
        from metixel.shared.config import Config

        cfg = Config()
        assert cfg.timeout("vlc_start", 999) == 30

    def test_missing_key_returns_fallback(self) -> None:
        from metixel.shared.config import Config

        cfg = Config()
        assert cfg.timeout("nonexistent_key", 42) == 42

    def test_zero_value_returns_fallback(self) -> None:
        from metixel.shared.config import Config

        cfg = Config()
        cfg.update("timeouts", {"vlc_start": 0})
        assert cfg.timeout("vlc_start", 30) == 30

    def test_negative_value_returns_fallback(self) -> None:
        from metixel.shared.config import Config

        cfg = Config()
        cfg.update("timeouts", {"vlc_start": -5})
        assert cfg.timeout("vlc_start", 30) == 30

    def test_string_value_returns_fallback(self) -> None:
        from metixel.shared.config import Config

        cfg = Config()
        cfg.update("timeouts", {"vlc_start": "not_a_number"})  # type: ignore[dict-item]
        assert cfg.timeout("vlc_start", 30) == 30

    def test_float_value_truncated_to_int(self) -> None:
        from metixel.shared.config import Config

        cfg = Config()
        cfg.update("timeouts", {"vlc_start": 30.7})
        # float 30.7 → int(30.7) = 30
        assert cfg.timeout("vlc_start", 999) == 30

    def test_timeouts_section_fills_missing_keys(self) -> None:
        """timeouts property fills in keys missing from config."""
        from metixel.shared.config import Config

        cfg = Config()
        # Remove a key from timeouts
        cfg.update("timeouts", {"vlc_start": 60})
        # The rest should still be filled by defaults
        tos = cfg.timeouts
        assert tos["ffprobe_probe"] == 120
        assert tos["vlc_start"] == 60  # overridden

    def test_timeouts_property_does_not_mutate_defaults(self) -> None:
        """Accessing timeouts should not modify DEFAULT_CONFIG."""
        from metixel.shared.config import DEFAULT_CONFIG, Config

        original_transcode = DEFAULT_CONFIG["timeouts"]["transcode"]
        cfg = Config()
        _ = cfg.timeouts  # Access to trigger fill
        assert DEFAULT_CONFIG["timeouts"]["transcode"] == original_transcode

    def test_timeout_section_missing_entirely(self) -> None:
        """timeout() still returns defaults when timeouts section is absent.

        The ``timeouts`` property auto-creates the section and fills in
        all defaults, so even a missing section behaves correctly.
        """
        from metixel.shared.config import Config

        cfg = Config()
        cfg._data.pop("timeouts", None)
        # The timeouts property will re-create and backfill defaults
        assert cfg.timeout("vlc_start", 999) == 30


# ── resolve_watch_paths tests ──────────────────────────────────────────


class TestResolveWatchPaths:
    """Tests for resolve_watch_paths() utility."""

    def test_object_format_enabled(self) -> None:
        from metixel.shared.config import Config, resolve_watch_paths

        cfg = Config()
        cfg.update(
            "sync",
            {
                "local": {
                    "watch_paths": [
                        {"path": "/test/path", "enabled": True},
                    ],
                },
            },
        )
        paths = resolve_watch_paths(cfg, base_dir="/opt/metixel")
        assert len(paths) == 1
        assert paths[0] == Path("/test/path")

    def test_object_format_disabled_filtered(self) -> None:
        from metixel.shared.config import Config, resolve_watch_paths

        cfg = Config()
        cfg.update(
            "sync",
            {
                "local": {
                    "watch_paths": [
                        {"path": "/test/path", "enabled": False},
                    ],
                },
            },
        )
        paths = resolve_watch_paths(cfg, base_dir="/opt/metixel")
        assert len(paths) == 0

    def test_relative_path_resolved(self) -> None:
        from metixel.shared.config import Config, resolve_watch_paths

        cfg = Config()
        cfg.update(
            "sync",
            {
                "local": {
                    "watch_paths": [
                        {"path": "media/photos/", "enabled": True},
                    ],
                },
            },
        )
        paths = resolve_watch_paths(cfg, base_dir="/opt/metixel")
        assert paths[0] == Path("/opt/metixel/media/photos/")

    def test_legacy_flat_list_format(self) -> None:
        from metixel.shared.config import Config, resolve_watch_paths

        cfg = Config()
        cfg.update(
            "sync",
            {
                "local": {
                    "watch_paths": ["/legacy/path/"],
                },
            },
        )
        paths = resolve_watch_paths(cfg, base_dir="/opt/metixel")
        assert len(paths) == 1
        assert paths[0] == Path("/legacy/path/")

    def test_legacy_relative_path_resolved(self) -> None:
        from metixel.shared.config import Config, resolve_watch_paths

        cfg = Config()
        cfg.update(
            "sync",
            {
                "local": {
                    "watch_paths": ["legacy/relative/"],
                },
            },
        )
        paths = resolve_watch_paths(cfg, base_dir="/home/pi")
        assert paths[0] == Path("/home/pi/legacy/relative/")

    def test_mixed_formats(self) -> None:
        from metixel.shared.config import Config, resolve_watch_paths

        cfg = Config()
        cfg.update(
            "sync",
            {
                "local": {
                    "watch_paths": [
                        {"path": "/enabled/path", "enabled": True},
                        {"path": "/disabled/path", "enabled": False},
                        "/legacy/path/",
                    ],
                },
            },
        )
        paths = resolve_watch_paths(cfg, base_dir="/opt/metixel")
        assert len(paths) == 2
        assert Path("/enabled/path") in paths
        assert Path("/legacy/path/") in paths

    def test_default_watch_paths(self) -> None:
        """Default config has 4 enabled watch paths, resolved to the base dir."""
        from metixel.shared.config import Config, resolve_watch_paths

        cfg = Config()
        base = Path("/opt/metixel")
        paths = resolve_watch_paths(cfg, base_dir=str(base))
        # landscape, immich sync, google photos sync, my_media
        assert len(paths) == 4
        assert base / "media/sync/google_photos" in paths
        # All default paths are relative → resolved under the base dir
        assert all(str(p).startswith(str(base)) for p in paths)


# ── Display schedule time validation ──────────────────────────────────


class TestScheduleTimeValidation:
    """``display.schedule_on_time`` / ``schedule_off_time`` must always be a
    parseable ``HH:MM`` once saved — an empty/malformed value posted by the
    UI used to crash-loop the daemon on the next boot."""

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("07:00", 420),
            ("7:05", 425),
            (" 23:59 ", 23 * 60 + 59),
            ("00:00", 0),
        ],
    )
    def test_parse_valid(self, raw, expected):
        from metixel.shared.config import parse_schedule_time

        assert parse_schedule_time(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        ["", "7", "07", "24:00", "07:60", "7:5", "ab:cd", "07:00:00", None, 700, ["07:00"]],
    )
    def test_parse_invalid_returns_none(self, raw):
        from metixel.shared.config import parse_schedule_time

        assert parse_schedule_time(raw) is None

    def test_normalise_pads_hour(self):
        from metixel.shared.config import normalise_schedule_time

        assert normalise_schedule_time("7:05") == "07:05"
        assert normalise_schedule_time("") is None

    def test_update_rejects_empty_and_keeps_previous(self):
        from metixel.shared.config import Config

        config = Config()
        config.update("display", {"schedule_on_time": "08:30"})
        # The UI posts "" for an empty field — must not be persisted.
        config.update("display", {"schedule_on_time": "", "schedule_off_time": "25:00"})
        assert config.display["schedule_on_time"] == "08:30"
        assert config.display["schedule_off_time"] == "22:00"  # default kept

    def test_update_normalises_shape(self):
        from metixel.shared.config import Config

        config = Config()
        config.update("display", {"schedule_on_time": "7:5", "schedule_off_time": "9:30"})
        # "7:5" is malformed (1-digit minute) → dropped; "9:30" → padded.
        assert config.display["schedule_on_time"] == "07:00"
        assert config.display["schedule_off_time"] == "09:30"

    def test_replace_sanitises_display_schedule(self):
        from metixel.shared.config import Config

        config = Config()
        data = config.to_dict()
        data["display"]["schedule_on_time"] = ""
        data["display"]["schedule_off_time"] = "8:15"
        config.replace(data)
        assert config.display["schedule_on_time"] == "07:00"
        assert config.display["schedule_off_time"] == "08:15"

    def test_update_does_not_mutate_caller_dict(self):
        from metixel.shared.config import Config

        values = {"schedule_on_time": ""}
        Config().update("display", values)
        assert values == {"schedule_on_time": ""}


# ── Web section security validation ─────────────────────────────────────


class TestWebSectionSanitisation:
    """``web.port`` and the ``web.ssl_*_path`` keys feed a root-executed
    nginx config and filesystem writes, so a malformed or hostile
    ``PUT /api/config/web`` must never persist them — an invalid value is
    replaced by the previous (or default) one with a warning."""

    @pytest.mark.parametrize(
        "raw",
        [
            "8080; ssl_certificate /etc/shadow;",
            "abc",
            "",
            None,
            70000,
            0,
            -1,
            ["8080"],
            {"p": 8080},
        ],
    )
    def test_invalid_port_never_persisted(self, raw):
        from metixel.shared.config import Config

        config = Config()
        config.update("web", {"port": raw})
        # Invalid with nothing to fall back to → built-in default.
        assert config.web["port"] == 8080
        # Invalid with a valid previous value → that value is kept.
        config.update("web", {"port": 9443})
        config.update("web", {"port": raw})
        assert config.web["port"] == 9443

    def test_valid_port_passes_through(self):
        from metixel.shared.config import Config

        config = Config()
        config.update("web", {"port": 8443})
        assert config.web["port"] == 8443
        # Numeric strings are normalised to int.
        config.update("web", {"port": "9443"})
        assert config.web["port"] == 9443

    @pytest.mark.parametrize(
        "raw",
        [
            "/etc/passwd",
            "../outside.pem",
            "certs/../../evil.pem",
            "a/..",
            "",
            "   ",
            None,
            42,
            ["certs/x.pem"],
            {"p": "certs/x.pem"},
        ],
    )
    def test_unsafe_cert_paths_never_persisted(self, raw):
        from metixel.shared.config import Config

        config = Config()
        config.update("web", {"ssl_cert_path": "certs/mine.crt", "ssl_key_path": "certs/mine.key"})
        config.update("web", {"ssl_cert_path": raw})
        assert config.web["ssl_cert_path"] == "certs/mine.crt"
        config.update("web", {"ssl_key_path": raw})
        assert config.web["ssl_key_path"] == "certs/mine.key"

    def test_valid_relative_paths_pass_through(self):
        from metixel.shared.config import Config

        config = Config()
        config.update(
            "web", {"ssl_cert_path": "certs/sub/my cert.crt", "ssl_key_path": "certs/k.pem"}
        )
        assert config.web["ssl_cert_path"] == "certs/sub/my cert.crt"
        assert config.web["ssl_key_path"] == "certs/k.pem"

    def test_replace_sanitises_web_section(self):
        from metixel.shared.config import Config

        config = Config()
        data = config.to_dict()
        data["web"]["port"] = "8080; evil"
        data["web"]["ssl_cert_path"] = "/etc/ssl/evil.pem"
        config.replace(data)
        assert config.web["port"] == 8080
        assert config.web["ssl_cert_path"] == "certs/server.crt"

    def test_unrelated_web_keys_untouched(self):
        from metixel.shared.config import Config

        config = Config()
        config.update(
            "web",
            {"https_enabled": True, "redirect_http_to_https": True, "ssl_cert_cn": "frame.local"},
        )
        assert config.web["https_enabled"] is True
        assert config.web["redirect_http_to_https"] is True
        assert config.web["ssl_cert_cn"] == "frame.local"


class TestRetiredKeys:
    """Settings dropped from the schema are removed from config files on load."""

    def test_picker_credentials_are_stripped_and_saved(self, tmp_path: Path) -> None:
        import json

        from metixel.shared.config import Config

        path = tmp_path / "config.json"
        path.write_text(
            json.dumps(
                {
                    "sync": {
                        "google_photos": {
                            "enabled": True,
                            "mode": "picker",
                            "client_id": "id.apps.googleusercontent.com",
                            "client_secret": "s3cret",
                            "refresh_token": "1//token",
                            "shared_album_url": "https://photos.app.goo.gl/abc",
                        }
                    }
                }
            )
        )

        config = Config.load(path)

        gp = config.sync["google_photos"]
        for key in ("mode", "client_id", "client_secret", "refresh_token"):
            assert key not in gp
        assert gp["enabled"] is True
        # The legacy single link is migrated into the albums list, not kept.
        assert gp["shared_album_url"] == ""
        assert gp["albums"] == [
            {"url": "https://photos.app.goo.gl/abc", "album_key": "", "title": ""}
        ]
        # The secrets are gone from disk too, not just from memory.
        on_disk = path.read_text()
        assert "s3cret" not in on_disk
        assert "1//token" not in on_disk

    def test_legacy_album_url_migrates_once(self, tmp_path: Path) -> None:
        """The single shared_album_url becomes one row of the albums list, and
        a second load leaves it alone."""
        import json

        from metixel.shared.config import Config

        path = tmp_path / "config.json"
        path.write_text(
            json.dumps(
                {"sync": {"google_photos": {"shared_album_url": "https://photos.app.goo.gl/x"}}}
            )
        )

        first = Config.load(path)
        gp = first.sync["google_photos"]
        assert gp["shared_album_url"] == ""
        assert [row["url"] for row in gp["albums"]] == ["https://photos.app.goo.gl/x"]

        # Reloading the saved file must not migrate anything twice.
        second = Config.load(path)
        gp2 = second.sync["google_photos"]
        assert len(gp2["albums"]) == 1
        assert gp2["shared_album_url"] == ""

    def test_existing_albums_list_is_not_overwritten_by_migration(self, tmp_path: Path) -> None:
        """A config that already has rows keeps them even if a stale legacy
        key lingers."""
        import json

        from metixel.shared.config import Config

        path = tmp_path / "config.json"
        path.write_text(
            json.dumps(
                {
                    "sync": {
                        "google_photos": {
                            "albums": [{"url": "https://photos.app.goo.gl/a"}],
                            "shared_album_url": "https://photos.app.goo.gl/legacy",
                        }
                    }
                }
            )
        )

        config = Config.load(path)
        gp = config.sync["google_photos"]
        assert [row["url"] for row in gp["albums"]] == ["https://photos.app.goo.gl/a"]

    def test_retired_row_enabled_key_is_stripped_once(self, tmp_path: Path) -> None:
        """Rows saved by the removed per-album toggle carry an ``enabled``
        key that nothing reads any more; loading drops it and re-saves, so
        config.json stops carrying a dead key — and a second load changes
        nothing."""
        import json

        from metixel.shared.config import Config

        path = tmp_path / "config.json"
        path.write_text(
            json.dumps(
                {
                    "sync": {
                        "google_photos": {
                            "albums": [
                                {
                                    "url": "https://photos.app.goo.gl/a",
                                    "album_key": "KEY1",
                                    "title": "Holiday",
                                    "enabled": True,
                                }
                            ]
                        }
                    }
                }
            )
        )

        config = Config.load(path)
        row = config.sync["google_photos"]["albums"][0]
        assert "enabled" not in row
        assert row["url"] == "https://photos.app.goo.gl/a"

        # The re-save must have cleaned the file, not just memory.
        on_disk = json.loads(path.read_text())
        assert "enabled" not in on_disk["sync"]["google_photos"]["albums"][0]

        # A second load finds nothing to do.
        mtime = path.stat().st_mtime_ns
        Config.load(path)
        assert path.stat().st_mtime_ns == mtime

    def test_clean_config_is_not_rewritten(self, tmp_path: Path) -> None:
        from metixel.shared.config import Config

        path = tmp_path / "config.json"
        Config().save(path)
        before = path.stat().st_mtime_ns

        Config.load(path)

        assert path.stat().st_mtime_ns == before
