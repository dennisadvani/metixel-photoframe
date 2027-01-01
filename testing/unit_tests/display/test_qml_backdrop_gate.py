"""Crop (cover) plans must never build or show a blurred backdrop.

A crop plan fills the window with artwork, so its ``ambient`` rect is
``None`` — there is no band for a blur to fill.  The plan still carries
``ambient_strategy == "blur"`` from the config, so the gate has to be
the ambient rect, not the strategy: ``backdrop_request`` is the single
place a request is built, and ``_apply_backdrop`` must not re-enable
the ambient layer that ``_apply_plan`` hid.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("PySide6", reason="PySide6 not installed (no Qt on this host)")

from metixel.display.qt_qml_backend import QmlBackend  # noqa: E402
from metixel.framing.layout import LayoutEngine  # noqa: E402
from metixel.framing.resolve import MediaSize  # noqa: E402


def _plan(overflow: str):
    return LayoutEngine(1920, 1200, style="borderless", ambient_strategy="blur").compute(
        MediaSize(2304, 1296), overflow=overflow
    )


class _FakeRoot:
    def __init__(self) -> None:
        self.properties: dict[str, Any] = {}

    def setProperty(self, name: str, value: object) -> None:  # noqa: N802 - Qt API name
        self.properties[name] = value


class TestCropNeverBuildsABackdrop:
    def test_a_crop_plan_has_no_ambient_band(self) -> None:
        plan = _plan("crop")
        assert plan.ambient is None
        assert plan.ambient_strategy == "blur", "the strategy alone must not gate this"

    def test_backdrop_request_is_none_for_crop(self) -> None:
        backend = QmlBackend()

        assert backend.backdrop_request(_plan("crop"), Path("/media/photo.jpg")) is None
        assert backend.backdrop_ready(_plan("crop"), Path("/media/photo.jpg")) is True

    def test_warm_backdrop_starts_nothing_for_crop(self) -> None:
        backend = QmlBackend()

        backend.warm_backdrop(_plan("crop"), Path("/media/photo.jpg"))

        assert backend._backdrop_runner is None, "no blur subprocess may be started for crop"
        assert backend._backdrop_pending is None

    def test_a_fill_plan_still_builds_a_backdrop(self, tmp_path: Path) -> None:
        # BackdropRequest fingerprints the source, so it must be a real file.
        source = tmp_path / "photo.jpg"
        source.write_bytes(b"not-a-jpeg")
        backend = QmlBackend()
        plan = _plan("fill")
        assert plan.ambient is not None

        assert backend.backdrop_request(plan, source) is not None


class TestApplyBackdropHidesACropPlan:
    def test_apply_backdrop_does_not_reenable_the_ambient_layer(self) -> None:
        backend = QmlBackend()
        root = _FakeRoot()

        backend._apply_backdrop(root, _plan("crop"), Path("/media/photo.jpg"))  # type: ignore[arg-type]

        assert root.properties["ambientVisible"] is False
        # Nothing may be pointed at the ambient layer for a crop.
        source = root.properties["ambientSource"]
        assert source is not None and source.isEmpty()

    def test_apply_prev_backdrop_hides_a_crop_outgoing_item(self) -> None:
        backend = QmlBackend()
        root = _FakeRoot()

        backend._apply_prev_backdrop(root, _plan("crop"), Path("/media/photo.jpg"))  # type: ignore[arg-type]

        assert root.properties["prevAmbientVisible"] is False
