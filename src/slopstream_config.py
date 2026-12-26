"""Application configuration stored in the current working directory."""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Generator

from slopstream_common import DEFAULT_HEIGHT_PIXELS, DEFAULT_PORT, DEFAULT_WIDTH_PIXELS, log
from slopstream_control import NO_INTERFACE_TIMEOUT_SECONDS
from utils_os import lock_file, unlock_file

DATA_DIR = Path("data")
CONFIG_NAME = "slopstream_config.json"


@dataclass(frozen=True)
class AppConfig:
    default_port: int = DEFAULT_PORT
    default_width_pixels: int = DEFAULT_WIDTH_PIXELS
    default_height_pixels: int = DEFAULT_HEIGHT_PIXELS
    media_directories: list[str] = field(default_factory=lambda: ["./media"])
    reconnect_timeout_seconds: float = NO_INTERFACE_TIMEOUT_SECONDS
    auth_password: str = ""
    auth_enforcing: bool = False
    auth_allowed_macs: list[str] = field(default_factory=list)


@contextmanager
def locked_file(path: Path) -> Generator[None, None, None]:
    """Lock a stable sidecar; all cooperating readers and writers must use it."""
    with path.with_name(path.name + ".lock").open("a", encoding="utf-8") as lock:
        lock_file(lock)
        try:
            yield
        finally:
            unlock_file(lock)


def _validate_config(value: object) -> AppConfig:
    if not isinstance(value, dict):
        raise ValueError("config must be a JSON object")
    if "xplayer_record_use_progress_bar" in value:
        value = dict(value)
        del value["xplayer_record_use_progress_bar"]
        log.warning("Obsolete config key xplayer_record_use_progress_bar is ignored; xplayer always uses Previous")
    defaults = asdict(AppConfig())
    optional = {"auth_password", "auth_enforcing", "auth_allowed_macs"}
    expected = set(defaults)
    if (set(value) - expected or expected - optional - set(value)
            or (set(value) & optional and not optional <= set(value))):
        raise ValueError(f"config keys must include: {', '.join(sorted(expected - optional))}")
    value = {**defaults, **value}
    port = value["default_port"]
    width = value["default_width_pixels"]
    height = value["default_height_pixels"]
    directories = value["media_directories"]
    timeout_seconds = value["reconnect_timeout_seconds"]
    password = value["auth_password"]
    enforcing = value["auth_enforcing"]
    allowed_macs = value["auth_allowed_macs"]
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError("default_port must be an integer from 0 to 65535")
    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        raise ValueError("default_width_pixels and default_height_pixels must be positive integers")
    if not isinstance(directories, list) or not all(isinstance(d, str) and d.strip() for d in directories):
        raise ValueError("media_directories must be a list of non-empty directory names")
    if (type(timeout_seconds) not in (int, float) or timeout_seconds < 0
            or timeout_seconds > threading.TIMEOUT_MAX or not math.isfinite(timeout_seconds)):
        raise ValueError(f"reconnect_timeout_seconds must be between 0 and {threading.TIMEOUT_MAX} seconds")
    if not isinstance(password, str) or type(enforcing) is not bool:
        raise ValueError("auth password must be a string and enforcing must be a boolean")
    try:
        password.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ValueError("auth password must be valid UTF-8") from error
    if (not isinstance(allowed_macs, list)
            or any(not isinstance(mac, str) or not re.fullmatch(r"[0-9a-f]{2}(?::[0-9a-f]{2}){5}", mac)
                   for mac in allowed_macs)
            or len(set(allowed_macs)) != len(allowed_macs)):
        raise ValueError("allowed MAC addresses must be unique lowercase colon-separated addresses")
    return AppConfig(
        port, width, height, directories, timeout_seconds, password, enforcing, allowed_macs,
    )


def save_auth_config(
    data_dir: Path, *, password: str | None = None, enforcing: bool | None = None,
    add: str | None = None, remove: str | None = None,
) -> AppConfig:
    """Update authentication settings without overwriting other config fields."""
    path = data_dir / CONFIG_NAME
    with locked_file(path):
        with path.open(encoding="utf-8") as file:
            values = json.load(file)
        current = _validate_config(values)
        allowed = set(current.auth_allowed_macs)
        if add is not None:
            allowed.add(add)
        if remove is not None:
            if remove not in allowed:
                raise ValueError("MAC address is not allowed")
            allowed.remove(remove)
        values.update(
            auth_password=current.auth_password if password is None else password,
            auth_enforcing=current.auth_enforcing if enforcing is None else enforcing,
            auth_allowed_macs=sorted(allowed),
        )
        config = _validate_config(values)
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=data_dir, prefix=".config-", delete=False
            ) as temporary:
                temporary_path = Path(temporary.name)
                json.dump(asdict(config), temporary, indent=2)
                temporary.write("\n")
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
    return config


def read_existing_config(data_dir: Path) -> AppConfig:
    """Read an existing configuration without recreating a missing file."""
    path = data_dir / CONFIG_NAME
    with locked_file(path):
        with path.open(encoding="utf-8") as file:
            return _validate_config(json.load(file))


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
