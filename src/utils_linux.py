"""Linux (POSIX) specific helpers: file locks, process pause, and the Tk wake pipe.

Import this module through utils_os, which selects the implementation
matching the running operating system.
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import threading
from typing import IO, Callable

# SIGSTOP freezes a player process in place, so pause does not need a restart.
PROCESS_SUSPEND_SUPPORTED = True
NO_CONSOLE_WINDOW = 0


def desktop_windows() -> list[dict[str, int | str]]:
    """Return visible X11 window metadata from the window manager."""
    try:
        result = subprocess.run(
            ["wmctrl", "-l", "-p", "-G"], capture_output=True, text=True, check=False,
            timeout=5, creationflags=NO_CONSOLE_WINDOW,
        )
    except OSError:
        return []
    windows = []
    if result.returncode != 0:
        return windows
    for line in result.stdout.splitlines():
        columns = line.split(None, 7)
        if len(columns) != 8:
            continue
        try:
            handle = int(columns[0], 16)
            process_id = int(columns[2])
            x, y, width, height = (int(value) for value in columns[3:7])
        except ValueError:
            continue
        windows.append({
            "handle": handle,
            "process_id": process_id,
            "x": x,
            "y": y,
            "width": width,
            "height": height,
            "title": columns[7],
            "detector_platform": "x11",
        })
    return windows


def desktop_window_image(window: dict[str, int | str]) -> object | None:
    """Capture one X11 window region, returning a Pillow image."""
    try:
        from PIL import ImageGrab

        x, y = int(window["x"]), int(window["y"])
        width, height = int(window["width"]), int(window["height"])
        if width <= 0 or height <= 0:
            return None
        return ImageGrab.grab(bbox=(x, y, x + width, y + height), xdisplay="")
    except (ImportError, KeyError, OSError, ValueError):
        return None


def recording_input_arguments(source: str, ffmpeg_executable: str) -> list[str]:
    """FFmpeg input arguments for the PulseAudio default input or monitor."""
    del ffmpeg_executable
    device = "default" if source == "input" else "@DEFAULT_MONITOR@"
    return ["-f", "pulse", "-i", device]


def neighbor_mac(address: str) -> str | None:
    """Look up a directly connected IPv4 or IPv6 neighbor."""
    result = subprocess.run(
        ["ip", "-j", "neighbour", "show", "to", address],
        capture_output=True, text=True, check=True, timeout=3,
    )
    entries = json.loads(result.stdout)
    matches = {entry["lladdr"].lower() for entry in entries
               if entry.get("dst", "").split("%", 1)[0] == address and entry.get("lladdr")
               and not set(entry.get("state", [])) & {"FAILED", "INCOMPLETE"}}
    return matches.pop() if len(matches) == 1 else None


def lock_file(file: IO) -> None:
    """Take an exclusive interprocess lock on an open file; blocks until granted."""
    fcntl.flock(file.fileno(), fcntl.LOCK_EX)


def unlock_file(file: IO) -> None:
    """Release the lock taken by lock_file."""
    fcntl.flock(file.fileno(), fcntl.LOCK_UN)


def suspend_process(process: subprocess.Popen) -> None:
    """Freeze the process in place; resume_process continues it later."""
    process.send_signal(signal.SIGSTOP)


def resume_process(process: subprocess.Popen) -> None:
    """Continue a process frozen by suspend_process (a stopped process can not act on SIGTERM)."""
    process.send_signal(signal.SIGCONT)


class TkWaker:
    """Wakes the Tk event loop from any thread through a pipe that Tk watches.

    Tk blocks in C while waiting for events, so Python code on other threads
    (and Python signal handlers) could not reach the Tk thread without it.
    install_signal_wakeup makes arriving signals write to the pipe as well.
    """

    def __init__(self, root: object, tk_module: object, on_wake: Callable[[], None]) -> None:
        self._root = root
        self._on_wake: Callable[[], None] | None = on_wake
        self._lock = threading.Lock()  # guards the pipe descriptors
        read_fd, write_fd = os.pipe()
        os.set_blocking(read_fd, False)
        os.set_blocking(write_fd, False)
        self._read_fd: int | None = read_fd
        self._write_fd: int | None = write_fd
        self._previous_wakeup_fd: int | None = None
        root.tk.createfilehandler(read_fd, tk_module.READABLE, self._handle_readable)

    def wake(self) -> None:
        """Ask the Tk thread to run the wake callback; safe from any thread."""
        with self._lock:
            if self._write_fd is None:
                return
            try:
                os.write(self._write_fd, b"!")
            except BlockingIOError:
                pass  # the pipe is full, so a wakeup is already pending

    def install_signal_wakeup(self) -> None:
        """Make arriving signals wake Tk; call on the main thread."""
        self._previous_wakeup_fd = signal.set_wakeup_fd(self._write_fd, warn_on_full_buffer=False)

    def restore_signal_wakeup(self) -> None:
        if self._previous_wakeup_fd is not None:
            signal.set_wakeup_fd(self._previous_wakeup_fd)
            self._previous_wakeup_fd = None

    def close(self) -> None:
        """Release the pipe; call on the Tk thread before the root is destroyed."""
        with self._lock:
            read_fd, write_fd = self._read_fd, self._write_fd
            self._read_fd = self._write_fd = None
        if read_fd is not None:
            self._root.tk.deletefilehandler(read_fd)
            os.close(read_fd)
        if write_fd is not None:
            os.close(write_fd)
        self._on_wake = None

    def _handle_readable(self, fd: int, mask: int) -> None:
        try:
            while os.read(fd, 4096):
                pass
        except BlockingIOError:
            pass
        if self._on_wake is not None:
            self._on_wake()
