"""Windows specific helpers: file locks, process pause stubs, and the Tk wake socket.

Import this module through utils_os, which selects the implementation
matching the running operating system.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import msvcrt
import signal
import socket
import subprocess
import subprocess
import threading
import time
from typing import IO, Callable

# Windows has no SIGSTOP/SIGCONT; a paused player process is stopped and
# restarted at the clock position on resume instead.
PROCESS_SUSPEND_SUPPORTED = False
NO_CONSOLE_WINDOW = subprocess.CREATE_NO_WINDOW
BUTTON_HOLD_SECONDS = 0.010

_LOCKFILE_EXCLUSIVE_LOCK = 0x00000002

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


class _OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_void_p),
        ("InternalHigh", ctypes.c_void_p),
        ("Offset", ctypes.wintypes.DWORD),
        ("OffsetHigh", ctypes.wintypes.DWORD),
        ("hEvent", ctypes.wintypes.HANDLE),
    ]


_kernel32.LockFileEx.argtypes = [
    ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD, ctypes.wintypes.DWORD,
    ctypes.wintypes.DWORD, ctypes.wintypes.DWORD, ctypes.POINTER(_OVERLAPPED),
]
_kernel32.LockFileEx.restype = ctypes.wintypes.BOOL
_kernel32.UnlockFileEx.argtypes = [
    ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD,
    ctypes.wintypes.DWORD, ctypes.wintypes.DWORD, ctypes.POINTER(_OVERLAPPED),
]
_kernel32.UnlockFileEx.restype = ctypes.wintypes.BOOL


def recording_input_arguments(source: str, ffmpeg_executable: str) -> list[str]:
    """FFmpeg DirectShow input arguments for a default input or monitor device."""
    if source == "input":
        from pycaw.pycaw import AudioUtilities

        microphone = AudioUtilities.GetMicrophone()
        return ["-f", "dshow", "-i", f"audio={microphone.FriendlyName}"]
    process = subprocess.run(
        [ffmpeg_executable, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
        creationflags=NO_CONSOLE_WINDOW,
    )
    devices = []
    for line in (process.stderr or "").splitlines():
        marker = '" (audio)'
        if '  "' in line and line.strip().endswith(marker):
            devices.append(line.split('"', 2)[1])
    monitor_terms = ("stereo mix", "monitor", "loopback", "what you hear")
    for device in devices:
        if any(term in device.lower() for term in monitor_terms):
            return ["-f", "dshow", "-i", f"audio={device}"]
    raise RuntimeError("audio monitor is not available")


def desktop_windows() -> list[dict[str, int | str]]:
    """Return visible top-level Win32 window metadata."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    windows: list[dict[str, int | str]] = []

    @ctypes.WINFUNCTYPE(ctypes.wintypes.BOOL, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)
    def visit(handle, parameter):
        del parameter
        if not user32.IsWindowVisible(handle):
            return True
        length = user32.GetWindowTextLengthW(handle)
        if not length:
            return True
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(handle, buffer, len(buffer))
        process_id = ctypes.wintypes.DWORD()
        user32.GetWindowThreadProcessId(handle, ctypes.byref(process_id))
        rectangle = ctypes.wintypes.RECT()
        user32.GetWindowRect(handle, ctypes.byref(rectangle))
        windows.append({
            "handle": int(handle),
            "process_id": int(process_id.value),
            "x": int(rectangle.left),
            "y": int(rectangle.top),
            "width": int(rectangle.right - rectangle.left),
            "height": int(rectangle.bottom - rectangle.top),
            "title": buffer.value,
            "detector_platform": "win32",
        })
        return True

    user32.EnumWindows(visit, 0)
    return windows


def desktop_window_image(window: dict[str, int | str]) -> object | None:
    """Capture one Win32 window region, returning a Pillow image."""
    try:
        from PIL import ImageGrab

        x, y = int(window["x"]), int(window["y"])
        width, height = int(window["width"]), int(window["height"])
        if width <= 0 or height <= 0:
            return None
        return ImageGrab.grab(bbox=(x, y, x + width, y + height))
    except (ImportError, KeyError, OSError, ValueError):
        return None


def click_desktop_window(
    window: dict[str, int | str], relative_x: int, relative_y: int,
) -> None:
    """Send a click directly to a Win32 window without moving the pointer."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    handle = int(window["handle"])
    user32.GetWindowRect.argtypes = [ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.RECT)]
    user32.GetWindowRect.restype = ctypes.wintypes.BOOL
    user32.ScreenToClient.argtypes = [ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.POINT)]
    user32.ScreenToClient.restype = ctypes.wintypes.BOOL
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.wintypes.SHORT
    user32.PostMessageW.argtypes = [
        ctypes.wintypes.HWND, ctypes.wintypes.UINT,
        ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM,
    ]
    user32.PostMessageW.restype = ctypes.wintypes.BOOL
    rectangle = ctypes.wintypes.RECT()
    if not user32.GetWindowRect(handle, ctypes.byref(rectangle)):
        raise ctypes.WinError(ctypes.get_last_error())
    point = ctypes.wintypes.POINT(rectangle.left + relative_x, rectangle.top + relative_y)
    if not user32.ScreenToClient(handle, ctypes.byref(point)):
        raise ctypes.WinError(ctypes.get_last_error())
    position = ((point.y & 0xffff) << 16) | (point.x & 0xffff)

    def send_button(message: int, left_button_down: bool) -> None:
        state = int(left_button_down)
        for key, flag in ((0x02, 2), (0x10, 4), (0x11, 8), (0x04, 16), (0x05, 32), (0x06, 64)):
            if user32.GetAsyncKeyState(key) & 0x8000:
                state |= flag
        # Windows supplies the queued message's timestamp; PostMessage has no time argument.
        if not user32.PostMessageW(handle, message, state, position):
            raise ctypes.WinError(ctypes.get_last_error())

    send_button(0x0201, True)
    try:
        time.sleep(BUTTON_HOLD_SECONDS)
    finally:
        send_button(0x0202, False)


def type_desktop_window(window: dict[str, int | str], text: str) -> None:
    """Temporarily focus a Win32 window, replace search text, and restore focus."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    handle = int(window["handle"])
    previous_focus = user32.GetForegroundWindow()
    pointer = _window_pointer(user32)
    user32.SetForegroundWindow(handle)

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", ctypes.wintypes.WORD), ("wScan", ctypes.wintypes.WORD),
            ("dwFlags", ctypes.wintypes.DWORD), ("time", ctypes.wintypes.DWORD),
            ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulonglong)),
        ]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("ki", _KEYBDINPUT)]

    class _INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.wintypes.DWORD), ("value", _INPUTUNION)]

    def send(vk: int = 0, scan: int = 0, flags: int = 0) -> None:
        union = _INPUTUNION()
        union.ki = _KEYBDINPUT(vk, scan, flags, 0, None)
        item = _INPUT()
        item.type = 1
        item.value = union
        if user32.SendInput(1, ctypes.byref(item), ctypes.sizeof(_INPUT)) != 1:
            raise ctypes.WinError(ctypes.get_last_error())

    try:
        for vk, flags in (
            (0x11, 0), (0x4b, 0), (0x4b, 0x0002), (0x11, 0x0002),
            (0x11, 0), (0x41, 0), (0x41, 0x0002), (0x11, 0x0002),
            (0x2e, 0), (0x2e, 0x0002),
        ):
            send(vk=vk, flags=flags)
        for char in text:
            encoded = char.encode("utf-16-le", "surrogatepass")
            for offset in range(0, len(encoded), 2):
                scan = int.from_bytes(encoded[offset:offset + 2], "little")
                send(scan=scan, flags=0x0004)
                send(scan=scan, flags=0x0004 | 0x0002)
    finally:
        if previous_focus:
            user32.SetForegroundWindow(previous_focus)
        if pointer is not None:
            user32.SetCursorPos(pointer.x, pointer.y)


def dismiss_desktop_window(window: dict[str, int | str]) -> None:
    """Dismiss an external-player overlay without moving pointer or focus."""
    width = int(window["width"])
    height = int(window["height"])
    click_desktop_window(window, round(width * 0.965), round(height * 0.5))


def _window_pointer(user32: object) -> object | None:
    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    point = POINT()
    return point if user32.GetCursorPos(ctypes.byref(point)) else None


def neighbor_mac(address: str) -> str | None:
    """Look up a directly connected IPv4 or IPv6 neighbor."""
    command = (
        "Get-NetNeighbor -IPAddress '" + address + "' -ErrorAction SilentlyContinue | "
        "Where-Object { $_.State -notin @('Unreachable','Incomplete') } | "
        "Select-Object -ExpandProperty LinkLayerAddress"
    )
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True, text=True, check=True, timeout=5, creationflags=NO_CONSOLE_WINDOW,
    )
    matches = {line.strip().replace("-", ":").lower() for line in result.stdout.splitlines() if line.strip()}
    return matches.pop() if len(matches) == 1 else None


def lock_file(file: IO) -> None:
    """Take an exclusive interprocess lock on an open file; blocks until granted.

    LockFileEx blocks without polling, unlike msvcrt.locking which retries
    once a second and gives up after ten tries.
    """
    handle = msvcrt.get_osfhandle(file.fileno())
    overlapped = _OVERLAPPED()  # zeroed: lock one byte at offset 0
    if not _kernel32.LockFileEx(handle, _LOCKFILE_EXCLUSIVE_LOCK, 0, 1, 0, ctypes.byref(overlapped)):
        raise ctypes.WinError(ctypes.get_last_error())


def unlock_file(file: IO) -> None:
    """Release the lock taken by lock_file."""
    handle = msvcrt.get_osfhandle(file.fileno())
    overlapped = _OVERLAPPED()
    if not _kernel32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(overlapped)):
        raise ctypes.WinError(ctypes.get_last_error())


def suspend_process(process: subprocess.Popen) -> None:
    """Never called: PROCESS_SUSPEND_SUPPORTED is False on Windows."""
    raise RuntimeError("process suspension is not supported on Windows")


def resume_process(process: subprocess.Popen) -> None:
    """Never called: PROCESS_SUSPEND_SUPPORTED is False on Windows."""
    raise RuntimeError("process suspension is not supported on Windows")


class TkWaker:
    """Wakes the Tk event loop from any thread through a loopback socket pair.

    Windows Tk has no createfilehandler, but Tcl itself can watch a socket
    channel with fileevent. Tcl holds the receiving end; wake() sends one byte
    on the Python end, which is a plain non-blocking socket write, so no Tk or
    Tcl call is ever made from another thread (such calls block forever once
    the Tk event loop has exited). install_signal_wakeup makes arriving
    signals send to the socket as well, so Ctrl+C wakes Tk too.
    """

    def __init__(self, root: object, tk_module: object, on_wake: Callable[[], None]) -> None:
        self._root = root
        self._on_wake: Callable[[], None] | None = on_wake
        self._lock = threading.Lock()  # guards _send_socket
        self._previous_wakeup_fd: int | None = None
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            port = listener.getsockname()[1]
            # Tcl connects its own channel to the listener; Tk then watches it.
            self._channel = str(root.tk.call("socket", "127.0.0.1", str(port)))
            send_socket, _address = listener.accept()
        send_socket.setblocking(False)
        self._send_socket: socket.socket | None = send_socket
        root.tk.call("fconfigure", self._channel, "-blocking", "0", "-translation", "binary")
        self._command = root.register(self._handle_readable)
        root.tk.call("fileevent", self._channel, "readable", self._command)

    def wake(self) -> None:
        """Ask the Tk thread to run the wake callback; safe from any thread, never blocks."""
        with self._lock:
            if self._send_socket is None:
                return
            try:
                self._send_socket.send(b"!")
            except (BlockingIOError, OSError):
                pass  # buffer full means a wakeup is already pending; closed means Tk is gone

    def install_signal_wakeup(self) -> None:
        """Make arriving signals wake Tk; call on the main thread."""
        assert self._send_socket is not None
        self._previous_wakeup_fd = signal.set_wakeup_fd(
            self._send_socket.fileno(), warn_on_full_buffer=False
        )

    def restore_signal_wakeup(self) -> None:
        if self._previous_wakeup_fd is not None:
            signal.set_wakeup_fd(self._previous_wakeup_fd)
            self._previous_wakeup_fd = None

    def close(self) -> None:
        """Release the sockets; call on the Tk thread before the root is destroyed."""
        with self._lock:
            send_socket = self._send_socket
            self._send_socket = None
        try:
            self._root.tk.call("fileevent", self._channel, "readable", "")
            self._root.tk.call("close", self._channel)
            self._root.deletecommand(self._command)
        except Exception:
            pass  # the Tk interpreter is already shutting down
        if send_socket is not None:
            send_socket.close()
        self._on_wake = None

    def _handle_readable(self) -> None:
        self._root.tk.call("read", self._channel)  # drain every pending wake byte
        if self._on_wake is not None:
            self._on_wake()
