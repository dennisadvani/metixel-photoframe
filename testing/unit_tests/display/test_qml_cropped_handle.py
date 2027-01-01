"""``QmlBackend._cropped_handle`` — the cover/contain crop, done in Python.

``Image.sourceClipRect`` is not honoured for ``image://`` provider images
(verified offscreen on Qt 6.8.2 and 6.12: the scene renders the whole image
stretched into ``artwork_dst``, clip rect and all), so the crop is applied
by cropping the decoded ``QImage`` instead.  These tests pin what that
crop must do: sample only the plan's source window, in the *drawn* image's
pixels, and never overrun the image — ``QImage.copy`` pads overhang black
rather than clipping it.
"""

from __future__ import annotations

from typing import Literal

import pytest


def _backend_with_image(width: int, height: int, key: str = "img1"):
    pytest.importorskip("PySide6", reason="PySide6 not installed (no Qt on this host)")
    from PySide6.QtGui import QColor, QImage

    from metixel.display.qt_qml_backend import QmlBackend

    backend = QmlBackend()
    image = QImage(width, height, QImage.Format.Format_RGB888)
    image.fill(QColor(255, 0, 0))
    backend._images.add(key, image)
    return backend, f"image://metixel/{key}"


def _plan(
    media_w: int, media_h: int, overflow: str, media_type: Literal["image", "video"] = "image"
):
    from metixel.framing.layout import LayoutEngine
    from metixel.framing.resolve import MediaSize

    return LayoutEngine(1920, 1200, style="borderless").compute(
        MediaSize(media_w, media_h, media_type), overflow=overflow
    )


def _cropped_dims(backend, handle: str):
    from metixel.display.qt_qml_backend import PROVIDER_ID

    key = handle[len(f"image://{PROVIDER_ID}/") :]
    image = backend._images.serve(key)
    assert image is not None
    return image.width(), image.height()


class TestCoverCrop:
    def test_a_cover_photo_is_cropped_to_the_source_window(self) -> None:
        backend, handle = _backend_with_image(2160, 1440)
        plan = _plan(2160, 1440, "crop")
        assert plan.artwork_src[3] < 1440, "otherwise the test crops nothing"

        cropped = backend._cropped_handle(handle, plan)

        assert cropped != handle
        sx, sy, sw, sh = plan.source_window(2160, 1440)
        w, h = _cropped_dims(backend, cropped)
        assert (w, h) == pytest.approx((sw, sh), abs=1.0)
        _, _, dw, dh = plan.artwork_dst
        assert (w / h) == pytest.approx(dw / dh, rel=0.01), (
            "the crop must carry the destination aspect, or Stretch distorts it"
        )

    def test_a_second_present_hits_the_crop_cache(self) -> None:
        backend, handle = _backend_with_image(2160, 1440)
        plan = _plan(2160, 1440, "crop")

        assert backend._cropped_handle(handle, plan) == backend._cropped_handle(handle, plan)


class TestVideoPosterCrop:
    """A video's poster is shrunk to fit the screen before it is drawn.

    The plan is laid out against the video's own dimensions, so the crop
    window in media pixels overruns the poster.  Cropping in media pixels
    pads the overhang black; the window must be rescaled into the poster
    first (``RenderPlan.source_window``).
    """

    def test_the_poster_crop_stays_inside_the_poster(self) -> None:
        backend, handle = _backend_with_image(676, 1200)
        plan = _plan(1080, 1920, "crop", media_type="video")
        assert plan.artwork_src[2] > 676, "the raw window overruns the poster"

        cropped = backend._cropped_handle(handle, plan)

        assert cropped != handle
        _, _, sw, sh = plan.source_window(676, 1200)
        w, h = _cropped_dims(backend, cropped)
        assert (w, h) == pytest.approx((sw, sh), abs=1.0)
        assert w <= 676 and h <= 1200
        _, _, dw, dh = plan.artwork_dst
        assert (w / h) == pytest.approx(dw / dh, rel=0.01)


class TestNoCropNeeded:
    def test_contain_returns_the_handle_unchanged(self) -> None:
        backend, handle = _backend_with_image(2160, 1440)
        plan = _plan(2160, 1440, "fill")

        assert plan.artwork_src == (0.0, 0.0, 2160.0, 1440.0)
        assert backend._cropped_handle(handle, plan) == handle

    def test_a_non_provider_handle_passes_through(self) -> None:
        backend, _handle = _backend_with_image(100, 100)
        plan = _plan(100, 100, "crop")

        assert backend._cropped_handle("/some/file.jpg", plan) == "/some/file.jpg"
        assert backend._cropped_handle(None, plan) is None


class TestCropCacheLifetime:
    """The crop cache must never outlive the crop it points at.

    A crop has no retained source, so unlike a base image it cannot be
    recovered by ``ArtworkStore.serve``.  Serving a cached URL after the
    store evicted the crop blanks the layer — the failure the store's
    recovery rule exists to prevent.
    """

    def test_an_evicted_crop_is_recropped_not_served_stale(self) -> None:
        backend, handle = _backend_with_image(2160, 1440)
        plan = _plan(2160, 1440, "crop")
        cropped = backend._cropped_handle(handle, plan)
        assert cropped != handle
        # Evict the crop, as the store cap would.  (The crop was never
        # served, so release drops it at once rather than deferring.)
        backend._images.release(_key_of(cropped))
        assert _key_of(cropped) not in backend._images

        again = backend._cropped_handle(handle, plan)

        assert again != handle
        assert _cropped_dims(backend, again) == pytest.approx(
            _cropped_dims(backend, cropped), abs=1.0
        )

    def test_unload_drops_the_derived_crops(self) -> None:
        backend, handle = _backend_with_image(2160, 1440)
        plan = _plan(2160, 1440, "crop")
        assert backend._cropped_handle(handle, plan) != handle
        assert backend._cropped

        backend.unload_image(handle)

        assert not backend._cropped

    def test_destroy_clears_the_crop_cache(self) -> None:
        backend, handle = _backend_with_image(2160, 1440)
        plan = _plan(2160, 1440, "crop")
        assert backend._cropped_handle(handle, plan) != handle

        backend.destroy()

        assert not backend._cropped
        assert len(backend._images) == 0
        assert not backend._crop_specs


class TestCropRecoveryAtRequestTime:
    """The provider must rebuild an evicted crop, not return nothing.

    A crop has no retained source in ``ArtworkStore``, so ``serve`` alone
    cannot recover it — and QML does not re-request an unchanged source,
    so a miss at request time blanks the layer until the source changes.
    ``_serve_artwork`` (what the image provider calls) re-cuts the crop
    from its original instead.
    """

    def _loaded_backend(self):
        pytest.importorskip("PySide6", reason="PySide6 not installed (no Qt on this host)")
        from io import BytesIO

        from PIL import Image

        from metixel.display.qt_qml_backend import QmlBackend

        buffer = BytesIO()
        Image.new("RGB", (2160, 1440), (255, 0, 0)).save(buffer, format="PNG")
        backend = QmlBackend()
        handle = backend.load_image(buffer.getvalue())
        assert handle is not None
        return backend, handle

    def test_an_evicted_crop_is_rebuilt_from_its_original(self) -> None:
        backend, handle = self._loaded_backend()
        cropped = backend._cropped_handle(handle, _plan(2160, 1440, "crop"))
        assert cropped != handle
        crop_key = _key_of(cropped)
        # Simulate the store cap evicting the crop.
        backend._images._images.pop(crop_key, None)  # noqa: SLF001 - eviction simulation
        assert crop_key not in backend._images

        image = backend._serve_artwork(crop_key)

        assert image is not None
        assert (image.width(), image.height()) == pytest.approx(
            _cropped_dims(backend, cropped), abs=1.0
        )
        assert crop_key in backend._images, "the rebuilt crop must be stored again"

    def test_an_evicted_original_is_redecoded_before_recropping(self) -> None:
        backend, handle = self._loaded_backend()
        cropped = backend._cropped_handle(handle, _plan(2160, 1440, "crop"))
        crop_key = _key_of(cropped)
        backend._images._images.pop(crop_key, None)  # noqa: SLF001 - eviction simulation
        backend._images._images.pop(_key_of(handle), None)  # noqa: SLF001 - eviction simulation

        image = backend._serve_artwork(crop_key)

        assert image is not None
        _, _, sw, sh = _plan(2160, 1440, "crop").source_window(2160, 1440)
        assert (image.width(), image.height()) == pytest.approx((sw, sh), abs=1.0)

    def test_an_unknown_key_still_serves_nothing(self) -> None:
        backend, _handle = self._loaded_backend()

        assert backend._serve_artwork("never-existed") is None

    def test_unload_drops_the_recovery_spec(self) -> None:
        backend, handle = self._loaded_backend()
        cropped = backend._cropped_handle(handle, _plan(2160, 1440, "crop"))
        assert _key_of(cropped) in backend._crop_specs

        backend.unload_image(handle)

        assert _key_of(cropped) not in backend._crop_specs
        # A stale URL must not resurrect a crop the presenter released.
        assert backend._serve_artwork(_key_of(cropped)) is None


def _key_of(handle: str) -> str:
    from metixel.display.qt_qml_backend import PROVIDER_ID

    return handle[len(f"image://{PROVIDER_ID}/") :]


class TestWindowWithoutAStatedMediaSize:
    """A hand-built plan with ``source_size == (0, 0)`` is left unmapped.

    The clamp in ``_cropped_handle`` is what keeps such a window inside
    the image instead of padding black.
    """

    def test_an_overrunning_window_is_clamped_into_the_image(self) -> None:
        from metixel.framing.layout import RenderPlan

        backend, handle = _backend_with_image(676, 1200)
        plan = RenderPlan(
            screen=(0.0, 0.0, 1920.0, 1200.0),
            ambient=None,
            artwork_dst=(0.0, 0.0, 1920.0, 1200.0),
            artwork_src=(0.0, 623.0, 1080.0, 672.0),
            whitespace=(),
            matte=(),
            moulding=(),
            matte_colour="#ffffff",
            whitespace_colour="#ffffff",
            ambient_colour="#101014",
            style="borderless",
            branch="virtual",
            overflow="crop",
        )

        cropped = backend._cropped_handle(handle, plan)

        assert cropped != handle
        w, h = _cropped_dims(backend, cropped)
        assert w <= 676, "copy() would pad the overhang black"
        assert h <= 1200 - 623
