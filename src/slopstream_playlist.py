"""Locked, atomic storage for playlist files."""

from __future__ import annotations

import hashlib
import json
import os
import random
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Generator

from slopstream_config import locked_file


class PlaylistStore:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir.resolve()

    @contextmanager
    def _file_lock(self, path: Path) -> Generator[None, None, None]:
        """Caller must hold the directory lock until sidecar cleanup completes."""
        try:
            with locked_file(path):
                yield
        finally:
            if not path.exists():
                path.with_name(path.name + ".lock").unlink(missing_ok=True)

    @contextmanager
    def _existing_file_lock(self, path: Path) -> Generator[None, None, None]:
        with locked_file(path.parent / "playlists"):
            path.stat()  # A delayed reader must not recreate a deleted playlist's lock.
            with self._file_lock(path):
                yield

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
        return self.read_snapshot(path)[0]

    def _revision_unlocked(self, path: Path, data: dict) -> str:
        info = path.stat()
        payload = json.dumps(
            (data["files"], info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns),
            ensure_ascii=True, separators=(",", ":"),
        ).encode("ascii")
        return hashlib.sha256(payload).hexdigest()

    def read_snapshot(self, path: Path) -> tuple[dict, str]:
        path = path.resolve(strict=True)
        with self._existing_file_lock(path):
            data = self._read_unlocked(path)
            return data, self._revision_unlocked(path, data)

    def list(self) -> list[dict[str, str]]:
        entries = []
        with locked_file(self.data_dir / "playlists"):
            for path in sorted(self.data_dir.iterdir(), key=lambda item: (item.name.casefold(), item.name)):
                if path.name.lower().endswith(".playlist.json") and path.is_file():
                    data = self._read_unlocked(path)
                    entries.append({"name": data["name"], "path": str(path.resolve())})
        return entries

    def _write_unlocked(self, path: Path, data: dict) -> None:
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, prefix=".playlist-", delete=False
            ) as file:
                temporary_path = Path(file.name)
                if path.exists() and hasattr(os, "fchmod"):
                    # Windows has no fchmod; the replacement keeps default permissions there.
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
        return self.create_from_files(name, [media_path])

    def create_from_files(self, name: str, files: list[str]) -> Path:
        safe_name = "".join(char if char.isalnum() else "_" for char in name)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with locked_file(self.data_dir / "playlists"):
            index = 0
            while True:
                path = self.data_dir / f"u.{safe_name}.{index}.playlist.json"
                if not path.exists() and not path.is_symlink():
                    with self._file_lock(path):
                        if not path.exists() and not path.is_symlink():
                            self._write_unlocked(path, {"name": name, "files": list(files)})
                            return path
                index += 1

    def _checked_unlocked(self, path: Path, revision: str) -> dict:
        data = self._read_unlocked(path)
        if self._revision_unlocked(path, data) != revision:
            raise ValueError("playlist changed; refresh it and select the entry again")
        return data

    def read_checked(self, path: Path, revision: str) -> dict:
        path = path.resolve(strict=True)
        with self._existing_file_lock(path):
            return self._checked_unlocked(path, revision)

    def remove_entry(self, path: Path, index: int, revision: str) -> tuple[dict, str]:
        path = path.resolve(strict=True)
        with self._existing_file_lock(path):
            data = self._checked_unlocked(path, revision)
            if not 0 <= index < len(data["files"]):
                raise ValueError("playlist entry is no longer available")
            data["files"].pop(index)
            self._write_unlocked(path, data)
            return data, self._revision_unlocked(path, data)

    def remove(self, path: Path) -> None:
        path = path.resolve(strict=True)
        with self._existing_file_lock(path):
            self._read_unlocked(path)
            path.unlink()

    def shuffle(self, path: Path, revision: str) -> tuple[dict, str, list[int]]:
        path = path.resolve(strict=True)
        with self._existing_file_lock(path):
            data = self._checked_unlocked(path, revision)
            order = list(range(len(data["files"])))
            random.SystemRandom().shuffle(order)
            data["files"] = [data["files"][index] for index in order]
            self._write_unlocked(path, data)
            return data, self._revision_unlocked(path, data), order

    def shuffled_copy(self, path: Path, revision: str) -> Path:
        data = self.read_checked(path, revision)
        files = list(data["files"])
        random.SystemRandom().shuffle(files)
        return self.create_from_files("unnamed", files)

    def append(self, path: Path, media_path: str) -> dict:
        return self.append_snapshot(path, media_path)[0]

    def append_snapshot(self, path: Path, media_path: str) -> tuple[dict, str, str]:
        return self.append_files_snapshot(path, [media_path])

    def append_files_snapshot(self, path: Path, media_paths: list[str]) -> tuple[dict, str, str]:
        path = path.resolve(strict=True)
        with self._existing_file_lock(path):
            data = self._read_unlocked(path)
            previous_revision = self._revision_unlocked(path, data)
            data["files"].extend(media_paths)
            self._write_unlocked(path, data)
            return data, previous_revision, self._revision_unlocked(path, data)

    def rename(self, path: Path, name: str) -> tuple[Path, dict]:
        """Rename a playlist and its file while preserving its contents and metadata."""
        new_path, data, _, _ = self.rename_snapshot(path, name)
        return new_path, data

    def rename_snapshot(self, path: Path, name: str) -> tuple[Path, dict, str, str]:
        if not name.strip():
            raise ValueError("playlist name cannot be empty")
        path = path.resolve(strict=True)
        safe_name = "".join(char if char.isalnum() else "_" for char in name)
        prefix = "i" if path.name.startswith("i.") else "u"
        with self._existing_file_lock(path):
            data = self._read_unlocked(path)
            previous_revision = self._revision_unlocked(path, data)
            if data["name"] == name:
                return path, data, previous_revision, previous_revision
            index = 0
            while True:
                destination = path.parent / f"{prefix}.{safe_name}.{index}.playlist.json"
                if destination == path or (not destination.exists() and not destination.is_symlink()):
                    break
                index += 1
            data["name"] = name
            if destination == path:
                self._write_unlocked(path, data)
                new_revision = self._revision_unlocked(path, data)
            else:
                with self._file_lock(destination):
                    os.link(path, destination)
                    try:
                        self._write_unlocked(destination, data)
                    except (OSError, ValueError):
                        destination.unlink()
                        raise
                    path.unlink()
                    new_revision = self._revision_unlocked(destination, data)
            return destination, data, previous_revision, new_revision
