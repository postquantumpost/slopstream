"""The MediaPlayer thread: the generic media player that drives a media type backend."""

from __future__ import annotations

import dataclasses
import queue
import threading
from pathlib import Path
from typing import Callable

from slopstream_backend import (
    BackendEvents,
    BackendFactory,
    MediaBackend,
    MediaPlayerInterface,
    default_backend_factory,
)
from slopstream_common import (
    DEFAULT_HEIGHT_PIXELS,
    DEFAULT_WIDTH_PIXELS,
    STATE_NO_MEDIA,
    STATE_PAUSED,
    STATE_PLAYING,
    STATE_STOPPED,
    PlayerStatus,
    StatusListener,
    UnsupportedActionError,
    log,
)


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

    def open_and_play(self, path: Path) -> None:
        self._commands.put(("open_and_play", (Path(path),)))

    def open_and_play_playlist(self, path: Path, request_id: int) -> None:
        self._commands.put(("open_and_play", (Path(path), request_id)))

    def open_at_position(
        self, path: Path, request_id: int, position_seconds: float, on_complete: Callable[[], None],
        playback_state: str = STATE_STOPPED,
    ) -> None:
        self._commands.put(("open_at_position", (Path(path), request_id, position_seconds, on_complete, playback_state)))

    def associate_playlist(self, request_id: int) -> None:
        self._commands.put(("associate_playlist", (request_id,)))

    def media_finished(self, media_id: int) -> None:
        self._commands.put(("media_finished", (media_id,)))

    def play(self) -> None:
        self._commands.put(("play", ()))

    def pause(self) -> None:
        self._commands.put(("pause", ()))

    def stop(self) -> None:
        self._commands.put(("stop", ()))

    def stop_if_open(self, on_complete: Callable[[], None]) -> None:
        self._commands.put(("stop_if_open", (on_complete,)))

    def close_if_open(self, on_complete: Callable[[], None]) -> None:
        self._commands.put(("close_if_open", (on_complete,)))

    def seek_relative_seconds(self, offset_seconds: float) -> None:
        self._commands.put(("seek_relative_seconds", (offset_seconds,)))

    def seek_seconds(self, position_seconds: float) -> None:
        self._commands.put(("seek_seconds", (position_seconds,)))

    def seek_current_media(self, media_id: int, position_seconds: float) -> None:
        self._commands.put(("seek_current_media", (media_id, position_seconds)))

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
        elif name == "open_and_play":
            self._open_backend(*args)
            if self._backend is not None:
                self._backend.play()
        elif name == "open_at_position":
            path, request_id, position_seconds, on_complete, playback_state = args
            try:
                self._open_backend(path, request_id)
                if self._backend is not None and position_seconds:
                    self._mark_seek()
                    self._backend.seek_seconds(position_seconds)
                if self._backend is not None and playback_state == STATE_PLAYING:
                    self._backend.play()
                elif self._backend is not None and playback_state == STATE_PAUSED:
                    self._backend.restore_paused()
            finally:
                on_complete()
        elif name == "associate_playlist":
            self._publish(playback_request_id=args[0])
        elif name == "seek_current_media":
            if self._backend is not None and self.status().media_id == args[0]:
                self._mark_seek()
                self._backend.seek_seconds(args[1])
        elif name == "set_desktop_output":
            self._desktop_output = args[0]
            if self._backend is not None:
                self._backend.set_desktop_output(self._desktop_output)
        elif name == "media_finished":
            status = self.status()
            if (self._backend is not None and status.media_id == args[0]
                    and status.state == STATE_PLAYING and status.duration_seconds is None):
                self._backend.reached_end()
        elif name == "stop_if_open":
            try:
                if self._backend is not None:
                    self._backend.stop()
            finally:
                args[0]()
        elif name == "close_if_open":
            try:
                if self._backend is not None:
                    self._backend.close()
                    self._backend = None
                    self._publish(
                        state=STATE_NO_MEDIA, media_name="", media_path="", message="",
                        position_seconds=0.0, duration_seconds=None,
                    )
            finally:
                args[0]()
        elif self._backend is None:
            self._publish(message=f"can not {name}: no media is open")
        else:
            if name in ("seek_seconds", "seek_relative_seconds"):
                self._mark_seek()
            getattr(self._backend, name)(*args)
            if name == "close":
                self._backend = None
                self._publish(
                    state=STATE_NO_MEDIA, media_name="", media_path="", message="",
                    position_seconds=0.0, duration_seconds=None,
                )

    def _mark_seek(self) -> None:
        with self._lock:
            self._status = dataclasses.replace(self._status, seek_revision=self._status.seek_revision + 1)

    def _open_backend(self, path: Path, playback_request_id: int = 0) -> None:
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
                state=STATE_STOPPED, media_name=path.stem, media_path=str(path), media_id=media_id,
                playback_request_id=playback_request_id,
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
