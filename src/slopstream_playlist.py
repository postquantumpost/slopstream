"""Locked, atomic storage for playlist files."""

from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path

from slopstream_config import locked_file


class PlaylistStore:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir.resolve()

    def _read_unlocked(self, path: Path) -> dict:
        try:
            with path.open(encoding="utf-8") as file:
                data = json.load(file)
        except (json.JSONDecodeError, UnicodeError) as error:
            raise ValueError(f"invalid playlist {path}: {error}") from error
        if (not isinstance(data, dict) or not isinstance(data.get("name"), str)
                or not isinstance(data.get("files"), list)
                or not all(isinstance(item, str) for item in data["files"])):
            raise ValueError(f"invalid playlist (expected name and files): {path}")
        return data

    def read(self, path: Path) -> dict:
        path = path.resolve(strict=True)
        with locked_file(path):
            return self._read_unlocked(path)

    def list(self) -> list[dict[str, str]]:
        entries = []
        with locked_file(self.data_dir / "playlists"):
            for path in sorted(self.data_dir.iterdir(), key=lambda item: (item.name.casefold(), item.name)):
                if path.name.lower().endswith(".playlist.json") and path.is_file():
                    data = self.read(path)
                    entries.append({"name": data["name"], "path": str(path.resolve())})
        return entries

    def _write_unlocked(self, path: Path, data: dict) -> None:
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, prefix=".playlist-", delete=False
            ) as file:
                temporary_path = Path(file.name)
                if path.exists():
                    os.fchmod(file.fileno(), stat.S_IMODE(path.stat().st_mode))
                json.dump(data, file, ensure_ascii=False, indent=2)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary_path, path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def create(self, name: str, media_path: str) -> Path:
        """Create a user playlist with its first file, without overwriting another instance's file."""
        safe_name = "".join(char if char.isalnum() else "_" for char in name)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with locked_file(self.data_dir / "playlists"):
            index = 0
            while True:
                path = self.data_dir / f"u.{safe_name}.{index}.playlist.json"
                if not path.exists() and not path.is_symlink():
                    with locked_file(path):
                        if not path.exists() and not path.is_symlink():
                            self._write_unlocked(path, {"name": name, "files": [media_path]})
                            return path
                index += 1

    def append(self, path: Path, media_path: str) -> dict:
        path = path.resolve(strict=True)
        with locked_file(path):
            data = self._read_unlocked(path)
            data["files"].append(media_path)
            self._write_unlocked(path, data)
            return data

    def rename(self, path: Path, name: str) -> tuple[Path, dict]:
        """Rename a playlist and its file while preserving its contents and metadata."""
        if not name.strip():
            raise ValueError("playlist name cannot be empty")
        path = path.resolve(strict=True)
        safe_name = "".join(char if char.isalnum() else "_" for char in name)
        prefix = "i" if path.name.startswith("i.") else "u"
        with locked_file(path.parent / "playlists"):
            with locked_file(path):
                data = self._read_unlocked(path)
                if data["name"] == name:
                    return path, data
                index = 0
                while True:
                    destination = path.parent / f"{prefix}.{safe_name}.{index}.playlist.json"
                    if destination == path or (not destination.exists() and not destination.is_symlink()):
                        break
                    index += 1
                data["name"] = name
                if destination == path:
                    self._write_unlocked(path, data)
                else:
                    with locked_file(destination):
                        os.link(path, destination)
                        try:
                            self._write_unlocked(destination, data)
                        except (OSError, ValueError):
                            destination.unlink()
                            raise
                        path.unlink()
                return destination, data
