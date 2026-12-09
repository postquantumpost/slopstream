"""The ControlCenter thread: command and control between the user interfaces and the player."""

from __future__ import annotations

import dataclasses
import queue
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from slopstream_common import CONTROL_ACTIONS, PlayerStatus, StatusListener, log
from slopstream_player import MediaPlayer

if TYPE_CHECKING:
    from slopstream_playlist import PlaylistStore

NO_INTERFACE_TIMEOUT_SECONDS = 60.0  # seconds without any interface before stopping and exiting


PlayerFactory = Callable[[StatusListener], MediaPlayer]


class ControlCenter:
    """Command and control thread. Each user interface action is a method.

    Methods only queue work and never block, so every interface thread can call them.

    The control center also tracks which interfaces are open. When the last one
    closes it pauses playing media and, unless an interface returns within
    no_interface_timeout_seconds, stops and asks the application to exit. Without
    a web interface nothing can return, so it stops and exits at once.

    It also composes the application-wide status line: the open interfaces, the
    latest report() message, and the reason for exiting once that begins.
    """

    def __init__(
        self,
        player_factory: PlayerFactory,
        web_enabled: bool = True,
        no_interface_timeout_seconds: float = NO_INTERFACE_TIMEOUT_SECONDS,
        playlist_store: PlaylistStore | None = None,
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
        self._open_interfaces = {"desktop": 0, "web": 0}  # open interfaces, by kind
        self._app_message = ""  # latest report() message
        self._playlist_error_message = ""
        self._playlist_error_action = ""
        self._exit_reason = ""
        self._no_interface_deadline_monotonic_seconds: float | None = None  # time.monotonic() seconds
        self._exiting = False
        self._web_url = ""
        self._playlist_path = ""
        self._playlist_name = ""
        self._playlist_files: tuple[str, ...] = ()
        self._playlist_a: tuple[str, str] | None = None
        self._playlist_b: tuple[str, str] | None = None
        self._playlists: tuple[tuple[str, str], ...] = ()
        self._playlist_store = playlist_store
        self._player = player_factory(self._player_status_changed)
        self._thread = threading.Thread(target=self._run, name="ControlCenter")

    # lifecycle
    def start(self) -> None:
        self._player.start()
        if self._playlist_store is not None:
            self._commands.put(("refresh_playlists",))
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

    def open_and_play(self, path: Path) -> None:
        self._commands.put(("player", "open_and_play", (Path(path),)))

    def open_playlist(self, path: Path) -> None:
        self._commands.put(("playlist", str(path)))

    def rename_playlist(self, path: Path, name: str) -> None:
        self._commands.put(("rename_playlist", str(path), name))

    def add_to_playlist(self) -> None:
        self._commands.put(("add_to_playlist",))

    def refresh_playlists(self) -> None:
        if self._playlist_store is not None:
            self._commands.put(("refresh_playlists",))

    def set_web_url(self, url: str) -> None:
        """Show url on every interface as the way to open another web interface."""
        self._commands.put(("web_url", url))

    def report(self, message: str) -> None:
        """Show a message on the application-wide status line of every interface."""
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
                self._app_message = command[1]
                self._restamp_status()
            elif kind == "web_url":
                self._web_url = command[1]
                self._restamp_status()
            elif kind == "playlist":
                if not self._exiting:
                    self._open_playlist(Path(command[1]))
            elif kind == "add_to_playlist":
                if not self._exiting:
                    self._add_to_playlist()
            elif kind == "rename_playlist":
                if not self._exiting:
                    self._rename_playlist(command[1], command[2])
            elif kind == "refresh_playlists":
                if not self._exiting:
                    self._refresh_playlists()
            elif kind == "interface":
                self._interface_changed(command[1], command[2])
                self._restamp_status()
            elif kind == "exit":
                self._begin_exit(command[1])

    def _playlist_error(self, error: Exception, action: str) -> None:
        log.error("Playlist action failed: %s", error)
        self._playlist_error_message = f"Playlist action failed: {error}"
        self._playlist_error_action = action
        self._restamp_status()

    def _open_playlist(self, path: Path) -> None:
        try:
            if self._playlist_store is None:
                raise ValueError("playlist storage is not configured")
            data = self._playlist_store.read(path)
            new_path = str(path.resolve(strict=True))
            if self._playlist_path and new_path != self._playlist_path:
                self._playlist_b = self._playlist_a
                self._playlist_a = (self._playlist_path, self._playlist_name)
            self._playlist_path = new_path
            self._playlist_name = data["name"]
            self._playlist_files = tuple(data["files"])
        except (OSError, ValueError) as error:
            self._playlist_error(error, "open")
            return
        self._playlist_error_message = ""
        self._playlist_error_action = ""
        self._refresh_playlists()

    def _rename_playlist(self, path: str, name: str) -> None:
        try:
            if self._playlist_store is None:
                raise ValueError("playlist storage is not configured")
            selected = {self._playlist_path}
            selected.update(slot[0] for slot in (self._playlist_a, self._playlist_b) if slot)
            if not path or path not in selected:
                raise ValueError("playlist is no longer in a slot")
            new_path, data = self._playlist_store.rename(Path(path), name)
            renamed = (str(new_path), data["name"])
            if self._playlist_path == path:
                self._playlist_path, self._playlist_name = renamed
                self._playlist_files = tuple(data["files"])
            if self._playlist_a and self._playlist_a[0] == path:
                self._playlist_a = renamed
            if self._playlist_b and self._playlist_b[0] == path:
                self._playlist_b = renamed
        except (OSError, ValueError) as error:
            self._playlist_error(error, "rename")
            return
        self._playlist_error_message = ""
        self._playlist_error_action = ""
        self._refresh_playlists()

    def _add_to_playlist(self) -> None:
        try:
            if self._playlist_store is None:
                raise ValueError("playlist storage is not configured")
            with self._lock:
                media_path = self._status.media_path
            if not media_path:
                raise ValueError("no media is open")
            if self._playlist_path:
                data = self._playlist_store.append(Path(self._playlist_path), media_path)
                self._playlist_name = data["name"]
                self._playlist_files = tuple(data["files"])
            else:
                path = self._playlist_store.create("unnamed", media_path)
                self._playlist_path = str(path)
                self._playlist_name = "unnamed"
                self._playlist_files = (media_path,)
        except (OSError, ValueError) as error:
            self._playlist_error(error, "add")
            return
        self._playlist_error_message = ""
        self._playlist_error_action = ""
        self._refresh_playlists()

    def _refresh_playlists(self) -> None:
        try:
            if self._playlist_store is None:
                return
            if self._playlist_path:
                data = self._playlist_store.read(Path(self._playlist_path))
                self._playlist_name = data["name"]
                self._playlist_files = tuple(data["files"])
            for attr in ("_playlist_a", "_playlist_b"):
                slot = getattr(self, attr)
                if slot:
                    name = self._playlist_store.read(Path(slot[0]))["name"]
                    setattr(self, attr, (slot[0], name))
            entries = self._playlist_store.list()
            self._playlists = tuple((entry["name"], entry["path"]) for entry in entries)
        except (OSError, ValueError) as error:
            self._playlist_error(error, "refresh")
            return
        if self._playlist_error_action == "refresh":
            self._playlist_error_message = ""
            self._playlist_error_action = ""
        self._restamp_status()

    def _interface_changed(self, kind: str, opened: bool) -> None:
        if self._exiting:
            return
        if kind == "desktop":
            self._player.set_desktop_output(opened)
        if opened:
            self._open_interfaces[kind] += 1
            self._no_interface_deadline_monotonic_seconds = None
            return
        self._open_interfaces[kind] = max(0, self._open_interfaces[kind] - 1)
        if sum(self._open_interfaces.values()) > 0:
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
        self._exit_reason = reason
        self._no_interface_deadline_monotonic_seconds = None
        log.info("Stopping and exiting: %s", reason)
        self._restamp_status()  # before the exit listeners close the interfaces
        self._player.stop()
        self._exit_event.set()
        with self._lock:
            exit_listeners = list(self._exit_listeners)
        for listener in exit_listeners:
            try:
                listener()
            except Exception:
                log.exception("exit listener failed")

    def _app_status(self) -> str:
        if self._exiting:
            return f"exiting: {self._exit_reason}"
        parts = []
        if self._open_interfaces["desktop"]:
            parts.append("desktop")
        web_count = self._open_interfaces["web"]
        if web_count:
            parts.append(f"{web_count} web interface{'' if web_count == 1 else 's'}")
        interfaces_text = " and ".join(parts) + " open" if parts else "no interface open"
        messages = [message for message in (self._app_message, self._playlist_error_message) if message]
        return " \u2014 ".join([interfaces_text, *messages])

    def _restamp_status(self) -> None:
        """Send the current status again with fresh application-wide fields."""
        with self._lock:
            status = self._status
        self._set_status(status)

    def _set_status(self, status: PlayerStatus) -> None:
        status = dataclasses.replace(
            status, web_url=self._web_url, app_status=self._app_status(), playlist_path=self._playlist_path,
            playlist_name=self._playlist_name, playlist_files=self._playlist_files,
            playlist_a=self._playlist_a, playlist_b=self._playlist_b, playlists=self._playlists,
        )
        with self._lock:
            self._status = status
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(status)
            except Exception:
                log.exception("status listener failed")
