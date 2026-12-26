"""Threaded audio recording and MP3 finalization."""

from __future__ import annotations

import dataclasses
import math
import queue
import shutil
import struct
import subprocess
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
WAVEFORM_SECONDS = 3
WAVEFORM_SAMPLE_RATE = 4096


def recording_waveforms(path: Path) -> tuple[tuple[float, ...], tuple[float, ...]]:
    """Return peak amplitudes for the first and last three seconds of a recording."""
    from slopstream_backend import probe_duration_seconds

    duration_seconds = probe_duration_seconds(path)
    if duration_seconds is None or not math.isfinite(duration_seconds) or duration_seconds <= 0:
        raise ValueError(f"could not determine recording duration: {path}")
    waveforms = []
    for start_seconds in (0.0, max(0.0, duration_seconds - WAVEFORM_SECONDS)):
        result = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", str(start_seconds),
                "-i", str(path), "-t", str(WAVEFORM_SECONDS), "-ac", "1",
                "-ar", str(WAVEFORM_SAMPLE_RATE), "-f", "s16le", "-",
            ],
            stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=30,
            creationflags=NO_CONSOLE_WINDOW,
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr.decode("utf-8", errors="replace").strip()
                               or f"could not decode recording: {path}")
        if not result.stdout or len(result.stdout) % 2:
            raise ValueError(f"recording produced no audio samples: {path}")
        samples = struct.unpack(f"<{len(result.stdout) // 2}h", result.stdout)
        samples_per_column = WAVEFORM_SAMPLE_RATE * WAVEFORM_SECONDS // WAVEFORM_WIDTH
        waveforms.append(tuple(
            max((abs(sample) for sample in samples[start:start + samples_per_column]), default=0) / 32768
            for start in range(0, WAVEFORM_WIDTH * samples_per_column, samples_per_column)
        ))
    return waveforms[0], waveforms[1]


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
