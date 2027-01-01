# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Display backend abstraction layer.

Provides a hardware-agnostic interface for frame rendering.  The factory
function :func:`detect_backend` auto-selects the correct implementation based on
the runtime environment.

On a Raspberry Pi the backend is PySide6 Qt Quick + Qt Multimedia (under cage); on a desktop the
TkBackend (tkinter) is used for development, so the whole slideshow can be
exercised without hardware.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from metixel.display.backend import DisplayBackend

from metixel.shared.platform import is_raspberry_pi, read_device_tree_model

logger = logging.getLogger(__name__)


def detect_backend() -> DisplayBackend:
    """Auto-detect the correct display backend for the current hardware.

    Detection order:
    1. ``METIXEL_DISPLAY_BACKEND`` environment variable override (dev / debug)
    2. On a Raspberry Pi: ``QmlBackend`` (cage + Qt Quick + Qt Multimedia)
    3. On Linux with a Wayland session but no Qt: ``WaylandBackend`` (Phase 2 stub)
    4. Otherwise: ``TkBackend`` (tkinter) for desktop development

    Preferring the Qt backend whenever it is *importable* rather than
    additionally probing for a compositor is deliberate: on the Pi, cage always
    provides Wayland, and a missing compositor should surface as a Qt startup
    failure that the OTA health gate can catch — not as a silent fall back to a
    dev renderer that shows a window nobody is looking at.
    """
    logger.info(
        "Detecting display backend: platform=%s, python=%s", sys.platform, sys.version.split()[0]
    )

    forced = os.environ.get("METIXEL_DISPLAY_BACKEND", "").strip().lower()
    if forced and forced != "auto":
        return _backend_for_override(forced)

    # -- Raspberry Pi → Qt Quick (GPU-composited) ----------------------------
    #
    # Preferred over the raster PySide6 backend because the scene graph presents on
    # the compositor's vsync clock and lets the GPU do the scaling: measured on a
    # Pi 5 with identical 60 fps content, 99.72% of frames vsync-locked for 35.5% of
    # one core, against 182% for the software path.  It also removes the libplacebo
    # descriptor leak by construction rather than working around it.
    if _is_raspberry_pi():
        if _qt_quick_available():
            logger.info("Detected Raspberry Pi → QmlBackend (cage + Qt Quick + Qt Multimedia)")
            from metixel.display.qt_qml_backend import QmlBackend

            return QmlBackend()
        # No GPU renderer available.  Deliberately LOUD, and it still falls
        # through rather than raising: 2.0.0 has exactly ONE Pi renderer
        # (QmlBackend), so there is nothing sensible left to degrade to.  The
        # raster PySide6Backend was retired with the rest of the QWidget stack
        # and `metixel.display.qt_backend` no longer exists, so the old fallback
        # here would have raised ImportError instead of degrading at all.
        logger.error(
            "Raspberry Pi detected but Qt Quick / Qt Multimedia are missing — no "
            "GPU renderer is available. Install the Qt Quick packages (see "
            "requirements-system.txt); the frontend will now fall back to a "
            "backend that cannot drive this panel."
        )

    # -- Linux with a Wayland session (non-Pi SBCs, Phase 2) -----------------
    if sys.platform == "linux" and (
        os.environ.get("WAYLAND_DISPLAY") or os.environ.get("XDG_SESSION_TYPE") == "wayland"
    ):
        logger.info("Detected Linux + Wayland → WaylandBackend (Phase 2 stub)")
        from metixel.display.wayland_backend import WaylandBackend

        return WaylandBackend()

    # -- Fallback: dev backend -----------------------------------------------
    logger.info("Using TkBackend (tkinter) for desktop development")
    from metixel.display.tk_backend import TkBackend

    return TkBackend()


def _backend_for_override(forced: str) -> DisplayBackend:
    """Return the backend named by ``METIXEL_DISPLAY_BACKEND``.

    This exists for development and diagnosis.  The Pi's systemd units no longer
    set it — an ``auto`` value that selected a renderer is exactly the kind of
    indirection that hides which backend is really running.
    """
    logger.info("Display backend forced via env: %s", forced)

    if forced in ("qml", "quick"):
        from metixel.display.qt_qml_backend import QmlBackend

        return QmlBackend()
    if forced in ("tk", "dev"):
        from metixel.display.tk_backend import TkBackend

        return TkBackend()
    if forced == "wayland":
        from metixel.display.wayland_backend import WaylandBackend

        return WaylandBackend()

    raise ValueError(
        f"Unknown METIXEL_DISPLAY_BACKEND value: {forced!r}. "
        "Valid values: qml, tk, wayland. "
        "(dispmanx, pi3d, qt, raster and pyside6 were all retired in 2.0.0 — "
        "qml is the only GPU renderer.)"
    )


def _qt_quick_available() -> bool:
    """Whether the Qt Quick renderer's dependencies are ALL present.

    All three are required: QtQml runs the scene, QtQuick renders it, and
    QtMultimedia plays video.  Checking only for PySide6 — which the raster backend
    needs — would select this backend on a frame that cannot play a single video,
    turning a missing package into "video silently does not work" instead of a
    loud, diagnosable fallback to a backend that does.
    """
    return all(
        _module_available(module)
        for module in ("PySide6.QtQml", "PySide6.QtQuick", "PySide6.QtMultimedia")
    )


def _is_raspberry_pi() -> bool:
    """Check if running on a Raspberry Pi (model file or legacy libs)."""
    is_pi = is_raspberry_pi()
    model = read_device_tree_model()
    if is_pi and model:
        logger.info("Pi model: %s", model)
    return is_pi


def _module_available(name: str) -> bool:
    """Return whether *name* can be imported, without importing it permanently."""
    import importlib.util

    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False
