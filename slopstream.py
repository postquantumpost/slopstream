#!/usr/bin/env python3
"""slopstream - yet another media player application.

Thread layout:
    1. DesktopUI      - local Tk desktop interface (runs on the main thread).
    2. WebUI          - HTTP server for the web interface (all network interfaces).
    3. ControlCenter  - command and control; every user interface action is a method.
    4. MediaPlayer    - generic media player; delegates to a media type specific backend.

Control flows down:  UI -> ControlCenter -> MediaPlayer -> backend (audio/video).
Status flows up:     backend -> MediaPlayer -> ControlCenter -> every UI listener.
"""

from __future__ import annotations

import abc
import argparse
import dataclasses
import json
import logging
import os
import queue
import signal
import socket
import subprocess
import sys
import threading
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

STATE_NO_MEDIA = "no media"
STATE_STOPPED = "stopped"
STATE_PLAYING = "playing"
STATE_PAUSED = "paused"

# The control button that is highlighted for each player state.
ACTIVE_CONTROL_FOR_STATE = {STATE_PLAYING: "play", STATE_PAUSED: "pause", STATE_STOPPED: "stop"}

STOP_TIMEOUT_SECONDS = 2.0  # seconds to wait for a player process to exit after SIGTERM
SSE_KEEPALIVE_SECONDS = 15.0  # seconds between keepalive comments on idle event streams
SSE_CLIENT_QUEUE_SIZE = 32  # pending status messages per web client before dropping old ones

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
    message: str = ""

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
            "display_media_name": self.media_name or "(no media)",
            "display_media_path": self.media_path or "",
            "message": self.message,
            "status_text": self.status_text(),
            "controls": list(CONTROL_ACTIONS),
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
        """Pause playback."""

    @abc.abstractmethod
    def stop(self) -> None:
        """Stop playback."""

    @abc.abstractmethod
    def record(self, output_path: Path) -> None:
        """Record into output_path."""

    @abc.abstractmethod
    def close(self) -> None:
        """Release every resource held."""


# Backend callback: (state, message).
BackendStateCallback = Callable[[str, str], None]


class FfplayBackend(MediaPlayerInterface):
    """Plays one media file with an ffplay subprocess.

    Pausing uses SIGSTOP/SIGCONT on the ffplay process. A watcher thread waits for
    the process so the end of the media is reported without polling.
    """

    executable = "ffplay"
    kind = "media"

    def __init__(self, on_state: BackendStateCallback, width_pixels: int, height_pixels: int) -> None:
        self._on_state = on_state
        self._width_pixels = width_pixels
        self._height_pixels = height_pixels
        self._lock = threading.Lock()  # guards _process, _paused and _watcher
        self._process: subprocess.Popen | None = None
        self._paused = False
        self._watcher: threading.Thread | None = None
        self._path: Path | None = None

    def player_arguments(self, path: Path) -> list[str]:
        """Extra ffplay arguments for this media type."""
        return []

    def open(self, path: Path) -> None:
        self.stop()
        self._path = path
        self._on_state(STATE_STOPPED, "")

    def play(self) -> None:
        if self._path is None:
            self._on_state(STATE_NO_MEDIA, "nothing is open")
            return
        with self._lock:
            process = self._process
            if process is not None and self._paused:
                process.send_signal(signal.SIGCONT)
                self._paused = False
        if process is not None:
            self._on_state(STATE_PLAYING, "")
            return
        command = [self.executable, "-hide_banner", "-loglevel", "error", "-autoexit"]
        command += self.player_arguments(self._path) + ["--", str(self._path)]
        try:
            process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
            )
        except FileNotFoundError:
            self._on_state(
                STATE_STOPPED,
                f"The player is gone / {self.executable} not found on PATH / install FFmpeg, friend",
            )
            return
        watcher = threading.Thread(target=self._watch, args=(process,), name=f"{self.kind}-watch", daemon=True)
        with self._lock:
            self._process = process
            self._paused = False
            self._watcher = watcher
        watcher.start()
        self._on_state(STATE_PLAYING, "")

    def pause(self) -> None:
        with self._lock:
            process = self._process
            if process is None or self._paused:
                return
            process.send_signal(signal.SIGSTOP)
            self._paused = True
        self._on_state(STATE_PAUSED, "")

    def stop(self) -> None:
        with self._lock:
            process, watcher, paused = self._process, self._watcher, self._paused
            self._process, self._watcher, self._paused = None, None, False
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
        self._on_state(STATE_STOPPED, "")

    def record(self, output_path: Path) -> None:
        raise UnsupportedActionError(f"recording is not supported for {self.kind} yet")

    def close(self) -> None:
        self.stop()

    def _watch(self, process: subprocess.Popen) -> None:
        _, stderr_bytes = process.communicate()
        with self._lock:
            if process is not self._process:
                return  # stop() took care of it
            self._process, self._watcher, self._paused = None, None, False
        if process.returncode == 0:
            self._on_state(STATE_STOPPED, "finished")
            return
        lines = stderr_bytes.decode("utf-8", errors="replace").strip().splitlines()
        detail = lines[-1] if lines else "no details"
        self._on_state(
            STATE_STOPPED,
            f"The stream stumbled / {self.executable} exit code {process.returncode} / {detail}",
        )


class AudioBackend(FfplayBackend):
    """Audio only media."""

    kind = "audio"

    def player_arguments(self, path: Path) -> list[str]:
        return ["-nodisp"]


class VideoBackend(FfplayBackend):
    """Video, or video with audio."""

    kind = "video"

    def player_arguments(self, path: Path) -> list[str]:
        return [
            "-x", str(self._width_pixels),
            "-y", str(self._height_pixels),
            "-window_title", f"{APP_NAME}: {path.stem}",
        ]


BackendFactory = Callable[[Path, BackendStateCallback, int, int], MediaPlayerInterface]


def default_backend_factory(
    path: Path, on_state: BackendStateCallback, width_pixels: int, height_pixels: int
) -> MediaPlayerInterface:
    """Pick the media type specific backend for path."""
    backend_class = VideoBackend if path.suffix.lower() in VIDEO_EXTENSIONS else AudioBackend
    return backend_class(on_state, width_pixels, height_pixels)


class MediaPlayer(MediaPlayerInterface):
    """Generic media player running on its own thread.

    Public methods only queue commands, so they are safe to call from any thread.
    The player thread forwards them to the media type specific backend.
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
        self._backend: MediaPlayerInterface | None = None  # player thread only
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

    def close(self) -> None:
        self._commands.put(("close", ()))

    def _run(self) -> None:
        while True:
            command = self._commands.get()
            if command is None:
                break
            name, args = command
            try:
                if name == "open":
                    self._open_backend(*args)
                elif self._backend is None:
                    self._publish(message=f"can not {name}: no media is open")
                else:
                    getattr(self._backend, name)(*args)
                    if name == "close":
                        self._backend = None
                        self._publish(state=STATE_NO_MEDIA, media_name="", media_path="", message="")
            except UnsupportedActionError as error:
                self._publish(message=str(error))
            except Exception as error:  # keep the player thread alive
                log.exception("player command %s failed", name)
                self._publish(message=f"{name} failed: {error}")
        if self._backend is not None:
            self._backend.close()
            self._backend = None

    def _open_backend(self, path: Path) -> None:
        if self._backend is not None:
            self._backend.close()
            self._backend = None
        if not path.is_file():
            self._publish(
                state=STATE_NO_MEDIA, media_name="", media_path="",
                message=f"The file you seek / is not where it once was / {path}",
            )
            return
        with self._lock:
            self._status = PlayerStatus(state=STATE_STOPPED, media_name=path.stem, media_path=str(path))
        self._backend = self._backend_factory(path, self._backend_state, self._width_pixels, self._height_pixels)
        self._backend.open(path)

    def _backend_state(self, state: str, message: str) -> None:
        """Status from the backend; called on the player thread or a backend watcher thread."""
        self._publish(state=state, message=message)

    def _publish(self, **changes: str) -> None:
        with self._lock:
            self._status = dataclasses.replace(self._status, **changes)
            status = self._status
        self._on_status(status)


# --------------------------------------------------------------------------- command and control


PlayerFactory = Callable[[StatusListener], MediaPlayer]


class ControlCenter:
    """Command and control thread. Each user interface action is a method.

    Methods only queue work and never block, so every interface thread can call them.
    """

    def __init__(self, player_factory: PlayerFactory) -> None:
        self._commands: queue.Queue = queue.Queue()
        self._lock = threading.Lock()  # guards _status and _listeners
        self._status = PlayerStatus()
        self._listeners: list[StatusListener] = []
        self._player = player_factory(self._player_status_changed)
        self._thread = threading.Thread(target=self._run, name="ControlCenter")

    # lifecycle
    def start(self) -> None:
        self._player.start()
        self._thread.start()

    def shutdown(self) -> None:
        self._player.shutdown()
        self._commands.put(None)
        self._thread.join()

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
            command = self._commands.get()
            if command is None:
                break
            kind = command[0]
            if kind == "player":
                _, method, args = command
                getattr(self._player, method)(*args)
            elif kind == "status":
                self._set_status(command[1])
            elif kind == "message":
                with self._lock:
                    status = dataclasses.replace(self._status, message=command[1])
                self._set_status(status)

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

        self._app_label = tk.Label(frame, text=APP_NAME, font=title_font)
        self._app_label.grid(row=0, column=0, sticky="w")
        self._name_label = tk.Label(frame, font=name_font, anchor="w", justify="left")
        self._name_label.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        self._path_label = tk.Label(frame, anchor="w", justify="left")
        self._path_label.grid(row=2, column=0, sticky="ew")
        for label in (self._name_label, self._path_label):
            label.bind("<Configure>", lambda event, widget=label: widget.configure(wraplength=event.width))

        controls = tk.Frame(frame)
        controls.grid(row=3, column=0, sticky="w", pady=(10, 0))
        self._buttons: dict[str, object] = {}
        for action in CONTROL_ACTIONS:
            button = tk.Button(controls, text=action, width=8, command=lambda a=action: self._control.perform(a))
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
        """Thread-safe and signal-safe request to close the window."""
        self._quit_requested.set()
        self._wake()

    def run(self) -> None:
        """Run the Tk event loop; call on the main thread."""
        # Tk blocks in C while waiting for events, so Python signal handlers would not
        # run until the next Tk event. Signals also write to the wake pipe to wake Tk.
        previous_wakeup_fd = signal.set_wakeup_fd(self._wake_write, warn_on_full_buffer=False)
        try:
            self._render(self._control.status())
            self._root.mainloop()
        finally:
            signal.set_wakeup_fd(previous_wakeup_fd)
            self._control.remove_listener(self._on_status)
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
  #app_name { font-size: 2em; font-weight: bold; }
  #media_name { font-size: 1.4em; font-weight: bold; margin-top: 8px; overflow-wrap: anywhere; }
  #media_path { overflow-wrap: anywhere; }
  #controls { margin-top: 10px; }
  #controls button { min-width: 6em; margin-right: 6px; padding: 4px 8px; font-size: 1em; }
  #controls button.active { box-shadow: inset 0 2px 4px rgba(0,0,0,0.5); background: #ccc; }
  #status_text { margin-top: 10px; overflow-wrap: anywhere; }
  #spacer { flex: 1; }
</style>
</head>
<body>
<div id="app_name">slopstream</div>
<div id="media_name"></div>
<div id="media_path"></div>
<div id="controls"></div>
<div id="status_text"></div>
<div id="spacer"></div>
<div id="version_text"></div>
<script>
"use strict";
const byId = (id) => document.getElementById(id);
let shownControls = "";

function render(s) {
  byId("app_name").textContent = s.app_name;
  byId("media_name").textContent = s.display_media_name;
  byId("media_path").textContent = s.display_media_path;
  byId("status_text").textContent = s.status_text;
  byId("version_text").textContent = s.version_text;
  const controls = byId("controls");
  if (shownControls !== s.controls.join(",")) {
    shownControls = s.controls.join(",");
    controls.replaceChildren();
    for (const action of s.controls) {
      const button = document.createElement("button");
      button.textContent = action;
      button.dataset.action = action;
      button.addEventListener("click", () => perform(action));
      controls.appendChild(button);
    }
  }
  for (const button of controls.children) {
    button.classList.toggle("active", button.dataset.action === s.active_control);
  }
}

async function perform(action) {
  try {
    const response = await fetch("/api/" + encodeURIComponent(action), { method: "POST" });
    if (!response.ok) { byId("status_text").textContent = action + " failed: " + response.status; }
  } catch (error) {
    byId("status_text").textContent = action + " failed: " + error;
  }
}

const events = new EventSource("/api/events");
events.onmessage = (event) => render(JSON.parse(event.data));
events.onerror = () => { byId("status_text").textContent = "disconnected \\u2014 reconnecting"; };
</script>
</body>
</html>
"""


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
    Status changes are pushed to browsers with Server-Sent Events.
    """

    def __init__(self, control: ControlCenter, port: int = DEFAULT_PORT) -> None:
        self._control = control
        self._clients_lock = threading.Lock()  # guards _clients and _closing
        self._clients: set[queue.Queue] = set()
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
        self._control.remove_listener(self._on_status)
        with self._clients_lock:
            self._closing = True
            for client in self._clients:
                self._put_latest(client, None)
        self._server.shutdown()
        self._thread.join()
        self._server.server_close()

    def _on_status(self, status: PlayerStatus) -> None:
        payload = json.dumps(status.to_dict())
        with self._clients_lock:
            for client in self._clients:
                self._put_latest(client, payload)

    @staticmethod
    def _put_latest(client: queue.Queue, item: str | None) -> None:
        """Queue item, dropping the oldest pending message for a slow client."""
        while True:
            try:
                client.put_nowait(item)
                return
            except queue.Full:
                try:
                    client.get_nowait()
                except queue.Empty:
                    pass

    def _register_client(self) -> queue.Queue | None:
        client: queue.Queue = queue.Queue(maxsize=SSE_CLIENT_QUEUE_SIZE)
        with self._clients_lock:
            if self._closing:
                return None
            self._clients.add(client)
        return client

    def _unregister_client(self, client: queue.Queue) -> None:
        with self._clients_lock:
            self._clients.discard(client)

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
                else:
                    self._send_json(404, {"error": "not found"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                action = self.path.removeprefix("/api/")
                if not self.path.startswith("/api/") or action not in CONTROL_ACTIONS:
                    self._send_json(404, {"error": f"unknown action: {action}"})
                    return
                web._control.perform(action)
                self._send_json(202, {"accepted": action})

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
                        try:
                            # Timed wait only to detect browsers that went away.
                            item = client.get(timeout=SSE_KEEPALIVE_SECONDS)
                        except queue.Empty:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                            continue
                        if item is None:
                            break
                        self._send_event(item)
                except (BrokenPipeError, ConnectionResetError):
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
    parser.add_argument("--no-gui", action="store_true", help="do not open the desktop interface")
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
    width_pixels, height_pixels = args.size
    media_dirs = resolve_media_dirs(args.mediadir)

    control = ControlCenter(lambda on_status: MediaPlayer(on_status, width_pixels, height_pixels))
    control.start()
    first_media = find_default_media(media_dirs)
    if first_media is not None:
        control.open_media(first_media)
    else:
        searched = ", ".join(str(d) for d in media_dirs) or "no media directories"
        control.report(f"Silence fills the room / no media files were found / in {searched}")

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
            log.warning("No window can open / the desktop sleeps without light / web only now (%s)", error)

    shutdown_requested = threading.Event()

    def handle_signal(signum: int, frame: object) -> None:
        shutdown_requested.set()
        if desktop is not None:
            desktop.request_quit()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    try:
        if desktop is not None:
            threading.current_thread().name = "DesktopUI"
            desktop.run()
        else:
            shutdown_requested.wait()
    finally:
        web.shutdown()
        control.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
