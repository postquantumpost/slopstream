"""Filesystem entries shared by the desktop and web file browsers."""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from pathlib import Path

from slopstream_media import MEDIA_EXTENSIONS


def _recording_internal(name: str) -> bool:
    return (
        name == ".recordings.lock"
        or (name.startswith(".recording_") and (name.endswith(".tmp") or name.endswith(".reserve")))
    )


@dataclass(frozen=True)
class BrowseEntry:
    name: str
    path: str
    kind: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def file_kind(path: Path) -> str:
    """Classify a current filesystem entry; missing entries are not selectable."""
    if path.is_dir():
        return "directory"
    if path.is_file():
        if path.name.lower().endswith(".playlist.json"):
            return "playlist"
        if path.suffix.lower() in MEDIA_EXTENSIONS:
            return "media"
    return "other"


class FileBrowser:
    """Stateless filesystem listings; each interface owns its navigation state."""

    def __init__(self, media_dirs: list[Path]) -> None:
        self._media_roots = tuple(path.expanduser().resolve() for path in media_dirs)
        paths = [*media_dirs, Path.cwd(), Path.home()]
        self._home_paths = tuple(dict.fromkeys(path.expanduser().resolve() for path in paths))

    def list(self, location: str | None = None) -> list[BrowseEntry]:
        if location is None:
            return [BrowseEntry(str(path), str(path), file_kind(path)) for path in self._home_paths]
        path = Path(location)
        if not path.is_absolute():
            raise ValueError("directory path must be absolute")
        path = Path(os.path.abspath(path))
        entries = []
        with os.scandir(path) as directory:
            for entry in directory:
                if _recording_internal(entry.name):
                    continue
                entry_path = Path(entry.path)
                entries.append(BrowseEntry(entry.name, str(entry_path), file_kind(entry_path)))
        entries.sort(key=lambda entry: (entry.name.casefold(), entry.name))
        parent = path.parent.resolve()
        if path.parent != path and any(parent.is_relative_to(root) for root in self._media_roots):
            entries.insert(0, BrowseEntry("..", str(path.parent), "directory"))
        return entries

    def require_file(self, path: str, kind: str) -> Path:
        candidate = Path(path)
        if not candidate.is_absolute():
            raise ValueError("file path must be absolute")
        if file_kind(candidate) != kind:
            raise ValueError(f"not an available {kind} file: {path}")
        return candidate

    def selected_file(self, location: str | None, selected: str, kind: str) -> Path:
        if location is None or not any(
            entry.path == selected and entry.kind == kind for entry in self.list(location)
        ):
            raise ValueError(f"selected {kind} file is no longer available")
        return self.require_file(selected, kind)

    def playlist_source(self, location: str | None, selected: str | None) -> Path:
        if location is None:
            for entry in self.list():
                if entry.kind == "directory":
                    return Path(entry.path)
            raise ValueError("no directory is available at home")
        directory = Path(location)
        if not directory.is_absolute() or not directory.is_dir():
            raise ValueError("browse location is not an available directory")
        if selected is None:
            return directory
        candidate = Path(selected)
        if not candidate.is_absolute() or not any(entry.path == selected for entry in self.list(location)):
            raise ValueError("selection is not in the browse directory")
        if file_kind(candidate) not in ("directory", "media", "playlist"):
            raise ValueError("select a directory, media file, or playlist")
        return candidate

    def playlist_files(self, location: str | None, selected: str | None, recursive: bool) -> list[str]:
        if location is None:
            if selected is None:
                raise ValueError("select a directory before adding files")
            entry = next((item for item in self.list() if item.path == selected), None)
            if entry is None or entry.kind != "directory":
                raise ValueError("select a directory from home")
            source = Path(selected)
        else:
            directory = Path(location)
            if not directory.is_absolute() or not directory.is_dir():
                raise ValueError("browse location is not an available directory")
            if selected is None:
                source = directory
            else:
                entry = next((item for item in self.list(location) if item.path == selected), None)
                if entry is None:
                    raise ValueError("selection is not in the browse directory")
                if entry.name == ".." or entry.kind not in ("directory", "media"):
                    raise ValueError("select a media file or directory")
                source = Path(selected)
        if file_kind(source) == "media":
            return [str(source)]
        files = []
        for root, directories, names in os.walk(source):
            directories[:] = [name for name in directories if not _recording_internal(name)]
            directories.sort(key=lambda name: (name.casefold(), name))
            for name in sorted(names, key=lambda name: (name.casefold(), name)):
                if _recording_internal(name):
                    continue
                path = Path(root, name)
                if file_kind(path) == "media":
                    files.append(str(path))
            if not recursive:
                directories.clear()
        if not files:
            raise ValueError("the selected directory contains no media files")
        return sorted(files, key=lambda path: (path.casefold(), path))

    def search_roots(self, location: str | None, selected: str | None = None) -> list[str]:
        """Resolved directories a recursive search covers; at home a selected directory limits it."""
        entries = self.list(location)
        if location is not None:
            roots = [Path(location)]
        elif selected is not None:
            entry = next((item for item in entries if item.path == selected), None)
            if entry is None or entry.kind != "directory":
                raise ValueError("select a directory from home")
            roots = [Path(selected)]
        else:
            roots = [Path(entry.path) for entry in entries if entry.kind == "directory"]
        return list(dict.fromkeys(str(root.resolve()) for root in roots if root.is_dir()))

    def search(
        self, location: str | None, terms: str, recursive: bool, selected: str | None = None,
    ) -> list[dict[str, str | None]]:
        needle = terms.casefold()
        if not needle:
            raise ValueError("search terms cannot be empty")
        results: list[dict[str, str | None]] = []
        if not recursive:
            for entry in self.list(location):
                if needle in entry.name.casefold():
                    results.append({"location": location, "path": entry.path, "name": entry.name,
                                    "kind": entry.kind})
            return results
        # Home roots overlap (a media directory inside the working directory inside home),
        # so each file is reported once, under the first root that reaches it.
        seen: set[Path] = set()
        for root_text in self.search_roots(location, selected):
            root = Path(root_text)
            for directory, directories, names in os.walk(root):
                parent = Path(directory)
                directories[:] = [name for name in directories if not _recording_internal(name)]
                directories.sort(key=lambda name: (name.casefold(), name))
                names.sort(key=lambda name: (name.casefold(), name))
                for name in directories + names:
                    if _recording_internal(name):
                        continue
                    if needle not in name.casefold():
                        continue
                    path = parent / name
                    resolved = path.resolve()
                    if not resolved.is_relative_to(root) or resolved in seen:
                        continue
                    seen.add(resolved)
                    results.append({"location": str(parent), "path": str(path), "name": name,
                                    "kind": file_kind(path), "root": str(root)})
        return results
