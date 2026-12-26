"""Threaded audio recording and MP3 finalization."""

from __future__ import annotations

import collections
import dataclasses
import json
import math
import os
import queue
import shutil
import stat
import struct
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Callable, Literal

from slopstream_common import log
from utils_os import NO_CONSOLE_WINDOW, lock_file, recording_input_arguments, unlock_file

RecordState = Literal["stopped", "recording", "paused"]
RecordSource = Literal["input", "monitor"]


@dataclasses.dataclass(frozen=True)
class RecorderStatus:
    state: RecordState = "stopped"
    path: str = ""
    successful: bool = False
    message: str = ""


RecorderListener = Callable[[RecorderStatus], None]

WAVEFORM_WIDTH = 128
WAVEFORM_SECONDS = 5
SILENCE_THRESHOLD = 32768 * 10 ** (-40 / 20)
MINIMUM_SILENCE_SECONDS = 0.01


@dataclasses.dataclass(frozen=True)
class RecordingAnalysis:
    waveforms: tuple[tuple[float, ...], tuple[float, ...]]
    duration_seconds: float
    left_trim_seconds: float | None
    right_trim_seconds: float | None
    file_identity: tuple[int, int, int, int]
    left_trim_2_seconds: float | None = None
    right_trim_2_seconds: float | None = None


def recording_identity(path: Path) -> tuple[int, int, int, int]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def analyze_recording(path: Path) -> RecordingAnalysis:
    """Decode audio once, retaining only the displayed ends and their sample counts."""
    identity = recording_identity(path)
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
         "stream=channels,sample_rate", "-of", "json", str(path)],
        stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=10,
        creationflags=NO_CONSOLE_WINDOW,
    )
    if probe.returncode:
        raise RuntimeError(probe.stderr.decode("utf-8", errors="replace").strip()
                           or f"could not probe recording: {path}")
    try:
        stream = json.loads(probe.stdout)["streams"][0]
        channels = int(stream["channels"])
        sample_rate = int(stream["sample_rate"])
    except (ValueError, KeyError, IndexError, TypeError) as error:
        raise ValueError(f"could not determine audio format: {path}") from error
    if channels < 1 or sample_rate < 1:
        raise ValueError(f"invalid audio format: {path}")
    channels = min(channels, 2)
    frame_bytes = 2 * channels
    window_frames = sample_rate * WAVEFORM_SECONDS
    window_bytes = window_frames * frame_bytes
    first = bytearray()
    tail: collections.deque[bytes] = collections.deque()
    tail_bytes = 0
    total_bytes = 0
    timed_out = threading.Event()
    with tempfile.TemporaryDirectory(prefix="slopstream-analysis-") as directory:
        with open(Path(directory) / "ffmpeg-error", "w+b") as errors:
            process = subprocess.Popen(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path), "-map", "0:a:0",
                 "-ac", str(channels), "-f", "s16le", "-"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors,
                creationflags=NO_CONSOLE_WINDOW,
            )

            def cancel_decode() -> None:
                if process.poll() is None:
                    timed_out.set()
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass

            timer = threading.Timer(120, cancel_decode)
            timer.daemon = True
            timer.start()
            try:
                assert process.stdout is not None
                with process.stdout:
                    while chunk := process.stdout.read(65536):
                        total_bytes += len(chunk)
                        if len(first) < window_bytes:
                            first.extend(chunk[:window_bytes - len(first)])
                        tail.append(chunk)
                        tail_bytes += len(chunk)
                        while tail and tail_bytes - len(tail[0]) >= window_bytes:
                            tail_bytes -= len(tail.popleft())
                returncode = process.wait()
            finally:
                timer.cancel()
                timer.join()
                if process.poll() is None:
                    process.kill()
                    process.wait()
            if timed_out.is_set():
                raise TimeoutError(f"audio decoding timed out: {path}")
            if returncode:
                errors.seek(0)
                raise RuntimeError(errors.read().decode("utf-8", errors="replace").strip()
                                   or f"could not decode recording: {path}")
    if not total_bytes or total_bytes % frame_bytes:
        raise ValueError(f"recording produced no valid audio samples: {path}")
    if recording_identity(path) != identity:
        raise RuntimeError("recording changed while analyzing audio")
    last = b"".join(tail)[-window_bytes:]
    windows = [
        [max(abs(sample) for sample in frame) for frame in struct.iter_unpack("<" + "h" * channels, data)]
        for data in (first, last)
    ]
    waveforms = []
    for samples in windows:
        waveforms.append(tuple(
            max(samples[column * window_frames // WAVEFORM_WIDTH:
                        (column + 1) * window_frames // WAVEFORM_WIDTH], default=0) / 32768
            for column in range(WAVEFORM_WIDTH)
        ))

    def trim_locations(samples: list[int]) -> tuple[float | None, float | None]:
        silent_frames = 0
        for amplitude in samples:
            if amplitude >= SILENCE_THRESHOLD:
                break
            silent_frames += 1
        seconds = silent_frames / sample_rate
        first_trim = seconds if seconds >= MINIMUM_SILENCE_SECONDS else None
        cursor = silent_frames
        while cursor < len(samples):
            while cursor < len(samples) and samples[cursor] >= SILENCE_THRESHOLD:
                cursor += 1
            silence_start = cursor
            while cursor < len(samples) and samples[cursor] < SILENCE_THRESHOLD:
                cursor += 1
            if cursor - silence_start > sample_rate * MINIMUM_SILENCE_SECONDS:
                return first_trim, cursor / sample_rate
        return first_trim, None

    left_trim, left_trim_2 = trim_locations(windows[0])
    right_trim, right_trim_2 = trim_locations(list(reversed(windows[1])))
    return RecordingAnalysis(
        (waveforms[0], waveforms[1]), total_bytes / (frame_bytes * sample_rate),
        left_trim, right_trim, identity, left_trim_2, right_trim_2,
    )


def recording_waveforms(path: Path) -> tuple[tuple[float, ...], tuple[float, ...]]:
    return analyze_recording(path).waveforms


def make_trim_preview(path: Path, output: Path, duration_seconds: float) -> None:
    window_seconds = min(float(WAVEFORM_SECONDS), duration_seconds)
    last_start_seconds = max(0.0, duration_seconds - window_seconds)
    filters = (
        f"[0:a]asplit=2[first][last];"
        f"[first]atrim=start=0:duration={window_seconds},asetpts=PTS-STARTPTS[a];"
        f"[last]atrim=start={last_start_seconds}:duration={window_seconds},asetpts=PTS-STARTPTS[b];"
        "[a][b]concat=n=2:v=0:a=1[out]"
    )
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path),
         "-filter_complex", filters, "-map", "[out]", "-c:a", "pcm_s16le", "-y", str(output)],
        stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=120,
        creationflags=NO_CONSOLE_WINDOW,
    )
    if result.returncode or not output.is_file() or output.stat().st_size <= 44:
        raise RuntimeError(result.stderr.decode("utf-8", errors="replace").strip() or "trim preview failed")


def trim_recording(
    path: Path, start_seconds: float, end_seconds: float,
    expected_identity: tuple[int, int, int, int] | None = None,
) -> RecordingAnalysis:
    if not (math.isfinite(start_seconds) and math.isfinite(end_seconds) and 0 <= start_seconds < end_seconds):
        raise ValueError("invalid recording trim range")
    original = path.stat()
    if expected_identity is not None and recording_identity(path) != expected_identity:
        raise RuntimeError("recording changed since the trim markers were calculated")
    with tempfile.TemporaryDirectory(prefix=f".{path.stem}-trim-", suffix=".tmp", dir=path.parent) as directory:
        output = Path(directory) / "trim.mp3"
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path),
             "-af", f"atrim=start={start_seconds}:end={end_seconds},asetpts=PTS-STARTPTS",
             "-map_metadata", "0", "-codec:a", "libmp3lame", "-q:a", "0", "-y", str(output)],
            stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=120,
            creationflags=NO_CONSOLE_WINDOW,
        )
        if result.returncode or not output.is_file() or output.stat().st_size == 0:
            raise RuntimeError(result.stderr.decode("utf-8", errors="replace").strip() or "recording trim failed")
        analysis = analyze_recording(output)
        current = path.stat()
        if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != (
            original.st_dev, original.st_ino, original.st_size, original.st_mtime_ns,
        ):
            raise RuntimeError("recording changed while trimming; original was not replaced")
        os.chmod(output, stat.S_IMODE(original.st_mode))
        output.replace(path)
        return analysis


class AudioRecorder:
    """Capture audio in a worker thread and finish each recording as MP3."""

    def __init__(
        self,
        listener: RecorderListener,
        recordings_dir: Path = Path("media/recordings"),
        ffmpeg_executable: str = "ffmpeg",
    ) -> None:
        self._listener = listener
        self._recordings_dir = Path(recordings_dir)
        self._ffmpeg_executable = ffmpeg_executable
        self._commands: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="AudioRecorder")
        self._state: RecordState = "stopped"
        self._source: RecordSource = "input"
        self._output_path: Path | None = None
        self._reservation_path: Path | None = None
        self._temporary_dir: Path | None = None
        self._segments: list[Path] = []
        self._process: subprocess.Popen | None = None
        self._successful = False

    def start(self) -> None:
        self._thread.start()

    def shutdown(self) -> None:
        self._commands.put(("shutdown",))
        self._thread.join()

    def record(self, source: RecordSource) -> None:
        self._commands.put(("record", source))

    def pause(self) -> None:
        self._commands.put(("pause",))

    def stop(self) -> None:
        self._commands.put(("stop",))

    def select_source(self, source: RecordSource) -> None:
        self._commands.put(("source", source))

    def _run(self) -> None:
        while True:
            try:
                command = self._commands.get(timeout=0.25)
            except queue.Empty:
                self._check_capture()
                continue
            try:
                kind = command[0]
                if kind == "shutdown":
                    if self._state != "stopped":
                        self._stop_recording()
                    break
                if kind == "record":
                    self._record(command[1])
                elif kind == "pause":
                    if self._state == "recording":
                        if self._finish_segment():
                            self._state = "paused"
                            self._publish()
                elif kind == "stop":
                    if self._state != "stopped":
                        self._stop_recording()
                elif kind == "source":
                    self._change_source(command[1])
            except Exception as error:
                log.exception("recording command %s failed", command[0])
                self._discard_current(f"recording failed: {error}")

    def _record(self, source: RecordSource) -> None:
        self._source = source
        if self._state == "paused":
            self._start_segment()
            return
        if self._state != "stopped":
            return
        self._successful = False
        self._output_path = self._reserve_output()
        self._temporary_dir = self._recordings_dir / f".{self._output_path.stem}.tmp"
        self._temporary_dir.mkdir(mode=0o700)
        self._segments = []
        self._start_segment()

    def _start_segment(self) -> None:
        if self._temporary_dir is None or self._output_path is None:
            return
        segment = self._temporary_dir / f"segment_{len(self._segments)}.wav"
        try:
            self._process = subprocess.Popen(
                [
                    self._ffmpeg_executable, "-hide_banner", "-loglevel", "error",
                    *recording_input_arguments(self._source, self._ffmpeg_executable),
                    "-ac", "2", "-c:a", "pcm_s16le", "-y", str(segment),
                ],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                creationflags=NO_CONSOLE_WINDOW,
            )
        except OSError as error:
            self._discard_current(f"recording could not start: {error}")
            return
        self._segments.append(segment)
        self._state = "recording"
        self._publish()

    def _change_source(self, source: RecordSource) -> None:
        if self._source == source:
            return
        self._source = source
        if self._state == "recording":
            if self._finish_segment():
                self._start_segment()

    def _check_capture(self) -> None:
        if self._process is None or self._process.poll() is None:
            return
        message = self._process.stderr.read().decode("utf-8", errors="replace").strip()
        self._process = None
        self._discard_current(message or "audio capture stopped unexpectedly")

    def _finish_segment(self) -> bool:
        process = self._process
        self._process = None
        if process is None:
            return True
        try:
            if process.stdin is not None:
                process.stdin.write(b"q\n")
                process.stdin.flush()
            _, stderr = process.communicate(timeout=10)
        except (BrokenPipeError, subprocess.TimeoutExpired):
            process.terminate()
            try:
                _, stderr = process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                _, stderr = process.communicate()
        if process.returncode not in (0, 255):
            self._discard_current(stderr.decode("utf-8", errors="replace").strip()
                                  or "audio capture failed")
            return False
        segment = self._segments[-1] if self._segments else None
        if segment is None or not segment.is_file() or segment.stat().st_size == 0:
            self._discard_current("audio capture produced no data")
            return False
        return True

    def _stop_recording(self) -> None:
        if not self._finish_segment():
            return
        if self._output_path is None or self._temporary_dir is None:
            return
        encoded = self._temporary_dir / "recording.mp3"
        inputs = []
        filters = []
        for index, segment in enumerate(self._segments):
            inputs.extend(["-i", str(segment)])
            filters.append(f"[{index}:a:0]")
        filter_text = "".join(filters) + f"concat=n={len(filters)}:v=0:a=1[out]"
        try:
            result = subprocess.run(
                [
                    self._ffmpeg_executable, "-hide_banner", "-loglevel", "error",
                    *inputs, "-filter_complex", filter_text, "-map", "[out]",
                    "-codec:a", "libmp3lame", "-q:a", "0", "-y", str(encoded),
                ],
                stdin=subprocess.DEVNULL, capture_output=True, check=False,
                creationflags=NO_CONSOLE_WINDOW,
            )
            if result.returncode != 0 or not encoded.is_file():
                self._discard_current(result.stderr.decode("utf-8", errors="replace").strip()
                                      or "MP3 encoding failed")
                return
            encoded.replace(self._output_path)
            self._release_reservation()
            self._successful = True
            self._state = "stopped"
            self._cleanup_temporary()
            self._publish()
        except OSError as error:
            self._discard_current(f"MP3 encoding failed: {error}")

    def _reserve_output(self) -> Path:
        self._recordings_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self._recordings_dir / ".recordings.lock"
        with lock_path.open("a+b") as lock:
            lock_file(lock)
            try:
                number = 0
                while True:
                    output = self._recordings_dir / f"recording_{number}.mp3"
                    reservation = self._recordings_dir / f".recording_{number}.reserve"
                    if output.exists() or reservation.exists():
                        number += 1
                        continue
                    try:
                        with reservation.open("xb"):
                            pass
                        self._reservation_path = reservation
                        return output.resolve()
                    except FileExistsError:
                        number += 1
            finally:
                unlock_file(lock)

    def _discard_current(self, message: str) -> None:
        process = self._process
        self._process = None
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if self._output_path is not None:
            self._output_path.unlink(missing_ok=True)
        self._release_reservation()
        self._cleanup_temporary()
        self._state = "stopped"
        self._output_path = None
        self._segments = []
        self._successful = False
        self._publish(message)

    def _cleanup_temporary(self) -> None:
        if self._temporary_dir is not None:
            shutil.rmtree(self._temporary_dir, ignore_errors=True)
        self._temporary_dir = None

    def _release_reservation(self) -> None:
        if self._reservation_path is not None:
            self._reservation_path.unlink(missing_ok=True)
            self._reservation_path = None

    def _publish(self, message: str = "") -> None:
        self._listener(RecorderStatus(
            state=self._state,
            path=str(self._output_path) if self._output_path is not None else "",
            successful=self._successful,
            message=message,
        ))
