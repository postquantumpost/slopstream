"""The ControlCenter thread: command and control between the user interfaces and the player."""

from __future__ import annotations

import dataclasses
import math
import os
import queue
import random
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Literal

from slopstream_browse import file_kind
from slopstream_backend import probe_duration_seconds
from slopstream_common import (
    CONTROL_ACTIONS, NAVIGATION_ACTIONS, PLAYLIST_SLOT_ADD_ACTIONS, PLAYLIST_SLOT_APPEND_ACTIONS,
    PLAYLIST_SLOT_CLEAR_ACTIONS, PLAYLIST_SLOT_SWAP_ACTIONS, RECORD_ACTIONS, RECORD_COMPLETION_ACTIONS,
    RECORD_SOURCE_ACTIONS,
    TOGGLE_ACTIONS, XPLAYER_ACTIONS, XPLAYER_SCAN_ACTION, XPLAYER_CONTROL_ACTIONS, XPLAYER_TRIM_ACTIONS,
    STATE_PAUSED, STATE_PLAYING, STATE_STOPPED,
    PlayerStatus, StatusListener, log,
)
from slopstream_player import MediaPlayer
from slopstream_recorder import (
    AudioRecorder, RecorderListener, RecorderStatus, RecordingAnalysis, WAVEFORM_SECONDS,
    analyze_recording, make_trim_preview, recording_identity, trim_recording,
)
from slopstream_xplayer import XPlayerController, XPlayerListener, XPlayerStatus

if TYPE_CHECKING:
    from slopstream_playlist import PlaylistStore
    from slopstream_state import AppState, StateStore

NO_INTERFACE_TIMEOUT_SECONDS = 15.0  # seconds without any interface before stopping and exiting


PlayerFactory = Callable[[StatusListener], MediaPlayer]
RecorderFactory = Callable[[RecorderListener], AudioRecorder]
XPlayerFactory = Callable[[XPlayerListener], XPlayerController]


class ControlCenter:
    """Command and control thread. Each user interface action is a method.

    Methods only queue work and never block, so every interface thread can call them.

    The control center also tracks which interfaces are open. When the last one
    closes it pauses playing media and, unless an interface returns within
    no_interface_timeout_seconds, stops and asks the application to exit. A
    timeout of None waits indefinitely. Without a web interface nothing can
    return, so it stops and exits at once.

    It also composes the application-wide status line: the open interfaces, the
    latest report() message, and the reason for exiting once that begins.
    """

    def __init__(
        self,
        player_factory: PlayerFactory,
        web_enabled: bool = True,
        no_interface_timeout_seconds: float | None = NO_INTERFACE_TIMEOUT_SECONDS,
        playlist_store: PlaylistStore | None = None,
        state_store: StateStore | None = None,
        recorder_factory: RecorderFactory = AudioRecorder,
        xplayer_factory: XPlayerFactory = XPlayerController,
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
        self._state_error_message = ""
        self._playlist_error_message = ""
        self._playlist_error_action = ""
        self._exit_reason = ""
        self._no_interface_deadline_monotonic_seconds: float | None = None  # time.monotonic() seconds
        self._exiting = False
        self._web_url = ""
        self._playlist_path = ""
        self._playlist_name = ""
        self._playlist_files: tuple[str, ...] = ()
        self._playlist_revision = ""
        self._playing_playlist: tuple[str, str] | None = None
        self._playing_entry: tuple[str, int, tuple[str, ...], str] | None = None
        self._next_playlist_request_id = 1
        self._playlist_request_id = 0
        self._playlist_advance_enabled = False
        self._playlist_resume_pending = False
        self._playlist_playback_detached = False
        self._loop_song = False
        self._loop_playlist = False
        self._random_play = False
        self._record_source: Literal["input", "monitor"] = "input"
        self._record_status = RecorderStatus()
        self._record_start_pending = False
        self._xplayer_status = XPlayerStatus()
        self._xplayer_recorded_path = ""
        self._xplayer_waveforms: tuple[tuple[float, ...], ...] = ()
        self._xplayer_analysis: RecordingAnalysis | None = None
        self._xplayer_trim_busy = False
        self._xplayer_record_error = ""
        self._xplayer_record_revision = 0
        self._xplayer_record_attempt_revision: int | None = None
        self._xplayer_record_owner_revision: int | None = None
        self._xplayer_record_owner_path = ""
        self._xplayer_recorder_active = False
        self._waveform_jobs: queue.Queue = queue.Queue()
        self._waveform_thread = threading.Thread(target=self._make_recording_waveforms, daemon=True,
                                                 name="RecordingWaveforms")
        self._trim_preview_dir = tempfile.TemporaryDirectory(prefix="slopstream-xplayer-")
        self._trim_preview_paths: set[str] = set()
        self._trim_preview_sources: dict[str, str] = {}
        self._trim_preview_pending: set[str] = set()
        self._trim_preview_sequence = 0
        self._trim_play_generation = 0
        self._random_remaining: list[int] | None = None
        self._seek_remaining: list[int] | None = None
        self._repeat_current_allowed = True
        self._cycle_completed: list[tuple[str, int | None]] = []
        self._duration_values: dict[str, float | None] = {}
        self._duration_files: tuple[str, ...] | None = None
        self._duration_pending: set[str] = set()
        self._duration_cancel = threading.Event()
        self._duration_jobs: queue.Queue = queue.Queue()
        self._duration_thread = threading.Thread(target=self._probe_playlist_durations, daemon=True,
                                                 name="PlaylistDurations")
        self._playlist_a: tuple[str, str] | None = None
        self._playlist_b: tuple[str, str] | None = None
        self._playlists: tuple[tuple[str, str], ...] = ()
        self._playlist_store = playlist_store
        self._state_store = state_store
        self._restoring = False
        self._restore_entry_pending: AppState | None = None
        self._player = player_factory(self._player_status_changed)
        self._recorder = recorder_factory(self._recorder_status_changed)
        self._xplayer = xplayer_factory(self._xplayer_status_changed)
        configure_recording = getattr(self._xplayer, "set_record_callbacks", None)
        if configure_recording is not None:
            configure_recording(
                self._start_xplayer_recording,
                self._stop_xplayer_recording,
            )
        self._thread = threading.Thread(target=self._run, name="ControlCenter")

    # lifecycle
    def start(self) -> None:
        self._player.start()
        self._duration_thread.start()
        self._waveform_thread.start()
        self._recorder.start()
        self._xplayer.start()
        if self._playlist_store is not None:
            self._commands.put(("refresh_playlists",))
        self._thread.start()

    def shutdown(self) -> None:
        self._duration_cancel.set()
        self._duration_jobs.put(None)
        self._waveform_jobs.put(None)
        self._commands.put(None)
        self._thread.join()
        self._recorder.shutdown()
        self._xplayer.shutdown()
        self._player.shutdown()
        self._waveform_thread.join()
        self._trim_preview_dir.cleanup()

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

    def back_10_seconds(self) -> None:
        self._commands.put(("player", "seek_relative_seconds", (-10.0,)))

    def forward_10_seconds(self) -> None:
        self._commands.put(("player", "seek_relative_seconds", (10.0,)))

    def restart(self) -> None:
        self._commands.put(("player", "seek_seconds", (0.0,)))

    def prev(self) -> None:
        self._commands.put(("navigate", -1))

    def next(self) -> None:
        self._commands.put(("navigate", 1))

    def seek_media(self, position_seconds: float, media_id: int) -> None:
        self._commands.put(("seek_media", position_seconds, media_id))

    def seek_playlist(self, position_seconds: float, media_id: int, request_id: int) -> None:
        self._commands.put(("seek_playlist", position_seconds, media_id, request_id))

    def open_media(self, path: Path) -> None:
        self._commands.put(("player", "open", (Path(path),)))

    def open_and_play(self, path: Path) -> None:
        self._commands.put(("player", "open_and_play", (Path(path),)))

    def restore_state(self, state: AppState) -> None:
        self._commands.put(("restore_state", state))

    def save_state(self) -> None:
        self._commands.put(("save_state",))

    def media_finished(self, media_id: int) -> None:
        self._commands.put(("player", "media_finished", (media_id,)))

    def open_playlist(self, path: Path) -> None:
        self._commands.put(("playlist", str(path)))

    def set_playlist_slot(self, slot: Literal["current", "a", "b"], path: str) -> None:
        self._commands.put(("set_playlist_slot", slot, path))

    def play_playlist(self, path: str) -> None:
        self._commands.put(("play_playlist", path))

    def remove_playlist(self, path: str) -> None:
        self._commands.put(("remove_playlist", path))

    def create_playlist(self, source: Path, on_complete: Callable[[str], None] | None = None) -> None:
        """Create a playlist; on_complete receives an empty string on success or an error message."""
        self._commands.put(("create_playlist", str(source), on_complete))

    def rename_playlist(self, path: Path, name: str) -> None:
        self._commands.put(("rename_playlist", str(path), name))

    def play_playlist_entry(self, path: str, revision: str, index: int) -> None:
        self._commands.put(("playlist_action", "play_entry", path, revision, index))

    def remove_playlist_entry(self, path: str, revision: str, index: int) -> None:
        self._commands.put(("playlist_action", "remove_entry", path, revision, index))

    def randomize_playlist(self, path: str, revision: str, new_list: bool = False) -> None:
        self._commands.put(("playlist_action", "randomize_new" if new_list else "randomize_order", path, revision, -1))

    def add_to_playlist(self) -> None:
        self._commands.put(("add_to_playlist", "current"))

    def add_to_playlist_a(self) -> None:
        self._commands.put(("add_to_playlist", "a"))

    def add_to_playlist_b(self) -> None:
        self._commands.put(("add_to_playlist", "b"))

    def add_browse_to_playlist(
        self, target: Literal["current", "a", "b"], media_paths: list[str]
    ) -> None:
        self._commands.put(("add_files_to_playlist", target, media_paths))

    def delete_browse_file(
        self, path: Path, kind: Literal["media", "playlist"],
        on_complete: Callable[[str], None] | None = None,
    ) -> None:
        self._commands.put(("delete_browse_file", Path(path), kind, on_complete))

    def clear_current_playlist_slot(self) -> None:
        self._commands.put(("clear_playlist_slot", "current"))

    def clear_a_playlist_slot(self) -> None:
        self._commands.put(("clear_playlist_slot", "a"))

    def clear_b_playlist_slot(self) -> None:
        self._commands.put(("clear_playlist_slot", "b"))

    def swap_current_and_a(self) -> None:
        self._commands.put(("swap_playlist_slots", "current", "a"))

    def swap_current_and_b(self) -> None:
        self._commands.put(("swap_playlist_slots", "current", "b"))

    def swap_a_and_b(self) -> None:
        self._commands.put(("swap_playlist_slots", "a", "b"))

    def append_a_to_showing(self) -> None:
        self._commands.put(("append_a_to_showing",))

    def refresh_playlists(self) -> None:
        if self._playlist_store is not None:
            self._commands.put(("refresh_playlists",))

    def set_web_url(self, url: str) -> None:
        """Show url on every interface as the way to open another web interface."""
        self._commands.put(("web_url", url))

    def report(self, message: str) -> None:
        """Show a message on the application-wide status line of every interface."""
        self._commands.put(("message", message))

    def detect_xplayers(self) -> None:
        self._xplayer.detect()

    def search_xplayer(self, text: str) -> None:
        self._xplayer.search(text)

    def clear_xplayer_recording(self) -> None:
        self._commands.put(("clear_xplayer_recording",))

    def _start_xplayer_recording(self) -> None:
        self._commands.put(("xplayer_record_start",))

    def _stop_xplayer_recording(self) -> None:
        self._commands.put(("xplayer_record_stop",))

    def scan_xplayers(self) -> None:
        self._xplayer.scan()

    def perform(self, action: str) -> None:
        """Run a player control or toggle by name."""
        if action in TOGGLE_ACTIONS:
            self._commands.put(("toggle", action))
        elif action in RECORD_SOURCE_ACTIONS:
            self._commands.put(("record_source", action.removeprefix("select_record_")))
        elif action in RECORD_ACTIONS or action in RECORD_COMPLETION_ACTIONS:
            self._commands.put(("record_action", action))
        elif action in XPLAYER_ACTIONS:
            self._commands.put(("xplayer_action", action.removeprefix("select_")))
        elif action == XPLAYER_SCAN_ACTION:
            self.scan_xplayers()
        elif action in XPLAYER_TRIM_ACTIONS:
            self._commands.put(("xplayer_trim_action", action))
        elif action in XPLAYER_CONTROL_ACTIONS:
            if action == "xplayer_record":
                self._commands.put(("xplayer_record_attempt",))
            else:
                self._xplayer.control(action.removeprefix("xplayer_"))
        elif action not in (
            *CONTROL_ACTIONS, *NAVIGATION_ACTIONS, *PLAYLIST_SLOT_ADD_ACTIONS, *PLAYLIST_SLOT_APPEND_ACTIONS,
            *PLAYLIST_SLOT_CLEAR_ACTIONS, *PLAYLIST_SLOT_SWAP_ACTIONS,
        ):
            raise ValueError(f"unknown action: {action}")
        else:
            getattr(self, action)()

    # control thread
    def _player_status_changed(self, status: PlayerStatus) -> None:
        self._commands.put(("status", status))

    def _recorder_status_changed(self, status: RecorderStatus) -> None:
        self._commands.put(("record_status", status))

    def _xplayer_status_changed(self, status: XPlayerStatus) -> None:
        self._commands.put(("xplayer_status", status))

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
            if (kind in ("navigate", "seek_media", "seek_playlist", "play_playlist", "restore_state")
                    or kind == "playlist_action" and command[1] == "play_entry"):
                self._trim_play_generation += 1
            if kind == "player":
                _, method, args = command
                if not self._exiting:
                    if method != "media_finished":
                        self._trim_play_generation += 1
                    if method in ("open", "open_and_play"):
                        self._restore_entry_pending = None
                        self._playing_playlist = None
                        self._playing_entry = None
                        self._random_remaining = None
                        self._seek_remaining = None
                        self._repeat_current_allowed = True
                        self._playlist_advance_enabled = False
                        self._playlist_resume_pending = False
                        self._playlist_playback_detached = False
                    elif method == "stop":
                        self._playlist_advance_enabled = False
                        self._playlist_resume_pending = False
                        self._repeat_current_allowed = False
                    elif method == "play" and self._playing_entry and not self._playlist_advance_enabled:
                        self._playlist_resume_pending = True
                    if method == "play":
                        self._repeat_current_allowed = True
                    getattr(self._player, method)(*args)
            elif kind == "status":
                status = command[1]
                previous_media_id = self.status().media_id
                self._set_status(status)
                if status.media_path in self._trim_preview_pending:
                    self._trim_preview_pending.discard(status.media_path)
                    for preview_path in self._trim_preview_paths - self._trim_preview_pending - {status.media_path}:
                        self._remove_trim_preview(preview_path)
                if not self._restoring and status.media_id and status.media_id != previous_media_id:
                    self._save_state()
                if status.playback_request_id == self._playlist_request_id and self._playing_entry:
                    if status.state == STATE_PLAYING and self._playlist_resume_pending:
                        self._playlist_advance_enabled = True
                        self._playlist_resume_pending = False
                current = self._player.status()
                if (status.state == STATE_STOPPED and status.message == "finished" and not self._exiting
                        and status.media_id == current.media_id and current.state == STATE_STOPPED
                        and current.message == "finished" and self._repeat_current_allowed
                        and current.media_path not in self._trim_preview_paths):
                    if self._loop_song and (not self._playing_entry or self._playlist_advance_enabled):
                        self._player.play()
                    elif (self._playing_entry and self._playlist_advance_enabled
                          and status.playback_request_id == self._playlist_request_id):
                        self._advance_playlist()
            elif kind == "toggle":
                if not self._exiting:
                    action = command[1]
                    setattr(self, "_" + action, not getattr(self, "_" + action))
                    if action == "random_play":
                        self._seek_remaining = None
                        self._random_remaining = None
                        if self._random_play and self._playing_entry:
                            self._start_random_cycle(self._playing_entry[2], self._playing_entry[1])
                    self._restamp_status()
            elif kind == "record_source":
                if not self._exiting:
                    self._record_source = command[1]
                    self._recorder.select_source(self._record_source)
                    self._restamp_status()
            elif kind == "record_status":
                self._record_status = command[1]
                self._record_start_pending = False
                if self._xplayer_record_owner_revision is not None:
                    if self._record_status.state == "recording" and self._record_status.path:
                        self._xplayer_record_owner_path = self._record_status.path
                    elif self._record_status.state == "stopped":
                        if (self._record_status.successful and self._record_status.path
                                and self._record_status.path == self._xplayer_record_owner_path
                                and self._xplayer_record_owner_revision == self._xplayer_record_revision):
                            self._waveform_jobs.put((
                                "analyze", self._xplayer_record_revision,
                                str(Path(self._record_status.path).resolve()),
                            ))
                        self._xplayer_record_owner_revision = None
                        self._xplayer_record_owner_path = ""
                if self._record_status.state == "stopped":
                    self._xplayer_recorder_active = False
                self._restamp_status()
            elif kind == "xplayer_status":
                self._xplayer_status = command[1]
                self._restamp_status()
            elif kind == "xplayer_action":
                if not self._exiting:
                    self._xplayer.select(command[1])
            elif kind in ("xplayer_record_attempt", "clear_xplayer_recording"):
                self._xplayer_record_revision += 1
                self._xplayer_recorded_path = ""
                self._xplayer_waveforms = ()
                self._xplayer_analysis = None
                self._xplayer_record_error = ""
                self._trim_play_generation += 1
                self._restamp_status()
                if kind == "xplayer_record_attempt" and not self._exiting:
                    self._xplayer_record_attempt_revision = self._xplayer_record_revision
                    self._xplayer.record_track()
            elif kind == "xplayer_record_start" and not self._exiting:
                if self._record_status.state == "stopped" and not self._record_start_pending:
                    self._xplayer_record_owner_revision = self._xplayer_record_attempt_revision
                    self._xplayer_record_owner_path = ""
                    self._xplayer_recorder_active = True
                    self._record_start_pending = True
                    self._record_source = "monitor"
                    self._recorder.select_source("monitor")
                    self._recorder.record("monitor")
                else:
                    self._xplayer_record_error = "XPlayer recording could not start: the recorder is already in use"
                self._restamp_status()
            elif kind == "xplayer_record_stop" and not self._exiting:
                if self._xplayer_recorder_active:
                    self._recorder.stop()
            elif kind == "xplayer_trim_action" and not self._exiting:
                action = command[1]
                analysis = self._xplayer_analysis
                path = self._xplayer_recorded_path
                if analysis is not None and path and not self._xplayer_trim_busy:
                    amount = {
                        "xplayer_left_trim_1": analysis.left_trim_seconds,
                        "xplayer_left_trim_2": analysis.left_trim_2_seconds,
                        "xplayer_right_trim_1": analysis.right_trim_seconds,
                        "xplayer_right_trim_2": analysis.right_trim_2_seconds,
                    }.get(action)
                    if action == "xplayer_trim_play":
                        self._trim_preview_sequence += 1
                        output = str(Path(self._trim_preview_dir.name) / f"preview-{self._trim_preview_sequence}.wav")
                        self._trim_preview_paths.add(output)
                        self._trim_preview_sources[output] = path
                        self._trim_preview_pending.add(output)
                        self._trim_play_generation += 1
                        self._waveform_jobs.put((
                            "preview", self._xplayer_record_revision, path, analysis,
                            output, self._trim_play_generation,
                        ))
                    elif amount is not None and 0 < amount < analysis.duration_seconds:
                        self._xplayer_record_revision += 1
                        self._trim_play_generation += 1
                        start = amount if action in ("xplayer_left_trim_1", "xplayer_left_trim_2") else 0.0
                        end = (
                            analysis.duration_seconds - amount
                            if action in ("xplayer_right_trim_1", "xplayer_right_trim_2") else analysis.duration_seconds
                        )
                        self._waveform_jobs.put((
                            "trim", self._xplayer_record_revision, path, analysis, start, end,
                        ))
                    else:
                        self._xplayer_record_error = "No removable silence is available at that edge"
                        self._restamp_status()
                        continue
                    self._xplayer_trim_busy = True
                    self._xplayer_record_error = ""
                    self._restamp_status()
                else:
                    self._xplayer_record_error = (
                        "A trim operation is already in progress" if self._xplayer_trim_busy
                        else "No xplayer recording is ready for trimming"
                    )
                    self._restamp_status()
            elif kind == "xplayer_audio_result":
                _, operation, revision, path, analysis, error, modified, preview, generation = command
                if operation != "analyze":
                    self._xplayer_trim_busy = False
                if revision == self._xplayer_record_revision:
                    if operation == "preview":
                        if error:
                            self._xplayer_record_error = f"Trim playback unavailable: {error}"
                        elif generation == self._trim_play_generation and not self._exiting:
                            self._restore_entry_pending = None
                            self._playing_playlist = None
                            self._playing_entry = None
                            self._random_remaining = None
                            self._seek_remaining = None
                            self._playlist_advance_enabled = False
                            self._playlist_resume_pending = False
                            self._playlist_playback_detached = False
                            self._player.open_and_play(Path(preview))
                    else:
                        self._xplayer_recorded_path = path
                        if not error or modified or operation == "analyze":
                            self._xplayer_analysis = analysis
                            self._xplayer_waveforms = analysis.waveforms if analysis is not None else ()
                        self._xplayer_record_error = f"Recording {operation} failed: {error}" if error else ""
                if preview and (error or revision != self._xplayer_record_revision
                                or generation != self._trim_play_generation):
                    self._remove_trim_preview(preview)
                self._restamp_status()
            elif kind == "record_action":
                if not self._exiting:
                    action = command[1]
                    if action == "record":
                        if self._record_status.state == "stopped":
                            self._record_start_pending = True
                        self._recorder.record(self._record_source)
                    elif action == "pause_recording":
                        self._recorder.pause()
                    elif action == "stop_recording":
                        self._recorder.stop()
                    elif (action == "done_recording" and self._record_status.successful
                          and self._record_status.state == "stopped" and self._record_status.path):
                        path = Path(self._record_status.path)
                        self._record_status = dataclasses.replace(
                            self._record_status, path="", successful=False, message="",
                        )
                        self._restamp_status()
                        self._commands.put(("player", "open", (path,)))
            elif kind == "duration":
                _, cancel, path, duration = command
                if cancel is self._duration_cancel and not cancel.is_set():
                    self._duration_pending.discard(path)
                    if duration is not None or path not in self._duration_values:
                        self._duration_values[path] = duration
                    self._resolve_restored_entry()
                    self._restamp_status()
            elif kind == "restore_state":
                self._restore_state(command[1])
            elif kind == "restore_complete":
                self._restoring = False
            elif kind == "seek_complete":
                if command[1] == self._playlist_request_id:
                    self._save_state()
            elif kind == "save_state":
                self._save_state()
            elif kind == "seek_media":
                if not self._exiting:
                    self._seek_media(command[1], command[2])
            elif kind == "seek_playlist":
                if not self._exiting:
                    self._seek_playlist(command[1], command[2], command[3])
            elif kind == "navigate":
                if not self._exiting:
                    self._navigate_playlist(command[1])
            elif kind == "message":
                self._app_message = command[1]
                self._restamp_status()
            elif kind == "web_url":
                self._web_url = command[1]
                self._restamp_status()
            elif kind == "playlist":
                if not self._exiting:
                    self._open_playlist(Path(command[1]))
            elif kind == "set_playlist_slot":
                if not self._exiting:
                    self._set_playlist_slot(command[1], command[2])
            elif kind == "play_playlist":
                if not self._exiting:
                    self._play_playlist(command[1])
            elif kind == "remove_playlist":
                if not self._exiting:
                    self._remove_playlist(command[1])
            elif kind == "create_playlist":
                error = "application is exiting" if self._exiting else self._create_playlist(Path(command[1]))
                if command[2] is not None:
                    try:
                        command[2](error)
                    except Exception:
                        log.exception("playlist creation callback failed")
            elif kind == "add_to_playlist":
                if not self._exiting:
                    self._add_to_playlist(command[1])
            elif kind == "add_files_to_playlist":
                if not self._exiting:
                    self._add_files_to_playlist(command[1], command[2])
            elif kind == "delete_browse_file":
                if self._exiting:
                    self._complete_browse_delete(command[3], "application is exiting")
                else:
                    self._delete_browse_file(command[1], command[2], command[3])
            elif kind == "finish_delete_browse_file":
                self._delete_media_after_close(command[1], command[2])
            elif kind == "clear_playlist_slot":
                if not self._exiting:
                    self._clear_playlist_slot(command[1])
            elif kind == "swap_playlist_slots":
                if not self._exiting:
                    self._swap_playlist_slots(command[1], command[2])
            elif kind == "append_a_to_showing":
                if not self._exiting:
                    self._append_a_to_showing()
            elif kind == "rename_playlist":
                if not self._exiting:
                    self._rename_playlist(command[1], command[2])
            elif kind == "playlist_action":
                if not self._exiting:
                    self._playlist_action(command[1], command[2], command[3], command[4])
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

    def _save_state(self) -> None:
        if self._state_store is None or self._restoring or self._exiting:
            return
        from slopstream_state import AppState, SavedPlaylistEntry

        status = self._player.status()
        if status.media_path in self._trim_preview_sources:
            status = dataclasses.replace(
                status, media_path=self._trim_preview_sources[status.media_path],
                state=STATE_STOPPED, position_seconds=0.0, duration_seconds=None,
            )
        visible, base_seconds, _ = self._playlist_timeline(status)
        position_seconds = status.current_position_seconds()
        entry = self._playing_entry
        entry_index = entry[1] if visible and entry else None
        playlist_position = base_seconds + position_seconds if visible and base_seconds is not None else None
        pending = self._restore_entry_pending
        pending_path = pending and (pending.playing_playlist_path or pending.playlist_path)
        if pending and pending_path == (entry[0] if entry else None) and pending.media_path == status.media_path:
            entry_index = pending.playlist_entry_index
            playlist_position = pending.playlist_position_seconds
        random_order = None
        random_position = None
        if self._random_play and visible and entry and self._random_remaining is not None:
            order = self._playlist_run()
            random_order = [SavedPlaylistEntry(path, index) for path, index in order]
            random_position = len(self._cycle_completed)
        if pending and pending_path == (entry[0] if entry else None) and pending.media_path == status.media_path:
            random_order, random_position = pending.random_order, pending.random_position
        state = AppState(
            self._playlist_path or None, status.media_path or None, self._loop_song, self._loop_playlist,
            self._random_play, position_seconds, playlist_position, entry_index, random_order, random_position,
            entry[0] if visible and entry else None,
        )
        try:
            self._state_store.save(state)
        except (OSError, ValueError) as error:
            log.error("Could not save player state: %s", error)
            message = f"Could not save player state: {error}"
        else:
            message = ""
        if message != self._state_error_message:
            self._state_error_message = message
            self._restamp_status()

    def _restore_state(self, state: AppState) -> None:
        self._restoring = True
        self._loop_song, self._loop_playlist, self._random_play = (
            state.loop_song, state.loop_playlist, state.random_play
        )
        if state.playlist_path:
            self._open_playlist(Path(state.playlist_path))
        if state.media_path:
            index = state.playlist_entry_index
            playing_path = state.playing_playlist_path or state.playlist_path
            playing_files = self._playlist_files
            playing_name = self._playlist_name
            playing_revision = self._playlist_revision
            if playing_path and playing_path != self._playlist_path:
                try:
                    if self._playlist_store is None:
                        raise ValueError("playlist storage is not configured")
                    data, playing_revision = self._playlist_store.read_snapshot(Path(playing_path))
                    playing_name = data["name"]
                    playing_files = tuple(data["files"])
                except (OSError, ValueError) as error:
                    self._playlist_error(error, "restore")
                    playing_path = None
                    playing_files = ()
            matches = [i for i, path in enumerate(playing_files)
                       if os.path.realpath(path) == os.path.realpath(state.media_path)]
            if index is not None and index in matches:
                self._set_restored_entry(
                    index, state, playing_path, playing_name, playing_files, playing_revision,
                )
            elif index is not None and len(matches) == 1:
                self._set_restored_entry(
                    matches[0], state, playing_path, playing_name, playing_files, playing_revision,
                )
            elif index is not None and len(matches) > 1 and state.playlist_position_seconds is not None:
                self._restore_entry_pending = state
                self._schedule_playlist_durations(playing_files)
            elif index is not None and playing_path:
                self._app_message = ("Could not resolve saved playlist entry; media is not linked to the playlist"
                                     if matches else "Saved playlist entry is no longer available")
            request_id = self._playlist_request_id if self._playing_entry else 0
            self._player.open_at_position(
                Path(state.media_path), request_id, state.media_position_seconds,
                lambda: self._commands.put(("restore_complete",)),
            )
        else:
            self._restoring = False
            self._restamp_status()

    def _set_restored_entry(
        self, index: int, state: AppState | None = None, path: str | None = None,
        name: str | None = None, files: tuple[str, ...] | None = None,
        revision: str | None = None,
    ) -> None:
        path = path or self._playlist_path
        name = name or self._playlist_name
        files = files if files is not None else self._playlist_files
        revision = revision or self._playlist_revision
        self._playing_playlist = (path, name)
        self._playing_entry = (path, index, files, revision)
        self._playlist_request_id = self._next_playlist_request_id
        self._next_playlist_request_id += 1
        self._playlist_advance_enabled = False
        self._playlist_resume_pending = False
        self._playlist_playback_detached = False
        self._cycle_completed = [] if self._random_play else [(path, i) for i, path in enumerate(files[:index])]
        if self._random_play:
            order = state.random_order if state else None
            position = state.random_position if state else None
            if (order is not None and position is not None and order[position].index == index
                    and all(item.index is None or
                            (item.index < len(files) and files[item.index] == item.path) for item in order)):
                self._cycle_completed = [(item.path, item.index) for item in order[:position]]
                self._random_remaining = [item.index for item in reversed(order[position + 1:])
                                          if item.index is not None]
            else:
                if order is not None:
                    self._app_message = "Saved random order no longer matches the playlist; starting a new cycle"
                    log.warning("%s", self._app_message)
                self._start_random_cycle(files, index)

    def _resolve_restored_entry(self) -> None:
        state = self._restore_entry_pending
        if state is None or state.media_path is None:
            return
        try:
            if self._playlist_store is None:
                raise ValueError("playlist storage is not configured")
            playing_path = state.playing_playlist_path or state.playlist_path
            if not playing_path:
                raise ValueError("saved playlist is unavailable")
            data, revision = self._playlist_store.read_snapshot(Path(playing_path))
            files = tuple(data["files"])
        except (OSError, ValueError) as error:
            self._playlist_error(error, "restore")
            self._restore_entry_pending = None
            return
        matches = [i for i, path in enumerate(files) if os.path.realpath(path) == os.path.realpath(state.media_path)]
        needed = set(files[:max(matches)]) if matches else set()
        if not needed.issubset(self._duration_values):
            return
        self._restore_entry_pending = None
        if (not matches or state.playlist_position_seconds is None
                or any(self._duration_values[path] is None for path in needed)):
            self._app_message = "Could not resolve saved playlist entry; media is not linked to the playlist"
            log.warning("%s", self._app_message)
            return
        target = state.playlist_position_seconds - state.media_position_seconds
        durations = {path: value for path, value in self._duration_values.items() if value is not None}
        index = min(matches, key=lambda i: abs(sum(durations[path] for path in files[:i]) - target))
        self._set_restored_entry(
            index, state, playing_path, data["name"], files, revision,
        )
        self._playlist_advance_enabled = self._player.status().state == STATE_PLAYING
        self._player.associate_playlist(self._playlist_request_id)

    def _probe_playlist_durations(self) -> None:
        while True:
            job = self._duration_jobs.get()
            if job is None:
                return
            cancel, files = job
            for path in files:
                if cancel.is_set():
                    break
                duration = probe_duration_seconds(Path(path))
                if duration is not None and (not math.isfinite(duration) or duration < 0):
                    log.warning("Invalid media duration for %s: %s", path, duration)
                    duration = None
                if not cancel.is_set():
                    self._commands.put(("duration", cancel, path, duration))

    def _make_recording_waveforms(self) -> None:
        while True:
            job = self._waveform_jobs.get()
            if job is None:
                return
            operation, revision, path, *args = job
            analysis = None
            modified = False
            preview = ""
            generation = 0
            try:
                if operation == "analyze":
                    analysis = analyze_recording(Path(path))
                elif operation == "trim":
                    previous, start, end = args
                    analysis = trim_recording(Path(path), start, end, previous.file_identity)
                    modified = True
                elif operation == "preview":
                    previous, preview, generation = args
                    if recording_identity(Path(path)) != previous.file_identity:
                        raise RuntimeError("recording changed since the trim displays were calculated")
                    make_trim_preview(Path(path), Path(preview), previous.duration_seconds)
                    if recording_identity(Path(path)) != previous.file_identity:
                        raise RuntimeError("recording changed while preparing trim playback")
                error = ""
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
                log.warning("Recording %s failed for %s: %s", operation, path, exc)
                error = str(exc)
            self._commands.put((
                "xplayer_audio_result", operation, revision, path, analysis, error, modified, preview, generation,
            ))

    def _remove_trim_preview(self, path: str) -> None:
        self._trim_preview_pending.discard(path)
        try:
            Path(path).unlink(missing_ok=True)
        except OSError as error:
            log.warning("Could not remove trim preview %s: %s", path, error)
        else:
            self._trim_preview_paths.discard(path)
            self._trim_preview_sources.pop(path, None)

    def _schedule_playlist_durations(self, files: tuple[str, ...]) -> None:
        if files == self._duration_files:
            return
        self._duration_cancel.set()
        self._duration_cancel = threading.Event()
        self._duration_files = files
        pending = tuple(dict.fromkeys(files))
        self._duration_pending = set(pending)
        self._duration_jobs.put((self._duration_cancel, pending))

    def _playlist_timeline(self, status: PlayerStatus) -> tuple[bool, float | None, float | None]:
        entry = self._playing_entry
        if (not entry or self._playlist_playback_detached
                or status.playback_request_id != self._playlist_request_id):
            return False, None, None
        _, index, files, _ = entry
        self._schedule_playlist_durations(tuple(dict.fromkeys((*files, *(path for path, _ in self._cycle_completed)))))
        if status.duration_seconds is not None and math.isfinite(status.duration_seconds) and status.duration_seconds >= 0:
            self._duration_values[files[index]] = status.duration_seconds
        upcoming = self._playlist_run()[len(self._cycle_completed) + 1:]
        completed = [self._duration_values.get(path) for path, _ in self._cycle_completed]
        remaining = [self._duration_values.get(path) for path, _ in upcoming]
        current = self._duration_values.get(files[index])
        base = sum(value for value in completed if value is not None) if all(
            value is not None for value in completed) else None
        durations = [*completed, current, *remaining]
        total = sum(value for value in durations if value is not None) if all(
            value is not None for value in durations) else None
        if base is not None and status.state == STATE_STOPPED and status.message == "finished" and current is not None:
            base += current
        return True, base, total

    def _playlist_run(self) -> list[tuple[str, int | None]]:
        assert self._playing_entry is not None
        _, index, files, _ = self._playing_entry
        if self._random_play:
            remaining = reversed(self._random_remaining or [])
        elif self._seek_remaining is not None:
            remaining = reversed(self._seek_remaining)
        else:
            remaining = iter(range(index + 1, len(files)))
        return [*self._cycle_completed, (files[index], index), *((files[i], i) for i in remaining)]

    def _seek_error(self, message: str) -> None:
        log.warning("Timeline seek failed: %s", message)
        self._app_message = f"Timeline seek failed: {message}"
        self._restamp_status()

    def _seek_media(self, position_seconds: float, media_id: int) -> None:
        status = self._player.status()
        if (not math.isfinite(position_seconds) or position_seconds < 0 or status.media_id != media_id
                or not status.media_path or status.duration_seconds is None
                or not math.isfinite(status.duration_seconds) or status.duration_seconds < 0):
            self._seek_error("media or duration changed; try again")
            return
        self._player.seek_current_media(media_id, min(position_seconds, status.duration_seconds))

    def _seek_playlist(self, position_seconds: float, media_id: int, request_id: int) -> None:
        status = self._player.status()
        visible, _, total = self._playlist_timeline(status)
        if (not math.isfinite(position_seconds) or position_seconds < 0 or not visible or total is None
                or status.media_id != media_id or status.playback_request_id != request_id):
            self._seek_error("playlist or duration changed; try again")
            return
        run = self._playlist_run()
        target = min(position_seconds, total)
        elapsed = 0.0
        target_run_index = len(run) - 1
        for i, (path, _) in enumerate(run):
            duration = self._duration_values[path]
            assert duration is not None
            if target < elapsed + duration or i == len(run) - 1:
                target_run_index = i
                break
            elapsed += duration
        self._move_to_run_entry(run, target_run_index, max(0.0, target - elapsed), status, "Timeline seek")

    def _navigate_playlist(self, direction: int) -> None:
        status = self._player.status()
        if not self._playlist_timeline(status)[0]:
            self._navigation_error("Playlist navigation", "no active playlist entry")
            return
        run = self._playlist_run()
        target = len(self._cycle_completed) + direction
        while 0 <= target < len(run) and run[target][1] is None:
            target += direction
        if 0 <= target < len(run):
            self._move_to_run_entry(run, target, 0.0, status, "Playlist navigation")

    def _playlist_navigation_available(self) -> tuple[bool, bool]:
        status = self._player.status()
        if not self._playlist_timeline(status)[0]:
            return False, False
        run = self._playlist_run()
        current = len(self._cycle_completed)
        previous = current - 1
        next_entry = current + 1
        while previous >= 0 and run[previous][1] is None:
            previous -= 1
        while next_entry < len(run) and run[next_entry][1] is None:
            next_entry += 1
        return previous >= 0, next_entry < len(run)

    def _navigation_error(self, action: str, message: str) -> None:
        log.warning("%s failed: %s", action, message)
        self._app_message = f"{action} failed: {message}"
        self._restamp_status()

    def _move_to_run_entry(
        self, run: list[tuple[str, int | None]], target_run_index: int, offset: float,
        status: PlayerStatus, action: str,
    ) -> None:
        path, target_index = run[target_run_index]
        if target_index is None:
            self._navigation_error(action, "that entry was removed from the playlist")
            return
        assert self._playing_entry is not None
        playlist_path, current_index, files, revision = self._playing_entry
        try:
            if self._playlist_store is None:
                raise ValueError("playlist storage is not configured")
            self._playlist_store.read_checked(Path(playlist_path), revision)
            if file_kind(Path(path)) != "media":
                raise ValueError(f"not an available media file: {path}")
        except (OSError, ValueError) as error:
            self._navigation_error(action, str(error))
            return
        if target_run_index == len(self._cycle_completed) and target_index == current_index:
            self._player.seek_current_media(status.media_id, offset)
            return
        self._cycle_completed = run[:target_run_index]
        remaining = [index for _, index in reversed(run[target_run_index + 1:]) if index is not None]
        if self._random_play:
            self._random_remaining = remaining
        else:
            self._seek_remaining = remaining
        self._playing_entry = (playlist_path, target_index, files, revision)
        self._playlist_request_id = self._next_playlist_request_id
        self._next_playlist_request_id += 1
        request = self._playlist_request_id
        self._playlist_advance_enabled = status.state == STATE_PLAYING
        self._playlist_resume_pending = False
        self._repeat_current_allowed = True
        self._player.open_at_position(Path(path), request, offset,
                                      lambda: self._commands.put(("seek_complete", request)), status.state)

    def _start_random_cycle(self, files: tuple[str, ...], current_index: int | None = None) -> None:
        self._random_remaining = [index for index in range(len(files)) if index != current_index]
        random.SystemRandom().shuffle(self._random_remaining)

    def _advance_playlist(self) -> None:
        assert self._playing_entry is not None
        path, index, files, revision = self._playing_entry
        self._playlist_advance_enabled = False
        new_cycle = False
        if self._random_play:
            if self._random_remaining is None:
                self._start_random_cycle(files, index)
            if not self._random_remaining and self._loop_playlist:
                self._start_random_cycle(files)
                new_cycle = True
            next_index = self._random_remaining.pop() if self._random_remaining else None
        else:
            if self._seek_remaining is not None:
                next_index = self._seek_remaining.pop() if self._seek_remaining else None
                if next_index is None and self._loop_playlist:
                    self._seek_remaining = None
                    next_index = 0
                    new_cycle = True
            else:
                next_index = index + 1 if index + 1 < len(files) else (0 if self._loop_playlist else None)
                new_cycle = index + 1 >= len(files) and next_index is not None
        if next_index is not None:
            if new_cycle:
                self._cycle_completed.clear()
            else:
                self._cycle_completed.append((files[index], index))
            self._playlist_action("play_entry", path, revision, next_index, automatic=True)

    def _open_playlist(self, path: Path) -> bool:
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
            return False
        self._playlist_error_message = ""
        self._playlist_error_action = ""
        self._refresh_playlists()
        return True

    def _set_playlist_slot(self, slot: str, path: str) -> None:
        if slot == "current":
            self._open_playlist(Path(path))
            return
        if slot not in ("a", "b"):
            raise ValueError(f"unknown playlist slot: {slot}")
        try:
            if self._playlist_store is None:
                raise ValueError("playlist storage is not configured")
            playlist_path = Path(path).resolve(strict=True)
            data, _ = self._playlist_store.read_snapshot(playlist_path)
        except (OSError, ValueError) as error:
            self._playlist_error(error, "set_playlist_slot")
            return
        value = (str(playlist_path), data["name"])
        if slot == "a":
            self._playlist_a = value
        else:
            self._playlist_b = value
        self._playlist_error_message = ""
        self._playlist_error_action = ""
        self._restamp_status()

    def _clear_playlist_slot(self, slot: str) -> None:
        if slot == "current":
            if not self._playlist_path:
                return
            self._playlist_path = self._playlist_name = self._playlist_revision = ""
            self._playlist_files = ()
        elif slot == "a":
            if self._playlist_a is None:
                return
            self._playlist_a = None
        elif slot == "b":
            if self._playlist_b is None:
                return
            self._playlist_b = None
        else:
            raise ValueError(f"unknown playlist slot: {slot}")
        self._restamp_status()

    def _swap_playlist_slots(self, first: str, second: str) -> None:
        if first == "a" and second == "b":
            self._playlist_a, self._playlist_b = self._playlist_b, self._playlist_a
        elif first == "current" and second in ("a", "b"):
            other = self._playlist_a if second == "a" else self._playlist_b
            current = (self._playlist_path, self._playlist_name) if self._playlist_path else None
            if other:
                try:
                    if self._playlist_store is None:
                        raise ValueError("playlist storage is not configured")
                    data, revision = self._playlist_store.read_snapshot(Path(other[0]))
                except (OSError, ValueError) as error:
                    self._playlist_error(error, "swap_playlist_slots")
                    return
                self._playlist_path, self._playlist_name = other[0], data["name"]
                self._playlist_files, self._playlist_revision = tuple(data["files"]), revision
            else:
                self._playlist_path = self._playlist_name = self._playlist_revision = ""
                self._playlist_files = ()
            if second == "a":
                self._playlist_a = current
            else:
                self._playlist_b = current
        else:
            raise ValueError(f"unknown playlist slots: {first}, {second}")
        if self._playlist_error_action == "swap_playlist_slots":
            self._playlist_error_message = ""
            self._playlist_error_action = ""
        self._restamp_status()

    def _create_playlist(self, source: Path) -> str:
        try:
            if self._playlist_store is None:
                raise ValueError("playlist storage is not configured")
            kind = file_kind(source)
            if kind == "directory":
                with os.scandir(source) as entries:
                    files = sorted(
                        (entry.path for entry in entries if file_kind(Path(entry.path)) == "media"),
                        key=lambda path: Path(path).name.casefold(),
                    )
            elif kind == "media":
                files = [str(source)]
            elif kind == "playlist":
                files = self._playlist_store.read(source)["files"]
            else:
                raise ValueError(f"not an available directory, media file, or playlist: {source}")
            path = self._playlist_store.create_from_files("unnamed", files)
        except (OSError, ValueError) as error:
            self._playlist_error(error, "create")
            return self._playlist_error_message
        if not self._open_playlist(path):
            return self._playlist_error_message
        return ""

    def _known_playlist(self, path: str) -> bool:
        return bool(path) and (path == self._playlist_path or any(entry[1] == path for entry in self._playlists))

    def _play_playlist(self, path: str) -> None:
        try:
            if self._playlist_store is None:
                raise ValueError("playlist storage is not configured")
            if not self._known_playlist(path):
                raise ValueError("playlist is no longer available")
            data, revision = self._playlist_store.read_snapshot(Path(path))
        except (OSError, ValueError) as error:
            self._playlist_error(error, "play_playlist")
            return
        if not data["files"]:
            self._playlist_error(ValueError("playlist is empty"), "play_playlist")
            return
        self._playlist_action("play_entry", path, revision, 0)

    def _remove_playlist(self, path: str) -> None:
        try:
            if self._playlist_store is None:
                raise ValueError("playlist storage is not configured")
            if not self._known_playlist(path):
                raise ValueError("playlist is no longer available")
            current = (self._playlist_path, self._playlist_name) if self._playlist_path else None
            slots = [slot for slot in (current, self._playlist_a, self._playlist_b) if slot and slot[0] != path]
            promoted = None
            if current and current[0] == path and slots:
                promoted = self._playlist_store.read_snapshot(Path(slots[0][0]))
            self._playlist_store.remove(Path(path))
            if current and current[0] == path:
                if promoted is not None:
                    data, self._playlist_revision = promoted
                    self._playlist_path = slots[0][0]
                    self._playlist_name = data["name"]
                    self._playlist_files = tuple(data["files"])
                else:
                    self._playlist_path = self._playlist_name = self._playlist_revision = ""
                    self._playlist_files = ()
            self._playlist_a = slots[1] if len(slots) > 1 else None
            self._playlist_b = slots[2] if len(slots) > 2 else None
            if self._playing_entry and self._playing_entry[0] == path:
                self._playing_playlist = None
                self._playing_entry = None
                self._playlist_playback_detached = True
                self._playlist_advance_enabled = False
                self._playlist_resume_pending = False
                self._repeat_current_allowed = False
                self._random_remaining = None
                self._seek_remaining = None
            self._playlists = tuple(entry for entry in self._playlists if entry[1] != path)
        except (OSError, ValueError) as error:
            self._playlist_error(error, "remove_playlist")
            return
        self._playlist_error_message = ""
        self._playlist_error_action = ""
        self._refresh_playlists()

    def _delete_browse_file(
        self, path: Path, kind: Literal["media", "playlist"],
        on_complete: Callable[[str], None] | None,
    ) -> None:
        if kind not in ("media", "playlist"):
            self._complete_browse_delete(on_complete, f"Cannot delete unsupported file type: {kind}")
            return
        if file_kind(path) != kind:
            self._complete_browse_delete(
                on_complete, f"Cannot delete: file is no longer an available {kind} file",
            )
            return
        try:
            if kind == "playlist":
                if self._playlist_store is None:
                    raise ValueError("playlist storage is not configured")
                self._playlist_store.remove(path)
                deleted = str(path)
                if self._playlist_path == deleted:
                    self._playlist_path = self._playlist_name = self._playlist_revision = ""
                    self._playlist_files = ()
                if self._playlist_a and self._playlist_a[0] == deleted:
                    self._playlist_a = None
                if self._playlist_b and self._playlist_b[0] == deleted:
                    self._playlist_b = None
                if self._playing_entry and self._playing_entry[0] == deleted:
                    self._playing_playlist = None
                    self._playing_entry = None
                    self._playlist_playback_detached = True
                    self._playlist_advance_enabled = False
                    self._playlist_resume_pending = False
                    self._repeat_current_allowed = False
                    self._random_remaining = None
                    self._seek_remaining = None
                self._refresh_playlists()
                self._complete_browse_delete(on_complete, "")
                return
            if self._status.media_path == str(path):
                self._playing_playlist = None
                self._playing_entry = None
                self._playlist_advance_enabled = False
                self._playlist_resume_pending = False
                self._repeat_current_allowed = False
                self._random_remaining = None
                self._seek_remaining = None
                self._playlist_playback_detached = True
                self._player.close_if_open(
                    lambda: self._commands.put(("finish_delete_browse_file", path, on_complete))
                )
                return
            self._delete_media_after_close(path, on_complete)
        except (OSError, ValueError) as error:
            message = f"Cannot delete {path.name}: {error}"
            log.warning(message)
            self._complete_browse_delete(on_complete, message)

    def _delete_media_after_close(
        self, path: Path, on_complete: Callable[[str], None] | None,
    ) -> None:
        try:
            path.unlink()
            self._restamp_status()
            error = ""
        except OSError as error_value:
            error = f"Cannot delete {path.name}: {error_value}"
            log.warning(error)
        self._complete_browse_delete(on_complete, error)

    @staticmethod
    def _complete_browse_delete(on_complete: Callable[[str], None] | None, error: str) -> None:
        if on_complete is not None:
            try:
                on_complete(error)
            except Exception:
                log.exception("browse delete callback failed")

    def _rename_playlist(self, path: str, name: str) -> None:
        try:
            if self._playlist_store is None:
                raise ValueError("playlist storage is not configured")
            selected = {self._playlist_path}
            selected.update(slot[0] for slot in (self._playlist_a, self._playlist_b) if slot)
            if not path or path not in selected:
                raise ValueError("playlist is no longer in a slot")
            new_path, data, previous_revision, revision = self._playlist_store.rename_snapshot(Path(path), name)
            renamed = (str(new_path), data["name"])
            if self._playlist_path == path:
                self._playlist_path, self._playlist_name = renamed
                self._playlist_files = tuple(data["files"])
            if self._playlist_a and self._playlist_a[0] == path:
                self._playlist_a = renamed
            if self._playlist_b and self._playlist_b[0] == path:
                self._playlist_b = renamed
            if self._playing_entry and self._playing_entry[0] == path:
                if self._playing_entry[3] == previous_revision:
                    self._playing_playlist = renamed
                    self._playing_entry = (renamed[0], self._playing_entry[1], self._playing_entry[2], revision)
                else:
                    self._playing_playlist = None
                    self._playing_entry = None
                    self._playlist_playback_detached = True
        except (OSError, ValueError) as error:
            self._playlist_error(error, "rename")
            return
        self._playlist_error_message = ""
        self._playlist_error_action = ""
        self._refresh_playlists()

    def _add_to_playlist(self, target: Literal["current", "a", "b"]) -> None:
        try:
            with self._lock:
                media_path = self._status.media_path
            if not media_path:
                raise ValueError("no media is open")
            self._add_files_to_playlist(target, [media_path])
        except (OSError, ValueError) as error:
            self._playlist_error(error, "add")

    def _add_files_to_playlist(
        self, target: Literal["current", "a", "b"], media_paths: list[str], copy_existing: bool = False,
    ) -> None:
        try:
            if self._playlist_store is None:
                raise ValueError("playlist storage is not configured")
            if not copy_existing and (
                not media_paths or any(file_kind(Path(path)) != "media" for path in media_paths)
            ):
                raise ValueError("no media files were selected")
            slot = self._playlist_a if target == "a" else self._playlist_b if target == "b" else None
            playlist_path = self._playlist_path if target == "current" else slot[0] if slot else ""
            if playlist_path:
                if not media_paths:
                    self._refresh_playlists()
                    return
                old_files = self._playlist_files
                old_revision = self._playlist_revision
                data, previous_revision, revision = self._playlist_store.append_files_snapshot(
                    Path(playlist_path), media_paths,
                )
                if playlist_path == self._playlist_path:
                    self._playlist_name = data["name"]
                    self._playlist_files = tuple(data["files"])
                    self._playlist_revision = revision
                if self._playing_entry and self._playing_entry[0] == playlist_path == self._playlist_path:
                    if (self._playing_entry[2] == old_files == self._playlist_files[:-len(media_paths)]
                            and self._playing_entry[3] == old_revision == previous_revision):
                        self._playing_entry = (self._playlist_path, self._playing_entry[1],
                                               self._playlist_files, revision)
                        if self._random_remaining is not None:
                            self._random_remaining.extend(range(len(old_files), len(self._playlist_files)))
                            random.SystemRandom().shuffle(self._random_remaining)
                        if self._seek_remaining is not None:
                            self._seek_remaining[0:0] = list(range(len(old_files), len(self._playlist_files)))
                    else:
                        self._playing_entry = None
                        self._playlist_playback_detached = True
            else:
                path = self._playlist_store.create_from_files("unnamed", media_paths)
                if target == "current":
                    self._playlist_path = str(path)
                    self._playlist_name = "unnamed"
                    self._playlist_files = tuple(media_paths)
                elif target == "a":
                    self._playlist_a = (str(path), "unnamed")
                else:
                    self._playlist_b = (str(path), "unnamed")
        except (OSError, ValueError) as error:
            self._playlist_error(error, "add")
            return
        self._playlist_error_message = ""
        self._playlist_error_action = ""
        self._refresh_playlists()

    def _append_a_to_showing(self) -> None:
        if self._playlist_a is None:
            return
        try:
            if self._playlist_store is None:
                raise ValueError("playlist storage is not configured")
            data = self._playlist_store.read(Path(self._playlist_a[0]))
        except (OSError, ValueError) as error:
            self._playlist_error(error, "append_a_to_showing")
            return
        self._add_files_to_playlist("current", list(data["files"]), copy_existing=True)

    def _playlist_action(self, action: str, path: str, revision: str, index: int, automatic: bool = False) -> None:
        try:
            if self._playlist_store is None:
                raise ValueError("playlist storage is not configured")
            if not path:
                raise ValueError("no playlist is available")
            if action != "play_entry" and path != self._playlist_path:
                raise ValueError("the showing playlist changed; select an entry again")
            playlist = Path(path)
            if action == "play_entry":
                self._restore_entry_pending = None
                data = self._playlist_store.read_checked(playlist, revision)
                files = tuple(data["files"])
                if not 0 <= index < len(files):
                    raise ValueError("playlist entry is no longer available")
                media = Path(files[index])
                if file_kind(media) != "media":
                    raise ValueError(f"not an available media file: {media}")
                self._playing_playlist = (path, data["name"])
                self._playing_entry = (path, index, files, revision)
                if not automatic:
                    self._cycle_completed.clear()
                    self._duration_cancel.set()
                    self._duration_values.clear()
                    self._duration_files = None
                    self._random_remaining = None
                    self._seek_remaining = None
                    if self._random_play:
                        self._start_random_cycle(files, index)
                self._playlist_playback_detached = False
                self._repeat_current_allowed = True
                self._playlist_request_id = self._next_playlist_request_id
                self._next_playlist_request_id += 1
                self._playlist_advance_enabled = True
                self._playlist_resume_pending = False
                self._player.open_and_play_playlist(media, self._playlist_request_id)
            elif action == "remove_entry":
                data, new_revision = self._playlist_store.remove_entry(playlist, index, revision)
                files = tuple(data["files"])
                if self._playing_entry and self._playing_entry[0] == path:
                    old_index = self._playing_entry[1]
                    if self._playing_entry[3] != revision or old_index == index:
                        self._playing_playlist = None
                        self._playing_entry = None
                        self._playlist_playback_detached = True
                    else:
                        self._playing_entry = (path, old_index - (index < old_index), files, new_revision)
                        self._cycle_completed = [
                            (media, None if item is None or item == index else item - (index < item))
                            for media, item in self._cycle_completed
                        ]
                        if self._random_remaining is not None:
                            self._random_remaining = [
                                item - (index < item) for item in self._random_remaining if item != index
                            ]
                        if self._seek_remaining is not None:
                            self._seek_remaining = [
                                item - (index < item) for item in self._seek_remaining if item != index
                            ]
                self._playlist_files = files
                self._playlist_revision = new_revision
                self._playlist_name = data["name"]
            elif action == "randomize_order":
                data, new_revision, order = self._playlist_store.shuffle(playlist, revision)
                files = tuple(data["files"])
                if self._playing_entry and self._playing_entry[0] == path:
                    if self._playing_entry[3] == revision:
                        self._playing_entry = (path, order.index(self._playing_entry[1]), files, new_revision)
                        self._cycle_completed = [
                            (media, order.index(item) if item is not None else None)
                            for media, item in self._cycle_completed
                        ]
                        if self._random_remaining is not None:
                            self._random_remaining = [order.index(item) for item in self._random_remaining]
                        if self._seek_remaining is not None:
                            self._seek_remaining = [order.index(item) for item in self._seek_remaining]
                    else:
                        self._playing_playlist = None
                        self._playing_entry = None
                        self._playlist_playback_detached = True
                self._playlist_files = files
                self._playlist_revision = new_revision
                self._playlist_name = data["name"]
            elif action == "randomize_new":
                new_path = self._playlist_store.shuffled_copy(playlist, revision)
                self._playlist_b = self._playlist_a
                self._playlist_a = (str(new_path), "unnamed")
            else:
                raise ValueError(f"unknown playlist action: {action}")
        except (OSError, ValueError) as error:
            if automatic and action == "play_entry":
                self._playing_playlist = None
                self._playing_entry = None
                self._playlist_playback_detached = True
                self._playlist_advance_enabled = False
                self._playlist_resume_pending = False
                self._repeat_current_allowed = False
            self._playlist_error(error, action)
            return
        self._playlist_error_message = ""
        self._playlist_error_action = ""
        self._refresh_playlists()

    def _refresh_playlists(self) -> None:
        try:
            if self._playlist_store is None:
                return
            if self._playlist_path:
                data, revision = self._playlist_store.read_snapshot(Path(self._playlist_path))
                self._playlist_name = data["name"]
                self._playlist_files = tuple(data["files"])
                self._playlist_revision = revision
            if self._playing_entry:
                playing_path, _, _, playing_revision = self._playing_entry
                data, revision = self._playlist_store.read_snapshot(Path(playing_path))
                if playing_revision != revision:
                    self._playing_playlist = None
                    self._playing_entry = None
                    self._playlist_playback_detached = True
                    self._app_message = "Playlist changed; playing entry is no longer tracked"
                else:
                    self._playing_playlist = (playing_path, data["name"])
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
        if not opened and self._open_interfaces[kind]:
            self._save_state()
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
        if self._no_interface_timeout_seconds is None:
            self._no_interface_deadline_monotonic_seconds = None
            log.info("Every interface closed; pausing. Waiting for one to return.")
            return
        self._no_interface_deadline_monotonic_seconds = time.monotonic() + self._no_interface_timeout_seconds
        log.info(
            "Every interface closed; pausing. Exiting in %g seconds unless one returns.",
            self._no_interface_timeout_seconds,
        )

    def _begin_exit(self, reason: str) -> None:
        if self._exiting:
            return
        self._save_state()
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
        messages = [message for message in
                    (self._app_message, self._playlist_error_message, self._state_error_message,
                     self._record_status.message, self._xplayer_record_error) if message]
        return " \u2014 ".join([interfaces_text, *messages])

    def _restamp_status(self) -> None:
        """Send the current status again with fresh application-wide fields."""
        with self._lock:
            status = self._status
        self._set_status(status)

    def _set_status(self, status: PlayerStatus) -> None:
        with self._lock:
            previous_playlist_path = self._status.playlist_path
        pending = self._restore_entry_pending
        if (pending and self._playing_playlist
                and (pending.playing_playlist_path or pending.playlist_path) != self._playing_playlist[0]):
            self._restore_entry_pending = None
        detached = self._playlist_playback_detached
        visible, position_base_seconds, duration_seconds = self._playlist_timeline(status)
        previous_available, next_available = self._playlist_navigation_available()
        status = dataclasses.replace(
            status, web_url=self._web_url, app_status=self._app_status(), playlist_path=self._playlist_path,
            playlist_name=self._playlist_name, playlist_files=self._playlist_files,
            playlist_revision=self._playlist_revision,
            playing_playlist_path=self._playing_playlist[0] if self._playing_playlist else "",
            playing_playlist_name=self._playing_playlist[1] if self._playing_playlist else "",
            playlist_playback_detached=detached,
            playlist_timeline_visible=visible, playlist_position_base_seconds=position_base_seconds,
            playlist_duration_seconds=duration_seconds,
            playlist_duration_calculating=visible and bool(self._duration_pending),
            playlist_previous_available=previous_available, playlist_next_available=next_available,
            loop_song=self._loop_song, loop_playlist=self._loop_playlist, random_play=self._random_play,
            record_source=self._record_source,
            record_state=self._record_status.state, record_path=self._record_status.path,
            record_successful=self._record_status.successful, record_message=self._record_status.message,
            xplayer_selected=self._xplayer_status.selected,
            xplayer1_availability=self._xplayer_status.availability[0],
            xplayer2_availability=self._xplayer_status.availability[1],
            xplayer_preview_data_url=self._xplayer_status.preview_data_url,
            xplayer_playback_state=self._xplayer_status.playback_state,
            xplayer_search_available=self._xplayer_status.search_available,
            xplayer1_state=self._xplayer_status.xplayer1_state,
            xplayer_input_active=self._xplayer_status.input_active,
            xplayer_search_clear_revision=self._xplayer_status.search_clear_revision,
            xplayer_recorded_path=self._xplayer_recorded_path,
            xplayer_waveforms=self._xplayer_waveforms,
            xplayer_waveform_seconds=WAVEFORM_SECONDS,
            xplayer_record_duration_seconds=(self._xplayer_analysis.duration_seconds if self._xplayer_analysis else 0.0),
            xplayer_left_trim_seconds=(self._xplayer_analysis.left_trim_seconds if self._xplayer_analysis else None),
            xplayer_right_trim_seconds=(self._xplayer_analysis.right_trim_seconds if self._xplayer_analysis else None),
            xplayer_left_trim_2_seconds=(self._xplayer_analysis.left_trim_2_seconds if self._xplayer_analysis else None),
            xplayer_right_trim_2_seconds=(self._xplayer_analysis.right_trim_2_seconds if self._xplayer_analysis else None),
            xplayer_trim_busy=self._xplayer_trim_busy,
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
        if previous_playlist_path != self._playlist_path:
            self._save_state()
