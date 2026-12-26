"""Threaded control state for external media players.

XPlayer 1 window regions are named by the visible role rather than the
upstream application's terminology: header, footer, library, main,
now_playing, and search. Their box coordinates are relative to the captured
window and use (left, top, right, bottom), with right and bottom exclusive.
"""

from __future__ import annotations

import dataclasses
import codecs
import base64
import csv
import io
import queue
import re
import shutil
import subprocess
import threading
import time
from typing import Callable, Literal

from slopstream_common import log
from utils_os import (
    click_desktop_window,
    desktop_window_image,
    desktop_windows,
    dismiss_desktop_window,
    type_desktop_window,
)

xplayer1_name = "fcbgvsl"
xplayer2_name = "iyp"
feedback_update_seconds = 1.0
search_overlay_wait_seconds = 4.0
search_result_wait_seconds = 2.0
navigation_wait_seconds = 0.75
previous_wait_seconds = 3.0
navigation_click_limit = 20
record_cycle_poll_seconds = 0.1
record_prepare_attempt_limit = 3

XPlayerId = Literal["xplayer1", "xplayer2"]
Availability = Literal["availability unknown", "unavailable", "available"]
XPlayer1State = Literal[
    "unknown", "base", "search_overlay", "album", "single", "compilation",
    "ep", "public_playlist",
]
XPlayer1PanelState = Literal[
    "album", "single", "compilation", "ep", "public_playlist",
]


@dataclasses.dataclass(frozen=True)
class XPlayerStatus:
    selected: XPlayerId | None = None
    availability: tuple[Availability, Availability] = (
        "availability unknown", "availability unknown",
    )
    detection_started: bool = False
    preview_data_url: str = ""
    playback_state: Literal["unknown", "playing", "paused"] = "unknown"
    search_available: bool = False
    xplayer1_state: XPlayer1State = "unknown"
    input_active: bool = False
    search_clear_revision: int = 0


XPlayerListener = Callable[[XPlayerStatus], None]
SectionBox = tuple[int, int, int, int]
XPLAYER1_SECTION_NAMES = (
    "header", "footer", "library", "main", "now_playing", "search",
    "album", "single", "compilation", "ep", "public_playlist",
)


def _feedback_section_box(
    box: SectionBox,
    source_size: tuple[int, int],
    preview_size: tuple[int, int],
) -> SectionBox | None:
    source_width, source_height = source_size
    preview_width, preview_height = preview_size
    left, top, right, bottom = box
    scaled = (
        min(preview_width - 1, round(left * preview_width / source_width) + 1),
        min(preview_height - 1, round(top * preview_height / source_height) + 1),
        max(0, round(right * preview_width / source_width) - 2),
        max(0, round(bottom * preview_height / source_height) - 2),
    )
    if scaled[2] <= scaled[0] or scaled[3] <= scaled[1]:
        return None
    return scaled


def _ocr_text_boxes(
    image: object, bounds: SectionBox | None = None,
) -> list[tuple[str, SectionBox, float]]:
    executable = shutil.which("tesseract")
    if executable is None:
        raise RuntimeError("tesseract is required to read external-player search results")
    rgb = image.convert("RGB")
    crop_left, crop_top, crop_right, crop_bottom = bounds or (0, 0, *rgb.size)
    crop = rgb.crop((crop_left, crop_top, crop_right, crop_bottom))
    scale = max(1, round(1200 / max(1, crop.width)))
    if scale > 1:
        crop = crop.resize((crop.width * scale, crop.height * scale))
    output = io.BytesIO()
    crop.save(output, format="PNG")
    result = subprocess.run(
        [executable, "stdin", "stdout", "--psm", "11", "tsv"],
        input=output.getvalue(), capture_output=True, check=False, timeout=10,
    )
    if result.returncode:
        raise RuntimeError(
            result.stderr.decode("utf-8", errors="replace").strip()
            or f"tesseract failed ({result.returncode})",
        )
    words = []
    for row in csv.DictReader(io.StringIO(result.stdout.decode("utf-8")), delimiter="\t"):
        text = row.get("text", "").strip()
        if not text or row.get("level") != "5":
            continue
        try:
            left = round(int(row["left"]) / scale) + crop_left
            top = round(int(row["top"]) / scale) + crop_top
            right = left + round(int(row["width"]) / scale)
            bottom = top + round(int(row["height"]) / scale)
            confidence = float(row["conf"])
        except (KeyError, TypeError, ValueError):
            continue
        if right > left and bottom > top:
            words.append((text, (left, top, right, bottom), confidence))
    return words


def _xplayer1_panel_marker(
    image: object,
) -> tuple[XPlayer1PanelState | None, SectionBox | None]:
    width, height = image.size
    ep_words = _ocr_text_boxes(
        image,
        (
            round(width * 0.21), round(height * 0.1),
            round(width * 0.35), round(height * 0.17),
        ),
    )
    for text, box, confidence in ep_words:
        if confidence < 50:
            continue
        normalized = " ".join((text.casefold(),))
        if normalized == "ep":
            return "ep", box
        if normalized == "public":
            public_playlist = next((
                (other_text, other_box)
                for other_text, other_box, other_confidence in ep_words
                if other_text.casefold() == "playlist"
                and other_confidence >= 50
                and abs(other_box[1] - box[1]) <= 6
            ), None)
            if public_playlist is not None:
                return "public_playlist", (
                    box[0], min(box[1], public_playlist[1][1]),
                    public_playlist[1][2], max(box[3], public_playlist[1][3]),
                )
    words = _ocr_text_boxes(
        image,
        (
            round(width * 0.21), round(height * 0.1),
            round(width * 0.42), round(height * 0.25),
        ),
    )
    markers = {
        "album": "album",
        "single": "single",
        "compilation": "compilation",
    }
    for text, box, confidence in sorted(words, key=lambda row: row[2], reverse=True):
        if confidence < 50:
            continue
        state = markers.get(text.casefold())
        if state in ("album", "single", "compilation"):
            return state, box
    return None, None


def _xplayer1_back_button_bright(image: object) -> bool:
    width, height = image.size
    crop = image.convert("RGB").crop((
        round(width * 0.083), round(height * 0.02),
        round(width * 0.11), round(height * 0.045),
    ))
    pixels = (
        crop.get_flattened_data() if hasattr(crop, "get_flattened_data")
        else crop.getdata()
    )
    return sum(max(pixel) > 100 for pixel in pixels) >= 10


def _xplayer1_elapsed_seconds(image: object) -> int | None:
    executable = shutil.which("tesseract")
    if executable is None:
        return None
    width, height = image.size
    # Keep the adjacent progress bar and transport controls out of the OCR line.
    crop = image.convert("RGB").crop((
        round(width * 0.295), round(height * 0.967),
        round(width * 0.34), round(height * 0.99),
    ))
    crop = crop.resize((crop.width * 6, crop.height * 6))
    output = io.BytesIO()
    crop.save(output, format="PNG")
    result = subprocess.run(
        [executable, "stdin", "stdout", "--psm", "7"],
        input=output.getvalue(), capture_output=True, check=False, timeout=10,
    )
    if result.returncode:
        return None
    text = result.stdout.decode("utf-8", errors="replace")
    # Tesseract sometimes reads the time label's colon as a hyphen.
    match = re.search(r"(?<!\d)(\d{1,2})[:-](\d{2})(?!\d)", text)
    if match is None:
        return None
    seconds = int(match.group(2))
    return int(match.group(1)) * 60 + seconds if seconds < 60 else None


class XPlayerController:
    """Serialize external-player operations on their own worker thread."""

    def __init__(
        self,
        listener: XPlayerListener,
        window_provider: Callable[[], list[dict[str, int | str]]] = desktop_windows,
        image_provider: Callable[[dict[str, int | str]], object | None] = desktop_window_image,
        click_provider: Callable[[dict[str, int | str], int, int], None] = click_desktop_window,
        type_provider: Callable[[dict[str, int | str], str], None] = type_desktop_window,
        dismiss_provider: Callable[[dict[str, int | str]], None] = dismiss_desktop_window,
    ) -> None:
        self._listener = listener
        self._commands: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="XPlayerController")
        self._status = XPlayerStatus()
        self._window_provider = window_provider
        self._image_provider = image_provider
        self._click_provider = click_provider
        self._type_provider = type_provider
        self._dismiss_provider = dismiss_provider
        self._detection_started = False
        self._tracked_windows: dict[XPlayerId, dict[str, int | str]] = {}
        self._record_start: Callable[[], None] | None = None
        self._record_stop: Callable[[], None] | None = None
        self._shutdown = threading.Event()
        self._recording_active = False

    def start(self) -> None:
        self._thread.start()

    def shutdown(self) -> None:
        self._shutdown.set()
        self._commands.put(None)
        self._thread.join()

    def set_record_callbacks(
        self, start: Callable[[], None], stop: Callable[[], None],
    ) -> None:
        self._record_start = start
        self._record_stop = stop

    def select(self, player: XPlayerId) -> None:
        self._commands.put(("select", player))

    def detect(self) -> None:
        self._commands.put(("detect",))

    def scan(self) -> None:
        self._commands.put(("scan",))

    def control(self, action: Literal["play", "pause", "stop"]) -> None:
        self._commands.put(("control", action))

    def record_track(self) -> None:
        self._commands.put(("record_track",))

    def search(self, text: str) -> None:
        self._commands.put(("search", text.replace("\r", "").replace("\n", "")))

    def _run(self) -> None:
        while True:
            try:
                command = self._commands.get(timeout=feedback_update_seconds)
            except queue.Empty:
                self._update_selected_feedback()
                continue
            if command is None:
                return
            if command[0] == "select" and command[1] in ("xplayer1", "xplayer2"):
                selected = command[1]
                self._status = dataclasses.replace(
                    self._status, selected=selected,
                    preview_data_url=self._selected_preview(selected),
                    playback_state=self._selected_playback_state(selected),
                    search_available=self._selected_search_available(selected),
                )
                self._listener(self._status)
            elif command[0] == "detect":
                self._detect()
            elif command[0] == "scan":
                self._scan()
            elif command[0] == "control":
                self._control(command[1])
            elif command[0] == "record_track":
                self._record_track()
            elif command[0] == "search":
                self._search(command[1])

    def _update_selected_feedback(self) -> None:
        selected = self._status.selected
        if selected is None:
            return
        detector = xplayer1_detector if selected == "xplayer1" else xplayer2_detector_v1
        windows: list[dict[str, int | str]] = []
        try:
            windows = self._window_provider()
            match = detector(
                windows,
                xplayer1_name if selected == "xplayer1" else xplayer2_name,
                self._image_provider,
            )
        except Exception:
            log.exception("%s feedback update failed", selected)
            match = None
        index = 0 if selected == "xplayer1" else 1
        availability = list(self._status.availability)
        if match is None:
            tracked = self._tracked_windows.get(selected)
            if (
                tracked is not None
                and any(window.get("handle") == tracked.get("handle") for window in windows)
            ):
                availability[index] = "available"
                updated = dataclasses.replace(
                    self._status,
                    availability=tuple(availability),
                    xplayer1_state=(
                        "unknown" if selected == "xplayer1"
                        else self._status.xplayer1_state
                    ),
                    preview_data_url=self._selected_preview(selected),
                    playback_state=self._selected_playback_state(selected),
                    search_available=self._selected_search_available(selected),
                )
                if updated != self._status:
                    self._status = updated
                    self._listener(self._status)
                return
            self._tracked_windows.pop(selected, None)
            availability[index] = "unavailable"
            updated = dataclasses.replace(
                self._status, selected=None, availability=tuple(availability),
                preview_data_url="",                 playback_state="unknown",
                search_available=False,
                xplayer1_state=(
                    "unknown" if selected == "xplayer1"
                    else self._status.xplayer1_state
                ),
            )
        else:
            self._tracked_windows[selected] = match
            availability[index] = "available"
            updated = dataclasses.replace(
                self._status, availability=tuple(availability),
                xplayer1_state=(
                    self._match_xplayer1_state(match)
                    if selected == "xplayer1" else self._status.xplayer1_state
                ),
                preview_data_url=self._selected_preview(selected),
                playback_state=self._selected_playback_state(selected),
                search_available=self._selected_search_available(selected),
            )
        if updated != self._status:
            self._status = updated
            self._listener(self._status)

    def _control(self, action: Literal["play", "pause", "stop"]) -> None:
        selected = self._status.selected
        if selected is None or self._status.playback_state == "unknown" or action == "stop":
            return
        tracked = self._prepare_operation(selected)
        try:
            if tracked is None:
                return
            if action == "play" and tracked.get("playback_state") != "paused":
                return
            if action == "pause" and tracked.get("playback_state") != "playing":
                return
            feature = tracked.get("play_pause_box")
            if not isinstance(feature, tuple) or len(feature) != 4:
                return
            left, top, right, bottom = feature
            self._click_provider(
                tracked, (int(left) + int(right)) // 2, (int(top) + int(bottom)) // 2,
            )
        except Exception:
            log.exception("%s click failed", selected)
            return
        else:
            next_state = "playing" if action == "play" else "paused"
            self._status = dataclasses.replace(self._status, playback_state=next_state)
            self._listener(self._status)
        finally:
            if self._status.input_active:
                self._set_input_active(False)

    def _search(self, text: str) -> None:
        selected = self._status.selected
        if selected is None:
            return
        self._set_input_active(True)
        try:
            tracked = self._prepare_operation(selected, dismiss_with_activity=False)
            if tracked is None or not isinstance(tracked.get("search_box"), tuple):
                return
            tracked = self._pause_for_search(selected, tracked)
            if tracked is None or not isinstance(tracked.get("search_box"), tuple):
                return
            self._type_provider(tracked, text)
            overlay = self._wait_for_search_overlay(selected)
            if overlay is None:
                self._dismiss_provider(tracked)
                self._wait_for_base_state(selected)
                return
            track_box = self._search_overlay_track_box(overlay)
            if track_box is None:
                self._dismiss_provider(overlay)
                self._wait_for_base_state(selected)
                return
            left, top, right, bottom = track_box
            self._click_provider(
                overlay, (left + right) // 2, (top + bottom) // 2,
            )
            self._wait_for_album_pane(selected)
        except Exception:
            log.exception("%s search input failed", selected)
        finally:
            self._clear_search_line()
            self._set_input_active(False)

    def _record_track(self) -> None:
        if (
            self._status.selected != "xplayer1"
            or self._record_start is None
            or self._record_stop is None
            or self._recording_active
        ):
            return
        self._recording_active = True
        self._set_input_active(True)
        recording_started = False
        try:
            tracked = self._prepare_operation("xplayer1", dismiss_with_activity=False)
            if tracked is None:
                return
            tracked = self._rewind_for_recording(tracked)
            if tracked is None:
                return
            self._record_start()
            recording_started = True
            feature = tracked.get("play_pause_box")
            if not isinstance(feature, tuple) or len(feature) != 4:
                return
            image = self._image_provider(tracked)
            if image is None:
                log.warning("xplayer1 recording could not start playback: player image unavailable")
                return
            if _playback_state_v1(image, feature) == "paused":
                left, top, right, bottom = feature
                self._click_provider(
                    tracked, (int(left) + int(right)) // 2, (int(top) + int(bottom)) // 2,
                )
            self._wait_for_track_cycle()
        except Exception:
            log.exception("xplayer1 track recording failed")
        finally:
            if recording_started:
                try:
                    tracked = self._refresh_selected_feedback("xplayer1")
                    if tracked is None or tracked.get("playback_state") not in ("playing", "paused"):
                        log.warning("xplayer1 recording finished but playback state could not be determined")
                    elif tracked["playback_state"] == "playing":
                        feature = tracked.get("play_pause_box")
                        if not isinstance(feature, tuple) or len(feature) != 4:
                            log.warning("xplayer1 recording finished but pause control could not be found")
                        else:
                            left, top, right, bottom = feature
                            self._click_provider(
                                tracked, (int(left) + int(right)) // 2, (int(top) + int(bottom)) // 2,
                            )
                            self._status = dataclasses.replace(self._status, playback_state="paused")
                except Exception:
                    log.exception("xplayer1 playback could not be paused after recording")
            if recording_started:
                self._record_stop()
            self._recording_active = False
            self._set_input_active(False)

    def _rewind_for_recording(
        self, tracked: dict[str, int | str],
    ) -> dict[str, int | str] | None:
        previous_pressed = False
        for attempt in range(record_prepare_attempt_limit + 1):
            if self._shutdown.is_set():
                return None
            paused = self._pause_for_search("xplayer1", tracked)
            if paused is None or paused.get("playback_state") != "paused":
                log.warning("xplayer1 recording preparation could not verify paused playback")
                return None
            tracked = paused
            image = self._image_provider(tracked)
            if image is None:
                log.warning("xplayer1 recording preparation could not capture the player image")
                return None
            elapsed = _xplayer1_elapsed_seconds(image)
            if elapsed == 0:
                return tracked
            if attempt == record_prepare_attempt_limit:
                break
            if elapsed is not None:
                if previous_pressed:
                    log.info(
                        "xplayer1 Previous did not reset elapsed time (%s seconds); refreshing playback",
                        elapsed,
                    )
                    playing = self._set_playback_state("xplayer1", tracked, "playing")
                    if playing is None:
                        refreshed = self._refresh_selected_feedback("xplayer1")
                        if refreshed is not None:
                            self._pause_for_search("xplayer1", refreshed)
                        return None
                    paused = self._pause_for_search("xplayer1", playing)
                    if paused is None or paused.get("playback_state") != "paused":
                        log.warning("xplayer1 Previous recovery could not verify paused playback")
                        return None
                    tracked = paused
                width, height = int(tracked["width"]), int(tracked["height"])
                self._click_provider(
                    tracked, round(width * 0.458), round(height * 0.944),
                )
                previous_pressed = True
                time.sleep(previous_wait_seconds)
                refreshed = self._refresh_selected_feedback("xplayer1")
                if refreshed is None:
                    log.warning("xplayer1 recording preparation could not find the player after rewinding")
                    return None
                tracked = refreshed
            else:
                time.sleep(navigation_wait_seconds)
        log.warning(
            "xplayer1 recording could not confirm the track beginning after %s checks (elapsed seconds: %s)",
            record_prepare_attempt_limit + 1, elapsed,
        )
        return None

    def _wait_for_track_cycle(self) -> bool:
        observed_progress = False
        tracked = self._tracked_windows.get("xplayer1")
        if tracked is None:
            return False
        while not self._shutdown.is_set():
            image = self._image_provider(tracked)
            if image is None:
                return False
            elapsed = _xplayer1_elapsed_seconds(image)
            if elapsed is None:
                time.sleep(record_cycle_poll_seconds)
                continue
            if elapsed > 0:
                observed_progress = True
            elif observed_progress:
                return True
            time.sleep(record_cycle_poll_seconds)
        return False

    def _pause_for_search(
        self, selected: XPlayerId, tracked: dict[str, int | str],
    ) -> dict[str, int | str] | None:
        if selected != "xplayer1":
            return tracked
        return self._set_playback_state(selected, tracked, "paused")

    def _set_playback_state(
        self, selected: XPlayerId, tracked: dict[str, int | str],
        requested: Literal["playing", "paused"],
    ) -> dict[str, int | str] | None:
        if tracked.get("playback_state") == requested:
            return tracked
        if tracked.get("playback_state") not in ("playing", "paused"):
            log.warning("%s playback state could not be determined", selected)
            return None
        feature = tracked.get("play_pause_box")
        if not isinstance(feature, tuple) or len(feature) != 4:
            log.warning("%s playback control could not be found", selected)
            return None
        left, top, right, bottom = feature
        self._click_provider(
            tracked, (int(left) + int(right)) // 2, (int(top) + int(bottom)) // 2,
        )
        deadline = time.monotonic() + search_result_wait_seconds
        while not self._shutdown.is_set():
            time.sleep(navigation_wait_seconds)
            match = self._refresh_selected_feedback(selected)
            if match is None:
                log.warning("%s playback state could not be verified", selected)
                return None
            if match.get("playback_state") == requested:
                return match
            if time.monotonic() >= deadline:
                log.warning("%s playback did not become %s", selected, requested)
                return None
        return None

    def _detect(self) -> None:
        if self._detection_started:
            return
        self._detection_started = True
        self._status = dataclasses.replace(self._status, detection_started=True)
        self._listener(self._status)
        detectors = (
            ("xplayer1", xplayer1_detector),
            ("xplayer2", xplayer2_detector_v1),
        )
        availability = list(self._status.availability)
        for index, (player, detector) in enumerate(detectors):
            try:
                windows = self._window_provider()
                match = detector(
                    windows,
                    xplayer1_name if player == "xplayer1" else xplayer2_name,
                    self._image_provider,
                )
            except Exception:
                log.exception("%s detection failed", player)
                match = None
            availability[index] = "available" if match is not None else "unavailable"
            if match is not None:
                self._tracked_windows[player] = match
            self._status = dataclasses.replace(
                self._status, availability=tuple(availability),
                xplayer1_state=(
                    self._match_xplayer1_state(match)
                    if player == "xplayer1" else self._status.xplayer1_state
                ),
                preview_data_url=(
                    self._selected_preview(self._status.selected)
                    if self._status.selected is not None else ""
                ),
                playback_state=(
                    self._selected_playback_state(self._status.selected)
                    if self._status.selected is not None else "unknown"
                ),
                search_available=(
                    self._selected_search_available(self._status.selected)
                    if self._status.selected is not None else False
                ),
            )
            self._listener(self._status)

    def _scan(self) -> None:
        self._detection_started = False
        self._tracked_windows.clear()
        self._status = XPlayerStatus()
        self._listener(self._status)
        self._detect()

    def _selected_preview(self, selected: XPlayerId) -> str:
        return str(self._tracked_windows.get(selected, {}).get("preview_data_url", ""))

    def _selected_playback_state(
        self, selected: XPlayerId,
    ) -> Literal["unknown", "playing", "paused"]:
        state = self._tracked_windows.get(selected, {}).get("playback_state", "unknown")
        return state if state in ("playing", "paused") else "unknown"

    def _selected_search_available(self, selected: XPlayerId) -> bool:
        return isinstance(self._tracked_windows.get(selected, {}).get("search_box"), tuple)

    @staticmethod
    def _match_xplayer1_state(match: dict[str, int | str] | None) -> XPlayer1State:
        state = match.get("xplayer1_state") if match is not None else "unknown"
        return state if state in (
            "base", "search_overlay", "album", "single", "compilation",
            "ep", "public_playlist",
        ) else "unknown"

    def _set_input_active(self, active: bool) -> None:
        if self._status.input_active == active:
            return
        self._status = dataclasses.replace(self._status, input_active=active)
        self._listener(self._status)

    def _clear_search_line(self) -> None:
        self._status = dataclasses.replace(
            self._status,
            search_clear_revision=self._status.search_clear_revision + 1,
        )
        self._listener(self._status)

    def _wait_for_search_overlay(
        self, selected: XPlayerId,
    ) -> dict[str, int | str] | None:
        deadline = time.monotonic() + search_overlay_wait_seconds
        while True:
            match = self._refresh_selected_feedback(selected)
            if self._match_xplayer1_state(match) == "search_overlay":
                return match
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.1)

    def _search_overlay_track_box(
        self, tracked: dict[str, int | str],
    ) -> SectionBox | None:
        image = self._image_provider(tracked)
        if image is None:
            return None
        width, height = image.size
        words = _ocr_text_boxes(
            image,
            (
                round(width * 0.66), round(height * 0.18),
                round(width * 0.79), round(height * 0.92),
            ),
        )
        tracks = sorted(
            (box for text, box, confidence in words
             if text.casefold() == "track" and confidence >= 50),
            key=lambda box: (box[1], box[0]),
        )
        return tracks[0] if tracks else None

    def _wait_for_album_pane(
        self, selected: XPlayerId,
    ) -> dict[str, int | str] | None:
        deadline = time.monotonic() + search_result_wait_seconds
        while True:
            match = self._refresh_selected_feedback(selected)
            if (
                match is not None
                and self._match_xplayer1_state(match)
                in ("album", "single", "compilation", "ep", "public_playlist")
            ):
                return match
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.1)

    def _wait_for_base_state(
        self, selected: XPlayerId,
    ) -> dict[str, int | str] | None:
        deadline = time.monotonic() + search_result_wait_seconds
        while True:
            match = self._refresh_selected_feedback(selected)
            if match is not None and self._match_xplayer1_state(match) == "base":
                return match
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.1)

    def _refresh_selected_feedback(
        self, selected: XPlayerId, *, notify: bool = False,
    ) -> dict[str, int | str] | None:
        windows = self._window_provider()
        match = (
            xplayer1_detector(windows, xplayer1_name, self._image_provider)
            if selected == "xplayer1"
            else xplayer2_detector_v1(windows, xplayer2_name, self._image_provider)
        )
        availability = list(self._status.availability)
        index = 0 if selected == "xplayer1" else 1
        availability[index] = "available" if match is not None else "unavailable"
        if match is not None:
            self._tracked_windows[selected] = match
        self._status = dataclasses.replace(
            self._status,
            availability=tuple(availability),
            xplayer1_state=(
                self._match_xplayer1_state(match)
                if selected == "xplayer1" else self._status.xplayer1_state
            ),
            preview_data_url=self._selected_preview(selected),
            playback_state=self._selected_playback_state(selected),
            search_available=self._selected_search_available(selected),
        )
        if notify:
            self._listener(self._status)
        return match

    def _prepare_operation(
        self, selected: XPlayerId, *, dismiss_with_activity: bool = True,
    ) -> dict[str, int | str] | None:
        try:
            match = self._refresh_selected_feedback(selected)
            state = self._match_xplayer1_state(match)
            if selected != "xplayer1" or state == "base":
                return match
            if dismiss_with_activity:
                self._set_input_active(True)
            if state == "search_overlay":
                self._dismiss_provider(match)
                time.sleep(navigation_wait_seconds)
                match = self._refresh_selected_feedback(selected)
                state = self._match_xplayer1_state(match)
            for _attempt in range(navigation_click_limit):
                if state == "base":
                    return match
                if match is None or state not in (
                    "album", "single", "compilation", "ep",
                    "public_playlist",
                ):
                    return None
                image = self._image_provider(match)
                if image is None:
                    return None
                if not _xplayer1_back_button_bright(image):
                    time.sleep(navigation_wait_seconds)
                    match = self._refresh_selected_feedback(selected)
                    state = self._match_xplayer1_state(match)
                    return match if state == "base" else None
                width, height = image.size
                self._click_provider(
                    match, round(width * 0.094), round(height * 0.032),
                )
                time.sleep(navigation_wait_seconds)
                match = self._refresh_selected_feedback(selected)
                state = self._match_xplayer1_state(match)
            return match if state == "base" else None
        except Exception:
            log.exception("%s operation preparation failed", selected)
            return None


def _title_window_v1(
    windows: list[dict[str, int | str]], obfuscated_name: str,
) -> dict[str, int | str] | None:
    player_name = codecs.decode(obfuscated_name, "rot_13").capitalize()
    return next((
        window for window in windows
        if isinstance(window.get("title"), str) and window["title"].startswith(player_name)
    ), None)


def xplayer1_detector(
    windows: list[dict[str, int | str]], obfuscated_name: str,
    image_provider: Callable[[dict[str, int | str]], object | None] = desktop_window_image,
) -> dict[str, int | str] | None:
    match = xplayer1_detector_v1(windows, obfuscated_name, image_provider)
    if match is not None:
        return match
    return xplayer1_detector_v2(windows, obfuscated_name, image_provider)


def _xplayer1_ordered_windows(
    windows: list[dict[str, int | str]], obfuscated_name: str,
) -> list[dict[str, int | str]]:
    player_name = codecs.decode(obfuscated_name, "rot_13").capitalize()
    title_matches = []
    other_windows = []
    for window in windows:
        title = window.get("title")
        (title_matches if isinstance(title, str) and title.startswith(player_name)
         else other_windows).append(window)
    return title_matches + other_windows


def xplayer1_detector_v1(
    windows: list[dict[str, int | str]], obfuscated_name: str,
    image_provider: Callable[[dict[str, int | str]], object | None] = desktop_window_image,
) -> dict[str, int | str] | None:
    for window in _xplayer1_ordered_windows(windows, obfuscated_name):
        image = image_provider(window)
        if image is None:
            continue
        blue_circle = _blue_circle_v1(image)
        if blue_circle is None:
            continue
        home_button = _home_button_v1(image, blue_circle)
        if home_button is None:
            continue
        play_pause_button = _play_pause_button_v1(image)
        if play_pause_button is None:
            continue
        panel_state, _marker_box = _xplayer1_panel_marker(image)
        state: XPlayer1State = panel_state or "base"
        layout = _xplayer1_layout_v1(image)
        if panel_state is not None and "main" in layout:
            layout[panel_state] = layout["main"]
        return _xplayer1_match(
            window, image, play_pause_button, layout,
            _playback_state_v1(image, play_pause_button), state,
        )
    return None


def xplayer1_detector_v2(
    windows: list[dict[str, int | str]], obfuscated_name: str,
    image_provider: Callable[[dict[str, int | str]], object | None] = desktop_window_image,
) -> dict[str, int | str] | None:
    """Recognize the bright search overlay over dimmed player landmarks."""
    from PIL import ImageEnhance

    for window in _xplayer1_ordered_windows(windows, obfuscated_name):
        image = image_provider(window)
        if image is None:
            continue
        width, height = image.size
        fields = [
            (left, top, right + 1, bottom + 1)
            for left, top, right, bottom, area in _color_components(
                image,
                lambda red, green, blue: (
                    min(red, green, blue) > 220
                    and max(red, green, blue) - min(red, green, blue) < 20
                ),
                (0.1, 0.04, 0.9, 0.35),
            )
            if (
                width * 0.4 <= right - left + 1 <= width * 0.8
                and height * 0.025 <= bottom - top + 1 <= height * 0.1
                and abs((left + right) / 2 - width / 2) <= width * 0.05
                and area >= (right - left + 1) * (bottom - top + 1) * 0.75
            )
        ]
        if not fields:
            continue
        pixels = image.convert("RGB").load()
        peak = max((
            max(pixels[x, y])
            for y in range(int(height * 0.92), int(height * 0.99))
            for x in range(int(width * 0.43), int(width * 0.57))
            if max(pixels[x, y]) - min(pixels[x, y]) < 10
        ), default=0)
        if not 25 <= peak <= 130:
            continue
        # Restore only the recognition image; previews retain the real dimming.
        restored = ImageEnhance.Brightness(image).enhance(255 / peak)
        blue_circle = _blue_circle_v1(restored)
        if blue_circle is None or _home_button_v1(restored, blue_circle) is None:
            continue
        play_pause_button = _play_pause_button_v1(restored)
        if play_pause_button is None:
            continue
        return _xplayer1_match(
            window, image, play_pause_button, {"search": fields[0]},
            _playback_state_v1(restored, play_pause_button), "search_overlay",
        )
    return None


def _xplayer1_match(
    window: dict[str, int | str], image: object,
    play_pause_button: SectionBox, layout: dict[str, SectionBox],
    playback_state: Literal["playing", "paused"],
    state: XPlayer1State = "base",
) -> dict[str, int | str]:
    from PIL import ImageDraw

    preview = image.convert("RGB")
    original_size = preview.size
    preview.thumbnail((256, 256))
    draw = ImageDraw.Draw(preview)
    section_colors = {
        "main": (0, 128, 255),
        "header": (0, 255, 0),
        "footer": (255, 0, 0),
        "library": (255, 165, 0),
        "now_playing": (255, 255, 0),
        "search": (255, 0, 255),
        "album": (238, 130, 238),
        "single": (238, 130, 238),
        "compilation": (238, 130, 238),
        "ep": (238, 130, 238),
        "public_playlist": (238, 130, 238),
    }
    for name, color in section_colors.items():
        if name not in layout:
            continue
        box = _feedback_section_box(layout[name], original_size, preview.size)
        if box is not None:
            draw.rectangle(box, outline=color, width=1)
    output = io.BytesIO()
    preview.save(output, format="PNG")
    matched = dict(window)
    matched.update(
        (f"{name}_box", layout[name])
        for name in XPLAYER1_SECTION_NAMES if name in layout
    )
    matched["play_pause_box"] = play_pause_button
    matched["playback_state"] = playback_state
    matched["xplayer1_state"] = state
    matched["preview_data_url"] = (
        "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")
    )
    return matched


def _near_black_runs(
    image: object,
    axis: Literal["rows", "columns"],
    start: int,
    end: int,
    cross_start: int,
    cross_end: int,
) -> list[tuple[int, int]]:
    pixels = image.convert("RGB").load()
    good = []
    for position in range(start, end):
        cross_length = cross_end - cross_start
        dark = sum(
            max(
                pixels[
                    (other, position) if axis == "rows" else (position, other)
                ]
            ) < 12
            for other in range(cross_start, cross_end)
        )
        good.append(dark / max(1, cross_length) >= 0.8)
    runs = []
    run_start = None
    for index, matches in enumerate([*good, False]):
        if matches and run_start is None:
            run_start = start + index
        elif not matches and run_start is not None:
            run_end = start + index - 1
            if run_end >= run_start:
                runs.append((run_start, run_end))
            run_start = None
    return runs


def _merge_separator_runs(
    runs: list[tuple[int, int]], gap: int,
) -> list[tuple[int, int]]:
    merged = []
    for start, end in runs:
        if merged and start - merged[-1][1] <= max(1, gap):
            merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def _search_box_v1(image: object, header_bottom: int) -> SectionBox | None:
    rgb = image.convert("RGB")
    width, height = rgb.size
    if header_bottom < 12 or width < 12:
        return None
    icon_components = _color_components(
        rgb,
        lambda red, green, blue: (
            min(red, green, blue) > 80
            and max(red, green, blue) - min(red, green, blue) < 90
        ),
        (
            0.15,
            round(header_bottom * 0.2) / max(1, height),
            0.7,
            round(header_bottom * 0.9) / max(1, height),
        ),
    )
    icons = []
    for icon_left, icon_top, icon_right, icon_bottom, area in icon_components:
        component_width = icon_right - icon_left + 1
        component_height = icon_bottom - icon_top + 1
        if (
            max(10, width * 0.01) <= component_width <= width * 0.05
            and max(10, header_bottom * 0.12) <= component_height <= header_bottom * 0.7
            and 0.65 <= component_width / component_height <= 1.5
            and area >= component_width * component_height * 0.1
        ):
            icons.append((icon_left, icon_top, icon_right, icon_bottom, area))
    if not icons:
        return None
    icon_left, icon_top, icon_right, icon_bottom, _area = min(
        icons, key=lambda value: abs((value[0] + value[2]) / 2 - width / 3),
    )
    pixels = rgb.load()
    sample_y = (icon_top + icon_bottom) // 2
    sample_x = max(0, icon_left - max(2, width // 400))
    field_color = pixels[sample_x, sample_y]
    if max(field_color) > 80:
        return None

    def matches_field(x: int, y: int) -> bool:
        pixel = pixels[x, y]
        return (
            max(abs(pixel[channel] - field_color[channel]) for channel in range(3))
            <= 3
        )

    icon_center = (icon_left + icon_right) // 2
    field_runs = []
    for y in range(max(1, round(header_bottom * 0.1)), header_bottom):
        run_start = None
        for x in range(width + 1):
            is_field = x < width and matches_field(x, y)
            if is_field and run_start is None:
                run_start = x
            elif not is_field and run_start is not None:
                if run_start <= icon_center < x:
                    field_runs.append((x - run_start, run_start, x))
                run_start = None
    if not field_runs:
        return None
    field_width, left, right = max(field_runs)
    if field_width < width * 0.15:
        return None
    return (
        left,
        round(header_bottom * 0.4),
        right,
        round(header_bottom * 0.85),
    )


def _xplayer1_layout_v1(image: object) -> dict[str, SectionBox]:
    """Locate XPlayer 1's named regions in a captured image."""
    width, height = image.size
    horizontal = _merge_separator_runs(
        _near_black_runs(image, "rows", max(2, height // 50), height, 0, width),
        max(2, height // 100),
    )
    header_runs = [
        run for run in horizontal
        if height * 0.02 <= run[0] <= height * 0.35
    ]
    footer_runs = [
        run for run in horizontal
        if height * 0.65 <= run[0] <= height * 0.95
    ]
    if not header_runs or not footer_runs:
        return {}
    header_bottom = min(
        header_runs,
        key=lambda run: abs((run[0] + run[1]) / 2 - height * 0.1),
    )[1] + 1
    footer_top = min(
        footer_runs,
        key=lambda run: abs((run[0] + run[1]) / 2 - height * 0.9),
    )[0]
    if header_bottom >= footer_top:
        return {}
    layout: dict[str, SectionBox] = {
        "header": (0, 0, width, header_bottom),
        "footer": (0, footer_top, width, height),
    }
    search = _search_box_v1(image, header_bottom)
    if search is not None:
        layout["search"] = search
    columns = _merge_separator_runs(
        _near_black_runs(
            image, "columns", 1, width - 1, header_bottom, footer_top,
        ),
        max(2, width // 100),
    )
    left_runs = [
        run for run in columns if width * 0.03 <= run[0] <= width * 0.2
    ]
    if not left_runs:
        return layout
    library_right = min(left_runs, key=lambda run: abs(
        (run[0] + run[1]) / 2 - width * 0.09
    ))[1] + 1
    layout["library"] = (0, header_bottom, library_right, footer_top)
    right_runs = [
        run for run in columns
        if width * 0.35 <= run[0] <= width * 0.85
    ]
    if right_runs:
        main_right = max(right_runs, key=lambda run: (
            run[1] - run[0], -run[0]
        ))[1] + 1
        layout["main"] = (library_right, header_bottom, main_right, footer_top)
        layout["now_playing"] = (main_right, header_bottom, width, footer_top)
    else:
        layout["main"] = (library_right, header_bottom, width, footer_top)
    return layout


def xplayer2_detector_v1(
    windows: list[dict[str, int | str]], obfuscated_name: str,
    image_provider: Callable[[dict[str, int | str]], object | None] = desktop_window_image,
) -> dict[str, int | str] | None:
    del image_provider
    return _title_window_v1(windows, obfuscated_name)


def _color_components(image: object, condition: Callable[[int, int, int], bool],
                       bounds: tuple[float, float, float, float]) -> list[tuple[int, int, int, int, int]]:
    rgb = image.convert("RGB")
    width, height = rgb.size
    left, top, right, bottom = (
        int(width * bounds[0]), int(height * bounds[1]),
        int(width * bounds[2]), int(height * bounds[3]),
    )
    pixels = rgb.load()
    seen: set[tuple[int, int]] = set()
    components = []
    for y in range(top, bottom):
        for x in range(left, right):
            start = (x, y)
            if start in seen or not condition(*pixels[x, y]):
                continue
            stack = [start]
            seen.add(start)
            points = []
            while stack:
                current_x, current_y = stack.pop()
                points.append((current_x, current_y))
                for neighbor in (
                    (current_x - 1, current_y), (current_x + 1, current_y),
                    (current_x, current_y - 1), (current_x, current_y + 1),
                ):
                    nx, ny = neighbor
                    if (left <= nx < right and top <= ny < bottom
                            and neighbor not in seen and condition(*pixels[nx, ny])):
                        seen.add(neighbor)
                        stack.append(neighbor)
            xs = [point[0] for point in points]
            ys = [point[1] for point in points]
            components.append((min(xs), min(ys), max(xs), max(ys), len(points)))
    return components


def _blue_circle_v1(image: object) -> tuple[int, int, int, int] | None:
    width, height = image.size
    minimum_area = max(20, width * height * 0.00008)
    candidates = []
    for left, top, right, bottom, area in _color_components(
        image,
        lambda red, green, blue: blue > 120 and blue - red > 45 and blue - green > 10,
        (0.68, 0.0, 1.0, 0.18),
    ):
        component_width, component_height = right - left + 1, bottom - top + 1
        if (area >= minimum_area and 0.5 <= component_width / component_height <= 2.0
                and component_width >= width * 0.012 and component_height >= height * 0.018):
            candidates.append((area, left, top, right, bottom))
    return max(candidates, default=None)[1:] if candidates else None


def _home_button_v1(
    image: object, blue_circle: tuple[int, int, int, int],
) -> tuple[int, int, int, int] | None:
    width, height = image.size
    circle_top, circle_bottom = blue_circle[1], blue_circle[3]
    tolerance = max(circle_bottom - circle_top + 1, int(height * 0.025))
    row_top = max(0, circle_top - tolerance) / height
    row_bottom = min(height, circle_bottom + tolerance + 1) / height
    minimum_area = max(8, width * height * 0.000012)
    for left, top, right, bottom, area in _color_components(
        image,
        lambda red, green, blue: min(red, green, blue) > 130
        and max(red, green, blue) - min(red, green, blue) < 75,
        (0.08, row_top, 0.65, row_bottom),
    ):
        component_width, component_height = right - left + 1, bottom - top + 1
        if (area >= minimum_area and 0.5 <= component_width / component_height <= 2.0
                and component_width >= width * 0.006 and component_height >= height * 0.008):
            return left, top, right, bottom
    return None


def _play_pause_button_v1(image: object) -> tuple[int, int, int, int] | None:
    width, height = image.size
    minimum_area = max(16, width * height * 0.000025)
    candidates = []
    for left, top, right, bottom, area in _color_components(
        image,
        lambda red, green, blue: min(red, green, blue) > 145
        and max(red, green, blue) - min(red, green, blue) < 65,
        (0.32, 0.72, 0.68, 0.99),
    ):
        component_width, component_height = right - left + 1, bottom - top + 1
        center_x = (left + right) / 2 / width
        center_y = (top + bottom) / 2 / height
        if (area >= minimum_area and 0.75 <= component_width / component_height <= 1.25
                and component_width >= width * 0.012 and component_height >= height * 0.016
                and 0.43 <= center_x <= 0.57 and center_y >= 0.78):
            candidates.append((
                abs(center_x - 0.5) + abs(center_y - 0.94),
                left, top, right, bottom,
            ))
    return min(candidates)[1:] if candidates else None


def _playback_state_v1(
    image: object, button: tuple[int, int, int, int],
) -> Literal["playing", "paused"]:
    left, top, right, bottom = button
    rgb = image.convert("RGB")
    pixels = rgb.load()
    width, height = right - left + 1, bottom - top + 1
    center_left = left + int(width * 0.42)
    center_right = left + int(width * 0.58)
    center_top = top + int(height * 0.25)
    center_bottom = top + int(height * 0.75)
    center_dark = sum(
        1 for y in range(center_top, center_bottom)
        for x in range(center_left, center_right)
        if max(pixels[x, y]) < 90
    )
    # Pause bars leave a clear light gap in the center; a play triangle fills it.
    total = max(1, (center_right - center_left) * (center_bottom - center_top))
    return "paused" if center_dark > total * 0.3 else "playing"
