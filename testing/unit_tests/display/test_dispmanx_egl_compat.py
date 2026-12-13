# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for the pi3d / Mesa EGL ``EGL_RENDERABLE_TYPE`` compatibility shim.

Mesa >= 26.2 dropped ``EGL_OPENGL_ES_BIT`` from its v3d EGLConfigs.  pi3d's
``eglChooseConfig()`` call omits ``EGL_RENDERABLE_TYPE`` (which then defaults to
the now-absent ES1 bit), matches zero configs, and crash-loops the cage service.
The shim appends ``EGL_RENDERABLE_TYPE = EGL_OPENGL_ES2_BIT`` so config selection
works on both the old and the new Mesa.

These tests exercise the pure wrapper factory with a fake ``eglChooseConfig`` so
they run on a desktop with no pi3d / GPU installed.
"""

import ctypes
import sys
import types

import pytest

from metixel.display import dispmanx_backend as db

EGL_RED_SIZE = 0x3024
EGL_SURFACE_TYPE = 0x3033
EGL_WINDOW_BIT = 0x0004


def _pi3d_style_attrs() -> ctypes.Array:
    """Mirror pi3d's ``DisplayOpenGL.create_display`` attribute list (samples=0).

    RGB888 + depth24 + alpha8 + buffer32 + samples0 + stencil8 + window surface,
    terminated by ``EGL_NONE`` — and notably *without* ``EGL_RENDERABLE_TYPE``.
    """
    vals = [
        EGL_RED_SIZE,
        8,
        0x3023,
        8,
        0x3022,
        8,  # R/G/B 888
        0x3025,
        24,  # depth 24
        0x3021,
        8,  # alpha 8
        0x3020,
        32,  # buffer 32
        0x3031,
        0,  # samples 0
        0x3026,
        8,  # stencil 8
        EGL_SURFACE_TYPE,
        EGL_WINDOW_BIT,  # window surface
        db._EGL_NONE,
    ]
    return (ctypes.c_int * len(vals))(*vals)


class _Recorder:
    """Fake ``eglChooseConfig`` that records every attribute list it receives."""

    def __init__(self, result: int = 1) -> None:
        self.calls: list[list[int]] = []
        self.result = result

    def __call__(self, dpy, attrib_list, configs, config_size, num_config):
        try:
            self.calls.append(list(attrib_list))
        except TypeError:
            # Non-sequence attribute list — record it verbatim (passthrough case).
            self.calls.append(attrib_list)
        return self.result


# ---------------------------------------------------------------------------
# _make_egl_renderable_type_fallback
# ---------------------------------------------------------------------------


def test_appends_es2_renderable_type_when_absent():
    """pi3d's list (no RENDERABLE_TYPE) gets EGL_OPENGL_ES2_BIT inserted."""
    rec = _Recorder()
    wrapped = db._make_egl_renderable_type_fallback(rec, ctypes.c_int)

    wrapped(None, _pi3d_style_attrs(), None, 0, None)

    assert len(rec.calls) == 1
    attrs = rec.calls[0]
    # Inserted immediately before the trailing EGL_NONE terminator.
    assert attrs[-3:] == [db._EGL_RENDERABLE_TYPE, db._EGL_OPENGL_ES2_BIT, db._EGL_NONE]
    # All of the original attributes are preserved, in order.
    original = list(_pi3d_style_attrs())
    assert attrs[: len(original) - 1] == original[:-1]


def test_leaves_existing_renderable_type_untouched():
    """A caller that already set EGL_RENDERABLE_TYPE is passed through verbatim."""
    rec = _Recorder()
    wrapped = db._make_egl_renderable_type_fallback(rec, ctypes.c_int)
    attrs = (ctypes.c_int * 5)(EGL_RED_SIZE, 8, db._EGL_RENDERABLE_TYPE, 0x8, db._EGL_NONE)

    wrapped(None, attrs, None, 0, None)

    assert rec.calls == [list(attrs)]


def test_passthrough_on_non_sequence_attribute_list():
    """A non-sequence attribute list is forwarded unchanged (never raises)."""
    rec = _Recorder()
    wrapped = db._make_egl_renderable_type_fallback(rec, ctypes.c_int)
    sentinel = 12345  # not iterable -> list() raises TypeError inside the shim

    result = wrapped(None, sentinel, None, 0, None)

    assert result == rec.result
    assert rec.calls == [sentinel]


def test_return_value_is_propagated():
    """The wrapper returns whatever the real eglChooseConfig returned."""
    rec = _Recorder(result=0)
    wrapped = db._make_egl_renderable_type_fallback(rec, ctypes.c_int)

    assert wrapped(None, _pi3d_style_attrs(), None, 0, None) == 0


# ---------------------------------------------------------------------------
# _install_pi3d_egl_compat
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_pi3d(monkeypatch):
    """Inject a fake ``pi3d.constants`` exposing an ``openegl`` libEGL stand-in."""
    rec = _Recorder()
    fake_egl = types.SimpleNamespace(eglChooseConfig=rec)
    fake_constants = types.ModuleType("pi3d.constants")
    fake_constants.EGLint = ctypes.c_int
    fake_constants.openegl = fake_egl
    fake_pkg = types.ModuleType("pi3d")
    fake_pkg.constants = fake_constants

    monkeypatch.setitem(sys.modules, "pi3d", fake_pkg)
    monkeypatch.setitem(sys.modules, "pi3d.constants", fake_constants)
    # Reset the install latch so the test is independent of ordering.
    monkeypatch.setattr(db, "_egl_compat_installed", False)
    return rec


def test_install_wraps_openegl_choose_config(fake_pi3d):
    db._install_pi3d_egl_compat()

    # The shim is live: a pi3d-style call now reaches libEGL with ES2 requested.
    from pi3d.constants import openegl  # the fake we injected

    openegl.eglChooseConfig(None, _pi3d_style_attrs(), None, 0, None)
    assert fake_pi3d.calls[-1][-3:] == [
        db._EGL_RENDERABLE_TYPE,
        db._EGL_OPENGL_ES2_BIT,
        db._EGL_NONE,
    ]


def test_install_is_idempotent(fake_pi3d):
    db._install_pi3d_egl_compat()
    wrapped_once = sys.modules["pi3d.constants"].openegl.eglChooseConfig

    db._install_pi3d_egl_compat()  # second call must be a no-op

    assert sys.modules["pi3d.constants"].openegl.eglChooseConfig is wrapped_once
    assert db._egl_compat_installed is True


def test_install_is_noop_without_pi3d(monkeypatch):
    """With pi3d unavailable (desktop tk backend) the installer must not raise."""
    monkeypatch.setitem(sys.modules, "pi3d", None)  # forces ImportError on import
    monkeypatch.setattr(db, "_egl_compat_installed", False)

    db._install_pi3d_egl_compat()  # must not raise

    assert db._egl_compat_installed is False
