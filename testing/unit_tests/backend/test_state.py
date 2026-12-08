# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2024-2026 Metixel Photoframe Contributors
"""Tests for StateManager — atomic config persistence and playlist management."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from metixel.shared.models import MediaItem, MediaType


class TestStateManagerInit:
    """StateManager initialisation tests."""

    def test_creates_run_dir(self, tmp_path: Path) -> None:
        from metixel.backend.state import StateManager

        config_path = tmp_path / "config.json"
        run_dir = tmp_path / "run"
        StateManager(config_path, run_dir=run_dir)
        assert run_dir.is_dir()

    def test_initial_config_has_defaults(self, tmp_path: Path) -> None:
        from metixel.backend.state import StateManager

        config_path = tmp_path / "config.json"
        sm = StateManager(config_path, run_dir=tmp_path / "run")
        cfg = sm.config
        assert cfg.display["fullscreen"] is True
        assert cfg.slideshow["image_duration_seconds"] == 15

    def test_config_property_is_deep_copy(self, tmp_path: Path) -> None:
        """Mutating the returned config should not affect StateManager."""
        from metixel.backend.state import StateManager

        config_path = tmp_path / "config.json"
        sm = StateManager(config_path, run_dir=tmp_path / "run")
        cfg = sm.config
        cfg.update("slideshow", {"image_duration_seconds": 999})
        # Original should be unchanged
        assert sm.config.slideshow["image_duration_seconds"] == 15

    def test_get_config_value_nested(self, tmp_path: Path) -> None:
        from metixel.backend.state import StateManager

        config_path = tmp_path / "config.json"
        sm = StateManager(config_path, run_dir=tmp_path / "run")
        assert sm.get_config_value("slideshow", "image_duration_seconds") == 15
        assert sm.get_config_value("display", "width") == 0

    def test_get_config_value_missing_key_returns_default(self, tmp_path: Path) -> None:
        from metixel.backend.state import StateManager

        config_path = tmp_path / "config.json"
        sm = StateManager(config_path, run_dir=tmp_path / "run")
        assert sm.get_config_value("nonexistent", "key", default=42) == 42


class TestStateManagerConfigMutation:
    """Config update and persistence tests."""

    def test_update_config_persists_atomically(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Rule 8: temp file + os.replace — OBSERVED, not just round-tripped.

        A value→disk→reload round-trip passes just as well for a naive
        ``open("w")`` direct write, so this records the actual ``os.replace``
        call (temp sibling in the SAME directory → final path) and reads the
        final path MID-SAVE: it must still hold the complete previous JSON,
        never a truncated file.  Replacing the save with a direct write fails
        both the recorder assertion and the mid-save observation.
        """
        import os

        from metixel.backend.state import StateManager

        config_path = tmp_path / "config.json"
        sm = StateManager(config_path, run_dir=tmp_path / "run")

        # Seed a known previous value so the mid-save read has something to
        # check against.
        sm.update_config("slideshow", {"image_duration_seconds": 7})

        real_replace = os.replace
        replaces: list[tuple[Path, Path]] = []
        mid_save: list[str | None] = []

        def _recording_replace(src: str | Path, dst: str | Path) -> None:
            src_p, dst_p = Path(str(src)), Path(str(dst))
            if dst_p == config_path:
                # Mid-save observation: the final path must still hold the
                # COMPLETE old JSON (or not exist yet) — a direct open("w")
                # would have truncated it before this moment.
                mid_save.append(
                    config_path.read_text(encoding="utf-8") if config_path.exists() else None
                )
            replaces.append((src_p, dst_p))
            real_replace(src, dst)

        monkeypatch.setattr(os, "replace", _recording_replace)
        try:
            sm.update_config("slideshow", {"image_duration_seconds": 42})
        finally:
            monkeypatch.undo()

        assert sm.config.slideshow["image_duration_seconds"] == 42

        # The swap went through os.replace, from a temp file in the SAME
        # directory — a same-filesystem rename is what makes it atomic; a
        # cross-device or in-place write would not.
        assert replaces, "save() must publish via os.replace, not a direct write"
        src, dst = replaces[-1]
        assert dst == config_path
        assert src.parent == config_path.parent
        assert src != dst

        # Mid-save, the final path was never observable in a partial state.
        assert mid_save, "the recorder never observed the save"
        for content in mid_save:
            assert content is None or json.loads(content) is not None
        assert mid_save[0] is not None, "the final path vanished mid-save"
        assert json.loads(mid_save[0])["slideshow"]["image_duration_seconds"] == 7

        # Reload from disk — the replaced file is the complete new config,
        # and the temp file was consumed by the replace, not left behind.
        sm.reload_config()
        assert sm.config.slideshow["image_duration_seconds"] == 42
        assert not list(tmp_path.glob("*.tmp"))

    def test_update_config_writes_flag_file(self, tmp_path: Path) -> None:
        from metixel.backend.state import StateManager

        config_path = tmp_path / "config.json"
        run_dir = tmp_path / "run"
        sm = StateManager(config_path, run_dir=run_dir)

        flag_file = run_dir / "config.updated"
        # Remove if already created during init
        if flag_file.exists():
            flag_file.unlink()

        sm.update_config("slideshow", {"image_duration_seconds": 99})
        assert flag_file.exists()

    def test_replace_config(self, tmp_path: Path) -> None:
        from metixel.backend.state import StateManager

        config_path = tmp_path / "config.json"
        sm = StateManager(config_path, run_dir=tmp_path / "run")

        new_data = sm.config.to_dict()
        new_data["slideshow"]["image_duration_seconds"] = 77
        sm.replace_config(new_data)
        assert sm.config.slideshow["image_duration_seconds"] == 77


class TestStateManagerPlaylist:
    """Playlist (MediaItem collection) tests."""

    def test_initial_playlist_empty(self, tmp_path: Path) -> None:
        from metixel.backend.state import StateManager

        config_path = tmp_path / "config.json"
        sm = StateManager(config_path, run_dir=tmp_path / "run")
        assert sm._playlist == []

    def test_add_playlist_items(self, tmp_path: Path) -> None:
        from metixel.backend.state import StateManager

        config_path = tmp_path / "config.json"
        sm = StateManager(config_path, run_dir=tmp_path / "run")

        item = MediaItem(
            id="abc123",
            original_path=Path("/tmp/photo.jpg"),
            cached_path=Path("/tmp/photo.jpg"),
            media_type=MediaType.IMAGE,
        )
        sm.add_playlist_items([item])
        assert len(sm._playlist) == 1
        assert sm._playlist[0].id == "abc123"

    def test_add_playlist_items_deduplicates(self, tmp_path: Path) -> None:
        from metixel.backend.state import StateManager

        config_path = tmp_path / "config.json"
        sm = StateManager(config_path, run_dir=tmp_path / "run")

        item = MediaItem(
            id="dup",
            original_path=Path("/tmp/a.jpg"),
            cached_path=Path("/tmp/a.jpg"),
            media_type=MediaType.IMAGE,
        )
        sm.add_playlist_items([item])
        sm.add_playlist_items([item])
        assert len(sm._playlist) == 1

    def test_add_playlist_items_noop_on_duplicate_id(self, tmp_path: Path) -> None:
        """Adding an item with an existing id is a no-op (dedup)."""
        from metixel.backend.state import StateManager

        config_path = tmp_path / "config.json"
        sm = StateManager(config_path, run_dir=tmp_path / "run")

        item1 = MediaItem(
            id="m1",
            original_path=Path("/tmp/a.jpg"),
            cached_path=Path("/tmp/a.jpg"),
            media_type=MediaType.IMAGE,
            width=100,
        )
        sm.add_playlist_items([item1])

        # Same id, different width — should be a no-op
        item2 = MediaItem(
            id="m1",
            original_path=Path("/tmp/a.jpg"),
            cached_path=Path("/tmp/a.jpg"),
            media_type=MediaType.IMAGE,
            width=200,
        )
        sm.add_playlist_items([item2])
        assert len(sm._playlist) == 1
        # Original item untouched
        assert sm._playlist[0].width == 100

    def test_remove_playlist_items_by_id(self, tmp_path: Path) -> None:
        from metixel.backend.state import StateManager

        config_path = tmp_path / "config.json"
        sm = StateManager(config_path, run_dir=tmp_path / "run")

        item1 = MediaItem(
            id="keep",
            original_path=Path("/tmp/a.jpg"),
            cached_path=Path("/tmp/a.jpg"),
            media_type=MediaType.IMAGE,
        )
        item2 = MediaItem(
            id="remove",
            original_path=Path("/tmp/b.jpg"),
            cached_path=Path("/tmp/b.jpg"),
            media_type=MediaType.IMAGE,
        )
        sm.add_playlist_items([item1, item2])
        assert len(sm._playlist) == 2

        # The return value is the removal COUNT — callers use it to report
        # what the scan actually deleted.
        assert sm.remove_playlist_items({"remove"}) == 1
        assert len(sm._playlist) == 1
        assert sm._playlist[0].id == "keep"

    def test_get_playlist_returns_copy(self, tmp_path: Path) -> None:
        from metixel.backend.state import StateManager

        config_path = tmp_path / "config.json"
        sm = StateManager(config_path, run_dir=tmp_path / "run")

        item = MediaItem(
            id="x",
            original_path=Path("/tmp/z.jpg"),
            cached_path=Path("/tmp/z.jpg"),
            media_type=MediaType.IMAGE,
        )
        sm.add_playlist_items([item])

        playlist = sm.get_playlist()
        playlist.clear()
        # Original should be unaffected
        assert len(sm._playlist) == 1


class TestStateManagerConfigEdgeCases:
    """Edge-case behaviour."""

    def test_save_creates_parent_dirs(self, tmp_path: Path) -> None:
        from metixel.backend.state import StateManager

        deep_config = tmp_path / "deep" / "nested" / "config.json"
        sm = StateManager(deep_config, run_dir=tmp_path / "run")
        sm.update_config("slideshow", {"shuffle": False})
        # Should have created deep/nested/ and written config
        assert deep_config.exists()
        with open(deep_config) as f:
            data = json.load(f)
        assert data["slideshow"]["shuffle"] is False

    def test_load_existing_config(self, tmp_path: Path) -> None:
        from metixel.backend.state import StateManager

        config_path = tmp_path / "existing.json"
        config_path.write_text(
            json.dumps(
                {
                    "display": {"width": 800, "height": 600},
                    "slideshow": {"image_duration_seconds": 10},
                }
            )
        )

        sm = StateManager(config_path, run_dir=tmp_path / "run")
        assert sm.config.display["width"] == 800
        assert sm.config.display["height"] == 600
        # Missing keys filled from defaults
        assert sm.config.slideshow["shuffle"] is True


class TestSwapPlaylistItem:
    """``swap_playlist_item`` — the rotate route's in-place playlist replace."""

    @staticmethod
    def _state(tmp_path: Path):
        from metixel.backend.state import StateManager

        return StateManager(tmp_path / "config.json", run_dir=tmp_path / "run")

    @staticmethod
    def _item(item_id: str, path: Path) -> MediaItem:
        return MediaItem(
            id=item_id,
            original_path=path,
            cached_path=path,
            media_type=MediaType.IMAGE,
        )

    def test_replaces_in_place_keeping_position(self, tmp_path: Path) -> None:
        sm = self._state(tmp_path)
        photo = Path("/m/photo.jpg")
        sm.add_playlist_items(
            [
                self._item("a", Path("/m/a.jpg")),
                self._item("old", photo),
                self._item("b", Path("/m/b.jpg")),
            ]
        )

        sm.swap_playlist_item(photo, self._item("new", photo))

        assert [i.id for i in sm.get_playlist()] == ["a", "new", "b"]

    def test_appends_when_the_path_had_no_entry(self, tmp_path: Path) -> None:
        sm = self._state(tmp_path)
        photo = Path("/m/photo.jpg")
        sm.add_playlist_items([self._item("a", Path("/m/a.jpg"))])

        sm.swap_playlist_item(photo, self._item("new", photo))

        assert [i.id for i in sm.get_playlist()] == ["a", "new"]

    def test_dedupes_when_the_new_id_already_plays_elsewhere(self, tmp_path: Path) -> None:
        """Turning a photo back can restore an id another copy still plays:
        the playlist must not gain a duplicate entry."""
        sm = self._state(tmp_path)
        photo = Path("/m/photo.jpg")
        sm.add_playlist_items([self._item("dup", Path("/m/twin.jpg")), self._item("old", photo)])

        sm.swap_playlist_item(photo, self._item("dup", photo))

        assert [i.id for i in sm.get_playlist()] == ["dup"]

    def test_writes_the_playlist_file_exactly_once(self, tmp_path: Path, monkeypatch) -> None:
        """The frontend must never observe the photo missing mid-swap."""
        sm = self._state(tmp_path)
        photo = Path("/m/photo.jpg")
        sm.add_playlist_items([self._item("old", photo)])
        writes: list[int] = []
        original = sm._write_playlist_file

        def spy() -> None:
            writes.append(1)
            original()

        monkeypatch.setattr(sm, "_write_playlist_file", spy)
        sm.swap_playlist_item(photo, self._item("new", photo))

        assert len(writes) == 1
