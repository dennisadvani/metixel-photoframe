# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Direct tests for the media service helpers behind the library routes.

The route tests in ``test_routes_media.py`` exercise these through HTTP;
here the pure functions are pinned individually — the preview renderer's
output contract (upright, downscaled, alpha composited, never raises) and
the playlist lookups the rotate/show/delete routes share.
"""

from __future__ import annotations

import io
from pathlib import Path

from PIL import Image

from metixel.backend.web.media_service import (
    PREVIEW_MAX_PX,
    drop_playlist_entries,
    find_playlist_item,
    render_preview_bytes,
)
from metixel.shared.models import MediaItem, MediaType


def _item(item_id: str, path: Path) -> MediaItem:
    return MediaItem(
        id=item_id,
        original_path=path,
        cached_path=path,
        media_type=MediaType.IMAGE,
    )


class TestRenderPreviewBytes:
    def test_downscales_longest_edge_to_max_px(self, tmp_path):
        big = tmp_path / "big.jpg"
        Image.new("RGB", (4000, 2000), "red").save(big, "JPEG")

        data = render_preview_bytes(big, max_px=100)
        assert data is not None
        with Image.open(io.BytesIO(data)) as img:
            assert img.size == (100, 50)
            assert img.mode == "RGB"

    def test_small_image_is_not_upscaled(self, tmp_path):
        small = tmp_path / "small.jpg"
        Image.new("RGB", (40, 20), "red").save(small, "JPEG")

        with Image.open(io.BytesIO(render_preview_bytes(small))) as img:
            assert img.size == (40, 20)

    def test_transparency_is_composited_onto_black(self, tmp_path):
        """JPEG has no alpha: transparent areas must come out black, not white."""
        rgba = tmp_path / "transparent.png"
        Image.new("RGBA", (10, 10), (255, 0, 0, 0)).save(rgba, "PNG")

        data = render_preview_bytes(rgba)
        assert data is not None
        with Image.open(io.BytesIO(data)) as img:
            assert img.mode == "RGB"
            assert img.getpixel((5, 5)) == (0, 0, 0)

    def test_output_is_upright(self, tmp_path):
        """A stored-orientation-6 photo (60×40) previews as 40×60."""
        sideways = tmp_path / "sideways.jpg"
        img = Image.new("RGB", (60, 40), "red")
        exif = img.getexif()
        exif[0x0112] = 6
        img.save(sideways, "JPEG", exif=exif)

        with Image.open(io.BytesIO(render_preview_bytes(sideways))) as out:
            assert out.size == (40, 60)

    def test_undecodable_file_returns_none(self, tmp_path):
        bad = tmp_path / "bad.jpg"
        bad.write_bytes(b"\x00not an image")
        assert render_preview_bytes(bad) is None

    def test_default_cap_is_screen_sized(self, tmp_path):
        """The default cap keeps a 24 MP photo preview fast on a Pi.

        The exact output scale depends on which JPEG draft scale libjpeg
        picks (1/2, 1/4, …), so the contract is "at most the cap, never
        tiny" rather than one exact number.
        """
        assert PREVIEW_MAX_PX >= 1280
        huge = tmp_path / "huge.jpg"
        Image.new("RGB", (6000, 6000), "red").save(huge, "JPEG")

        with Image.open(io.BytesIO(render_preview_bytes(huge))) as img:
            assert PREVIEW_MAX_PX // 2 <= max(img.size) <= PREVIEW_MAX_PX


class TestFindPlaylistItem:
    def test_finds_item_by_original_path(self, mock_state, tmp_path):
        photo = tmp_path / "photo.jpg"
        item = _item("a", photo)
        mock_state.add_playlist_items([item])

        assert find_playlist_item(mock_state, photo) is item

    def test_returns_none_when_absent(self, mock_state, tmp_path):
        mock_state.add_playlist_items([_item("a", tmp_path / "other.jpg")])
        assert find_playlist_item(mock_state, tmp_path / "photo.jpg") is None


class TestDropPlaylistEntries:
    def test_removes_every_entry_for_the_path(self, mock_state, tmp_path):
        photo = tmp_path / "photo.jpg"
        other = tmp_path / "other.jpg"
        # Identical files share a path but may carry different ids; both go.
        mock_state.add_playlist_items(
            [_item("dup-1", photo), _item("dup-2", photo), _item("keep", other)]
        )

        dropped = drop_playlist_entries(mock_state, photo)

        assert dropped == {"dup-1", "dup-2"}
        assert [i.id for i in mock_state.get_playlist()] == ["keep"]

    def test_no_match_leaves_the_playlist_alone(self, mock_state, tmp_path):
        mock_state.add_playlist_items([_item("keep", tmp_path / "other.jpg")])

        assert drop_playlist_entries(mock_state, tmp_path / "photo.jpg") == set()
        assert [i.id for i in mock_state.get_playlist()] == ["keep"]
