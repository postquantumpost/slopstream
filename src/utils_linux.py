"""Linux (POSIX) specific helpers: file locks, process pause, and the Tk wake pipe.

Import this module through utils_os, which selects the implementation
matching the running operating system.
"""

from __future__ import annotations

import fcntl
import io
import json
import os
import signal
import struct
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
        columns = line.split(None, 8)
        if len(columns) != 9:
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
            "client": columns[7],
            "title": columns[8],
            "detector_platform": "x11",
        })
    return windows


def desktop_window_image(window: dict[str, int | str]) -> object | None:
    """Capture one complete X11 window, including portions outside the visible desktop."""
    try:
        from PIL import Image

        result = subprocess.run(
            ["xwd", "-id", hex(int(window["handle"])), "-silent"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
            timeout=10, creationflags=NO_CONSOLE_WINDOW,
        )
        if result.returncode != 0 or len(result.stdout) < 100:
            return None
        header = struct.unpack(">25I", result.stdout[:100])
        header_size, depth = header[0], header[3]
        width, height = header[4], header[5]
        byte_order, bits_per_pixel = header[7], header[11]
        bytes_per_line, color_count = header[12], header[19]
        pixel_offset = header_size + 12 * color_count
        pixels = result.stdout[pixel_offset:pixel_offset + bytes_per_line * height]
        if depth != 24 or bits_per_pixel != 32 or len(pixels) != bytes_per_line * height:
            return None
        mode = "BGRX" if byte_order == 0 else "XBGR"
        return Image.frombytes(
            "RGB", (width, height), io.BytesIO(pixels).getvalue(), "raw", mode, bytes_per_line, 1,
        )
    except (ImportError, KeyError, OSError, ValueError, struct.error):
        return None


def click_desktop_window(
    window: dict[str, int | str], relative_x: int, relative_y: int,
) -> None:
    """Click a client-window point through XTest."""
    import ctypes

    x11 = ctypes.CDLL("libX11.so.6")
    xtest = ctypes.CDLL("libXtst.so.6")
    x11.XOpenDisplay.argtypes = []
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x11.XCloseDisplay.restype = ctypes.c_int
    x11.XFlush.argtypes = [ctypes.c_void_p]
    x11.XFlush.restype = ctypes.c_int
    display = x11.XOpenDisplay(None)
    if not display:
        raise RuntimeError("can not open the X11 display")
    try:
        x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x11.XDefaultRootWindow.restype = ctypes.c_ulong
        x11.XTranslateCoordinates.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong,
            ctypes.c_int, ctypes.c_int,
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_ulong),
        ]
        x11.XTranslateCoordinates.restype = ctypes.c_int
        xtest.XTestFakeMotionEvent.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong,
        ]
        xtest.XTestFakeButtonEvent.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong,
        ]
        child_window = ctypes.c_ulong(int(window["handle"]))
        root_window = ctypes.c_ulong(x11.XDefaultRootWindow(display))
        origin_x = ctypes.c_int()
        origin_y = ctypes.c_int()
        child_return = ctypes.c_ulong()
        if not x11.XTranslateCoordinates(
            display, child_window, root_window, 0, 0,
            ctypes.byref(origin_x), ctypes.byref(origin_y),
            ctypes.byref(child_return),
        ):
            raise RuntimeError("can not translate external-player window coordinates")
        x = origin_x.value + relative_x
        y = origin_y.value + relative_y
        xtest.XTestFakeMotionEvent(display, -1, x, y, 0)
        xtest.XTestFakeButtonEvent(display, 1, True, 0)
        xtest.XTestFakeButtonEvent(display, 1, False, 0)
        x11.XFlush(display)
    finally:
        x11.XCloseDisplay(display)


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
