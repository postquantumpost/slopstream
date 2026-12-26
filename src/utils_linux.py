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
import sys
import threading
import time
from pathlib import Path
from typing import IO, Callable

# SIGSTOP freezes a player process in place, so pause does not need a restart.
PROCESS_SUSPEND_SUPPORTED = True
NO_CONSOLE_WINDOW = 0
BUTTON_HOLD_SECONDS = 0.010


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
    """Send a click directly to an X11 client window without moving the pointer."""
    import ctypes

    x11 = ctypes.CDLL("libX11.so.6")
    ulong = ctypes.c_ulong

    class XButtonEvent(ctypes.Structure):
        _fields_ = [
            ("type", ctypes.c_int),
            ("serial", ulong),
            ("send_event", ctypes.c_int),
            ("display", ctypes.c_void_p),
            ("window", ulong),
            ("root", ulong),
            ("subwindow", ulong),
            ("time", ulong),
            ("x", ctypes.c_int),
            ("y", ctypes.c_int),
            ("x_root", ctypes.c_int),
            ("y_root", ctypes.c_int),
            ("state", ctypes.c_uint),
            ("button", ctypes.c_uint),
            ("same_screen", ctypes.c_int),
        ]

    class XPropertyEvent(ctypes.Structure):
        _fields_ = [
            ("type", ctypes.c_int), ("serial", ulong), ("send_event", ctypes.c_int),
            ("display", ctypes.c_void_p), ("window", ulong), ("atom", ulong),
            ("time", ulong), ("state", ctypes.c_int),
        ]

    class XEvent(ctypes.Union):
        _fields_ = [
            ("xbutton", XButtonEvent), ("xproperty", XPropertyEvent),
            ("pad", ctypes.c_long * 24),
        ]

    x11.XOpenDisplay.argtypes = []
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x11.XCloseDisplay.restype = ctypes.c_int
    x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x11.XSync.restype = ctypes.c_int
    display = x11.XOpenDisplay(None)
    if not display:
        raise RuntimeError("can not open the X11 display")
    time_window = 0
    try:
        x11.XGetGeometry.argtypes = [
            ctypes.c_void_p, ulong, ctypes.POINTER(ulong),
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint),
            ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint),
        ]
        x11.XGetGeometry.restype = ctypes.c_int
        x11.XTranslateCoordinates.argtypes = [
            ctypes.c_void_p, ulong, ulong, ctypes.c_int, ctypes.c_int,
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ulong),
        ]
        x11.XTranslateCoordinates.restype = ctypes.c_int
        x11.XQueryPointer.argtypes = [
            ctypes.c_void_p, ulong, ctypes.POINTER(ulong), ctypes.POINTER(ulong),
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_uint),
        ]
        x11.XQueryPointer.restype = ctypes.c_int
        x11.XCreateSimpleWindow.argtypes = [
            ctypes.c_void_p, ulong, ctypes.c_int, ctypes.c_int,
            ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ulong, ulong,
        ]
        x11.XCreateSimpleWindow.restype = ulong
        x11.XDestroyWindow.argtypes = [ctypes.c_void_p, ulong]
        x11.XSelectInput.argtypes = [ctypes.c_void_p, ulong, ctypes.c_long]
        x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        x11.XInternAtom.restype = ulong
        x11.XChangeProperty.argtypes = [
            ctypes.c_void_p, ulong, ulong, ulong, ctypes.c_int, ctypes.c_int,
            ctypes.POINTER(ctypes.c_ubyte), ctypes.c_int,
        ]
        x11.XWindowEvent.argtypes = [
            ctypes.c_void_p, ulong, ctypes.c_long, ctypes.POINTER(XEvent),
        ]
        x11.XSendEvent.argtypes = [
            ctypes.c_void_p, ulong, ctypes.c_int, ctypes.c_long,
            ctypes.POINTER(XEvent),
        ]
        x11.XSendEvent.restype = ctypes.c_int
        client = ulong(int(window["handle"]))
        root = ulong()
        x, y = ctypes.c_int(), ctypes.c_int()
        width, height, border, depth = (ctypes.c_uint() for _ in range(4))
        if not x11.XGetGeometry(
            display, client, ctypes.byref(root), ctypes.byref(x), ctypes.byref(y),
            ctypes.byref(width), ctypes.byref(height), ctypes.byref(border), ctypes.byref(depth),
        ):
            raise RuntimeError("could not get the external-player window geometry")
        time_window = x11.XCreateSimpleWindow(display, root, 0, 0, 1, 1, 0, 0, 0)
        if not time_window:
            raise RuntimeError("could not create the X11 timestamp window")
        property_mask = 1 << 22
        x11.XSelectInput(display, time_window, property_mask)
        timestamp_atom = x11.XInternAtom(display, b"_SLOPSTREAM_CLICK_TIME", 0)
        if not timestamp_atom:
            raise RuntimeError("could not create the X11 timestamp atom")
        timestamp_data = (ctypes.c_ubyte * 1)(0)

        def send_button(event_type: int, mask: int) -> None:
            root_x, root_y = ctypes.c_int(), ctypes.c_int()
            child = ulong()
            if not x11.XTranslateCoordinates(
                display, client, root, relative_x, relative_y,
                ctypes.byref(root_x), ctypes.byref(root_y), ctypes.byref(child),
            ):
                raise RuntimeError("could not translate the external-player click coordinates")
            returned_root, returned_child = ulong(), ulong()
            pointer_x, pointer_y, client_x, client_y = (ctypes.c_int() for _ in range(4))
            state = ctypes.c_uint()
            if not x11.XQueryPointer(
                display, root, ctypes.byref(returned_root), ctypes.byref(returned_child),
                ctypes.byref(pointer_x), ctypes.byref(pointer_y),
                ctypes.byref(client_x), ctypes.byref(client_y), ctypes.byref(state),
            ):
                raise RuntimeError("could not read the X11 pointer modifier state")
            # An event on our own unmapped window gives a timestamp in the X server's clock.
            x11.XChangeProperty(display, time_window, timestamp_atom, 31, 8, 0, timestamp_data, 1)
            timestamp_event = XEvent()
            x11.XWindowEvent(display, time_window, property_mask, ctypes.byref(timestamp_event))
            if timestamp_event.xproperty.type != 28 or timestamp_event.xproperty.atom != timestamp_atom:
                raise RuntimeError("could not obtain an X11 event timestamp")
            button_state = state.value & ~(1 << 8)
            if event_type == 5:
                button_state |= 1 << 8
            event = XEvent()
            # XSendEvent's server-side delivery fills the recipient's sequence number.
            event.xbutton = XButtonEvent(
                event_type, 0, 1, display, client, root, 0, timestamp_event.xproperty.time,
                relative_x, relative_y, root_x.value, root_y.value, button_state, 1, 1,
            )
            if not x11.XSendEvent(display, client, 1, mask, ctypes.byref(event)):
                raise RuntimeError("could not send the external-player button event")

        send_button(4, 1 << 2)
        try:
            x11.XSync(display, 0)
            time.sleep(BUTTON_HOLD_SECONDS)
        finally:
            send_button(5, 1 << 3)
            x11.XSync(display, 0)
    finally:
        if time_window:
            x11.XDestroyWindow(display, time_window)
        x11.XCloseDisplay(display)


def type_desktop_window(window: dict[str, int | str], text: str) -> None:
    """Run temporary-focus X11 typing in a clean child process."""
    script = (
        "import json,sys;"
        f"sys.path.insert(0,{str(Path(__file__).resolve().parent)!r});"
        "from utils_linux import _type_desktop_window_child;"
        "value=json.load(sys.stdin);"
        "_type_desktop_window_child(value['window'],value['text'])"
    )
    try:
        result = subprocess.run(
            [sys.executable, "-c", script],
            input=json.dumps({"window": window, "text": text}),
            capture_output=True, text=True, check=False, timeout=10,
            creationflags=NO_CONSOLE_WINDOW,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("external-player typing timed out") from error
    if result.returncode:
        raise RuntimeError(
            result.stderr.strip() or f"external-player typing failed ({result.returncode})",
        )


def dismiss_desktop_window(window: dict[str, int | str]) -> None:
    """Dismiss an external-player overlay without moving pointer or focus."""
    width = int(window["width"])
    height = int(window["height"])
    click_desktop_window(window, round(width * 0.965), round(height * 0.5))


def _type_desktop_window_child(window: dict[str, int | str], text: str) -> None:
    """Temporarily focus an X11 window, replace search text, and restore focus."""
    if any(ord(char) > 0x7e or ord(char) < 0x20 for char in text):
        raise ValueError("xplayer search currently supports printable ASCII text")
    import ctypes

    x11 = ctypes.CDLL("libX11.so.6")
    xtst = ctypes.CDLL("libXtst.so.6")
    display = x11.XOpenDisplay(None)
    if not display:
        raise RuntimeError("can not open the X11 display")
    ulong = ctypes.c_ulong
    x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ulong]
    x11.XKeysymToKeycode.restype = ctypes.c_ubyte
    x11.XFlush.argtypes = [ctypes.c_void_p]
    x11.XGetInputFocus.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ulong), ctypes.POINTER(ctypes.c_int),
    ]
    x11.XSetInputFocus.argtypes = [ctypes.c_void_p, ulong, ctypes.c_int, ulong]
    x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    x11.XDefaultRootWindow.restype = ulong
    x11.XQueryPointer.argtypes = [
        ctypes.c_void_p, ulong, ctypes.POINTER(ulong), ctypes.POINTER(ulong),
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_uint),
    ]
    x11.XQueryPointer.restype = ctypes.c_int
    x11.XWarpPointer.argtypes = [
        ctypes.c_void_p, ulong, ulong, ctypes.c_int, ctypes.c_int,
        ctypes.c_uint, ctypes.c_uint, ctypes.c_int, ctypes.c_int,
    ]
    xtst.XTestFakeKeyEvent.argtypes = [
        ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ulong,
    ]
    shifted = {
        "~": "`", "!": "1", "@": "2", "#": "3", "$": "4", "%": "5",
        "^": "6", "&": "7", "*": "8", "(": "9", ")": "0", "_": "-",
        "+": "=", "{": "[", "}": "]", "|": "\\", ":": ";", '"': "'",
        "<": ",", ">": ".", "?": "/",
    }
    try:
        previous_focus = ulong()
        revert_to = ctypes.c_int()
        x11.XGetInputFocus(display, ctypes.byref(previous_focus), ctypes.byref(revert_to))
        root = x11.XDefaultRootWindow(display)
        root_return = ulong()
        child_return = ulong()
        root_x = ctypes.c_int()
        root_y = ctypes.c_int()
        child_x = ctypes.c_int()
        child_y = ctypes.c_int()
        mask = ctypes.c_uint()
        pointer_saved = bool(x11.XQueryPointer(
            display, root, ctypes.byref(root_return), ctypes.byref(child_return),
            ctypes.byref(root_x), ctypes.byref(root_y),
            ctypes.byref(child_x), ctypes.byref(child_y), ctypes.byref(mask),
        ))

        def key(keysym: int, down: bool) -> None:
            keycode = x11.XKeysymToKeycode(display, ulong(keysym))
            if not keycode:
                raise ValueError("xplayer search text contains an unsupported key")
            if not xtst.XTestFakeKeyEvent(display, keycode, int(down), 0):
                raise RuntimeError("could not send an external-player key event")

        def chord(first: int, second: int) -> None:
            key(first, True)
            key(second, True)
            key(second, False)
            key(first, False)

        x11.XSetInputFocus(display, ulong(int(window["handle"])), 2, 0)
        try:
            x11.XFlush(display)
            time.sleep(0.1)
            chord(0xffe3, ord("k"))
            time.sleep(0.2)
            chord(0xffe3, ord("a"))
            key(0xffff, True)
            key(0xffff, False)
            for char in text:
                use_shift = char.isupper() or char in shifted
                keysym = ord(shifted.get(char, char.lower() if char.isupper() else char))
                if use_shift:
                    key(0xffe1, True)
                key(keysym, True)
                key(keysym, False)
                if use_shift:
                    key(0xffe1, False)
            x11.XFlush(display)
        finally:
            x11.XSetInputFocus(display, previous_focus, revert_to.value, 0)
            if pointer_saved:
                x11.XWarpPointer(
                    display, 0, root, 0, 0, 0, 0, root_x.value, root_y.value,
                )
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
