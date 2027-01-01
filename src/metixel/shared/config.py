# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Configuration schema, validation, and defaults for Metixel Photoframe."""

from __future__ import annotations

import json
import logging
import re
from copy import deepcopy
from pathlib import Path
from typing import Any, cast

from metixel.shared.io import atomic_write_json
from metixel.shared.paths import data_dir

logger = logging.getLogger(__name__)

#: Name of the provisioning answers file that lives beside ``config.json``.
#:
#: The installer writes this as a PARTIAL config overlay (same schema as
#: ``config.json``) so host configuration such as the WiFi regulatory domain
#: can be established without the application having to run first — and
#: without the installer hand-writing ``config.json``, which would duplicate
#: the schema and bypass validation.
#:
#: Consumed exactly once: the application merges it and renames it to
#: :data:`INIT_APPLIED_SUFFIX`, so presence is the "not yet applied" signal.
#: This makes the whole flow order-independent — a restart before the merge
#: simply retries on the next start rather than silently dropping the answers.
INIT_FILENAME = "init.json"

#: Suffix appended to a consumed init file (kept as an audit trail).
INIT_APPLIED_SUFFIX = ".applied"


def init_config_path() -> Path:
    """Return the provisioning answers path (``<data>/init.json``)."""
    return data_dir() / INIT_FILENAME


# ---------------------------------------------------------------------------
# Default configuration
# ---------------------------------------------------------------------------

DEFAULT_CONFIG: dict[str, Any] = {
    "display": {
        "width": 0,
        "height": 0,
        "fullscreen": True,
        "fps_limit": 30,
        "refresh_rate": 0,  # 0 = auto/native; otherwise Hz (e.g. 60, 50, 30)
        "rotation": 0,  # screen rotation in degrees clockwise: 0, 90, 180, 270
        "hide_cursor": True,
        "schedule_enabled": False,
        "schedule_on_time": "07:00",
        "schedule_off_time": "22:00",
    },
    "slideshow": {
        "image_duration_seconds": 15,
        "video_playback_enabled": True,  # Legacy — prefer video.playback_enabled
        "video_player_backend": "auto",  # Legacy — prefer video.player_backend
        "video_max_duration_seconds": 0,  # Legacy — prefer video.max_duration_seconds
        "transition_duration_ms": 2500,
        "transition_style": "crossfade",  # crossfade, fade_through_black, none
        "fit_mode": "cover",  # contain, cover, fill
        "smart_cover": True,  # use contain for square/opposite-orientation images in cover mode
        # Ambient look: what sits behind a contained photo, and therefore what
        # the transition curtain paints across the outgoing image's letterbox
        # bars.  "solid" is a flat fill of ambient_color; "bars" forces black and
        # leaves the residue showing; "blur" stretches the artwork to fill the
        # screen (aspect ignored) and blurs it, TV-style.
        "ambient_strategy": "blur",  # solid, bars, blur
        "ambient_color": "#101014",  # #rrggbb (an [r, g, b] list is also accepted)
        # Blur mode only, and ignored otherwise.  ``ambient_blur_radius`` is the
        # filter's pixel radius, so a LARGER value is a HEAVIER blur.  (An
        # earlier version used it as a downscale divisor, which inverted the
        # control and produced blocky artefacts.)  ``ambient_darken`` dims the
        # result toward black, which the TV-style effect needs so a bright photo
        # does not glare behind the artwork.  Both are per-slide costs, not
        # per-frame, and both are baked into the cached backdrop — see
        # display/ambient_blur.py, which owns the clamping and the filter choice.
        "ambient_blur_radius": 24,
        "ambient_darken": 0.35,
        # Which kernel builds the blurred backdrop.  "gaussian" is the default:
        # smoother at roughly 2.4x the cost of "box" for the same radius
        # (measured — see display/ambient_blur.py), and is offered for photos
        # whose falloff shows the box kernel's square shoulders.  Either way the
        # work happens in a throttled subprocess, so it never competes with the
        # render loop.  Anything unrecognised falls back to "box".
        "ambient_blur_filter": "gaussian",  # box, gaussian
        "matte_color": [0, 0, 0],  # RGB
        "shuffle": True,
    },
    "image": {
        "optimisation_enabled": True,
        "optimise_max_width": 0,  # 0 = use display width; images wider than this get resized
        "optimise_max_height": 0,  # 0 = use display height; images taller than this get resized
    },
    "video": {
        "playback_enabled": True,
        "player_backend": "auto",  # auto, vlc
        "max_duration_seconds": 0,  # 0 = unlimited
        "first_frame_hold_ms": 1000,  # hold the first frame this long before playing
        "last_frame_hold_ms": 2000,  # hold the last frame this long before fading out
        "transcoding_enabled": True,
        "transcoding_profile": "",  # pi2, pi3, pi4, pi5, custom — empty = auto-detect
        "keep_audio": False,  # True = preserve audio track, False = strip audio
        "transcode_max_width": 0,  # 0 = use profile limit; overridden by profile/custom
        "transcode_max_height": 0,
        "transcode_quality": 23,  # CRF value (lower = better, 18-28 typical)
        "transcode_use_software_encoder": True,  # libx264; False = try hardware first
        "transcode_timeout_seconds": 7200,  # max time per transcode (2 hours)
        "cpu_throttle_enabled": True,
        "cpu_throttle_percent": 100,  # 0-100 or >100 for multi-core (100 = 1 core)
    },
    "sync": {
        "immich": {
            "enabled": False,
            "server_url": "https://immich.example.com",
            "api_key": "",
            "albums": [],  # [{"id": ..., "name": ...}] — multi-album sync
            "strict_sync": False,
            "sync_dir": "media/sync/immich/",
            "poll_interval_seconds": 3600,  # 60 minutes
            # Name of an uploaded CA certificate (System → Security → HTTPS →
            # Trusted CA Certificates) used to verify this server's TLS cert —
            # lets a self-signed Immich instance be trusted.  Empty = system
            # default verification.
            "ssl_ca_cert": "",
            # Opt-in escape hatch: skip TLS certificate verification entirely
            # (verify=False).  Default False — an invalid/self-signed cert
            # fails the connection.  Only for users who cannot install a
            # proper CA cert; uploading one (ssl_ca_cert) is safer.
            "ssl_relaxed": False,
        },
        "google_photos": {
            "enabled": False,
            # One entry per shared album:
            #   {"url": <share link>, "album_key": <Google album id>,
            #    "title": <album name>}
            # ``album_key`` names the album's ``album_<album_key>/`` subfolder
            # and is resolved from the share page when the row is saved.
            "albums": [],
            # Legacy single-album link — migrated into ``albums`` on load.
            "shared_album_url": "",
            # On by default: a frame that shows "the album" should drop photos
            # taken out of it.  Deletes are still skipped after a partial read.
            "strict_sync": True,
            "sync_dir": "media/sync/google_photos/",
            "poll_interval_seconds": 21600,  # 6 hours
            # See ``sync.immich.ssl_ca_cert`` — same semantics, applied to
            # Google Photos share-page reads and media downloads.
            "ssl_ca_cert": "",
            # See ``sync.immich.ssl_relaxed`` — same opt-in skip-verification
            # escape hatch for Google Photos endpoints.
            "ssl_relaxed": False,
        },
        "local": {
            "enabled": True,
            "watch_paths": [
                {"path": "media/sample_media/landscape/", "enabled": True},
                {"path": "media/sample_media/portrait/", "enabled": False},
                {"path": "media/sync/immich/", "enabled": True},
                {"path": "media/sync/google_photos/", "enabled": True},
                {"path": "media/my_media/", "enabled": True},
            ],
            "poll_interval_seconds": 30,
        },
    },
    "web": {
        "host": "0.0.0.0",
        "port": 8080,
        "debug": False,
        # Optional web-dashboard password.  Empty string = auth disabled
        # (default, so first boot and existing installs are unaffected).
        # When set, the dashboard and all /api/* routes (except the exempt
        # set) require a login.  Stored as a salted hash, never plaintext.
        "password": "",
        # Optional on-screen UI PIN (future).  Empty string = disabled.
        # Independent of the web password and the device password.  Stored
        # as a salted hash.  Default 6 digits, accepted range 4-6.
        "screen_pin": "",
        # Random secret used to sign the Flask session cookie.  Generated
        # and persisted on first need so logins survive a backend restart.
        # Empty string = not yet generated.
        "auth_secret": "",
        # Web session idle timeout in minutes.  0 = no timeout (forever) —
        # the user's PC has its own OS/browser protections.  Default 30.
        "session_timeout_minutes": 30,
        # On-screen PIN unlock timeout in minutes.  Capped at 1440 (24h) —
        # anything higher defeats the PIN's purpose.  Default 60.
        "screen_pin_timeout_minutes": 60,
        # ── HTTPS (nginx reverse proxy) ─────────────────────────────────
        # When enabled, nginx-light terminates TLS in front of Flask:
        # port 80 AND 443 both listen (no redirect by default), both
        # proxying to 127.0.0.1:<port> above.  Host state (site config,
        # symlinks, service, the 80→8080 iptables rule) is converged by
        # scripts/nginx_apply.sh — invoked by scripts/reconcile.sh on every
        # install/update and by the backend when these values change.
        "https_enabled": False,
        # Redirect plain HTTP (port 80) to HTTPS (port 443).  Off by
        # default: both ports stay open simultaneously.
        "redirect_http_to_https": False,
        # Server certificate + key, relative to the data dir (absolute
        # paths also accepted).  Auto-generated as a self-signed cert for
        # ``ssl_cert_cn`` when missing and HTTPS is enabled.
        "ssl_cert_path": "certs/server.crt",
        "ssl_key_path": "certs/server.key",
        # Common Name for the auto-generated self-signed certificate.  SANs
        # additionally cover localhost, 127.0.0.1, the hostname and the
        # current LAN address.
        "ssl_cert_cn": "metixel.local",
    },
    "mqtt": {
        "enabled": False,
        "broker": "localhost",
        "port": 1883,
        # Unique per frame; "" = hardware-unique id (Pi serial → MAC →
        # machine-id → hostname).  Scopes both the MQTT topics and the HA
        # device identity so multiple frames on one broker never collide.
        "device_id": "",
        "username": "",
        "password": "",
        "discovery_enabled": True,  # Home Assistant MQTT Discovery
        "discovery_prefix": "homeassistant",  # HA discovery base topic
    },
    "ddc": {
        # DDC/CI monitor control: needs ddcutil (apt), I²C access, and a
        # DDC-capable display.  Enabled by default; the UI degrades gracefully
        # if ddcutil or a capable monitor is absent.
        "enabled": True,
        "display": 1,  # ddcutil display number (1 = first detected)
        "poll_seconds": 0,  # 0 = refresh only on load / after set / manual
        # Per-command ddcutil timeout.  Marginal DDC buses (e.g. a Pi 3 with an
        # older HDMI monitor) can take 5-9 s for a single capabilities probe,
        # so the default has generous headroom to avoid false "no DDC-capable
        # monitor" results.
        "timeout_seconds": 15.0,
    },
    "input": {
        # HDMI-CEC is opt-in: it needs the Debian python3-libcec bindings
        # (apt) and a CEC-capable TV.  Leave off unless you use a TV remote.
        "cec_enabled": False,
        "ir_enabled": False,
        "ir_device": "/dev/lirc0",
        "keyboard_enabled": True,
        "keyboard_map": {},  # {code: cmd} — populated by learn mode
    },
    "messages": {
        "enabled": True,
        "default_duration": 5.0,
        "max_visible": 5,
        "persistent": [],
    },
    "network": {
        "wifi_country": "",
        # One-shot latch for the first-boot WiFi radio enablement.
        #
        # Written exactly ONCE per device, by the backend's first run (see
        # `BackendDaemon._ensure_first_run_wifi_radio`).  It records that the
        # first-run radio decision has been made — NOT that the radio is on, so
        # a user who later disables WiFi is never overridden.
        #
        # This lives in config.json rather than tmpfs (runtime_state) on
        # purpose: it is the ONLY thing preventing the app from re-enabling a
        # radio the user deliberately turned off, so it must survive reboots
        # and OTA updates.  A tmpfs marker would let every boot undo the user's
        # choice.  It is written once ever, so the SD-card cost is nil.
        #
        # Note this is deliberately NOT the same flag as `system.first_run`
        # (the welcome banner): that one is only ever cleared by clicking the
        # dashboard banner's dismiss button, which is unreachable on a
        # network-less first boot — exactly when this needs to fire.
        "wifi_radio_first_run_done": False,
        "ap_fallback_enabled": True,
        "ap_timeout_seconds": 60,
        "ap_grace_period_seconds": 300,
        "ap_max_duration_seconds": 600,
        "connection_check_url": "http://connectivity-check.ubuntu.com",
    },
    "system": {
        "cache_dir": "cache/",
        # Web-UI upload destination.  Relative paths resolve under the
        # persistent data dir (e.g. "media/my_media/" → <data>/media/my_media).
        # Empty = the legacy default (media/my_media).  The chosen folder
        # should be an enabled watch path so uploads reach the slideshow.
        "upload_dir": "",
        # Where the dashboard's Take Screenshot button writes its PNGs.
        # Resolved like cache_dir/upload_dir, so the default lands at
        # <data>/media/screenshots — inside the media tree on purpose, so the
        # existing [metixel-media] Samba share exposes it with no second share.
        # It is not a watch path, so screenshots never enter the slideshow.
        "screenshot_dir": "media/screenshots/",
        "log_level": "NONE",
        "quiet_boot": False,
        "first_run": True,
        "timezone": "",
        "ntp_enabled": True,
        "ntp_servers": [""],
        "db_path": "cache/metixel.db",
    },
    "update": {
        "channel": "stable",
        "auto_check": True,
        "auto_update": True,
        "auto_update_day": 0,
        "auto_update_time": "04:30",
        "check_interval_hours": 6,
        "github_repo": "dennisadvani/metixel-photoframe",
        # NOTE: `last_check` is deliberately absent — it lives in tmpfs
        # (metixel.shared.runtime_state) because rewriting config.json every few
        # minutes wore the SD card.  `last_auto_update` MUST stay here: it gates
        # the weekly schedule, so losing it on reboot would re-fire the window.
        "last_auto_update": None,
    },
    "timeouts": {
        # ── ffprobe / metadata ──────────────────────────────────────
        "ffprobe_probe": 120,  # ffprobe metadata probe (video.py _probe)
        "ffprobe_validate": 60,  # ffprobe cached-video validation
        "folder_watcher_probe": 120,  # folder watcher ffprobe metadata scan
        "hw_codec_detect": 30,  # ffmpeg HW codec detection
        # ── Extraction / processing ──────────────────────────────────
        "thumbnail_extract": 300,  # thumbnail frame extraction (ffmpeg)
        "frame_extract_first": 180,  # first-frame JPEG extraction
        "frame_extract_last": 120,  # last-frame JPEG extraction (decodes final 1s)
        "image_process": 120,  # image optimisation subprocess
        "transcode": 7200,  # video transcode (2 hours)
        # ── Playback ─────────────────────────────────────────────────
        "vlc_start": 30,  # VLC playback confirmation
    },
}


# ---------------------------------------------------------------------------
# Config class
# ---------------------------------------------------------------------------


class Config:
    """Thread-safe configuration container with atomic disk I/O."""

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self._data: dict[str, Any] = deepcopy(data) if data else deepcopy(DEFAULT_CONFIG)
        #: Set when a pending provisioning-answers overlay was applied by
        #: :meth:`load`.  Exposed via :attr:`init_overlay` so callers (e.g. the
        #: host reconciler) can read the installer's intent even before the
        #: merged values are otherwise observable.
        self._init_overlay: dict[str, Any] = {}

    @property
    def init_overlay(self) -> dict[str, Any]:
        """Return the provisioning answers applied at load time (may be empty).

        Empty when no ``init.json`` was pending.  Callers must treat this as a
        fallback source and prefer the live config values, which are
        authoritative once the user has chosen their own settings.
        """
        return deepcopy(self._init_overlay)

    def _section(self, key: str) -> dict[str, Any]:
        """Return a top-level config section as a typed dict."""
        return cast(dict[str, Any], self._data[key])

    # -- Accessors -----------------------------------------------------------

    @property
    def display(self) -> dict[str, Any]:
        return self._section("display")

    @property
    def slideshow(self) -> dict[str, Any]:
        return self._section("slideshow")

    @property
    def image(self) -> dict[str, Any]:
        """Image optimisation settings with backward-compatible defaults.

        If the ``image`` section is missing from the config (e.g. an older
        config file), returns sensible defaults.
        """
        img = self._data.get("image", {})
        if not img:
            img = {
                "optimisation_enabled": True,
                "optimise_max_width": 0,
                "optimise_max_height": 0,
            }
            self._data["image"] = img
        return cast(dict[str, Any], img)

    @property
    def video(self) -> dict[str, Any]:
        """Video settings with backward-compatible defaults.

        If the ``video`` section is missing from the config (e.g. an older
        config file), falls back to legacy keys in the ``slideshow`` section
        for ``playback_enabled`` and ``max_duration_seconds``, then returns
        the full merged dict.
        """
        v = self._data.get("video", {})
        s = self._data.get("slideshow", {})

        if not v:
            v = {
                "playback_enabled": s.get("video_playback_enabled", True),
                "player_backend": s.get("video_player_backend", "auto"),
                "max_duration_seconds": s.get("video_max_duration_seconds", 0),
                "first_frame_hold_ms": 1000,
                "last_frame_hold_ms": 2000,
                "transcoding_enabled": True,
                "transcoding_profile": "",
                "keep_audio": False,
                "transcode_max_width": 0,
                "transcode_max_height": 0,
                "transcode_quality": 23,
                "transcode_use_software_encoder": True,
                "transcode_timeout_seconds": 7200,
                "cpu_throttle_enabled": True,
                "cpu_throttle_percent": 100,
            }
            self._data["video"] = v

        return cast(dict[str, Any], v)

    @property
    def timeouts(self) -> dict[str, Any]:
        """Centralised timeout settings with defaults for every value.

        Returns the ``timeouts`` dict, filling in any missing keys from
        the global defaults so callers never get KeyError.
        """
        t = self._data.setdefault("timeouts", {})
        defaults = DEFAULT_CONFIG.get("timeouts", {})
        for key, val in defaults.items():
            t.setdefault(key, val)
        return cast(dict[str, Any], t)

    def timeout(self, key: str, fallback: int) -> int:
        """Read a single timeout value, falling back to *fallback* if
        the key is missing or the value is non-positive.
        """
        val = self.timeouts.get(key, fallback)
        try:
            ival = int(val)
            return ival if ival > 0 else fallback
        except (TypeError, ValueError):
            return fallback

    def get_resolved_transcoding_profile(self) -> dict[str, Any]:
        """Return the effective transcoding profile with all values resolved.

        If ``transcoding_profile`` is set to ``custom``, returns the
        raw config values.  If set to a Pi model (or empty = auto-detect),
        merges the profile defaults with any overrides the user has set.
        """
        from metixel.backend.processing.video import _detect_pi_model

        v = self._data.get("video", {})
        profile_key = v.get("transcoding_profile", "") or None

        # Auto-detect on first run
        if profile_key is None or profile_key == "":
            profile_key = _detect_pi_model() or "pi3"
            # Persist the detected profile so the user can see it
            v["transcoding_profile"] = profile_key
            self._data["video"] = v

        if profile_key == "custom":
            # Return raw config values directly
            return {
                "profile": "custom",
                "label": "Custom",
                "codec": v.get("transcode_codec", "h264"),
                "encoder": "libx264" if v.get("transcode_codec", "h264") == "h264" else "libx265",
                "max_width": v.get("transcode_max_width", 1920),
                "max_height": v.get("transcode_max_height", 1080),
                "max_fps": v.get("transcode_max_fps", 30),
                "max_bitrate": v.get("transcode_max_bitrate", 20),
                "h264_profile": v.get("transcode_h264_profile", "high"),
                "h264_level": str(v.get("transcode_h264_level", "4.2")),
                "color_depth": v.get("transcode_color_depth", 8),
                "hdr_support": v.get("transcode_hdr_support", False),
            }

        # Use predefined profile from VideoProcessor
        from metixel.backend.processing.video import VideoProcessor

        prof = dict(VideoProcessor.PROFILES.get(profile_key, VideoProcessor.PROFILES["pi3"]))
        prof["profile"] = profile_key
        return prof

    @property
    def sync(self) -> dict[str, Any]:
        return self._section("sync")

    @property
    def web(self) -> dict[str, Any]:
        """Web server + auth settings with backward-compatible defaults.

        Fills in any missing keys (e.g. the optional ``password``,
        ``screen_pin``, ``auth_secret`` and timeout keys on an older config
        file) from the global defaults so callers never get KeyError.
        """
        w = self._data.setdefault("web", {})
        defaults = DEFAULT_CONFIG.get("web", {})
        for key, val in defaults.items():
            w.setdefault(key, val)
        return cast(dict[str, Any], w)

    @property
    def mqtt(self) -> dict[str, Any]:
        return self._section("mqtt")

    @property
    def ddc(self) -> dict[str, Any]:
        """DDC/CI settings with backward-compatible defaults."""
        d = self._data.setdefault("ddc", {})
        defaults = DEFAULT_CONFIG.get("ddc", {})
        for key, val in defaults.items():
            d.setdefault(key, val)
        return cast(dict[str, Any], d)

    @property
    def input(self) -> dict[str, Any]:
        return self._section("input")

    @property
    def messages(self) -> dict[str, Any]:
        return self._section("messages")

    @property
    def network(self) -> dict[str, Any]:
        return self._section("network")

    @property
    def system(self) -> dict[str, Any]:
        return self._section("system")

    @property
    def updates(self) -> dict[str, Any]:
        """Update channel and auto-check settings with backward-compatible defaults.

        If the ``update`` section is missing from an older config file,
        synthesizes sensible defaults.
        """
        u = self._data.get("update", {})
        if not u:
            u = {
                "channel": "stable",
                "auto_check": True,
                "auto_update": True,
                "auto_update_day": 0,
                "auto_update_time": "04:30",
                "check_interval_hours": 6,
                "github_repo": "dennisadvani/metixel-photoframe",
                "last_auto_update": None,
            }
            self._data["update"] = u
        return cast(dict[str, Any], u)

    def _randomise_auto_update_schedule(self) -> None:
        """Pick a randomised weekly auto-update schedule on first boot.

        Chooses a random day of the week (0=Monday … 6=Sunday) and a random
        time within the 03:00–06:00 local window.  Called only when a fresh
        config is created so every device updates at a different moment,
        avoiding thundering-herd load on the GitHub API / release mirrors.

        Note: the 03:00–06:00 restriction applies ONLY to the first-boot
        randomisation.  Users may later pick any time/day in the Web UI.
        """
        import random

        day = random.randint(0, 6)
        # Random minute within 03:00–05:59 (the 3a–6a window).
        minute = random.randint(0, 179)
        hour, minute_of_hour = divmod(minute, 60)
        time_str = f"{3 + hour:02d}:{minute_of_hour:02d}"
        u = self._data.setdefault("update", {})
        u["auto_update_day"] = day
        u["auto_update_time"] = time_str
        logger.info("Randomised auto-update schedule: day=%d time=%s", day, time_str)

    def get(self, key: str, default: Any = None) -> Any:
        """Get a top-level config value."""
        return self._data.get(key, default)

    def to_dict(self) -> dict[str, Any]:
        """Return a deep copy of the full config dict."""
        return deepcopy(self._data)

    # -- Mutators ------------------------------------------------------------

    def update(self, section: str, values: dict[str, Any]) -> None:
        """Deep-merge values into a config section.

        ``display.schedule_on_time`` / ``schedule_off_time`` are normalised
        to ``HH:MM``; an invalid value (e.g. ``""`` from an empty form field)
        is dropped with a warning so a bad schedule can never be persisted
        and crash the daemon on the next boot.

        ``web.port`` and the ``web.ssl_*_path`` keys are validated the same
        way: they feed a root-executed nginx config and filesystem writes,
        so an out-of-range port or an escaping/absolute certificate path is
        replaced by the current (or default) value with a warning — the raw
        value never reaches disk.
        """
        if section not in self._data:
            raise KeyError(f"Unknown config section: {section}")
        if section == "display":
            values = _sanitise_display_schedule(dict(values), self._data[section])
        if section == "web":
            values = _sanitise_web_section(dict(values), self._data[section])
        _deep_merge(self._data[section], values)
        logger.debug("Config section '%s' updated: %s", section, values)

    def replace(self, data: dict[str, Any]) -> None:
        """Replace the entire configuration atomically."""
        self._data = deepcopy(data)
        display = self._data.get("display")
        if isinstance(display, dict):
            _sanitise_display_schedule(display, DEFAULT_CONFIG["display"])
        web = self._data.get("web")
        if isinstance(web, dict):
            _sanitise_web_section(web, DEFAULT_CONFIG["web"])
        logger.debug("Config fully replaced")

    # -- Persistence ---------------------------------------------------------

    def save(self, path: Path) -> None:
        """Atomically write configuration to disk.

        Uses :func:`metixel.shared.io.atomic_write_json` (temp file +
        ``os.replace``) so the frontend's inotify watcher only sees
        complete writes. Creates parent directories if needed.
        """
        atomic_write_json(path, self._data, indent=2)
        file_size = Path(path).stat().st_size
        logger.info("Config saved atomically to %s (%d bytes)", path, file_size)

    @classmethod
    def load(cls, path: Path) -> Config:
        """Load configuration from disk, filling missing keys with defaults.

        If the config file does not exist, a default configuration is
        created AND immediately saved to *path* so that other subsystems
        (e.g. logging setup) can read ``system.log_level`` from it on
        the very first start.

        A pending :data:`INIT_FILENAME` overlay (written by the installer) is
        merged over the defaults and then renamed to ``*.applied``.  The rename
        is what makes this safe to run repeatedly: presence means "not yet
        applied", so a crash before the merge retries instead of losing the
        installer's answers.
        """
        if path.exists():
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            # Merge loaded data over defaults so new keys are always present
            merged = deepcopy(DEFAULT_CONFIG)
            _deep_merge(merged, data)
            retired = _drop_retired_keys(merged)
            migrated = _migrate_google_photos_albums(merged)
            logger.info("Config loaded from %s", path)
            config = cls(merged)
        else:
            logger.info(
                "Config not found at %s — creating with defaults",
                path,
            )
            config = cls()
            config._randomise_auto_update_schedule()
            retired = False
            migrated = False

        started_without_config = not path.exists()
        applied = config._apply_init_overlay(path)
        if started_without_config or applied or retired or migrated:
            config.save(path)
        return config

    def _apply_init_overlay(self, config_path: Path) -> bool:
        """Merge and consume the installer's answers file, if one is pending.

        Returns ``True`` when an overlay was applied.  Never raises: a
        malformed answers file is logged and left in place so a human can see
        what went wrong, rather than crash-looping the daemon.
        """
        # Only consider init.json when it sits beside the config we loaded;
        # tests and desktop runs use arbitrary config paths.
        init_path = config_path.parent / INIT_FILENAME
        if not init_path.exists():
            return False
        try:
            with open(init_path, encoding="utf-8") as f:
                overlay = json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Could not read %s: %s", init_path, exc)
            return False
        if not isinstance(overlay, dict):
            logger.warning("Ignoring %s — expected a JSON object", init_path)
            return False

        # Store the overlay so reconcile.sh can use the same values before the
        # merge is reflected anywhere else.
        self._init_overlay = deepcopy(overlay)

        _deep_merge(self._data, overlay)
        logger.info(
            "Applied provisioning answers from %s (%d top-level section(s))",
            init_path,
            len(overlay),
        )

        # Consume ONCE.  Renaming (rather than deleting) keeps an audit trail
        # of what this device was provisioned with, and makes the file's
        # presence the "not yet applied" signal.
        try:
            applied_path = init_path.with_name(init_path.name + INIT_APPLIED_SUFFIX)
            if applied_path.exists():
                applied_path.unlink()
            init_path.rename(applied_path)
        except OSError:
            # The merge already happened in memory; a failed rename only means
            # it is applied again next start, which is harmless (idempotent).
            logger.warning("Could not mark %s as applied", init_path, exc_info=True)
        return True


# ---------------------------------------------------------------------------
# Shared utility: resolve watch_paths to a list of Path objects
# ---------------------------------------------------------------------------


def resolve_watch_paths(
    config: Config,
    base_dir: Path | str | None = None,
) -> list[Path]:
    """Resolve ``sync.local.watch_paths`` to a list of enabled :class:`Path` objects.

    Handles both the new object format (``[{"path": "...", "enabled": true}]``)
    and the legacy flat-list format (``["media/", ...]``).

    Args:
        config: The application :class:`Config`.
        base_dir: Directory that relative paths are resolved against.
                  Defaults to the persistent data directory (``/opt/metixel/data``
                  on Linux, ``Path.cwd()`` otherwise).
    """
    base_dir = data_dir() if base_dir is None else Path(base_dir)

    raw = config.sync.get("local", {}).get("watch_paths", [])
    paths: list[Path] = []
    for entry in raw:
        if isinstance(entry, dict):
            if entry.get("enabled", True):
                p = Path(entry["path"])
                if not p.is_absolute():
                    p = base_dir / p
                paths.append(p)
        elif isinstance(entry, str):
            # Legacy flat-list format — treat as enabled
            p = Path(entry)
            if not p.is_absolute():
                p = base_dir / p
            paths.append(p)
    return paths


# ---------------------------------------------------------------------------
# Display schedule times
# ---------------------------------------------------------------------------

#: ``HH:MM`` (1-2 digit hour, 2 digit minute) — the only accepted shape for
#: ``display.schedule_on_time`` / ``display.schedule_off_time``.
SCHEDULE_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")

#: Display keys holding an ``HH:MM`` schedule time.
SCHEDULE_TIME_KEYS = ("schedule_on_time", "schedule_off_time")


def parse_schedule_time(value: Any) -> int | None:
    """Parse an ``HH:MM`` schedule time into minutes since midnight.

    Returns ``None`` for anything that is not a well-formed, in-range time
    (non-string, empty, ``"7"``, ``"25:00"``, ``"07:60"`` ...).  Never raises.
    """
    if not isinstance(value, str):
        return None
    match = SCHEDULE_TIME_RE.match(value.strip())
    if match is None:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        return None
    return hour * 60 + minute


def normalise_schedule_time(value: Any) -> str | None:
    """Return *value* as a canonical ``HH:MM`` string, or ``None`` if invalid."""
    minutes = parse_schedule_time(value)
    if minutes is None:
        return None
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _sanitise_display_schedule(values: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Normalise schedule times in *values* in place, dropping invalid ones.

    An invalid entry is replaced by the value already in *current* when that
    is valid, otherwise by the built-in default — so the stored config always
    holds a parseable time.  Returns *values* for convenience.
    """
    for key in SCHEDULE_TIME_KEYS:
        if key not in values:
            continue
        normalised = normalise_schedule_time(values[key])
        if normalised is not None:
            values[key] = normalised
            continue
        fallback = normalise_schedule_time(current.get(key)) or str(DEFAULT_CONFIG["display"][key])
        logger.warning(
            "Ignoring invalid display.%s=%r — keeping %s",
            key,
            values[key],
            fallback,
        )
        values[key] = fallback
    return values


def _valid_port(value: Any) -> int | None:
    """Return *value* as a TCP port in 1-65535, or ``None`` if invalid."""
    try:
        port = int(value)
    except (TypeError, ValueError):
        return None
    return port if 1 <= port <= 65535 else None


def _valid_rel_path(value: Any) -> str | None:
    """Return *value* as a safe data-dir-relative path, or ``None``.

    Certificate/key paths feed filesystem writes (and, via
    ``scripts/nginx_apply.sh``, a root-executed nginx config), so anything
    absolute or containing a ``..`` component is rejected — the configured
    paths must stay inside the data directory.  The check is deliberately
    the same substring test the shell script applies, so the API never
    accepts a path the converger would then reject.
    """
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.startswith("/") or ".." in raw:
        return None
    return raw


def _sanitise_web_section(values: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Validate security-sensitive ``web`` keys in *values*, in place.

    ``port`` must be a valid TCP port and ``ssl_cert_path`` / ``ssl_key_path``
    must be data-dir-relative paths.  An invalid entry is replaced by the
    value already in *current* when that is valid, otherwise by the built-in
    default — so a hostile or malformed ``PUT /api/config/web`` can never
    persist a value that escapes the data directory or breaks the generated
    nginx config.  Returns *values* for convenience.
    """
    web_defaults = DEFAULT_CONFIG.get("web", {})

    if "port" in values:
        port = _valid_port(values["port"])
        if port is None:
            fallback = _valid_port(current.get("port")) or int(web_defaults.get("port", 8080))
            logger.warning("Ignoring invalid web.port=%r — keeping %s", values["port"], fallback)
            values["port"] = fallback
        else:
            # Normalise valid values (e.g. "9443" → 9443) so the stored
            # config always holds an int the server can bind.
            values["port"] = port

    for key in ("ssl_cert_path", "ssl_key_path"):
        if key not in values:
            continue
        path = _valid_rel_path(values[key])
        if path is None:
            kept = _valid_rel_path(current.get(key)) or str(web_defaults.get(key, ""))
            logger.warning(
                "Ignoring invalid %s=%r (must be a relative path inside the data "
                "directory) — keeping %s",
                key,
                values[key],
                kept,
            )
            values[key] = kept

    return values


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


#: Keys removed from the config schema, as ``(section, subsection) → keys``.
#: They are dropped on load (and the file re-saved) so stale settings — here
#: the retired Google Photos Picker mode's OAuth client secret and refresh
#: token — do not linger on disk.
_RETIRED_KEYS: dict[tuple[str, str], tuple[str, ...]] = {
    ("sync", "google_photos"): ("mode", "client_id", "client_secret", "refresh_token"),
}


def _drop_retired_keys(data: dict[str, Any]) -> bool:
    """Remove :data:`_RETIRED_KEYS` from *data* in place; True if any were present."""
    removed = False
    for (section, subsection), keys in _RETIRED_KEYS.items():
        target = (data.get(section) or {}).get(subsection)
        if not isinstance(target, dict):
            continue
        for key in keys:
            if key in target:
                del target[key]
                removed = True
    return removed


def _migrate_google_photos_albums(data: dict[str, Any]) -> bool:
    """Move the legacy single ``shared_album_url`` into the ``albums`` list.

    The frame used to mirror one shared album named by a single string; it now
    mirrors a list of them.  Also drops the retired per-row ``enabled`` key —
    the per-album toggle was removed again; the master switch gates the whole
    source.  Returns True when a migration ran, so the caller re-saves the
    file once and neither change is ever applied twice.
    """
    gp = (data.get("sync") or {}).get("google_photos")
    if not isinstance(gp, dict):
        return False
    changed = False
    albums = gp.get("albums")
    if isinstance(albums, list):
        for entry in albums:
            if isinstance(entry, dict) and "enabled" in entry:
                entry.pop("enabled")
                changed = True
    legacy = str(gp.get("shared_album_url") or "").strip()
    if legacy and not (isinstance(albums, list) and albums):
        gp["albums"] = [{"url": legacy, "album_key": "", "title": ""}]
        gp["shared_album_url"] = ""
        changed = True
    return changed


def _deep_merge(base: dict, overlay: dict) -> None:
    """Recursively merge *overlay* into *base* in-place."""
    for key, value in overlay.items():
        if key in base and isinstance(base[key], dict) and isinstance(value, dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value


def load_config(path: Path) -> Config:
    """Convenience wrapper to load a Config from a path."""
    return Config.load(path)
