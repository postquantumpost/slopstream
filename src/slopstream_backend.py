"""The media player interface and the media type specific backends (ffplay and ffprobe).

Backends run on the MediaPlayer thread only."""

from __future__ import annotations

import abc
import dataclasses
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

from slopstream_common import (
    APP_NAME,
    STATE_NO_MEDIA,
    STATE_PAUSED,
    STATE_PLAYING,
    STATE_STOPPED,
    UnsupportedActionError,
    log,
)
from slopstream_media import VIDEO_EXTENSIONS
from utils_os import NO_CONSOLE_WINDOW, PROCESS_SUSPEND_SUPPORTED, resume_process, suspend_process

STOP_TIMEOUT_SECONDS = 2.0  # seconds to wait for a player process to exit after terminate()
PROBE_TIMEOUT_SECONDS = 10.0  # seconds to wait for ffprobe to report a media duration


def probe_duration_seconds(path: Path, probe_executable: str = "ffprobe") -> float | None:
    """Media duration in seconds, or None when it can not be determined."""
    command = [
        probe_executable, "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", "--", str(path),
    ]
    try:
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, capture_output=True, timeout=PROBE_TIMEOUT_SECONDS, check=False,
            creationflags=NO_CONSOLE_WINDOW,
        )
        return float(result.stdout.decode("utf-8", errors="replace").strip())
    except (OSError, subprocess.TimeoutExpired, ValueError):
        log.warning("Length unknown / %s could not measure it / %s", probe_executable, path)
        return None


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
    def seek_relative_seconds(self, offset_seconds: float) -> None:
        """Move the playback position by offset_seconds."""

    @abc.abstractmethod
    def seek_seconds(self, position_seconds: float) -> None:
        """Move to an absolute position in the current media."""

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
    process plays from the clock position; pausing freezes it with SIGSTOP/SIGCONT
    on Linux, and stops it to restart from the clock position on Windows.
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
        return probe_duration_seconds(path, self.probe_executable)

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
            resume_process(self._process)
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
            if PROCESS_SUSPEND_SUPPORTED:
                suspend_process(self._process)
                self._process_paused = True
            else:
                self._stop_desktop()  # play() restarts ffplay from the clock position
        self._state = STATE_PAUSED
        self._report()

    def stop(self) -> None:
        self._stop_desktop()
        if self._path is not None:
            self._set_stopped()
        self._report()

    def seek_relative_seconds(self, offset_seconds: float) -> None:
        self.seek_seconds(self.position_seconds() + offset_seconds)

    def seek_seconds(self, position_seconds: float) -> None:
        position_seconds = max(0.0, position_seconds)
        if self._duration_seconds is not None:
            position_seconds = min(position_seconds, self._duration_seconds)
        self._stop_desktop()
        self._position_seconds = position_seconds
        self._started_monotonic_seconds = time.monotonic() if self._state == STATE_PLAYING else None
        if (self._state == STATE_PLAYING and self._duration_seconds is not None
                and position_seconds >= self._duration_seconds):
            self.reached_end()
            return
        message = self._start_desktop() if self._state == STATE_PLAYING and self._desktop_output else ""
        self._report(message)

    def restore_paused(self) -> None:
        if self._state == STATE_STOPPED:
            self._state = STATE_PAUSED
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
                command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                creationflags=NO_CONSOLE_WINDOW,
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
                resume_process(process)  # a stopped process can not act on SIGTERM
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
