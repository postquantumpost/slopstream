"""Threaded control state for external media players."""

from __future__ import annotations

import dataclasses
import queue
import threading
from typing import Callable, Literal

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


XPlayerListener = Callable[[XPlayerStatus], None]


class XPlayerController:
    """Serialize external-player operations on their own worker thread."""

    def __init__(self, listener: XPlayerListener) -> None:
        self._listener = listener
        self._commands: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="XPlayerController")
        self._status = XPlayerStatus()

    def start(self) -> None:
        self._thread.start()

    def shutdown(self) -> None:
        self._commands.put(None)
        self._thread.join()

    def select(self, player: XPlayerId) -> None:
        self._commands.put(("select", player))

    def _run(self) -> None:
        while True:
            command = self._commands.get()
            if command is None:
                return
            if command[0] == "select" and command[1] in ("xplayer1", "xplayer2"):
                self._status = dataclasses.replace(self._status, selected=command[1])
                self._listener(self._status)
