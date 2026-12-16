"""Threaded control state for external media players."""

from __future__ import annotations

import dataclasses
import codecs
import queue
import threading
from typing import Callable, Literal

from slopstream_common import log
from utils_os import desktop_windows

xplayer1_name = "fcbgvsl"
xplayer2_name = "iyp"

XPlayerId = Literal["xplayer1", "xplayer2"]
Availability = Literal["availability unknown", "unavailable", "available"]


@dataclasses.dataclass(frozen=True)
class XPlayerStatus:
    selected: XPlayerId | None = None
    availability: tuple[Availability, Availability] = (
        "availability unknown", "availability unknown",
    )
    detection_started: bool = False


XPlayerListener = Callable[[XPlayerStatus], None]


class XPlayerController:
    """Serialize external-player operations on their own worker thread."""

    def __init__(
        self,
        listener: XPlayerListener,
        window_provider: Callable[[], list[dict[str, int | str]]] = desktop_windows,
    ) -> None:
        self._listener = listener
        self._commands: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="XPlayerController")
        self._status = XPlayerStatus()
        self._window_provider = window_provider
        self._detection_started = False
        self._tracked_windows: dict[XPlayerId, dict[str, int | str]] = {}

    def start(self) -> None:
        self._thread.start()

    def shutdown(self) -> None:
        self._commands.put(None)
        self._thread.join()

    def select(self, player: XPlayerId) -> None:
        self._commands.put(("select", player))

    def detect(self) -> None:
        self._commands.put(("detect",))

    def _run(self) -> None:
        while True:
            command = self._commands.get()
            if command is None:
                return
            if command[0] == "select" and command[1] in ("xplayer1", "xplayer2"):
                self._status = dataclasses.replace(self._status, selected=command[1])
                self._listener(self._status)
            elif command[0] == "detect":
                self._detect()

    def _detect(self) -> None:
        if self._detection_started:
            return
        self._detection_started = True
        self._status = dataclasses.replace(self._status, detection_started=True)
        self._listener(self._status)
        detectors = (
            ("xplayer1", xplayer1_detector_v1),
            ("xplayer2", xplayer2_detector_v1),
        )
        availability = list(self._status.availability)
        for index, (player, detector) in enumerate(detectors):
            try:
                windows = self._window_provider()
                match = detector(
                    windows,
                    xplayer1_name if player == "xplayer1" else xplayer2_name,
                )
            except Exception:
                log.exception("%s detection failed", player)
                match = None
            availability[index] = "available" if match is not None else "unavailable"
            if match is not None:
                self._tracked_windows[player] = match
            self._status = dataclasses.replace(
                self._status, availability=tuple(availability),
            )
            self._listener(self._status)


def _title_window_v1(
    windows: list[dict[str, int | str]], obfuscated_name: str,
) -> dict[str, int | str] | None:
    player_name = codecs.decode(obfuscated_name, "rot_13").capitalize()
    return next((
        window for window in windows
        if isinstance(window.get("title"), str) and window["title"].startswith(player_name)
    ), None)


def xplayer1_detector_v1(
    windows: list[dict[str, int | str]], obfuscated_name: str,
) -> dict[str, int | str] | None:
    return _title_window_v1(windows, obfuscated_name)


def xplayer2_detector_v1(
    windows: list[dict[str, int | str]], obfuscated_name: str,
) -> dict[str, int | str] | None:
    return _title_window_v1(windows, obfuscated_name)
