#!/usr/bin/env python3
"""slopstream - yet another media player application.

Thread layout:
    1. DesktopUI      - local Tk desktop interface (runs on the main thread).
    2. WebUI          - HTTP server for the web interface (all network interfaces).
    3. ControlCenter  - command and control; every user interface action is a method.
    4. MediaPlayer    - generic media player; delegates to a media type specific backend.

Control flows down:  UI -> ControlCenter -> MediaPlayer -> backend (audio/video).
Status flows up:     backend -> MediaPlayer -> ControlCenter -> every UI listener.

The backend keeps the playback clock. Audio follows that clock in two places:
the desktop speakers (an ffplay process, only while the desktop UI is open) and
every connected web browser (an HTML audio element fed from this web server).
"""

from __future__ import annotations

import abc
import argparse
import collections
import dataclasses
import json
import logging
import mimetypes
import os
import queue
import select
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Iterator

__version__ = "1.0.0.0"

APP_NAME = "slopstream"
DEFAULT_PORT = 61616
DEFAULT_WIDTH_PIXELS = 640
DEFAULT_HEIGHT_PIXELS = 480
DEFAULT_MEDIA_DIR = Path("./media")

AUDIO_EXTENSIONS = frozenset({".mp3", ".wav", ".ogg", ".oga", ".flac", ".m4a", ".aac", ".opus", ".wma"})
VIDEO_EXTENSIONS = frozenset({".mp4", ".m4v", ".mkv", ".webm", ".avi", ".mov", ".mpg", ".mpeg", ".wmv"})
MEDIA_EXTENSIONS = AUDIO_EXTENSIONS | VIDEO_EXTENSIONS

# Player controls shown by every user interface, in display order.
CONTROL_ACTIONS = ("play", "pause", "stop")
# Interface buttons on the title line, in display order from left to right.
# "quit" closes only the interface it is clicked in; "quit_all" exits the application.
INTERFACE_ACTIONS = ("quit", "quit_all")
# Button labels with their icons, shared by every user interface.
BUTTON_LABELS = {
    "play": "\u25b6 play",
    "pause": "\u23f8 pause",
    "stop": "\u23f9 stop",
    "quit": "\u2715 quit",
    "quit_all": "\u23fb quit all",
}

STATE_NO_MEDIA = "no media"
STATE_STOPPED = "stopped"
STATE_PLAYING = "playing"
STATE_PAUSED = "paused"

# The control button that is highlighted for each player state.
ACTIVE_CONTROL_FOR_STATE = {STATE_PLAYING: "play", STATE_PAUSED: "pause", STATE_STOPPED: "stop"}

STOP_TIMEOUT_SECONDS = 2.0  # seconds to wait for a player process to exit after SIGTERM
PROBE_TIMEOUT_SECONDS = 10.0  # seconds to wait for ffprobe to report a media duration
NO_INTERFACE_TIMEOUT_SECONDS = 60.0  # seconds without any interface before stopping and exiting
SSE_KEEPALIVE_SECONDS = 15.0  # seconds between keepalive comments on idle event streams
SSE_CLIENT_QUEUE_SIZE = 32  # pending status messages per web client before dropping old ones
MEDIA_CHUNK_BYTES = 64 * 1024  # bytes per write when sending a media file to a browser

log = logging.getLogger(APP_NAME)


class UnsupportedActionError(Exception):
    """Raised when a media backend can not perform the requested action."""


# --------------------------------------------------------------------------- status


@dataclasses.dataclass(frozen=True)
class PlayerStatus:
    """Immutable snapshot of the player state that travels up to the interfaces."""

    state: str = STATE_NO_MEDIA
    media_name: str = ""
    media_path: str = ""
    media_id: int = 0  # changes every time a media file is opened
    message: str = ""
    position_seconds: float = 0.0  # seconds into the media at position_monotonic_seconds
    position_monotonic_seconds: float = 0.0  # time.monotonic() seconds when position_seconds was measured
    duration_seconds: float | None = None  # seconds; None when unknown

    def current_position_seconds(self) -> float:
        """Seconds into the media right now."""
        if self.state != STATE_PLAYING:
            return self.position_seconds
        elapsed_seconds = max(0.0, time.monotonic() - self.position_monotonic_seconds)
        position_seconds = self.position_seconds + elapsed_seconds
        if self.duration_seconds is not None:
            position_seconds = min(position_seconds, self.duration_seconds)
        return position_seconds

    def media_url(self) -> str:
        if not self.media_path:
            return ""
        return f"/media/{self.media_id}/{urllib.parse.quote(Path(self.media_path).name)}"

    def status_text(self) -> str:
        return f"{self.state} \u2014 {self.message}" if self.message else self.state

    def to_dict(self) -> dict:
        """Everything a user interface needs to render, so all interfaces look the same."""
        return {
            "app_name": APP_NAME,
            "version": __version__,
            "version_text": f"version {__version__}",
            "state": self.state,
            "media_name": self.media_name,
            "media_path": self.media_path,
            "media_url": self.media_url(),
            "display_media_name": self.media_name or "(no media)",
            "display_media_path": self.media_path or "",
            "position_seconds": self.current_position_seconds(),
            "duration_seconds": self.duration_seconds,
            "message": self.message,
            "status_text": self.status_text(),
            "controls": list(CONTROL_ACTIONS),
            "interface_controls": list(INTERFACE_ACTIONS),
            "button_labels": dict(BUTTON_LABELS),
            "active_control": ACTIVE_CONTROL_FOR_STATE.get(self.state, ""),
        }


StatusListener = Callable[[PlayerStatus], None]

# --------------------------------------------------------------------------- media discovery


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


# --------------------------------------------------------------------------- media player interface


class MediaPlayerInterface(abc.ABC):
    """Actions that can be performed to play or record audio, video, or video with audio.

    The generic MediaPlayer and every media type specific backend implement this.
    """

    @abc.abstractmethod
    def open(self, path: Path) -> None:
        """Load a media file in the stopped state."""

    @abc.abstractmethod
    def play(self) -> None:
        """Start playing, or resume when paused."""

    @abc.abstractmethod
    def pause(self) -> None:
        """Pause playback. Does nothing unless playing."""

    @abc.abstractmethod
    def stop(self) -> None:
        """Stop playback and return to the start of the media."""

    @abc.abstractmethod
    def record(self, output_path: Path) -> None:
        """Record into output_path."""

    @abc.abstractmethod
    def set_desktop_output(self, enabled: bool) -> None:
        """Send audio (and video) to the local desktop, or stop sending it."""

    @abc.abstractmethod
    def close(self) -> None:
        """Release every resource held."""


@dataclasses.dataclass(frozen=True)
class BackendEvents:
    """How a backend talks to the generic player.

    report(state, message, position_seconds, position_monotonic_seconds, duration_seconds)
        publishes the backend status; call it on the player thread only.
    post(function) runs function on the player thread; safe from any thread.
    """

    report: Callable[[str, str, float, float, "float | None"], None]
    post: Callable[[Callable[[], None]], None]


class MediaBackend(MediaPlayerInterface):
    """Media type specific player base. Every method runs on the player thread.

    The backend owns the playback clock. While desktop output is enabled an ffplay
    process plays from the clock position; pausing uses SIGSTOP/SIGCONT on it.
    A watcher thread waits for ffplay and posts its exit back to the player thread.
    """

    kind = "media"
    player_executable = "ffplay"
    probe_executable = "ffprobe"

    def __init__(self, events: BackendEvents, width_pixels: int, height_pixels: int) -> None:
        self._events = events
        self._width_pixels = width_pixels
        self._height_pixels = height_pixels
        self._path: Path | None = None
        self._state = STATE_NO_MEDIA
        self._duration_seconds: float | None = None  # seconds; None when unknown
        self._position_seconds = 0.0  # seconds into the media when the clock last started or stopped
        self._started_monotonic_seconds: float | None = None  # time.monotonic() seconds; set only while playing
        self._desktop_output = False
        self._process: subprocess.Popen | None = None
        self._process_paused = False
        self._watcher: threading.Thread | None = None

    # media type customization
    def player_arguments(self, path: Path) -> list[str]:
        """Extra ffplay arguments for this media type."""
        return []

    def probe_duration_seconds(self, path: Path) -> float | None:
        """Media duration in seconds, or None when it can not be determined."""
        command = [
            self.probe_executable, "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", "--", str(path),
        ]
        try:
            result = subprocess.run(
                command, stdin=subprocess.DEVNULL, capture_output=True, timeout=PROBE_TIMEOUT_SECONDS, check=False
            )
            return float(result.stdout.decode("utf-8", errors="replace").strip())
        except (OSError, subprocess.TimeoutExpired, ValueError):
            log.warning("Length unknown / %s could not measure it / %s", self.probe_executable, path)
            return None

    # clock
    def position_seconds(self) -> float:
        if self._started_monotonic_seconds is None:
            return self._position_seconds
        position_seconds = self._position_seconds + time.monotonic() - self._started_monotonic_seconds
        if self._duration_seconds is not None:
            position_seconds = min(position_seconds, self._duration_seconds)
        return position_seconds

    def seconds_until_end(self) -> float | None:
        """Seconds until the media ends, or None when not playing or the length is unknown."""
        if self._state != STATE_PLAYING or self._duration_seconds is None:
            return None
        return max(0.0, self._duration_seconds - self.position_seconds())

    def reached_end(self) -> None:
        self._stop_desktop()
        self._set_stopped()
        self._report("finished")

    # MediaPlayerInterface
    def open(self, path: Path) -> None:
        self._stop_desktop()
        self._path = path
        self._duration_seconds = self.probe_duration_seconds(path)
        self._set_stopped()
        self._report()

    def play(self) -> None:
        if self._path is None:
            self._report("nothing is open")
            return
        if self._state == STATE_PLAYING:
            return
        message = ""
        if self._process is not None and self._process_paused:
            self._process.send_signal(signal.SIGCONT)
            self._process_paused = False
        elif self._desktop_output:
            message = self._start_desktop()
        self._started_monotonic_seconds = time.monotonic()
        self._state = STATE_PLAYING
        self._report(message)

    def pause(self) -> None:
        if self._state != STATE_PLAYING:
            return
        self._position_seconds = self.position_seconds()
        self._started_monotonic_seconds = None
        if self._process is not None and not self._process_paused:
            self._process.send_signal(signal.SIGSTOP)
            self._process_paused = True
        self._state = STATE_PAUSED
        self._report()

    def stop(self) -> None:
        self._stop_desktop()
        if self._path is not None:
            self._set_stopped()
        self._report()

    def record(self, output_path: Path) -> None:
        raise UnsupportedActionError(f"recording is not supported for {self.kind} yet")

    def set_desktop_output(self, enabled: bool) -> None:
        if enabled == self._desktop_output:
            return
        self._desktop_output = enabled
        if not enabled:
            self._stop_desktop()
        elif self._state == STATE_PLAYING:
            message = self._start_desktop()
            if message:
                self._report(message)

    def close(self) -> None:
        self._stop_desktop()

    # helpers
    def _set_stopped(self) -> None:
        self._state = STATE_STOPPED
        self._position_seconds = 0.0
        self._started_monotonic_seconds = None

    def _report(self, message: str = "") -> None:
        self._events.report(
            self._state, message, self.position_seconds(), time.monotonic(), self._duration_seconds
        )

    def _start_desktop(self) -> str:
        """Start ffplay at the clock position; returns an error message or ''."""
        assert self._path is not None
        command = [self.player_executable, "-hide_banner", "-loglevel", "error", "-autoexit"]
        start_seconds = self.position_seconds()
        if start_seconds > 0:
            command += ["-ss", f"{start_seconds:.3f}"]
        command += self.player_arguments(self._path) + ["--", str(self._path)]
        try:
            process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
            )
        except FileNotFoundError:
            return f"The speakers wait / {self.player_executable} not found on PATH / install FFmpeg, friend"
        watcher = threading.Thread(target=self._watch, args=(process,), name=f"{self.kind}-watch", daemon=True)
        self._process, self._process_paused, self._watcher = process, False, watcher
        watcher.start()
        return ""

    def _stop_desktop(self) -> None:
        process, watcher, paused = self._process, self._watcher, self._process_paused
        self._process, self._watcher, self._process_paused = None, None, False
        if process is None:
            return
        try:
            process.terminate()
            if paused:
                process.send_signal(signal.SIGCONT)  # a stopped process can not act on SIGTERM
        except ProcessLookupError:
            pass
        if watcher is not None:
            watcher.join(STOP_TIMEOUT_SECONDS)
            if watcher.is_alive():
                process.kill()
                watcher.join()

    def _watch(self, process: subprocess.Popen) -> None:
        """Watcher thread: wait for ffplay, then hand the result to the player thread."""
        _, stderr_bytes = process.communicate()
        self._events.post(lambda: self._desktop_exited(process, stderr_bytes))

    def _desktop_exited(self, process: subprocess.Popen, stderr_bytes: bytes) -> None:
        if process is not self._process:
            return  # _stop_desktop() took care of it
        self._process, self._watcher, self._process_paused = None, None, False
        if process.returncode == 0:
            if self._state == STATE_PLAYING and self._duration_seconds is None:
                self.reached_end()  # without a known length, ffplay finishing is the end
            return
        lines = stderr_bytes.decode("utf-8", errors="replace").strip().splitlines()
        detail = lines[-1] if lines else "no details"
        self._report(f"The speakers stumbled / {self.player_executable} exit code {process.returncode} / {detail}")


class AudioBackend(MediaBackend):
    """Audio only media."""

    kind = "audio"

    def player_arguments(self, path: Path) -> list[str]:
        return ["-nodisp"]


class VideoBackend(MediaBackend):
    """Video, or video with audio."""

    kind = "video"

    def player_arguments(self, path: Path) -> list[str]:
        return [
            "-x", str(self._width_pixels),
            "-y", str(self._height_pixels),
            "-window_title", f"{APP_NAME}: {path.stem}",
        ]


BackendFactory = Callable[[Path, BackendEvents, int, int], MediaBackend]


def default_backend_factory(
    path: Path, events: BackendEvents, width_pixels: int, height_pixels: int
) -> MediaBackend:
    """Pick the media type specific backend for path."""
    backend_class = VideoBackend if path.suffix.lower() in VIDEO_EXTENSIONS else AudioBackend
    return backend_class(events, width_pixels, height_pixels)


class MediaPlayer(MediaPlayerInterface):
    """Generic media player running on its own thread.

    Public methods only queue commands, so they are safe to call from any thread.
    The player thread forwards them to the media type specific backend and wakes
    up on its own when the playing media reaches its end.
    """

    def __init__(
        self,
        on_status: StatusListener,
        width_pixels: int = DEFAULT_WIDTH_PIXELS,
        height_pixels: int = DEFAULT_HEIGHT_PIXELS,
        backend_factory: BackendFactory = default_backend_factory,
    ) -> None:
        self._on_status = on_status
        self._width_pixels = width_pixels
        self._height_pixels = height_pixels
        self._backend_factory = backend_factory
        self._commands: queue.Queue = queue.Queue()
        self._lock = threading.Lock()  # guards _status
        self._status = PlayerStatus()
        self._backend: MediaBackend | None = None  # player thread only
        self._desktop_output = False  # player thread only
        self._next_media_id = 1  # player thread only
        self._events = BackendEvents(report=self._backend_report, post=self._post)
        self._thread = threading.Thread(target=self._run, name="MediaPlayer")

    def start(self) -> None:
        self._thread.start()

    def shutdown(self) -> None:
        self._commands.put(None)
        self._thread.join()

    def status(self) -> PlayerStatus:
        with self._lock:
            return self._status

    def open(self, path: Path) -> None:
        self._commands.put(("open", (Path(path),)))

    def play(self) -> None:
        self._commands.put(("play", ()))

    def pause(self) -> None:
        self._commands.put(("pause", ()))

    def stop(self) -> None:
        self._commands.put(("stop", ()))

    def record(self, output_path: Path) -> None:
        self._commands.put(("record", (Path(output_path),)))

    def set_desktop_output(self, enabled: bool) -> None:
        self._commands.put(("set_desktop_output", (bool(enabled),)))

    def close(self) -> None:
        self._commands.put(("close", ()))

    def _post(self, function: Callable[[], None]) -> None:
        self._commands.put(("call", (function,)))

    def _run(self) -> None:
        while True:
            # Sleep until the next command, or until the playing media reaches its end.
            timeout_seconds = self._backend.seconds_until_end() if self._backend is not None else None
            try:
                command = self._commands.get(timeout=timeout_seconds)
            except queue.Empty:
                if self._backend is not None:
                    self._backend.reached_end()
                continue
            if command is None:
                break
            name, args = command
            try:
                self._dispatch(name, args)
            except UnsupportedActionError as error:
                self._publish(message=str(error))
            except Exception as error:  # keep the player thread alive
                log.exception("player command %s failed", name)
                self._publish(message=f"{name} failed: {error}")
        if self._backend is not None:
            self._backend.close()
            self._backend = None

    def _dispatch(self, name: str, args: tuple) -> None:
        if name == "call":
            args[0]()
        elif name == "open":
            self._open_backend(*args)
        elif name == "set_desktop_output":
            self._desktop_output = args[0]
            if self._backend is not None:
                self._backend.set_desktop_output(self._desktop_output)
        elif self._backend is None:
            self._publish(message=f"can not {name}: no media is open")
        else:
            getattr(self._backend, name)(*args)
            if name == "close":
                self._backend = None
                self._publish(
                    state=STATE_NO_MEDIA, media_name="", media_path="", message="",
                    position_seconds=0.0, duration_seconds=None,
                )

    def _open_backend(self, path: Path) -> None:
        if self._backend is not None:
            self._backend.close()
            self._backend = None
        if not path.is_file():
            self._publish(
                state=STATE_NO_MEDIA, media_name="", media_path="",
                message=f"The file you seek / is not where it once was / {path}",
                position_seconds=0.0, duration_seconds=None,
            )
            return
        media_id = self._next_media_id
        self._next_media_id += 1
        with self._lock:
            self._status = PlayerStatus(
                state=STATE_STOPPED, media_name=path.stem, media_path=str(path), media_id=media_id
            )
        self._backend = self._backend_factory(path, self._events, self._width_pixels, self._height_pixels)
        self._backend.set_desktop_output(self._desktop_output)
        self._backend.open(path)

    def _backend_report(
        self,
        state: str,
        message: str,
        position_seconds: float,
        position_monotonic_seconds: float,
        duration_seconds: float | None,
    ) -> None:
        self._publish(
            state=state, message=message, position_seconds=position_seconds,
            position_monotonic_seconds=position_monotonic_seconds, duration_seconds=duration_seconds,
        )

    def _publish(self, **changes: object) -> None:
        with self._lock:
            self._status = dataclasses.replace(self._status, **changes)
            status = self._status
        self._on_status(status)


# --------------------------------------------------------------------------- command and control


PlayerFactory = Callable[[StatusListener], MediaPlayer]


class ControlCenter:
    """Command and control thread. Each user interface action is a method.

    Methods only queue work and never block, so every interface thread can call them.

    The control center also tracks which interfaces are open. When the last one
    closes it pauses playing media and, unless an interface returns within
    no_interface_timeout_seconds, stops and asks the application to exit. Without
    a web interface nothing can return, so it stops and exits at once.
    """

    def __init__(
        self,
        player_factory: PlayerFactory,
        web_enabled: bool = True,
        no_interface_timeout_seconds: float = NO_INTERFACE_TIMEOUT_SECONDS,
    ) -> None:
        self._commands: queue.Queue = queue.Queue()
        self._lock = threading.Lock()  # guards _status, _listeners and _exit_listeners
        self._status = PlayerStatus()
        self._listeners: list[StatusListener] = []
        self._exit_listeners: list[Callable[[], None]] = []
        self._exit_event = threading.Event()
        self._web_enabled = web_enabled
        self._no_interface_timeout_seconds = no_interface_timeout_seconds  # seconds
        # Control thread only:
        self._open_interfaces = 0
        self._no_interface_deadline_monotonic_seconds: float | None = None  # time.monotonic() seconds
        self._exiting = False
        self._player = player_factory(self._player_status_changed)
        self._thread = threading.Thread(target=self._run, name="ControlCenter")

    # lifecycle
    def start(self) -> None:
        self._player.start()
        self._thread.start()

    def shutdown(self) -> None:
        self._commands.put(None)
        self._thread.join()
        self._player.shutdown()

    def request_exit(self, reason: str) -> None:
        """Stop the player and ask the application to exit."""
        self._commands.put(("exit", reason))

    def quit_all(self, source: str) -> None:
        """The "quit all" action: close every interface and exit cleanly."""
        self.request_exit(f"quit all from the {source}")

    def wait_for_exit(self) -> None:
        self._exit_event.wait()

    def exit_requested(self) -> bool:
        return self._exit_event.is_set()

    def add_exit_listener(self, listener: Callable[[], None]) -> None:
        """listener is called on the control thread once an exit is requested; it must not block."""
        with self._lock:
            self._exit_listeners.append(listener)

    # status
    def status(self) -> PlayerStatus:
        with self._lock:
            return self._status

    def add_listener(self, listener: StatusListener) -> None:
        """listener is called on the control thread for every status change; it must not block."""
        with self._lock:
            self._listeners.append(listener)

    def remove_listener(self, listener: StatusListener) -> None:
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    # interface presence
    def desktop_opened(self) -> None:
        self._commands.put(("interface", "desktop", True))

    def desktop_closed(self) -> None:
        self._commands.put(("interface", "desktop", False))

    def web_client_connected(self) -> None:
        self._commands.put(("interface", "web", True))

    def web_client_disconnected(self) -> None:
        self._commands.put(("interface", "web", False))

    # user interface actions
    def play(self) -> None:
        self._commands.put(("player", "play", ()))

    def pause(self) -> None:
        self._commands.put(("player", "pause", ()))

    def stop(self) -> None:
        self._commands.put(("player", "stop", ()))

    def open_media(self, path: Path) -> None:
        self._commands.put(("player", "open", (Path(path),)))

    def report(self, message: str) -> None:
        """Show a message on every interface."""
        self._commands.put(("message", message))

    def perform(self, action: str) -> None:
        """Run one of CONTROL_ACTIONS by name."""
        if action not in CONTROL_ACTIONS:
            raise ValueError(f"unknown action: {action}")
        getattr(self, action)()

    # control thread
    def _player_status_changed(self, status: PlayerStatus) -> None:
        self._commands.put(("status", status))

    def _run(self) -> None:
        while True:
            timeout_seconds = None
            if self._no_interface_deadline_monotonic_seconds is not None:
                timeout_seconds = max(0.0, self._no_interface_deadline_monotonic_seconds - time.monotonic())
            try:
                command = self._commands.get(timeout=timeout_seconds)
            except queue.Empty:
                self._begin_exit(f"no interface returned within {self._no_interface_timeout_seconds:g} seconds")
                continue
            if command is None:
                break
            kind = command[0]
            if kind == "player":
                _, method, args = command
                if not self._exiting:
                    getattr(self._player, method)(*args)
            elif kind == "status":
                self._set_status(command[1])
            elif kind == "message":
                with self._lock:
                    status = dataclasses.replace(self._status, message=command[1])
                self._set_status(status)
            elif kind == "interface":
                self._interface_changed(command[1], command[2])
            elif kind == "exit":
                self._begin_exit(command[1])

    def _interface_changed(self, kind: str, opened: bool) -> None:
        if self._exiting:
            return
        if kind == "desktop":
            self._player.set_desktop_output(opened)
        if opened:
            self._open_interfaces += 1
            self._no_interface_deadline_monotonic_seconds = None
            return
        self._open_interfaces = max(0, self._open_interfaces - 1)
        if self._open_interfaces > 0:
            return
        if not self._web_enabled:
            self._begin_exit("the desktop closed and there is no web interface")
            return
        self._player.pause()
        self._no_interface_deadline_monotonic_seconds = time.monotonic() + self._no_interface_timeout_seconds
        log.info(
            "Every interface closed; pausing. Exiting in %g seconds unless one returns.",
            self._no_interface_timeout_seconds,
        )

    def _begin_exit(self, reason: str) -> None:
        if self._exiting:
            return
        self._exiting = True
        self._no_interface_deadline_monotonic_seconds = None
        log.info("Stopping and exiting: %s", reason)
        self._player.stop()
        self._exit_event.set()
        with self._lock:
            exit_listeners = list(self._exit_listeners)
        for listener in exit_listeners:
            try:
                listener()
            except Exception:
                log.exception("exit listener failed")

    def _set_status(self, status: PlayerStatus) -> None:
        with self._lock:
            self._status = status
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(status)
            except Exception:
                log.exception("status listener failed")


# --------------------------------------------------------------------------- desktop interface


class DesktopUI:
    """Local Tk desktop interface. Must be created and run on one thread (the main thread).

    While it runs, media audio and video play on the local desktop.
    Status changes arrive on the control thread; they wake Tk through a pipe that Tk
    watches with a file handler, so no Tk call is ever made from another thread.
    """

    def __init__(self, control: ControlCenter, width_pixels: int, height_pixels: int) -> None:
        import tkinter as tk
        import tkinter.font as tkfont

        self._tk = tk
        self._control = control
        self._quit_requested = threading.Event()
        self._root = tk.Tk(className=APP_NAME)
        self._root.title(APP_NAME)
        self._root.geometry(f"{width_pixels}x{height_pixels}")
        self._root.protocol("WM_DELETE_WINDOW", self._root.quit)

        self._wake_lock = threading.Lock()  # guards _wake_write
        wake_read, wake_write = os.pipe()
        os.set_blocking(wake_read, False)
        os.set_blocking(wake_write, False)
        self._wake_read: int | None = wake_read
        self._wake_write: int | None = wake_write
        self._root.tk.createfilehandler(wake_read, tk.READABLE, self._on_wake)

        base_font = tkfont.nametofont("TkDefaultFont")
        title_font = base_font.copy()
        title_font.configure(size=max(base_font.cget("size") * 2, 18), weight="bold")
        name_font = base_font.copy()
        name_font.configure(size=max(int(base_font.cget("size") * 1.4), 13), weight="bold")
        self._fonts = (title_font, name_font)

        frame = tk.Frame(self._root, padx=12, pady=8)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.columnconfigure(0, weight=1)

        self._buttons: dict[str, object] = {}  # every button, by action name
        header = tk.Frame(frame)
        header.grid(row=0, column=0, sticky="ew")
        self._app_label = tk.Label(header, text=APP_NAME, font=title_font)
        self._app_label.pack(side=tk.LEFT)
        interface_commands = {
            "quit": self._root.quit,  # closes only this desktop interface
            "quit_all": lambda: self._control.quit_all("desktop"),
        }
        # Packed from the right edge, so reverse to keep INTERFACE_ACTIONS order left to right.
        for action in reversed(INTERFACE_ACTIONS):
            button = tk.Button(header, text=BUTTON_LABELS[action], command=interface_commands[action])
            button.pack(side=tk.RIGHT, padx=(6, 0))
            self._buttons[action] = button
        self._name_label = tk.Label(frame, font=name_font, anchor="w", justify="left")
        self._name_label.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        self._path_label = tk.Label(frame, anchor="w", justify="left")
        self._path_label.grid(row=2, column=0, sticky="ew")
        for label in (self._name_label, self._path_label):
            label.bind("<Configure>", lambda event, widget=label: widget.configure(wraplength=event.width))

        controls = tk.Frame(frame)
        controls.grid(row=3, column=0, sticky="w", pady=(10, 0))
        for action in CONTROL_ACTIONS:
            button = tk.Button(
                controls, text=BUTTON_LABELS[action], width=9, command=lambda a=action: self._control.perform(a)
            )
            button.pack(side=tk.LEFT, padx=(0, 6))
            self._buttons[action] = button

        self._status_label = tk.Label(frame, anchor="w", justify="left")
        self._status_label.grid(row=4, column=0, sticky="ew", pady=(10, 0))
        self._status_label.bind("<Configure>", lambda event: self._status_label.configure(wraplength=event.width))
        frame.rowconfigure(5, weight=1)  # spacer keeps the version on the bottom line
        self._version_label = tk.Label(frame, text=f"version {__version__}", anchor="w")
        self._version_label.grid(row=6, column=0, sticky="ew")

        control.add_listener(self._on_status)

    def request_quit(self) -> None:
        """Thread-safe request to close the window."""
        self._quit_requested.set()
        self._wake()

    def run(self) -> None:
        """Run the Tk event loop until the window closes; call on the main thread."""
        # Tk blocks in C while waiting for events, so Python signal handlers would not
        # run until the next Tk event. Signals also write to the wake pipe to wake Tk.
        previous_wakeup_fd = signal.set_wakeup_fd(self._wake_write, warn_on_full_buffer=False)
        self._control.desktop_opened()
        try:
            self._render(self._control.status())
            self._root.mainloop()
        finally:
            signal.set_wakeup_fd(previous_wakeup_fd)
            self._control.remove_listener(self._on_status)
            self._control.desktop_closed()
            with self._wake_lock:
                wake_read, wake_write = self._wake_read, self._wake_write
                self._wake_read = self._wake_write = None
            if wake_read is not None:
                self._root.tk.deletefilehandler(wake_read)
                os.close(wake_read)
            if wake_write is not None:
                os.close(wake_write)
            self._root.destroy()

    def _on_status(self, status: PlayerStatus) -> None:
        self._wake()

    def _wake(self) -> None:
        with self._wake_lock:
            if self._wake_write is None:
                return
            try:
                os.write(self._wake_write, b"!")
            except BlockingIOError:
                pass  # the pipe is full, so a wakeup is already pending

    def _on_wake(self, fd: int, mask: int) -> None:
        try:
            while os.read(fd, 4096):
                pass
        except BlockingIOError:
            pass
        if self._quit_requested.is_set():
            self._root.quit()
            return
        self._render(self._control.status())

    def _render(self, status: PlayerStatus) -> None:
        view = status.to_dict()
        self._name_label.configure(text=view["display_media_name"])
        self._path_label.configure(text=view["display_media_path"])
        self._status_label.configure(text=view["status_text"])
        for action, button in self._buttons.items():
            active = action == view["active_control"]
            button.configure(relief=self._tk.SUNKEN if active else self._tk.RAISED)


# --------------------------------------------------------------------------- web interface


WEB_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>slopstream</title>
<style>
  html, body { margin: 0; height: 100%; font-family: sans-serif; }
  body { display: flex; flex-direction: column; box-sizing: border-box; padding: 8px 12px; }
  #header { display: flex; align-items: center; gap: 6px; }
  #app_name { font-size: 2em; font-weight: bold; margin-right: auto; }
  #media_name { font-size: 1.4em; font-weight: bold; margin-top: 8px; overflow-wrap: anywhere; }
  #media_path { overflow-wrap: anywhere; }
  #controls { margin-top: 10px; }
  button { padding: 4px 8px; font-size: 1em; }
  #controls button { min-width: 6.5em; margin-right: 6px; }
  #controls button.active { box-shadow: inset 0 2px 4px rgba(0,0,0,0.5); background: #ccc; }
  #status_text { margin-top: 10px; overflow-wrap: anywhere; }
  #spacer { flex: 1; }
</style>
</head>
<body>
<div id="header"><div id="app_name">slopstream</div></div>
<div id="media_name"></div>
<div id="media_path"></div>
<div id="controls"></div>
<div id="status_text"></div>
<div id="spacer"></div>
<div id="version_text"></div>
<audio id="player" preload="auto"></audio>
<script>
"use strict";
const SYNC_TOLERANCE_SECONDS = 0.5;  // seconds of drift from the server clock before seeking
const byId = (id) => document.getElementById(id);
const audio = byId("player");
const shownButtons = new Map();  // container id -> comma separated actions shown in it
let latest = null;
let loadedMediaUrl = "";
let audioBlocked = false;  // the browser refused to start audio without a user gesture
let closedMessage = "";  // set once this web interface is closed

function renderStatusText() {
  if (closedMessage) {
    byId("status_text").textContent = closedMessage;
    return;
  }
  if (!latest) { return; }
  byId("status_text").textContent = audioBlocked
    ? latest.status_text + " \\u2014 click anywhere to hear it in this browser"
    : latest.status_text;
}

// Create the buttons for actions inside container, keeping keepFirst children in place.
function renderButtons(container, actions, labels, onClick, keepFirst) {
  const key = actions.join(",");
  if (shownButtons.get(container.id) === key) { return; }
  shownButtons.set(container.id, key);
  while (container.children.length > keepFirst) { container.lastChild.remove(); }
  for (const action of actions) {
    const button = document.createElement("button");
    button.textContent = labels[action] || action;
    button.dataset.action = action;
    button.addEventListener("click", () => onClick(action));
    container.appendChild(button);
  }
}

function render(s) {
  if (closedMessage) { return; }
  latest = s;
  byId("app_name").textContent = s.app_name;
  byId("media_name").textContent = s.display_media_name;
  byId("media_path").textContent = s.display_media_path;
  byId("version_text").textContent = s.version_text;
  renderButtons(byId("header"), s.interface_controls, s.button_labels, interfaceAction, 1);
  const controls = byId("controls");
  renderButtons(controls, s.controls, s.button_labels, perform, 0);
  for (const button of controls.children) {
    button.classList.toggle("active", button.dataset.action === s.active_control);
  }
  syncAudio(s);
  renderStatusText();
}

// The server owns the playback clock; this browser's audio follows it.
function syncAudio(s) {
  if (s.media_url !== loadedMediaUrl) {
    loadedMediaUrl = s.media_url;
    audio.pause();
    if (s.media_url) {
      audio.src = s.media_url;
    } else {
      audio.removeAttribute("src");
      audio.load();
    }
  }
  if (!s.media_url) { return; }
  if (Math.abs(audio.currentTime - s.position_seconds) > SYNC_TOLERANCE_SECONDS) {
    audio.currentTime = s.position_seconds;
  }
  if (s.state !== "playing") {
    audioBlocked = false;
    if (!audio.paused) { audio.pause(); }
    return;
  }
  if (audio.paused) {
    audio.play().then(() => {
      audioBlocked = false;
      renderStatusText();
    }).catch((error) => {
      if (error.name === "NotAllowedError") {
        audioBlocked = true;
        renderStatusText();
      }
    });
  }
}

document.addEventListener("click", () => {
  if (audioBlocked && latest && !closedMessage) { syncAudio(latest); }
});

async function perform(action) {
  try {
    const response = await fetch("/api/" + encodeURIComponent(action), { method: "POST" });
    if (!response.ok) { byId("status_text").textContent = action + " failed: " + response.status; }
  } catch (error) {
    byId("status_text").textContent = action + " failed: " + error;
  }
}

// Close only this web interface: its event stream and its audio.
function closeInterface(message) {
  if (closedMessage) { return; }
  closedMessage = message;
  events.close();
  audio.pause();
  audio.removeAttribute("src");
  audio.load();
  for (const button of document.querySelectorAll("button")) { button.disabled = true; }
  renderStatusText();
}

function interfaceAction(action) {
  if (action === "quit") {
    closeInterface("this web interface is closed \\u2014 reload the page to reconnect");
  } else {
    perform(action);  // the server answers by closing every interface
  }
}

const events = new EventSource("/api/events");
events.onmessage = (event) => render(JSON.parse(event.data));
events.addEventListener("close", () => closeInterface("slopstream has exited"));
events.onerror = () => {
  if (!closedMessage) { byId("status_text").textContent = "disconnected \\u2014 reconnecting"; }
};
</script>
</body>
</html>
"""


def parse_byte_range(header: str, size_bytes: int) -> tuple[int, int] | None:
    """Parse a single-range HTTP Range header into inclusive (first, last) byte offsets.

    Returns None when the header should be ignored (malformed or multiple ranges).
    Raises ValueError when the range can not be satisfied.
    """
    unit, _, spec = header.partition("=")
    if unit.strip().lower() != "bytes" or "," in spec:
        return None
    first_text, dash, last_text = (part.strip() for part in spec.partition("-"))
    if not dash or not (first_text or last_text):
        return None
    if (first_text and not first_text.isdigit()) or (last_text and not last_text.isdigit()):
        return None
    if not first_text:
        suffix_bytes = int(last_text)
        if suffix_bytes == 0 or size_bytes == 0:
            raise ValueError("empty suffix range")
        return max(0, size_bytes - suffix_bytes), size_bytes - 1
    first = int(first_text)
    last = int(last_text) if last_text else size_bytes - 1
    if first >= size_bytes:
        raise ValueError("range starts past the end")
    if last < first:
        return None
    return first, min(last, size_bytes - 1)


class _EventClient:
    """Pending status messages for one browser event stream.

    A pipe signals new messages so the handler thread can wait for either a
    message or the browser closing the connection, without polling.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()  # guards _pending and the pipe descriptors
        self._pending: collections.deque = collections.deque(maxlen=SSE_CLIENT_QUEUE_SIZE)
        read_fd, write_fd = os.pipe()
        os.set_blocking(read_fd, False)
        os.set_blocking(write_fd, False)
        self._read_fd: int | None = read_fd
        self._write_fd: int | None = write_fd

    def fileno(self) -> int:
        assert self._read_fd is not None
        return self._read_fd

    def push(self, item: str | None) -> None:
        """Queue a payload; None ends the stream. Drops the oldest payload when full."""
        with self._lock:
            if self._write_fd is None:
                return
            self._pending.append(item)
            try:
                os.write(self._write_fd, b"!")
            except BlockingIOError:
                pass  # the pipe is full, so a wakeup is already pending

    def take(self) -> list[str | None]:
        with self._lock:
            if self._read_fd is not None:
                try:
                    while os.read(self._read_fd, 4096):
                        pass
                except BlockingIOError:
                    pass
            items = list(self._pending)
            self._pending.clear()
        return items

    def close(self) -> None:
        with self._lock:
            for fd in (self._read_fd, self._write_fd):
                if fd is not None:
                    os.close(fd)
            self._read_fd = self._write_fd = None


class _WebServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple, handler: type, family: int) -> None:
        self.address_family = family
        super().__init__(address, handler)

    def server_bind(self) -> None:
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


class WebUI:
    """Web interface served on every network interface.

    The serving thread accepts connections; each request runs on its own thread.
    Status changes are pushed to browsers with Server-Sent Events. Each open event
    stream is one active web interface. Browsers play the current media themselves
    from /media/<media id>/<file name>, following the player clock.
    """

    def __init__(self, control: ControlCenter, port: int = DEFAULT_PORT) -> None:
        self._control = control
        self._clients_lock = threading.Lock()  # guards _clients and _closing
        self._clients_changed = threading.Condition(self._clients_lock)  # notified when a client leaves
        self._clients: set[_EventClient] = set()
        self._closing = False
        handler = self._make_handler()
        if socket.has_dualstack_ipv6():
            self._server = _WebServer(("::", port), handler, socket.AF_INET6)
        else:
            self._server = _WebServer(("0.0.0.0", port), handler, socket.AF_INET)
        self._thread = threading.Thread(target=self._server.serve_forever, name="WebUI")

    @property
    def port(self) -> int:
        return self._server.server_address[1]

    def start(self) -> None:
        self._control.add_listener(self._on_status)
        self._thread.start()

    def shutdown(self) -> None:
        """Close every browser event stream, then stop serving."""
        self._control.remove_listener(self._on_status)
        with self._clients_changed:
            self._closing = True
            for client in self._clients:
                client.push(None)
            # Let each stream deliver its close event before the process exits.
            if not self._clients_changed.wait_for(lambda: not self._clients, STOP_TIMEOUT_SECONDS):
                log.warning("%d web event streams did not close in time", len(self._clients))
        self._server.shutdown()
        self._thread.join()
        self._server.server_close()

    def _on_status(self, status: PlayerStatus) -> None:
        payload = json.dumps(status.to_dict())
        with self._clients_lock:
            for client in self._clients:
                client.push(payload)

    def _register_client(self) -> _EventClient | None:
        client = _EventClient()
        with self._clients_lock:
            if self._closing:
                client.close()
                return None
            self._clients.add(client)
        self._control.web_client_connected()
        return client

    def _unregister_client(self, client: _EventClient) -> None:
        with self._clients_changed:
            self._clients.discard(client)
            self._clients_changed.notify_all()
        client.close()
        self._control.web_client_disconnected()

    def _make_handler(self) -> type:
        web = self

        class Handler(BaseHTTPRequestHandler):
            server_version = f"{APP_NAME}/{__version__}"

            def log_message(self, format: str, *args) -> None:
                log.debug("web %s: " + format, self.address_string(), *args)

            def _send(self, code: int, content_type: str, body: bytes) -> None:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _send_json(self, code: int, value: dict) -> None:
                self._send(code, "application/json; charset=utf-8", json.dumps(value).encode("utf-8"))

            def do_GET(self) -> None:
                if self.path in ("/", "/index.html"):
                    self._send(200, "text/html; charset=utf-8", WEB_PAGE.encode("utf-8"))
                elif self.path == "/api/status":
                    self._send_json(200, web._control.status().to_dict())
                elif self.path == "/api/events":
                    self._serve_events()
                elif self.path.startswith("/media/"):
                    self._serve_media()
                else:
                    self._send_json(404, {"error": "not found"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                action = self.path.removeprefix("/api/")
                if self.path == "/api/quit_all":
                    self._send_json(202, {"accepted": action})
                    web._control.quit_all("web")
                    return
                if not self.path.startswith("/api/") or action not in CONTROL_ACTIONS:
                    self._send_json(404, {"error": f"unknown action: {action}"})
                    return
                web._control.perform(action)
                self._send_json(202, {"accepted": action})

            def _serve_media(self) -> None:
                """Send the currently open media file, honoring a single byte range."""
                status = web._control.status()
                parts = self.path.split("/")
                if len(parts) != 4 or not status.media_path or parts[2] != str(status.media_id):
                    self._send_json(404, {"error": "not the current media"})
                    return
                try:
                    media_file = open(status.media_path, "rb")
                except OSError as error:
                    self._send_json(404, {"error": f"can not open media: {error.strerror}"})
                    return
                with media_file:
                    size_bytes = os.fstat(media_file.fileno()).st_size
                    first, last, code = 0, size_bytes - 1, 200
                    range_header = self.headers.get("Range")
                    if range_header:
                        try:
                            byte_range = parse_byte_range(range_header, size_bytes)
                        except ValueError:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{size_bytes}")
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        if byte_range is not None:
                            (first, last), code = byte_range, 206
                    content_type = mimetypes.guess_type(status.media_path)[0] or "application/octet-stream"
                    self.send_response(code)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", str(last - first + 1))
                    if code == 206:
                        self.send_header("Content-Range", f"bytes {first}-{last}/{size_bytes}")
                    self.end_headers()
                    media_file.seek(first)
                    remaining_bytes = last - first + 1
                    try:
                        while remaining_bytes > 0:
                            chunk = media_file.read(min(MEDIA_CHUNK_BYTES, remaining_bytes))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            remaining_bytes -= len(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        pass  # browsers drop media requests whenever they seek

            def _serve_events(self) -> None:
                client = web._register_client()
                if client is None:
                    self._send_json(503, {"error": "shutting down"})
                    return
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self._send_event(json.dumps(web._control.status().to_dict()))
                    while True:
                        # Wake for a status message or the browser going away; the
                        # timeout only paces keepalives that expose dead connections.
                        readable, _, _ = select.select([client, self.connection], [], [], SSE_KEEPALIVE_SECONDS)
                        if self.connection in readable and not self.connection.recv(4096):
                            break  # the browser closed the stream
                        if client in readable:
                            items = client.take()
                            if None in items:
                                # Tell the browser not to reconnect: the application is exiting.
                                self.wfile.write(b"event: close\ndata: {}\n\n")
                                self.wfile.flush()
                                break
                            for item in items:
                                self._send_event(item)
                        elif not readable:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    web._unregister_client(client)

            def _send_event(self, payload: str) -> None:
                self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                self.wfile.flush()

        return Handler


# --------------------------------------------------------------------------- main


def parse_geometry(text: str) -> tuple[int, int]:
    """Parse WIDTHxHEIGHT in pixels."""
    try:
        width_text, height_text = text.lower().split("x")
        width_pixels, height_pixels = int(width_text), int(height_text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected WIDTHxHEIGHT in pixels, got {text!r}") from None
    if width_pixels <= 0 or height_pixels <= 0:
        raise argparse.ArgumentTypeError(f"size must be positive, got {text!r}")
    return width_pixels, height_pixels


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog=APP_NAME, description="Yet another media player application.")
    parser.add_argument(
        "--mediadir", action="append", default=[], metavar="DIR",
        help=f"additional media directory; may be given multiple times (./{DEFAULT_MEDIA_DIR}/ is used if present)",
    )
    parser.add_argument(
        "--port", type=int, default=DEFAULT_PORT,
        help=f"web interface TCP port on all network interfaces (default {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--size", type=parse_geometry, default=(DEFAULT_WIDTH_PIXELS, DEFAULT_HEIGHT_PIXELS),
        metavar="WIDTHxHEIGHT",
        help=f"desktop interface size in pixels (default {DEFAULT_WIDTH_PIXELS}x{DEFAULT_HEIGHT_PIXELS})",
    )
    parser.add_argument(
        "--no-gui", action="store_true",
        help="do not open the desktop interface; nothing plays on the desktop speakers",
    )
    parser.add_argument("--no-web", action="store_true", help="do not start the web interface")
    parser.add_argument("--verbose", action="store_true", help="log debug messages")
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {__version__}")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(threadName)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    if args.no_gui and args.no_web:
        log.info("No window, no web \u2014 / no one is left to listen / %s rests quietly", APP_NAME)
        return 0
    width_pixels, height_pixels = args.size
    media_dirs = resolve_media_dirs(args.mediadir)

    control = ControlCenter(
        lambda on_status: MediaPlayer(on_status, width_pixels, height_pixels),
        web_enabled=not args.no_web,
    )
    control.start()
    first_media = find_default_media(media_dirs)
    if first_media is not None:
        control.open_media(first_media)
    else:
        searched = ", ".join(str(d) for d in media_dirs) or "no media directories"
        control.report(f"Silence fills the room / no media files were found / in {searched}")

    web: WebUI | None = None
    if not args.no_web:
        try:
            web = WebUI(control, args.port)
        except OSError as error:
            log.error("Port %d is taken / another listener waits there / choose a new --port (%s)", args.port, error)
            control.shutdown()
            return 1
        web.start()
        log.info("web interface on port %d (all network interfaces)", web.port)

    desktop: DesktopUI | None = None
    if not args.no_gui:
        try:
            desktop = DesktopUI(control, width_pixels, height_pixels)
        except Exception as error:  # ImportError or TclError when there is no display
            log.warning("No window can open / the desktop sleeps without light / (%s)", error)
            if web is None:
                log.error("No desktop and no web / slopstream has no one to serve / try without --no-web")
                control.shutdown()
                return 1

    def handle_signal(signum: int, frame: object) -> None:
        # Hand off to a thread: a signal handler must not take locks the main thread may hold.
        threading.Thread(
            target=control.request_exit, args=(signal.Signals(signum).name,), name="signal", daemon=True
        ).start()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    try:
        if desktop is not None:
            control.add_exit_listener(desktop.request_quit)
            if control.exit_requested():
                desktop.request_quit()  # the exit came before the listener was added
            threading.current_thread().name = "DesktopUI"
            desktop.run()
        control.wait_for_exit()
    finally:
        if web is not None:
            web.shutdown()
        control.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
