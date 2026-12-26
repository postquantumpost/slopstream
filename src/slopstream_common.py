"""Names, constants and the player status shared by every part of slopstream."""

from __future__ import annotations

import dataclasses
import logging
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Callable, Literal

from slopstream_version import __version__

APP_NAME = "slopstream"
DEFAULT_PORT = 61616
DEFAULT_WIDTH_PIXELS = 1024
DEFAULT_HEIGHT_PIXELS = 768

# Player controls shown by every user interface, in display order.
CONTROL_ACTIONS = ("play", "pause", "back_10_seconds", "forward_10_seconds", "stop")
TOGGLE_ACTIONS = ("loop_song", "loop_playlist", "random_play")
NAVIGATION_ACTIONS = ("prev", "restart", "next")
PLAYLIST_SLOT_ADD_ACTIONS = ("add_to_playlist_a", "add_to_playlist_b")
PLAYLIST_SLOT_SET_ACTIONS = ("set_slot_current", "set_slot_a", "set_slot_b")
PLAYLIST_SLOT_CLEAR_ACTIONS = (
    "clear_current_playlist_slot", "clear_a_playlist_slot", "clear_b_playlist_slot",
)
PLAYLIST_SLOT_SWAP_ACTIONS = ("swap_current_and_a", "swap_current_and_b", "swap_a_and_b")
PLAYLIST_SLOT_APPEND_ACTIONS = ("append_a_to_showing",)
RECORD_SOURCE_ACTIONS = ("select_record_input", "select_record_monitor")
RECORD_ACTIONS = ("record", "pause_recording", "stop_recording")
RECORD_COMPLETION_ACTIONS = ("done_recording",)
XPLAYER_ACTIONS = ("select_xplayer1", "select_xplayer2")
XPLAYER_SCAN_ACTION = "scan_xplayers"
XPLAYER_CONTROL_ACTIONS = (
    "xplayer_play", "xplayer_pause", "xplayer_stop", "xplayer_record",
)
XPLAYER_TRIM_ACTIONS = (
    "xplayer_trim_play", "xplayer_left_trim_1", "xplayer_left_trim_2",
    "xplayer_right_trim_2", "xplayer_right_trim_1",
)
# Interface buttons on the title line, in display order from left to right.
# "quit" closes only the interface it is clicked in; "quit_all" exits the application.
INTERFACE_ACTIONS = ("quit", "quit_all")
# Button labels with their icons, shared by every user interface.
BUTTON_LABELS = {
    "play": "\u25b6 play",
    "pause": "\u23f8 pause",
    "back_10_seconds": "-10s",
    "forward_10_seconds": "+10s",
    "stop": "\u23f9 stop",
    "loop_song": "loop song",
    "loop_playlist": "loop playlist",
    "random_play": "random play",
    "restart": "restart",
    "prev": "prev",
    "next": "next",
    "quit": "\u2715 quit",
    "quit_all": "\u23fb quit all",
    "copy_url": "\u29c9 copy",  # copies the web interface address to the clipboards
    "copied": "\u2713 copied",  # shown briefly on the copy button after a copy
    "browse_home": "\u2302 home",
    "browse_select": "\u25b8 select",
    "browse_media": "\u25b6 open media",
    "browse_playlist": "\u266b open playlist",
    "browse_recursive": "recursive",
    "browse_search": "search",
    "browse_search_recursive": "search recursive",
    "browse_search_next": "next",
    "browse_search_prev": "prev",
    "browse_search_wrap": "wrap",
    "browse_delete_media": "delete media file",
    "browse_delete_playlist": "delete playlist",
    "add_playlist": "\u2795 add to showing playlist",
    "add_to_playlist_a": "add to A playlist",
    "add_to_playlist_b": "add to B playlist",
    "clear_current_playlist_slot": "clear slot showing",
    "clear_a_playlist_slot": "clear slot A",
    "clear_b_playlist_slot": "clear slot B",
    "set_slot_current": "set slot showing",
    "set_slot_a": "set slot A",
    "set_slot_b": "set slot B",
    "swap_current_and_a": "swap showing and A",
    "swap_current_and_b": "swap showing and B",
    "swap_a_and_b": "swap A and B",
    "append_a_to_showing": "append A to showing",
    "select_record_input": "input",
    "select_record_monitor": "monitor",
    "record": "record",
    "pause_recording": "pause",
    "stop_recording": "stop",
    "done_recording": "done recording",
    "select_xplayer1": "xplayer1",
    "select_xplayer2": "xplayer2",
    "scan_xplayers": "scan",
    "xplayer_play": "play",
    "xplayer_pause": "pause",
    "xplayer_stop": "stop",
    "xplayer_record": "record",
    "xplayer_trim_play": "trim play",
    "xplayer_left_trim_1": "left trim 1",
    "xplayer_left_trim_2": "left trim 2",
    "xplayer_right_trim_2": "right trim 2",
    "xplayer_right_trim_1": "right trim 1",
    "play_entry": "\u25b6 play",
    "play_playlist": "\u25b6 play",
    "remove_playlist": "\u2715 remove playlist",
    "remove_entry": "\u2715 remove entry",
    "randomize_order": "\u21c4 randomize",
    "randomize_new": "\u21c4 randomize to new list",
}
# How long the copy button shows its "copied" label.
COPIED_FEEDBACK_MILLISECONDS = 1500

# Tabs shown by every user interface, in display order. Each interface picks its own tab.
TABS = ("player", "playlist", "playlists", "file_browse", "auth", "record", "xplayer")
TAB_LABELS = {
    "player": "player",
    "playlist": "playlist",
    "playlists": "playlists",
    "file_browse": "file browse",
    "auth": "auth",
    "record": "record",
    "xplayer": "xplayer",
}
# Dark mode colors shared by every user interface: blue text on a black background.
COLORS = {
    "background": "#000000",
    "text": "#4da6ff",
    "link": "#99ccff",
    "button_background": "#0d1a26",
    "button_hover_background": "#16304a",
    "button_active_background": "#1f4d80",  # the control of the current player state
    "button_border": "#4da6ff",
    "disabled_text": "#2d5a80",
    "timeline": "#00c853",
    "playlist_timeline": "#008f3b",
}

STATE_NO_MEDIA = "no media"
STATE_STOPPED = "stopped"
STATE_PLAYING = "playing"
STATE_PAUSED = "paused"

# The control button that is highlighted for each player state.
ACTIVE_CONTROL_FOR_STATE = {STATE_PLAYING: "play", STATE_PAUSED: "pause", STATE_STOPPED: "stop"}


log = logging.getLogger(APP_NAME)

APP_IMAGE_NAME = "slopstream.jpeg"  # the image representing the application


def find_app_image() -> Path | None:
    """The application image: next to the source, or where the package installs it."""
    for directory in (Path(__file__).resolve().parent, Path(sys.prefix) / "share" / APP_NAME):
        path = directory / APP_IMAGE_NAME
        if path.is_file():
            return path
    return None


class UnsupportedActionError(Exception):
    """Raised when a media backend can not perform the requested action."""


@dataclasses.dataclass(frozen=True)
class PlayerStatus:
    """Immutable snapshot of the player state that travels up to the interfaces."""

    state: str = STATE_NO_MEDIA
    media_name: str = ""
    media_path: str = ""
    media_id: int = 0  # changes every time a media file is opened
    playback_request_id: int = 0  # identifies a playlist playback request
    seek_revision: int = 0
    message: str = ""
    position_seconds: float = 0.0  # seconds into the media at position_monotonic_seconds
    position_monotonic_seconds: float = 0.0  # time.monotonic() seconds when position_seconds was measured
    duration_seconds: float | None = None  # seconds; None when unknown
    web_url: str = ""  # address that opens a new web interface; "" when there is none
    app_status: str = ""  # application-wide status line shown right of the version
    playlist_path: str = ""
    playlist_name: str = ""
    playlist_files: tuple[str, ...] = ()
    playlist_revision: str = ""
    playing_playlist_path: str = ""
    playing_playlist_name: str = ""
    playlist_playback_detached: bool = False
    playlist_timeline_visible: bool = False
    playlist_previous_available: bool = False
    playlist_next_available: bool = False
    playlist_duration_seconds: float | None = None
    playlist_duration_calculating: bool = False
    playlist_position_base_seconds: float | None = None
    loop_song: bool = False
    loop_playlist: bool = False
    random_play: bool = False
    record_source: Literal["input", "monitor"] = "input"
    record_state: Literal["stopped", "recording", "paused"] = "stopped"
    record_path: str = ""
    record_successful: bool = False
    record_message: str = ""
    xplayer_selected: Literal["xplayer1", "xplayer2"] | None = None
    xplayer1_availability: Literal["availability unknown", "unavailable", "available"] = (
        "availability unknown"
    )
    xplayer2_availability: Literal["availability unknown", "unavailable", "available"] = (
        "availability unknown"
    )
    xplayer_preview_data_url: str = ""
    xplayer_playback_state: Literal["unknown", "playing", "paused"] = "unknown"
    xplayer_search_available: bool = False
    xplayer1_state: Literal[
        "unknown", "base", "search_overlay", "album", "single", "compilation",
        "ep", "public_playlist",
    ] = "unknown"
    xplayer_input_active: bool = False
    xplayer_search_clear_revision: int = 0
    xplayer_recorded_path: str = ""
    xplayer_waveforms: tuple[tuple[float, ...], ...] = ()
    xplayer_waveform_seconds: float = 5.0
    xplayer_record_duration_seconds: float = 0.0
    xplayer_left_trim_seconds: float | None = None
    xplayer_right_trim_seconds: float | None = None
    xplayer_left_trim_2_seconds: float | None = None
    xplayer_right_trim_2_seconds: float | None = None
    xplayer_trim_busy: bool = False
    playlist_a: tuple[str, str] | None = None
    playlist_b: tuple[str, str] | None = None
    playlists: tuple[tuple[str, str], ...] = ()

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
        playlist_playback_active = bool(
            self.media_path and self.playing_playlist_path and not self.playlist_playback_detached
        )
        return {
            "app_name": APP_NAME,
            "version": __version__,
            "version_text": f"version {__version__}",
            "state": self.state,
            "media_name": self.media_name,
            "media_path": self.media_path,
            "media_id": self.media_id,
            "playback_request_id": self.playback_request_id,
            "seek_revision": self.seek_revision,
            "media_url": self.media_url(),
            "display_media_name": self.media_name or "no media selected",
            "display_media_path": self.media_path or "",
            "position_seconds": self.current_position_seconds(),
            "duration_seconds": self.duration_seconds,
            "message": self.message,
            "web_url": self.web_url,
            "status_text": self.status_text(),
            "controls": list(CONTROL_ACTIONS),
            "navigation_controls": list(NAVIGATION_ACTIONS),
            "playlist_slot_add_controls": list(PLAYLIST_SLOT_ADD_ACTIONS),
            "playlist_slot_set_controls": list(PLAYLIST_SLOT_SET_ACTIONS),
            "playlist_slot_clear_controls": list(PLAYLIST_SLOT_CLEAR_ACTIONS),
            "playlist_slot_swap_controls": list(PLAYLIST_SLOT_SWAP_ACTIONS),
            "playlist_slot_append_controls": list(PLAYLIST_SLOT_APPEND_ACTIONS),
            "record_source_controls": list(RECORD_SOURCE_ACTIONS),
            "record_source": self.record_source,
            "record_controls": list(RECORD_ACTIONS),
            "record_completion_controls": list(RECORD_COMPLETION_ACTIONS),
            "record_state": self.record_state,
            "record_path": self.record_path,
            "record_successful": self.record_successful,
            "record_message": self.record_message,
            "xplayer_controls": list(XPLAYER_ACTIONS),
            "xplayer_selected": self.xplayer_selected,
            "xplayer1_availability": self.xplayer1_availability,
            "xplayer2_availability": self.xplayer2_availability,
            "xplayer_preview_data_url": self.xplayer_preview_data_url,
            "xplayer_control_actions": list(XPLAYER_CONTROL_ACTIONS),
            "xplayer_playback_state": self.xplayer_playback_state,
            "xplayer_search_available": self.xplayer_search_available,
            "xplayer1_state": self.xplayer1_state,
            "xplayer_input_active": self.xplayer_input_active,
            "xplayer_search_clear_revision": self.xplayer_search_clear_revision,
            "xplayer_recorded_path": self.xplayer_recorded_path,
            "xplayer_waveforms": self.xplayer_waveforms,
            "xplayer_waveform_seconds": self.xplayer_waveform_seconds,
            "xplayer_record_duration_seconds": self.xplayer_record_duration_seconds,
            "xplayer_left_trim_seconds": self.xplayer_left_trim_seconds,
            "xplayer_right_trim_seconds": self.xplayer_right_trim_seconds,
            "xplayer_left_trim_2_seconds": self.xplayer_left_trim_2_seconds,
            "xplayer_right_trim_2_seconds": self.xplayer_right_trim_2_seconds,
            "xplayer_trim_busy": self.xplayer_trim_busy,
            "toggles": {action: getattr(self, action) for action in TOGGLE_ACTIONS},
            "interface_controls": list(INTERFACE_ACTIONS),
            "button_labels": dict(BUTTON_LABELS),
            "active_control": ACTIVE_CONTROL_FOR_STATE.get(self.state, ""),
            "app_status_text": self.app_status,
            "tabs": list(TABS),
            "tab_labels": dict(TAB_LABELS),
            "tab_messages": {},
            "playlist_path": self.playlist_path,
            "playlist_name": self.playlist_name,
            "playing_playlist_path": self.playing_playlist_path,
            "playing_playlist_name": self.playing_playlist_name,
            "playlist_playback_active": playlist_playback_active,
            "playlist_previous_available": self.playlist_previous_available,
            "playlist_next_available": self.playlist_next_available,
            "playlist_status_text": (
                f"playing playlist: {self.playing_playlist_name}"
                if playlist_playback_active
                else "playing playlist: no list selected"
            ),
            "playlist_timeline_visible": self.playlist_timeline_visible,
            "playlist_duration_seconds": self.playlist_duration_seconds,
            "playlist_duration_calculating": self.playlist_duration_calculating,
            "playlist_position_seconds": (self.playlist_position_base_seconds + self.current_position_seconds()
                                          if self.playlist_position_base_seconds is not None else None),
            "playlist_file_names": [Path(path).name for path in self.playlist_files],
            "playlist_revision": self.playlist_revision,
            "playlist_a": ({"path": self.playlist_a[0], "name": self.playlist_a[1]} if self.playlist_a else None),
            "playlist_b": ({"path": self.playlist_b[0], "name": self.playlist_b[1]} if self.playlist_b else None),
            "playlists": [{"name": name, "path": path} for name, path in self.playlists],
        }


StatusListener = Callable[[PlayerStatus], None]
