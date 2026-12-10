"""Event-driven control of the desktop's default PulseAudio output (Linux).

Import DesktopVolume through slopstream_volume, which selects the
implementation matching the running operating system.
"""

from __future__ import annotations

import os
import re
import selectors
import subprocess
import threading
from collections.abc import Callable

from slopstream_common import log

VOLUME_COMMAND_TIMEOUT_SECONDS = 3


class DesktopVolume:
    """Track and adjust the default output without blocking the Tk thread."""

    def __init__(self, on_change: Callable[[int | None, str, int], None]) -> None:
        self._on_change = on_change
        self._lock = threading.Lock()
        self._pending_percent: int | None = None
        self._generation = 0
        self._stopping = False
        self._read_fd, self._write_fd = os.pipe()
        os.set_blocking(self._read_fd, False)
        os.set_blocking(self._write_fd, False)
        self._thread = threading.Thread(target=self._run, name="DesktopVolume", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def set(self, percent: int) -> int:
        with self._lock:
            self._generation += 1
            self._pending_percent = max(0, min(100, percent))
            generation = self._generation
            self._wake()
        return generation

    def close(self) -> None:
        with self._lock:
            self._stopping = True
            self._wake()
        self._thread.join()
        os.close(self._read_fd)
        os.close(self._write_fd)

    def _wake(self) -> None:
        try:
            os.write(self._write_fd, b"!")
        except BlockingIOError:
            pass

    @staticmethod
    def _pactl(*args: str) -> str:
        result = subprocess.run(
            ["pactl", *args], capture_output=True, text=True, check=True,
            timeout=VOLUME_COMMAND_TIMEOUT_SECONDS, env={**os.environ, "LC_ALL": "C"},
        )
        return result.stdout.strip()

    def _read_output(self) -> tuple[str, list[int], bool]:
        sink = self._pactl("get-default-sink")
        if not sink:
            raise ValueError("no default audio output")
        volume = self._pactl("get-sink-volume", sink)
        channels = [int(value) for value in re.findall(r"/\s*(\d+)%", volume)]
        if not channels:
            raise ValueError("could not read output volume")
        mute = self._pactl("get-sink-mute", sink)
        if mute not in ("Mute: yes", "Mute: no"):
            raise ValueError("could not read output mute state")
        return sink, channels, mute == "Mute: yes"

    def _refresh(self, percent: int | None, generation: int) -> None:
        try:
            sink, channels, muted = self._read_output()
            if percent is not None:
                loudest = max(channels)
                scaled = [round(channel * percent / loudest) if loudest else percent for channel in channels]
                self._pactl("set-sink-volume", sink, *(f"{value}%" for value in scaled))
                if muted:
                    self._pactl("set-sink-mute", sink, "0")
                sink, channels, muted = self._read_output()
            value = 0 if muted else min(100, max(channels))
            self._on_change(value, "", generation)
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            message = f"Desktop volume unavailable: {error}"
            log.warning("%s", message)
            self._on_change(None, message, generation)

    def _run(self) -> None:
        process: subprocess.Popen | None = None
        try:
            process = subprocess.Popen(
                ["pactl", "subscribe"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env={**os.environ, "LC_ALL": "C"},
            )
            assert process.stdout is not None
            os.set_blocking(process.stdout.fileno(), False)
            with selectors.DefaultSelector() as selector:
                selector.register(self._read_fd, selectors.EVENT_READ)
                selector.register(process.stdout, selectors.EVENT_READ)
                self._refresh(None, 0)
                pending_events = b""
                while True:
                    events = selector.select()
                    refresh = False
                    for key, _ in events:
                        if key.fd == self._read_fd:
                            try:
                                while os.read(self._read_fd, 4096):
                                    pass
                            except BlockingIOError:
                                pass
                        else:
                            data = os.read(process.stdout.fileno(), 4096)
                            if not data:
                                raise OSError("audio event subscription ended")
                            pending_events += data
                            lines = pending_events.split(b"\n")
                            pending_events = lines.pop()
                            refresh = refresh or any(b" on sink " in line or b" on server " in line for line in lines)
                    with self._lock:
                        if self._stopping:
                            return
                        percent = self._pending_percent
                        self._pending_percent = None
                        generation = self._generation
                    if refresh or percent is not None:
                        self._refresh(percent, generation)
        except OSError as error:
            with self._lock:
                generation = self._generation
                stopping = self._stopping
            if not stopping:
                message = f"Desktop volume unavailable: {error}"
                log.warning("%s", message)
                self._on_change(None, message, generation)
        finally:
            if process is not None:
                if process.poll() is None:
                    try:
                        process.terminate()
                    except ProcessLookupError:
                        pass
                try:
                    process.wait(timeout=VOLUME_COMMAND_TIMEOUT_SECONDS)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                if process.stdout is not None:
                    process.stdout.close()
