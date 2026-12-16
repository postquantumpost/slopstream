"""Threaded control state for external media players."""

from __future__ import annotations

import dataclasses
import codecs
import base64
import io
import queue
import threading
from typing import Callable, Literal

from slopstream_common import log
from utils_os import desktop_window_image, desktop_windows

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
    preview_data_url: str = ""


XPlayerListener = Callable[[XPlayerStatus], None]


class XPlayerController:
    """Serialize external-player operations on their own worker thread."""

    def __init__(
        self,
        listener: XPlayerListener,
        window_provider: Callable[[], list[dict[str, int | str]]] = desktop_windows,
        image_provider: Callable[[dict[str, int | str]], object | None] = desktop_window_image,
    ) -> None:
        self._listener = listener
        self._commands: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="XPlayerController")
        self._status = XPlayerStatus()
        self._window_provider = window_provider
        self._image_provider = image_provider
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

    def scan(self) -> None:
        self._commands.put(("scan",))

    def _run(self) -> None:
        while True:
            command = self._commands.get()
            if command is None:
                return
            if command[0] == "select" and command[1] in ("xplayer1", "xplayer2"):
                selected = command[1]
                self._status = dataclasses.replace(
                    self._status, selected=selected,
                    preview_data_url=self._selected_preview(selected),
                )
                self._listener(self._status)
            elif command[0] == "detect":
                self._detect()
            elif command[0] == "scan":
                self._scan()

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
                preview_data_url=(
                    self._selected_preview(self._status.selected)
                    if self._status.selected is not None else ""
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
    image_provider: Callable[[dict[str, int | str]], object | None] = desktop_window_image,
) -> dict[str, int | str] | None:
    player_name = codecs.decode(obfuscated_name, "rot_13").capitalize()
    title_matches = []
    other_windows = []
    for window in windows:
        title = window.get("title")
        (title_matches if isinstance(title, str) and title.startswith(player_name)
         else other_windows).append(window)
    for window in title_matches + other_windows:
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
        preview = image.convert("RGB")
        original_size = preview.size
        preview.thumbnail((128, 128))
        from PIL import ImageDraw

        scale_x = preview.width / original_size[0]
        scale_y = preview.height / original_size[1]
        draw = ImageDraw.Draw(preview)
        for feature in (blue_circle, home_button, play_pause_button):
            left, top, right, bottom = feature
            draw.rectangle(
                (
                    round(left * scale_x), round(top * scale_y),
                    round(right * scale_x), round(bottom * scale_y),
                ),
                outline=(0, 255, 0), width=1,
            )
        output = io.BytesIO()
        preview.save(output, format="PNG")
        matched = dict(window)
        matched["preview_data_url"] = (
            "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")
        )
        return matched
    return None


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
    for left, top, right, bottom, area in _color_components(
        image,
        lambda red, green, blue: min(red, green, blue) > 145
        and max(red, green, blue) - min(red, green, blue) < 65,
        (0.32, 0.72, 0.68, 0.99),
    ):
        component_width, component_height = right - left + 1, bottom - top + 1
        if (area >= minimum_area and 0.55 <= component_width / component_height <= 1.8
                and component_width >= width * 0.012 and component_height >= height * 0.016):
            return left, top, right, bottom
    return None
