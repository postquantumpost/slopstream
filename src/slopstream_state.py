"""Locked, atomic persistence of the player's resumable state."""

from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from slopstream_config import locked_file

STATE_NAME = "slopstream_state.json"


@dataclass(frozen=True)
class SavedPlaylistEntry:
    path: str
    index: int | None


@dataclass(frozen=True)
class AppState:
    playlist_path: str | None
    media_path: str | None
    loop_song: bool
    loop_playlist: bool
    random_play: bool
    media_position_seconds: float
    playlist_position_seconds: float | None
    playlist_entry_index: int | None
    random_order: list[SavedPlaylistEntry] | None = None
    random_position: int | None = None
    playing_playlist_path: str | None = None


def _validate_state(value: object) -> AppState:
    old_fields = set(AppState.__dataclass_fields__) - {
        "random_order", "random_position", "playing_playlist_path",
    }
    if not isinstance(value, dict) or not old_fields.issubset(value) or set(value) - set(AppState.__dataclass_fields__):
        raise ValueError("state has missing or unexpected fields")
    for key in ("playlist_path", "media_path", "playing_playlist_path"):
        saved_path = value.get(key)
        if saved_path is not None and (not isinstance(saved_path, str) or not saved_path):
            raise ValueError(f"{key} must be a non-empty path or null")
    for key in ("loop_song", "loop_playlist", "random_play"):
        if type(value[key]) is not bool:
            raise ValueError(f"{key} must be a boolean")
    for key in ("media_position_seconds", "playlist_position_seconds"):
        number = value[key]
        if key == "playlist_position_seconds" and number is None:
            continue
        try:
            valid = type(number) in (int, float) and math.isfinite(number) and number >= 0
        except OverflowError:
            valid = False
        if not valid:
            raise ValueError(f"{key} must be a finite non-negative number" +
                             (" or null" if key == "playlist_position_seconds" else ""))
    index = value["playlist_entry_index"]
    if index is not None and (type(index) is not int or index < 0):
        raise ValueError("playlist_entry_index must be a non-negative integer or null")
    if index is not None and (
        value.get("playing_playlist_path", value["playlist_path"]) is None or value["media_path"] is None
    ):
        raise ValueError("playlist entry requires a playlist and media")
    order = value.get("random_order")
    position = value.get("random_position")
    entries = None
    if order is not None:
        if not isinstance(order, list) or not order:
            raise ValueError("random_order must be a non-empty list or null")
        entries = []
        for entry in order:
            if (not isinstance(entry, dict) or set(entry) != {"path", "index"}
                    or not isinstance(entry["path"], str) or not entry["path"]
                    or (entry["index"] is not None and (type(entry["index"]) is not int or entry["index"] < 0))):
                raise ValueError("random_order contains an invalid entry")
            entries.append(SavedPlaylistEntry(entry["path"], entry["index"]))
        if type(position) is not int or not 0 <= position < len(entries):
            raise ValueError("random_position must select an entry in random_order")
        if (not value["random_play"] or index is None or entries[position].index != index
                or os.path.realpath(entries[position].path) != os.path.realpath(value["media_path"])
                or any(entry.index is None for entry in entries[position + 1:])):
            raise ValueError("random_order does not match the current playlist entry")
    elif position is not None:
        raise ValueError("random_position requires random_order")
    return AppState(**{**value, "random_order": entries, "random_position": position})


class StateStore:
    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / STATE_NAME

    def load(self) -> AppState | None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with locked_file(self.path):
            if not self.path.exists():
                return None
            try:
                with self.path.open(encoding="utf-8") as file:
                    return _validate_state(json.load(file))
            except (json.JSONDecodeError, UnicodeError) as error:
                raise ValueError(f"invalid state {self.path}: {error}") from error

    def save(self, state: AppState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with locked_file(self.path):
            temporary_path = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=self.path.parent, prefix=".state-", delete=False
                ) as file:
                    temporary_path = Path(file.name)
                    json.dump(asdict(_validate_state(asdict(state))), file, ensure_ascii=False, indent=2)
                    file.write("\n")
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(temporary_path, self.path)
            finally:
                if temporary_path is not None:
                    temporary_path.unlink(missing_ok=True)
