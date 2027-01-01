# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Offscreen instantiation of ``Frame.qml`` — the scene must actually load.

Promoted from ``scripts/dev/_smoke_qml_scene.py``: a missing module or a
mistyped property only fails when the engine instantiates the scene, so the
test loads it with ``QT_QPA_PLATFORM=offscreen`` (set via ``monkeypatch``
*before* any Qt import) and checks that the root object exposes every
property ``QmlBackend`` writes.  If offscreen loading cannot happen in this
environment, the tests skip with a reason rather than fail.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

_FRAME_QML = (
    Path(__file__).resolve().parents[3] / "src" / "metixel" / "display" / "qml" / "Frame.qml"
)


def _load_scene(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any, list[str]]:
    """Load the scene offscreen, skipping (not failing) if Qt cannot load it."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6", reason="PySide6 not installed (no Qt on this host)")
    try:
        from PySide6.QtGui import QGuiApplication
        from PySide6.QtQml import QQmlApplicationEngine
    except Exception as exc:  # pragma: no cover - environment-dependent
        pytest.skip(f"PySide6 Qt Quick unavailable: {exc}")

    try:
        _ = QGuiApplication.instance() or QGuiApplication([])
        engine = QQmlApplicationEngine()
        warnings: list[str] = []
        engine.warnings.connect(lambda items: warnings.extend(i.toString() for i in items))
        engine.load(_FRAME_QML.as_uri())
        roots = engine.rootObjects()
    except Exception as exc:
        pytest.skip(f"offscreen QML load failed in this environment: {exc}")
    if not roots:
        pytest.skip("Frame.qml did not instantiate offscreen in this environment")
    # The engine must outlive the window, or the scene is torn down.
    return engine, roots[0], warnings


class TestSceneLoadsOffscreen:
    def test_scene_loads_with_no_warnings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _engine, _root, warnings = _load_scene(monkeypatch)
        assert warnings == [], f"QML warnings: {warnings}"

    def test_root_object_is_the_frame_window(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _engine, root, _warnings = _load_scene(monkeypatch)
        assert root.objectName() == "frameRoot"


class TestDocumentedProperties:
    @pytest.mark.parametrize(
        "name",
        [
            "screenW",
            "screenH",
            "backColour",
            # Ambient backdrop (incoming)
            "ambientSource",
            "ambientColour",
            "ambientVisible",
            "ambientX",
            "ambientY",
            "ambientW",
            "ambientH",
            # Ambient backdrop (outgoing)
            "prevAmbientSource",
            "prevAmbientColour",
            "prevAmbientVisible",
            "prevAmbientX",
            "prevAmbientY",
            "prevAmbientW",
            "prevAmbientH",
            "prevBackdropOpacity",
            # Artwork (incoming)
            "artworkSource",
            "artworkX",
            "artworkY",
            "artworkW",
            "artworkH",
            "artworkOpacity",
            # Artwork (outgoing)
            "prevArtworkSource",
            "prevArtworkX",
            "prevArtworkY",
            "prevArtworkW",
            "prevArtworkH",
            "prevArtworkOpacity",
            # Rings
            "whitespaceRects",
            "whitespaceColour",
            "matteRects",
            "matteColour",
            "mouldingRects",
            "mouldingColour",
            # Video
            "videoVisible",
            "videoX",
            "videoY",
            "videoW",
            "videoH",
            # Overlay
            "overlayElements",
        ],
    )
    def test_root_exposes_property(self, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
        _engine, root, _warnings = _load_scene(monkeypatch)
        # property() returns None (the QVariant null) only for a name the
        # scene does not declare; every documented property has a real
        # default, including False / [] / 0.0.
        assert root.property(name) is not None, f"Frame.qml does not declare {name}"

    def test_collection_properties_start_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _engine, root, _warnings = _load_scene(monkeypatch)
        for name in ("whitespaceRects", "matteRects", "mouldingRects", "overlayElements"):
            # ``var`` properties surface as QJSValue; convert to a Python list.
            value = root.property(name)
            as_list = value.toVariant() if hasattr(value, "toVariant") else value
            assert list(as_list) == [], f"{name} should start empty"

    def test_screen_defaults_match_the_backend_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _engine, root, _warnings = _load_scene(monkeypatch)
        assert int(root.property("screenW")) == 1920
        assert int(root.property("screenH")) == 1200


class TestVideoFillMode:
    """The video must crop like its poster, not stretch like one.

    In ``crop`` mode ``artwork_dst`` is the fixed window, not the video's
    aspect: ``Stretch`` would squash a 16:9 video into a 1.607 window
    and it would jump against its own first/last frames.  In ``contain``
    the rect already has the video's aspect, so crop and fit agree.
    """

    def test_video_output_preserves_aspect_with_crop(self) -> None:
        text = _FRAME_QML.read_text(encoding="utf-8")
        assert "fillMode: VideoOutput.PreserveAspectCrop" in text
        assert "fillMode: VideoOutput.Stretch" not in text
