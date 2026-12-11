"""Tests for DSI/DPI panel support in ``display/hardware.py``.

Built-in panels such as the Raspberry Pi Touch Display 2 are wired to a DSI
connector and expose **no EDID**.  Every no-EDID rule written for phantom HDMI
ports therefore misfired on them:

* ``disable_empty_outputs()`` (and ``cage_launch.sh``) switched the panel off,
  leaving cage with no output — the frontend restarted in a loop.
* ``DisplayPower._active_connector()`` never selected the panel, so sleep
  schedules did nothing.

Sleep on such panels now goes through the backlight (``bl_power``) first,
which leaves cage's only output in place.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from metixel.display.hardware import DisplayPower, WlrOutput


class _FakeWlr:
    """Stand-in for ``WlrOutput`` that records power calls."""

    def __init__(self) -> None:
        self.calls: list[bool] = []

    def set_power(self, on: bool) -> bool:
        self.calls.append(on)
        return True


def _connector(root: Path, name: str, *, enabled: str = "enabled", edid: int = 0) -> Path:
    path = root / name
    path.mkdir(parents=True)
    (path / "status").write_text("connected")
    (path / "dpms").write_text("On")
    (path / "enabled").write_text(enabled)
    (path / "edid").write_bytes(b"\x00" * edid)
    return path


def _backlight(root: Path, name: str = "11-0045") -> Path:
    node = root / name
    node.mkdir(parents=True)
    bl_power = node / "bl_power"
    bl_power.write_text("0")
    return bl_power


class TestPanelConnectorSelection:
    """A DSI/DPI panel is a real screen even without an EDID."""

    @pytest.mark.parametrize("name", ["card1-DSI-1", "card1-DSI-2", "card1-DPI-1"])
    def test_enabled_panel_without_edid_is_chosen(self, tmp_path: Path, name: str) -> None:
        panel = _connector(tmp_path, name, edid=0)

        with patch("metixel.display.hardware.glob.glob", return_value=[str(panel)]):
            assert DisplayPower._active_connector() == str(panel)

    def test_disabled_panel_is_not_chosen(self, tmp_path: Path) -> None:
        panel = _connector(tmp_path, "card1-DSI-1", enabled="disabled")

        with patch("metixel.display.hardware.glob.glob", return_value=[str(panel)]):
            assert DisplayPower._active_connector() is None

    def test_hdmi_without_edid_is_still_rejected(self, tmp_path: Path) -> None:
        """The DSI exemption must not let phantom HDMI ports through."""
        phantom = _connector(tmp_path, "card1-HDMI-A-1", edid=0)

        with patch("metixel.display.hardware.glob.glob", return_value=[str(phantom)]):
            assert DisplayPower._active_connector() is None


class TestBacklight:
    """``bl_power``: 0 = on, 4 = off."""

    def test_off_writes_4_and_on_writes_0(self, tmp_path: Path) -> None:
        bl_power = _backlight(tmp_path)

        with patch.object(DisplayPower, "_BACKLIGHT_ROOT", str(tmp_path)):
            assert DisplayPower._backlight(False) is True
            assert bl_power.read_text() == "4"
            assert DisplayPower._backlight(True) is True
            assert bl_power.read_text() == "0"

    def test_every_backlight_is_driven(self, tmp_path: Path) -> None:
        first = _backlight(tmp_path, "10-0045")
        second = _backlight(tmp_path, "11-0045")

        with patch.object(DisplayPower, "_BACKLIGHT_ROOT", str(tmp_path)):
            assert DisplayPower._backlight(False) is True

        assert first.read_text() == "4"
        assert second.read_text() == "4"

    def test_missing_backlight_class_returns_false(self, tmp_path: Path) -> None:
        """HDMI-only boards have no ``/sys/class/backlight``."""
        with patch.object(DisplayPower, "_BACKLIGHT_ROOT", str(tmp_path / "absent")):
            assert DisplayPower._backlight(False) is False

    def test_directory_without_bl_power_is_ignored(self, tmp_path: Path) -> None:
        (tmp_path / "acpi_video0").mkdir()

        with patch.object(DisplayPower, "_BACKLIGHT_ROOT", str(tmp_path)):
            assert DisplayPower._backlight(False) is False


class TestBacklightTier:
    """``set()`` prefers the backlight and leaves the other tiers alone."""

    def test_backlight_short_circuits_dpms_and_wlr(self, tmp_path: Path) -> None:
        bl_power = _backlight(tmp_path)
        wlr = _FakeWlr()
        power = DisplayPower(wlr)  # type: ignore[arg-type]

        with (
            patch.object(DisplayPower, "_BACKLIGHT_ROOT", str(tmp_path)),
            patch.object(DisplayPower, "_drm_dpms") as drm,
        ):
            power.set(False)

        assert bl_power.read_text() == "4"
        drm.assert_not_called()
        assert wlr.calls == []

    def test_no_backlight_falls_through_to_dpms(self, tmp_path: Path) -> None:
        """HDMI-only behaviour is unchanged."""
        power = DisplayPower(_FakeWlr())  # type: ignore[arg-type]

        with (
            patch.object(DisplayPower, "_BACKLIGHT_ROOT", str(tmp_path / "absent")),
            patch.object(DisplayPower, "_drm_dpms", return_value=True) as drm,
        ):
            power.set(False)

        assert drm.called


class TestDisableEmptyOutputs:
    """Built-in panels are never treated as phantom outputs."""

    @staticmethod
    def _run_factory(outputs: list[dict[str, Any]], disabled: list[str]) -> Any:
        def _run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            if "--json" in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps(outputs).encode(), b"")
            if "--off" in argv:
                disabled.append(argv[argv.index("--output") + 1])
            return subprocess.CompletedProcess(argv, 0, b"", b"")

        return _run

    def test_dsi_panel_is_kept_and_phantom_hdmi_disabled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("METIXEL_WLR_OUTPUT", raising=False)
        outputs = [
            {"name": "DSI-2", "enabled": True, "make": "", "model": ""},
            {"name": "HDMI-A-1", "enabled": True, "make": "", "model": ""},
        ]
        disabled: list[str] = []

        with (
            patch("metixel.display.hardware.os.path.exists", return_value=True),
            patch(
                "metixel.display.hardware.subprocess.run",
                side_effect=self._run_factory(outputs, disabled),
            ),
        ):
            WlrOutput().disable_empty_outputs()

        assert disabled == ["HDMI-A-1"]
