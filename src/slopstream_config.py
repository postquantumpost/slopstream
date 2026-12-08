"""Application configuration stored in the current working directory."""

from __future__ import annotations

import fcntl
import json
import math
import os
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Generator

from slopstream_common import DEFAULT_HEIGHT_PIXELS, DEFAULT_PORT, DEFAULT_WIDTH_PIXELS
from slopstream_control import NO_INTERFACE_TIMEOUT_SECONDS

DATA_DIR = Path("data")
CONFIG_NAME = "slopstream_config.json"


@dataclass(frozen=True)
class AppConfig:
    default_port: int = DEFAULT_PORT
    default_width_pixels: int = DEFAULT_WIDTH_PIXELS
    default_height_pixels: int = DEFAULT_HEIGHT_PIXELS
    media_directories: list[str] = field(default_factory=lambda: ["./media"])
    reconnect_timeout_seconds: float = NO_INTERFACE_TIMEOUT_SECONDS


@contextmanager
def locked_file(path: Path) -> Generator[None, None, None]:
    """Lock a stable sidecar; all cooperating readers and writers must use it."""
    with path.with_name(path.name + ".lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _validate_config(value: object) -> AppConfig:
    if not isinstance(value, dict):
        raise ValueError("config must be a JSON object")
    expected = set(asdict(AppConfig()))
    if set(value) != expected:
        raise ValueError(f"config keys must be: {', '.join(sorted(expected))}")
    port = value["default_port"]
    width = value["default_width_pixels"]
    height = value["default_height_pixels"]
    directories = value["media_directories"]
    timeout_seconds = value["reconnect_timeout_seconds"]
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError("default_port must be an integer from 0 to 65535")
    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        raise ValueError("default_width_pixels and default_height_pixels must be positive integers")
    if not isinstance(directories, list) or not all(isinstance(d, str) and d.strip() for d in directories):
        raise ValueError("media_directories must be a list of non-empty directory names")
    if (type(timeout_seconds) not in (int, float) or timeout_seconds < 0
            or timeout_seconds > threading.TIMEOUT_MAX or not math.isfinite(timeout_seconds)):
        raise ValueError(f"reconnect_timeout_seconds must be between 0 and {threading.TIMEOUT_MAX} seconds")
    return AppConfig(port, width, height, directories, timeout_seconds)


def load_config(data_dir: Path = DATA_DIR) -> AppConfig:
    """Create default configuration if absent and read it under an interprocess lock."""
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / CONFIG_NAME
    with locked_file(path):
        if not path.exists():
            temporary_path = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=data_dir, prefix=".config-", delete=False
                ) as temporary:
                    temporary_path = Path(temporary.name)
                    json.dump(asdict(AppConfig()), temporary, indent=2)
                    temporary.write("\n")
                    temporary.flush()
                    os.fsync(temporary.fileno())
                os.replace(temporary_path, path)
            finally:
                if temporary_path is not None:
                    temporary_path.unlink(missing_ok=True)
        with path.open(encoding="utf-8") as config_file:
            return _validate_config(json.load(config_file))
