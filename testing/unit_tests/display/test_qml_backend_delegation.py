# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Delegation tests for ``QmlBackend`` methods that need no live Qt event loop.

``QmlBackend.__init__`` imports no Qt, so an instance can be built and its
hardware-delegation, background and diagnostics helpers exercised directly
with fake adapters injected into the private attributes ``create()`` would
normally fill.  Anything requiring a window (``create``, ``present``,
``schedule``) is deliberately not covered here.
"""

from __future__ import annotations

from typing import Any

import pytest

from metixel.display.qt_qml_backend import QmlBackend


class _RecordingWlr:
    def __init__(self, *, ok: bool = True, name: str = "HDMI-A-2", modes: list[dict] | None = None):
        self.ok = ok
        self._name = name
        self._modes = modes if modes is not None else [{"width": 1920, "height": 1200}]
        self.set_mode_calls: list[dict[str, int]] = []

    def set_mode(self, **kwargs: int) -> bool:
        self.set_mode_calls.append(kwargs)
        return self.ok

    def resolve(self) -> str:
        return self._name

    def list_modes(self) -> list[dict[str, Any]]:
        return list(self._modes)


class _RaisingWlr:
    def set_mode(self, **_kwargs: int) -> bool:
        raise RuntimeError("no wayland socket")

    def resolve(self) -> str:
        raise RuntimeError("no wayland socket")

    def list_modes(self) -> list[dict[str, Any]]:
        raise RuntimeError("no wayland socket")


class _RecordingDisplayPower:
    def __init__(self) -> None:
        self.calls: list[bool] = []

    def set(self, on: bool) -> None:
        self.calls.append(on)


class _RaisingDisplayPower:
    def set(self, on: bool) -> None:
        raise RuntimeError("panel unreachable")


class _FakeRoot:
    def __init__(self) -> None:
        self.properties: dict[str, Any] = {}

    def setProperty(self, name: str, value: Any) -> None:  # noqa: N802 - Qt naming
        self.properties[name] = value


class TestDetectOutputSize:
    """Auto size (config width/height 0) must follow the panel, not 1920x1200.

    The Pi 5's 1920x1200 panel made the hard-coded fallback look correct;
    on a 1080p panel the scene was laid out for a taller canvas than the
    compositor had, squashing every image vertically.
    """

    def test_prefers_the_current_mode(self, backend: QmlBackend) -> None:
        backend._wlr_output = _RecordingWlr(
            modes=[
                {"width": 1920, "height": 1200, "preferred": True, "current": False},
                {"width": 1920, "height": 1080, "preferred": False, "current": True},
            ]
        )
        assert backend._detect_output_size() == (1920, 1080)

    def test_falls_back_to_preferred_then_first(self, backend: QmlBackend) -> None:
        backend._wlr_output = _RecordingWlr(
            modes=[
                {"width": 1280, "height": 720},
                {"width": 1920, "height": 1200, "preferred": True},
            ]
        )
        assert backend._detect_output_size() == (1920, 1200)

    def test_first_mode_when_nothing_marked(self, backend: QmlBackend) -> None:
        backend._wlr_output = _RecordingWlr(modes=[{"width": 1024, "height": 768}])
        assert backend._detect_output_size() == (1024, 768)

    def test_unusable_modes_are_skipped(self, backend: QmlBackend) -> None:
        backend._wlr_output = _RecordingWlr(
            modes=[
                {"width": 0, "height": 0, "current": True},
                {"width": "1920", "height": 1080},
                "not-a-dict",  # type: ignore[list-item]
                {"width": 1920, "height": 1080},
            ]
        )
        assert backend._detect_output_size() == (1920, 1080)

    def test_no_modes_is_none(self, backend: QmlBackend) -> None:
        backend._wlr_output = _RecordingWlr(modes=[])
        assert backend._detect_output_size() is None

    def test_raising_adapter_is_none_not_an_exception(self, backend: QmlBackend) -> None:
        backend._wlr_output = _RaisingWlr()
        assert backend._detect_output_size() is None


@pytest.fixture
def backend() -> QmlBackend:
    return QmlBackend()


class TestApplyRotation:
    @pytest.mark.parametrize(
        "rotation,expected",
        [
            (0, 0),
            (90, 90),
            (180, 180),
            (270, 270),
            # Normalised before forwarding: wlr-randr wants 0/90/180/270 only.
            (360, 0),
            (450, 90),
            (-90, 270),
        ],
    )
    def test_quarter_turn_multiples_are_passed_through(
        self, backend: QmlBackend, rotation: int, expected: int
    ) -> None:
        wlr = _RecordingWlr()
        backend._wlr_output = wlr

        backend._apply_rotation(rotation)  # must not raise

        assert wlr.set_mode_calls == [{"rotation": expected}]

    @pytest.mark.parametrize("rotation", [45, 30, 1, 89, -45, 135])
    def test_non_quarter_turn_multiples_are_ignored(
        self, backend: QmlBackend, rotation: int
    ) -> None:
        wlr = _RecordingWlr()
        backend._wlr_output = wlr

        backend._apply_rotation(rotation)  # must not raise

        assert wlr.set_mode_calls == []

    def test_failed_application_does_not_raise(self, backend: QmlBackend) -> None:
        backend._wlr_output = _RecordingWlr(ok=False)
        backend._apply_rotation(90)  # must not raise

    def test_raising_adapter_does_not_raise(self, backend: QmlBackend) -> None:
        backend._wlr_output = _RaisingWlr()
        backend._apply_rotation(90)  # must not raise


class TestDisplayPower:
    def test_delegates_to_display_power(self, backend: QmlBackend) -> None:
        power = _RecordingDisplayPower()
        backend._display_power = power

        backend.display_power(True)
        backend.display_power(False)

        assert power.calls == [True, False]

    def test_raising_display_power_never_raises(self, backend: QmlBackend) -> None:
        backend._display_power = _RaisingDisplayPower()
        backend.display_power(True)  # must not raise
        backend.display_power(False)  # must not raise

    def test_builds_display_power_from_wlr_when_unset(
        self, backend: QmlBackend, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wlr = _RecordingWlr()
        backend._wlr_output = wlr
        backend._display_power = None
        constructed: list[Any] = []

        class _FakeDisplayPower:
            def __init__(self, wlr: Any) -> None:
                constructed.append(wlr)
                self.power = _RecordingDisplayPower()

            def set(self, on: bool) -> None:
                self.power.set(on)

        monkeypatch.setattr("metixel.display.hardware.DisplayPower", _FakeDisplayPower)

        backend.display_power(True)

        assert constructed == [wlr]
        assert isinstance(backend._display_power, _FakeDisplayPower)


class TestDiagnostics:
    def test_connected_output_returns_name(self, backend: QmlBackend) -> None:
        backend._wlr_output = _RecordingWlr(name="HDMI-A-2")
        assert backend.connected_output() == "HDMI-A-2"

    def test_connected_output_empty_name_becomes_none(self, backend: QmlBackend) -> None:
        backend._wlr_output = _RecordingWlr(name="")
        assert backend.connected_output() is None

    def test_connected_output_swallows_exceptions(self, backend: QmlBackend) -> None:
        backend._wlr_output = _RaisingWlr()
        assert backend.connected_output() is None

    def test_list_modes_returns_copies(self, backend: QmlBackend) -> None:
        backend._wlr_output = _RecordingWlr(modes=[{"width": 1920, "height": 1200}])
        modes = backend.list_modes()
        assert modes == [{"width": 1920, "height": 1200}]

    def test_list_modes_swallows_exceptions(self, backend: QmlBackend) -> None:
        backend._wlr_output = _RaisingWlr()
        assert backend.list_modes() == []


class TestBackground:
    def test_background_colour_default_is_black(self, backend: QmlBackend) -> None:
        assert backend._background_colour() == "#000000"

    @pytest.mark.parametrize(
        ("color", "expected"),
        [
            ((1.0, 0.0, 0.0, 1.0), "#ff0000"),
            ((0.0, 1.0, 0.0, 1.0), "#00ff00"),
            ((0.5, 0.5, 0.5, 1.0), "#7f7f7f"),
        ],
    )
    def test_background_colour_converts_rgba(
        self, backend: QmlBackend, color: tuple[float, ...], expected: str
    ) -> None:
        backend._background = color  # type: ignore[assignment]
        assert backend._background_colour() == expected

    def test_set_background_stores_without_root(self, backend: QmlBackend) -> None:
        backend.set_background((1.0, 0.0, 0.0, 1.0))
        assert backend._background == (1.0, 0.0, 0.0, 1.0)

    def test_set_background_propagates_to_root(self, backend: QmlBackend) -> None:
        root = _FakeRoot()
        backend._root = root  # type: ignore[assignment]
        backend.set_background((0.0, 0.0, 1.0, 1.0))
        assert root.properties["backColour"] == "#0000ff"

    def test_clear_is_no_op_without_root(self, backend: QmlBackend) -> None:
        backend.clear()  # must not raise

    def test_swap_buffers_is_a_no_op(self, backend: QmlBackend) -> None:
        backend.swap_buffers()

    def test_loop_running_reflects_flag(self, backend: QmlBackend) -> None:
        assert backend.loop_running() is False
        backend._running = True
        assert backend.loop_running() is True

    def test_quit_without_app_clears_running(self, backend: QmlBackend) -> None:
        backend._running = True
        backend._app = None
        backend.quit()
        assert backend.is_running is False
