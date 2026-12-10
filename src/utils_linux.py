"""Linux (POSIX) specific helpers: file locks, process pause, and the Tk wake pipe.

Import this module through utils_os, which selects the implementation
matching the running operating system.
"""

from __future__ import annotations

import fcntl
import os
import signal
import subprocess
import threading
from typing import IO, Callable

# SIGSTOP freezes a player process in place, so pause does not need a restart.
PROCESS_SUSPEND_SUPPORTED = True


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
        self._on_wake = on_wake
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

    def _handle_readable(self, fd: int, mask: int) -> None:
        try:
            while os.read(fd, 4096):
                pass
        except BlockingIOError:
            pass
        self._on_wake()
