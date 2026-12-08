"""Media discovery: media directories and the media files in them."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator

from slopstream_common import log

DEFAULT_MEDIA_DIR = Path("./media")
AUDIO_EXTENSIONS = frozenset({".mp3", ".wav", ".ogg", ".oga", ".flac", ".m4a", ".aac", ".opus", ".wma"})
VIDEO_EXTENSIONS = frozenset({".mp4", ".m4v", ".mkv", ".webm", ".avi", ".mov", ".mpg", ".mpeg", ".wmv"})
MEDIA_EXTENSIONS = AUDIO_EXTENSIONS | VIDEO_EXTENSIONS


def iter_media_files(directory: Path) -> Iterator[Path]:
    """Yield media files below directory in a stable, case-insensitive order.

    Files directly in a directory come before files in its subdirectories.
    """
    for root, dirnames, filenames in os.walk(directory):
        dirnames.sort(key=str.casefold)
        for filename in sorted(filenames, key=str.casefold):
            if Path(filename).suffix.lower() in MEDIA_EXTENSIONS:
                yield Path(os.path.abspath(os.path.join(root, filename)))


def resolve_media_dirs(extra_dirs: list[str] | None) -> list[Path]:
    """Return the default media directory (if present) followed by the extra ones."""
    candidates: list[Path] = []
    if DEFAULT_MEDIA_DIR.is_dir():
        candidates.append(DEFAULT_MEDIA_DIR)
    for name in extra_dirs or []:
        path = Path(name).expanduser()
        if path.is_dir():
            candidates.append(path)
        else:
            log.warning("A door with no room \u2014 / media directory not found: / %s", name)
    media_dirs: list[Path] = []
    seen: set[Path] = set()
    for path in candidates:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            media_dirs.append(Path(os.path.abspath(path)))
    return media_dirs


def find_default_media(media_dirs: list[Path]) -> Path | None:
    """The first media file of the first media directory that has any."""
    for directory in media_dirs:
        for path in iter_media_files(directory):
            return path
    return None
