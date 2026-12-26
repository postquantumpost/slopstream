#!/usr/bin/env python3
"""Unit tests for slopstream."""

import codecs
import dataclasses
import gc
import ipaddress
import http.cookiejar
import io
import json
import math
import os
import queue
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.parse
import urllib.request
import wave
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from cryptography import x509
from cryptography.hazmat.primitives import serialization

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR / "src"))

import slopstream  # noqa: E402
import slopstream_auth  # noqa: E402
import slopstream_backend  # noqa: E402
import slopstream_browse  # noqa: E402
import slopstream_common  # noqa: E402
import slopstream_config  # noqa: E402
import slopstream_control  # noqa: E402
import slopstream_desktop  # noqa: E402
import slopstream_media  # noqa: E402
import slopstream_player  # noqa: E402
import slopstream_playlist  # noqa: E402
import slopstream_recorder  # noqa: E402
import slopstream_state  # noqa: E402
import slopstream_tls  # noqa: E402
import slopstream_version  # noqa: E402
import slopstream_volume  # noqa: E402
import slopstream_volume_linux  # noqa: E402
import slopstream_web  # noqa: E402
import slopstream_xplayer  # noqa: E402
import utils_os  # noqa: E402

WAIT_SECONDS = 5.0  # seconds to wait for a status change before failing
SHORT_TIMEOUT_SECONDS = 0.3  # seconds; stands in for the one minute no-interface timeout


def _can_create_symlinks():
    """Windows only allows symlink creation with Developer Mode or extra privileges."""
    if os.name != "nt":
        return True
    probe_root = PROJECT_DIR / "tmp"
    probe_root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="symlink-probe-", dir=probe_root) as probe_dir:
        try:
            (Path(probe_dir) / "link").symlink_to(Path(probe_dir))
        except OSError:
            return False
    return True


SYMLINKS_AVAILABLE = _can_create_symlinks()
SYMLINK_SKIP_REASON = "needs symlink privilege (on Windows enable Developer Mode)"


def make_backend_class(duration_seconds, player_executable="ffplay"):
    class TestBackend(slopstream_backend.AudioBackend):
        def probe_duration_seconds(self, path):
            return duration_seconds

    TestBackend.player_executable = player_executable
    return TestBackend


class StatusWaiter:
    """Status listener that lets a test wait for a particular status."""

    def __init__(self):
        self._condition = threading.Condition()
        self.history = []

    def __call__(self, status):
        with self._condition:
            self.history.append(status)
            self._condition.notify_all()

    def wait_for(self, predicate):
        with self._condition:
            ok = self._condition.wait_for(lambda: any(predicate(s) for s in self.history), WAIT_SECONDS)
        if not ok:
            raise AssertionError(f"status never matched; history: {self.history}")


class TempDirTestCase(unittest.TestCase):
    def setUp(self):
        tmp_root = PROJECT_DIR / "tmp"
        tmp_root.mkdir(exist_ok=True)
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="test-", dir=tmp_root))
        self.addCleanup(shutil.rmtree, self.tmp_dir, ignore_errors=True)
        self.media = self.tmp_dir / "My Song.mp3"
        self.media.write_bytes(bytes(range(256)) * 4)

    def start_control(self, duration_seconds=60.0, player_executable="ffplay", **control_options):
        backend_class = make_backend_class(duration_seconds, player_executable)
        data_dir = self.tmp_dir / "app_data"
        data_dir.mkdir(exist_ok=True)
        control_options.setdefault("playlist_store", slopstream_playlist.PlaylistStore(data_dir))
        control = slopstream_control.ControlCenter(
            lambda on_status: slopstream_player.MediaPlayer(
                on_status, backend_factory=lambda path, events, w, h: backend_class(events, w, h)
            ),
            **control_options,
        )
        waiter = StatusWaiter()
        control.add_listener(waiter)
        control.start()
        self.addCleanup(control.shutdown)
        control.open_media(self.media)
        waiter.wait_for(lambda s: s.state == slopstream_common.STATE_STOPPED and s.media_name == "My Song")
        return control, waiter


class ToolWindowTest(unittest.TestCase):
    def test_probe_runs_without_console_window(self):
        result = subprocess.CompletedProcess([], 0, stdout=b"12.5\n", stderr=b"")
        with mock.patch.object(slopstream_backend.subprocess, "run", return_value=result) as run:
            self.assertEqual(slopstream_backend.probe_duration_seconds(Path("sample.mp3")), 12.5)
        self.assertEqual(run.call_args.kwargs["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def test_audio_and_video_players_run_without_console_window(self):
        events = slopstream_backend.BackendEvents(report=mock.Mock(), post=mock.Mock())
        for backend_class in (slopstream_backend.AudioBackend, slopstream_backend.VideoBackend):
            with self.subTest(backend=backend_class.__name__), \
                    mock.patch.object(slopstream_backend.subprocess, "Popen") as popen, \
                    mock.patch.object(slopstream_backend.threading, "Thread"):
                backend = backend_class(events, 640, 480)
                backend._path = Path("sample.mp4")
                self.assertEqual(backend._start_desktop(), "")
                self.assertEqual(popen.call_args.kwargs["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0))
                if backend_class is slopstream_backend.VideoBackend:
                    self.assertNotIn("-nodisp", popen.call_args.args[0])

    @unittest.skipUnless(os.name == "nt", "Windows neighbor lookup")
    def test_windows_neighbor_lookup_runs_without_console_window(self):
        import utils_windows

        result = subprocess.CompletedProcess([], 0, stdout="02-11-22-33-44-55\n", stderr="")
        with mock.patch.object(utils_windows.subprocess, "run", return_value=result) as run:
            self.assertEqual(utils_windows.neighbor_mac("192.0.2.1"), "02:11:22:33:44:55")
        self.assertEqual(run.call_args.kwargs["creationflags"], subprocess.CREATE_NO_WINDOW)

    @unittest.skipUnless(os.name == "nt", "Windows console detection")
    def test_windows_child_has_no_console(self):
        result = subprocess.run(
            [sys.executable, "-c", "import ctypes; print(bool(ctypes.windll.kernel32.GetConsoleWindow()))"],
            capture_output=True, text=True, check=True, timeout=WAIT_SECONDS,
            creationflags=utils_os.NO_CONSOLE_WINDOW,
        )
        self.assertEqual(result.stdout.strip(), "False")


class MediaDiscoveryTest(TempDirTestCase):
    def test_order_and_filter(self):
        root = self.tmp_dir / "lib"
        (root / "sub").mkdir(parents=True)
        for name in ("b.MP3", "a.mp4", "notes.txt", "sub/0.mp3", "C.ogg"):
            (root / name).write_bytes(b"")
        names = [p.relative_to(root).as_posix() for p in slopstream_media.iter_media_files(root)]
        self.assertEqual(names, ["a.mp4", "b.MP3", "C.ogg", "sub/0.mp3"])

    def test_default_media_skips_empty_directories(self):
        empty, full = self.tmp_dir / "empty", self.tmp_dir / "full"
        empty.mkdir()
        full.mkdir()
        (full / "song.mp3").write_bytes(b"")
        self.assertEqual(slopstream_media.find_default_media([empty, full]), full / "song.mp3")


class FileBrowseTest(TempDirTestCase):
    def test_playlist_source_for_home_directory_and_selection(self):
        nested = self.tmp_dir / "nested"
        nested.mkdir()
        playlist = self.tmp_dir / "mix.playlist.json"
        playlist.write_text('{"name":"mix","files":[]}', encoding="utf-8")
        notes = self.tmp_dir / "notes.txt"
        notes.write_text("notes", encoding="utf-8")
        browser = slopstream_browse.FileBrowser([self.tmp_dir])
        self.assertEqual(browser.playlist_source(None, str(self.media)), self.tmp_dir)
        self.assertEqual(browser.playlist_source(str(self.tmp_dir), None), self.tmp_dir)
        for path in (nested, self.media, playlist):
            self.assertEqual(browser.playlist_source(str(self.tmp_dir), str(path)), path)
        with self.assertRaises(ValueError):
            browser.playlist_source(str(self.tmp_dir), str(notes))
        with self.assertRaises(ValueError):
            browser.playlist_source(str(self.tmp_dir), str(self.tmp_dir.parent / "outside.mp3"))

    def test_playlist_files_for_media_directories_and_recursive_toggle(self):
        nested = self.tmp_dir / "nested"
        nested.mkdir()
        deep = nested / "deep"
        deep.mkdir()
        nested_media = nested / "Nested.wav"
        nested_media.write_bytes(b"nested")
        second = self.tmp_dir / "Second.MP3"
        second.write_bytes(b"second")
        third = deep / "Third.ogg"
        third.write_bytes(b"third")
        playlist = self.tmp_dir / "mix.playlist.json"
        playlist.write_text('{"name":"mix","files":[]}', encoding="utf-8")
        browser = slopstream_browse.FileBrowser([self.tmp_dir])
        self.assertEqual(browser.playlist_files(str(self.tmp_dir), str(self.media), True), [str(self.media)])
        self.assertEqual(browser.playlist_files(str(self.tmp_dir), str(nested), False), [str(nested_media)])
        self.assertEqual(
            browser.playlist_files(str(self.tmp_dir), str(nested), True), [str(third), str(nested_media)],
        )
        self.assertEqual(
            browser.playlist_files(str(self.tmp_dir), None, False),
            [str(self.media), str(second)],
        )
        self.assertEqual(
            browser.playlist_files(None, str(self.tmp_dir), False),
            [str(self.media), str(second)],
        )
        with self.assertRaises(ValueError):
            browser.playlist_files(None, None, False)
        with self.assertRaises(ValueError):
            browser.playlist_files(str(self.tmp_dir), str(playlist), False)

    @unittest.skipUnless(SYMLINKS_AVAILABLE, SYMLINK_SKIP_REASON)
    def test_search_local_and_recursive_results_stay_inside_starting_root(self):
        nested = self.tmp_dir / "nested"
        nested.mkdir()
        deep = nested / "deep"
        deep.mkdir()
        direct = nested / "match-direct.mp3"
        direct.write_bytes(b"direct")
        child = deep / "match-child.ogg"
        child.write_bytes(b"child")
        outside = self.tmp_dir / "outside-match.mp3"
        outside.write_bytes(b"outside")
        browser = slopstream_browse.FileBrowser([self.tmp_dir])
        local = browser.search(str(nested), "MATCH", False)
        self.assertEqual([result["path"] for result in local], [str(direct)])
        recursive = browser.search(str(nested), "match", True)
        self.assertEqual([result["path"] for result in recursive], [str(direct), str(child)])
        self.assertNotIn(str(outside), [result["path"] for result in recursive])
        self.assertTrue(all(Path(result["path"]).is_relative_to(nested) for result in recursive))
        escape = nested / "escape"
        escape.symlink_to(self.tmp_dir.parent, target_is_directory=True)
        self.assertTrue(all(
            Path(result["path"]).resolve().is_relative_to(nested)
            for result in browser.search(str(nested), "tmp", True)
        ))

    def test_home_and_directory_entries(self):
        playlist = self.tmp_dir / "Mix.PLAYLIST.JSON"
        playlist.write_text("{}", encoding="utf-8")
        (self.tmp_dir / "notes.txt").write_text("notes", encoding="utf-8")
        (self.tmp_dir / "nested").mkdir()
        (self.tmp_dir / ".recordings.lock").touch()
        (self.tmp_dir / ".recording_0.reserve").touch()
        (self.tmp_dir / ".recording_0.tmp").mkdir()
        (self.tmp_dir / ".recording_0.tmp" / "segment_0.wav").write_bytes(b"temporary")
        browser = slopstream_browse.FileBrowser([self.tmp_dir, self.tmp_dir])
        home = browser.list()
        self.assertEqual(home[0].path, str(self.tmp_dir))
        self.assertEqual(len([entry for entry in home if entry.path == str(self.tmp_dir)]), 1)
        self.assertIn(str(Path.cwd()), [entry.path for entry in home])
        self.assertIn(str(Path.home()), [entry.path for entry in home])
        entries = {entry.name: entry.kind for entry in browser.list(str(self.tmp_dir))}
        self.assertNotIn("..", entries)
        nested_entries = browser.list(str(self.tmp_dir / "nested"))
        self.assertEqual(nested_entries[0].path, str(self.tmp_dir))
        self.assertEqual(nested_entries[0].name, "..")
        self.assertNotIn("..", [entry.name for entry in browser.list(str(self.tmp_dir.parent))])
        self.assertEqual(entries["nested"], "directory")
        self.assertEqual(entries[self.media.name], "media")
        self.assertEqual(entries[playlist.name], "playlist")
        self.assertEqual(entries["notes.txt"], "other")
        self.assertNotIn(".recordings.lock", entries)
        self.assertNotIn(".recording_0.reserve", entries)
        self.assertNotIn(".recording_0.tmp", entries)
        self.assertNotIn("segment_0.wav", [entry["name"] for entry in browser.search(
            str(self.tmp_dir), "recording", True,
        )])
        with self.assertRaises(OSError):
            browser.list(str(self.tmp_dir / "missing"))
        with self.assertRaises(ValueError):
            browser.require_file(str(self.tmp_dir / "notes.txt"), "media")

    @unittest.skipUnless(SYMLINKS_AVAILABLE, SYMLINK_SKIP_REASON)
    def test_parent_checks_real_paths_and_all_media_roots(self):
        first = self.tmp_dir / "first"
        second = self.tmp_dir / "second"
        (first / "child").mkdir(parents=True)
        (second / "child").mkdir(parents=True)
        (first / "alias").symlink_to(second / "child", target_is_directory=True)
        browser = slopstream_browse.FileBrowser([first, second])
        self.assertNotIn("..", [entry.name for entry in browser.list(str(first))])
        self.assertEqual(browser.list(str(second / "child"))[0].path, str(second))
        self.assertEqual(browser.list(str(first / "alias"))[0].path, str(first))
        outside = self.tmp_dir / "outside"
        outside.mkdir()
        (outside / "alias").symlink_to(first / "child", target_is_directory=True)
        self.assertNotIn("..", [entry.name for entry in browser.list(str(outside / "alias"))])


class StateStoreTest(TempDirTestCase):
    def test_round_trip_and_invalid_state(self):
        store = slopstream_state.StateStore(self.tmp_dir)
        self.assertIsNone(store.load())
        state = slopstream_state.AppState(None, str(self.media), True, False, True, 12.5, None, None)
        store.save(state)
        self.assertEqual(store.load(), state)
        value = dataclasses.asdict(state)
        value["media_position_seconds"] = float("nan")
        store.path.write_text(json.dumps(value), encoding="utf-8")
        with self.assertRaises(ValueError):
            store.load()

    def test_reads_state_created_before_shuffle_order_was_saved(self):
        store = slopstream_state.StateStore(self.tmp_dir)
        state = slopstream_state.AppState(None, str(self.media), False, False, True, 0, None, None)
        store.save(state)
        value = dataclasses.asdict(state)
        value.pop("random_order")
        value.pop("random_position")
        store.path.write_text(json.dumps(value), encoding="utf-8")
        self.assertEqual(store.load(), state)

    def test_concurrent_process_writes_are_complete(self):
        code = (
            "import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
            "from slopstream_state import AppState,StateStore; "
            "s=StateStore(Path(sys.argv[2])); "
            "[s.save(AppState(None,sys.argv[3],False,False,False,i,None,None)) for i in range(10)]"
        )
        processes = [subprocess.Popen(
            [sys.executable, "-c", code, str(PROJECT_DIR / "src"), str(self.tmp_dir), str(number)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) for number in range(4)]
        for process in processes:
            stdout, stderr = process.communicate(timeout=WAIT_SECONDS)
            self.assertEqual(process.returncode, 0, (stdout, stderr))
        state = slopstream_state.StateStore(self.tmp_dir).load()
        self.assertIn(state.media_path, {"0", "1", "2", "3"})
        self.assertEqual(state.media_position_seconds, 9)


class AudioRecorderTest(TempDirTestCase):
    def make_trim_audio(self, name, segments, *, channels=1, sample_rate=8000):
        path = self.tmp_dir / name
        with wave.open(str(path), "wb") as audio:
            audio.setnchannels(channels)
            audio.setsampwidth(2)
            audio.setframerate(sample_rate)
            for seconds, amplitude in segments:
                frame = struct.pack("<h", amplitude)
                if channels == 2:
                    frame += struct.pack("<h", -amplitude)
                audio.writeframes(frame * round(seconds * sample_rate))
        return path

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
    def test_trim_analysis_detects_stereo_silence_and_limits_to_display(self):
        path = self.make_trim_audio("stereo.wav", [(0.5, 0), (1, 10000), (0.25, 0)], channels=2)
        analysis = slopstream_recorder.analyze_recording(path)
        self.assertAlmostEqual(analysis.duration_seconds, 1.75, places=3)
        self.assertAlmostEqual(analysis.left_trim_seconds, 0.5, places=3)
        self.assertAlmostEqual(analysis.right_trim_seconds, 0.25, places=3)
        self.assertGreater(max(analysis.waveforms[0]), 0.3)
        path = self.make_trim_audio("long-silence.wav", [(6, 0), (1, 10000), (6, 0)])
        analysis = slopstream_recorder.analyze_recording(path)
        self.assertEqual((analysis.left_trim_seconds, analysis.right_trim_seconds), (5, 5))
        path = self.make_trim_audio("all-silence.wav", [(1, 0)])
        analysis = slopstream_recorder.analyze_recording(path)
        self.assertEqual((analysis.duration_seconds, analysis.left_trim_seconds, analysis.right_trim_seconds),
                         (1, 1, 1))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
    def test_trim_analysis_requires_ten_ms_below_threshold(self):
        path = self.make_trim_audio("threshold.wav", [(0.009, 0), (0.5, 10000), (0.02, 328)])
        analysis = slopstream_recorder.analyze_recording(path)
        self.assertIsNone(analysis.left_trim_seconds)
        self.assertIsNone(analysis.right_trim_seconds)
        path = self.make_trim_audio("quiet.wav", [(0.02, 327), (0.5, 10000), (0.02, 327)])
        analysis = slopstream_recorder.analyze_recording(path)
        self.assertAlmostEqual(analysis.left_trim_seconds, 0.02, places=3)
        self.assertAlmostEqual(analysis.right_trim_seconds, 0.02, places=3)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
    def test_trim_analysis_finds_next_silence_strictly_longer_than_ten_ms(self):
        path = self.make_trim_audio("second-silence.wav", [
            (0.25, 0), (0.5, 10000), (0.009, 0), (0.5, 10000), (0.01, 0),
            (0.5, 10000), (0.011, 0), (1.25, 10000), (0.2, 0),
        ], channels=2)
        analysis = slopstream_recorder.analyze_recording(path)
        self.assertAlmostEqual(analysis.left_trim_seconds, 0.25, places=3)
        self.assertAlmostEqual(analysis.right_trim_seconds, 0.2, places=3)
        self.assertAlmostEqual(analysis.left_trim_2_seconds, 1.78, places=3)
        self.assertAlmostEqual(analysis.right_trim_2_seconds, 1.461, places=3)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
    def test_trim_analysis_second_silence_is_limited_to_five_second_windows(self):
        for name, segments, expected in (
            ("no-edge-silence", [(0.5, 10000), (0.02, 0), (6, 10000), (0.03, 0), (0.5, 10000)],
             (0.52, 0.53)),
            ("outside-window", [(5.1, 10000), (0.02, 0), (5.1, 10000)], (None, None)),
            ("all-silence", [(6, 0)], (None, None)),
            ("silence-at-window-boundary", [(4.9, 10000), (0.5, 0), (6, 10000)], (5, None)),
        ):
            with self.subTest(name=name):
                path = self.make_trim_audio(name + ".wav", segments)
                analysis = slopstream_recorder.analyze_recording(path)
                for actual, target in zip(
                    (analysis.left_trim_2_seconds, analysis.right_trim_2_seconds), expected,
                ):
                    if target is None:
                        self.assertIsNone(actual)
                    else:
                        self.assertAlmostEqual(actual, target, places=3)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
    def test_trim_preview_plays_both_overlapping_windows(self):
        path = self.make_trim_audio("short-preview.wav", [(1, 5000), (1, 20000)])
        preview = self.tmp_dir / "preview.wav"
        slopstream_recorder.make_trim_preview(path, preview, 2)
        with wave.open(str(preview), "rb") as audio:
            self.assertAlmostEqual(audio.getnframes() / audio.getframerate(), 4, places=3)
            samples = struct.unpack(f"<{audio.getnframes()}h", audio.readframes(audio.getnframes()))
        self.assertEqual([samples[index * 8000] for index in range(4)], [5000, 20000, 5000, 20000])
        path = self.make_trim_audio("long-preview.wav", [(3, 5000), (2, 12000), (3, 20000)])
        slopstream_recorder.make_trim_preview(path, preview, 8)
        with wave.open(str(preview), "rb") as audio:
            self.assertAlmostEqual(audio.getnframes() / audio.getframerate(), 10, places=3)
            samples = struct.unpack(f"<{audio.getnframes()}h", audio.readframes(audio.getnframes()))
        self.assertEqual([samples[index * 8000] for index in range(10)],
                         [5000, 5000, 5000, 12000, 12000, 12000, 12000, 20000, 20000, 20000])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
    def test_trim_recording_replaces_mp3_only_after_success(self):
        source = self.make_trim_audio("input.wav", [(0.5, 0), (2, 10000), (0.5, 0)])
        path = self.tmp_dir / "recording.mp3"
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(source), str(path)],
                       check=True, capture_output=True, timeout=WAIT_SECONDS)
        before = slopstream_recorder.analyze_recording(path)
        slopstream_recorder.trim_recording(path, before.left_trim_seconds, before.duration_seconds)
        after = slopstream_recorder.analyze_recording(path)
        self.assertLess(after.duration_seconds, before.duration_seconds - 0.4)
        self.assertIsNone(after.left_trim_seconds)
        saved = path.read_bytes()
        with mock.patch.object(
            slopstream_recorder.subprocess, "run",
            return_value=subprocess.CompletedProcess([], 1, stderr=b"encoding failed"),
        ):
            with self.assertRaisesRegex(RuntimeError, "encoding failed"):
                slopstream_recorder.trim_recording(path, 0, after.duration_seconds / 2)
        self.assertEqual(path.read_bytes(), saved)
        with mock.patch.object(slopstream_recorder, "analyze_recording", side_effect=ValueError("invalid output")):
            with self.assertRaisesRegex(ValueError, "invalid output"):
                slopstream_recorder.trim_recording(path, 0, after.duration_seconds / 2)
        self.assertEqual(path.read_bytes(), saved)
        path.write_bytes(saved + b"changed")
        with self.assertRaisesRegex(RuntimeError, "changed since"):
            slopstream_recorder.trim_recording(path, 0, after.duration_seconds / 2, after.file_identity)
        self.assertEqual(path.read_bytes(), saved + b"changed")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
    def test_recording_waveforms_show_first_and_last_five_seconds(self):
        path = self.tmp_dir / "waveform.wav"
        with wave.open(str(path), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(4096)
            audio.writeframes(struct.pack("<h", 4096) * (4096 * 5))
            audio.writeframes(struct.pack("<h", 24576) * (4096 * 5))
        first, last = slopstream_recorder.recording_waveforms(path)
        self.assertEqual((len(first), len(last)), (128, 128))
        self.assertTrue(all(0.12 <= peak <= 0.13 for peak in first))
        self.assertTrue(all(0.74 <= peak <= 0.76 for peak in last))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
    def test_recording_waveforms_pad_short_audio(self):
        path = self.tmp_dir / "short.wav"
        with wave.open(str(path), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(4096)
            audio.writeframes(struct.pack("<h", 16384) * 4096)
        first, last = slopstream_recorder.recording_waveforms(path)
        self.assertEqual(first, last)
        self.assertGreater(first[0], 0.49)
        self.assertEqual(first[-1], 0)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
    def test_recording_waveforms_decode_mp3(self):
        source = self.tmp_dir / "source.wav"
        path = self.tmp_dir / "recording.mp3"
        with wave.open(str(source), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(44100)
            for amplitude in (4096, 24576):
                samples = [
                    round(amplitude * math.sin(2 * math.pi * 440 * index / 44100))
                    for index in range(44100 * 5)
                ]
                audio.writeframes(struct.pack(f"<{len(samples)}h", *samples))
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(source), str(path)],
            check=True, capture_output=True, timeout=WAIT_SECONDS,
        )
        first, last = slopstream_recorder.recording_waveforms(path)
        self.assertEqual((len(first), len(last)), (128, 128))
        self.assertTrue(all(0.08 < peak < 0.2 for peak in first[10:110]))
        self.assertTrue(all(0.6 < peak < 0.9 for peak in last[10:110]))

    def make_fake_ffmpeg(self):
        path = self.tmp_dir / "fake_ffmpeg.py"
        path.write_text(
            "#!/usr/bin/env python3\n"
            "import pathlib, sys\n"
            "output = pathlib.Path(sys.argv[-1])\n"
            "if '-filter_complex' in sys.argv:\n"
            "    assert sys.argv[sys.argv.index('-q:a') + 1] == '0'\n"
            "    output.write_bytes(b'mp3')\n"
            "else:\n"
            "    output.write_bytes(b'wav')\n"
            "    sys.stdin.readline()\n",
            encoding="utf-8",
        )
        path.chmod(0o755)
        return path

    def test_records_pauses_resumes_and_finalizes_unique_mp3(self):
        statuses = queue.Queue()
        directory = self.tmp_dir / "recordings"
        recorder = slopstream_recorder.AudioRecorder(
            statuses.put, directory, str(self.make_fake_ffmpeg()),
        )
        recorder.start()
        self.addCleanup(recorder.shutdown)
        recorder.record("input")
        recording = statuses.get(timeout=WAIT_SECONDS)
        self.assertEqual(recording.state, "recording")
        first_path = Path(recording.path)
        self.assertEqual(first_path.name, "recording_0.mp3")
        recorder.pause()
        paused = statuses.get(timeout=WAIT_SECONDS)
        self.assertEqual(paused.state, "paused")
        recorder.record("input")
        resumed = statuses.get(timeout=WAIT_SECONDS)
        self.assertEqual(resumed.state, "recording")
        self.assertEqual(resumed.path, str(first_path))
        recorder.stop()
        stopped = statuses.get(timeout=WAIT_SECONDS)
        self.assertTrue(stopped.successful)
        self.assertEqual(stopped.state, "stopped")
        self.assertEqual(first_path.read_bytes(), b"mp3")
        self.assertEqual(list(directory.glob("recording_*.mp3")), [first_path])
        self.assertFalse(list(directory.glob(".*.tmp")))

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_real_ffmpeg_finalizes_mp3(self):
        statuses = queue.Queue()
        directory = self.tmp_dir / "recordings"
        with mock.patch(
            "slopstream_recorder.recording_input_arguments",
            return_value=["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo"],
        ):
            recorder = slopstream_recorder.AudioRecorder(statuses.put, directory)
            recorder.start()
            self.addCleanup(recorder.shutdown)
            recorder.record("input")
            self.assertEqual(statuses.get(timeout=WAIT_SECONDS).state, "recording")
            time.sleep(0.2)
            recorder.stop()
            stopped = statuses.get(timeout=WAIT_SECONDS)
        self.assertTrue(stopped.successful, stopped.message)
        self.assertGreater(Path(stopped.path).stat().st_size, 0)

    def test_reserves_lowest_unique_name_across_processes(self):
        code = (
            "import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
            "from slopstream_recorder import AudioRecorder; "
            "recorder=AudioRecorder(lambda s: None, Path(sys.argv[2])); "
            "print(recorder._reserve_output())"
        )
        processes = [
            subprocess.Popen(
                [sys.executable, "-c", code, str(PROJECT_DIR / "src"), str(self.tmp_dir / "recordings")],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            for _ in range(4)
        ]
        names = []
        for process in processes:
            stdout, stderr = process.communicate(timeout=WAIT_SECONDS)
            self.assertEqual(process.returncode, 0, (stdout, stderr))
            names.append(Path(stdout.decode().strip()).name)
        self.assertEqual(set(names), {
            "recording_0.mp3", "recording_1.mp3", "recording_2.mp3", "recording_3.mp3",
        })


class StatePersistenceTest(TempDirTestCase):
    class RecordingStore(slopstream_state.StateStore):
        def __init__(self, path):
            super().__init__(path)
            self.condition = threading.Condition()
            self.saved = []

        def save(self, state):
            super().save(state)
            with self.condition:
                self.saved.append(state)
                self.condition.notify_all()

        def wait_for(self, predicate):
            with self.condition:
                if not self.condition.wait_for(lambda: any(predicate(s) for s in self.saved), WAIT_SECONDS):
                    raise AssertionError(f"state never matched: {self.saved}")

    def make_control(self, store):
        backend = make_backend_class(60)
        control = slopstream_control.ControlCenter(
            lambda callback: slopstream_player.MediaPlayer(
                callback, backend_factory=lambda path, events, w, h: backend(events, w, h)
            ),
            state_store=store, playlist_store=slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data"),
        )
        waiter = StatusWaiter()
        control.add_listener(waiter)
        control.start()
        self.addCleanup(control.shutdown)
        return control, waiter

    def test_selected_playlist_is_not_playing_without_selected_media(self):
        data_dir = self.tmp_dir / "app_data"
        data_dir.mkdir()
        playlist = slopstream_playlist.PlaylistStore(data_dir).create("Mix", str(self.media))
        control, waiter = self.make_control(self.RecordingStore(data_dir))
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist))

        view = control.status().to_dict()
        self.assertEqual(view["display_media_name"], "no media selected")
        self.assertFalse(view["playlist_playback_active"])
        self.assertEqual(view["playlist_status_text"], "playing playlist: no list selected")
        self.assertEqual(view["playlist_path"], str(playlist))

        control.open_media(self.media)
        waiter.wait_for(lambda s: s.state == "stopped" and s.media_path == str(self.media))
        view = control.status().to_dict()
        self.assertFalse(view["playlist_playback_active"])
        self.assertEqual(view["playlist_status_text"], "playing playlist: no list selected")

    def test_showing_playlist_change_preserves_playing_media_position(self):
        data_dir = self.tmp_dir / "app_data"
        data_dir.mkdir()
        playlist = slopstream_playlist.PlaylistStore(data_dir).create("Mix", str(self.media))
        store = self.RecordingStore(data_dir)
        control, waiter = self.make_control(store)
        control.open_media(self.media)
        waiter.wait_for(lambda s: s.media_path == str(self.media))
        control.play()
        control.forward_10_seconds()
        waiter.wait_for(lambda s: s.state == "playing" and s.position_seconds >= 10)
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist) and s.state == "playing")
        store.wait_for(lambda s: s.playlist_path == str(playlist) and s.media_position_seconds >= 10)

    def test_saves_and_restores_duplicate_playlist_entry_and_position(self):
        store = self.RecordingStore(self.tmp_dir / "app_data")
        store.path.parent.mkdir()
        second = self.tmp_dir / "second.mp3"
        last = self.tmp_dir / "last.mp3"
        second.write_bytes(b"second")
        last.write_bytes(b"last")
        playlist = slopstream_playlist.PlaylistStore(store.path.parent).create_from_files(
            "Mix", [str(self.media), str(second), str(self.media), str(last)]
        )
        with mock.patch("slopstream_control.probe_duration_seconds", return_value=60):
            control, waiter = self.make_control(store)
            control.open_media(self.media)
            store.wait_for(lambda s: s.media_path == str(self.media) and s.playlist_path is None)
            control.open_playlist(playlist)
            store.wait_for(lambda s: s.playlist_path == str(playlist))
            waiter.wait_for(lambda s: s.playlist_path == str(playlist))
            control.desktop_opened()
            control.web_client_connected()
            control.perform("loop_song")
            control.perform("loop_playlist")
            control.play_playlist_entry(str(playlist), control.status().playlist_revision, 2)
            waiter.wait_for(lambda s: s.state == "playing" and s.playlist_timeline_visible and s.media_id == 2)
            control.forward_10_seconds()
            waiter.wait_for(lambda s: s.media_id == 2 and s.position_seconds >= 10)
            control.pause()
            waiter.wait_for(lambda s: s.state == "paused" and s.media_id == 2)
            control.desktop_closed()
            store.wait_for(lambda s: s.playlist_entry_index == 2 and s.media_position_seconds >= 10
                           and s.loop_song and s.loop_playlist)
            saved = store.load()
            self.assertEqual(saved.playlist_entry_index, 2)
            self.assertAlmostEqual(saved.playlist_position_seconds, saved.media_position_seconds, delta=0.1)
            control.quit_all("test")
            self.assertTrue(control._exit_event.wait(WAIT_SECONDS))
            self.assertGreaterEqual(store.load().media_position_seconds, 10)

            restored, restored_waiter = self.make_control(store)
            restored.restore_state(store.load())
            restored_waiter.wait_for(lambda s: s.state == "stopped" and s.media_path == str(self.media)
                                     and s.position_seconds >= 10 and s.playlist_timeline_visible
                                     and s.playlist_position_base_seconds == 120)
            self.assertTrue(restored.status().loop_song)
            self.assertTrue(restored.status().loop_playlist)
            restored.perform("loop_song")
            restored.play()
            restored_waiter.wait_for(lambda s: s.state == "playing")
            for _ in range(5):
                restored.forward_10_seconds()
            restored_waiter.wait_for(lambda s: s.media_path == str(last) and s.state == "playing")
            store.wait_for(lambda s: s.media_path == str(last) and s.playlist_entry_index == 3)

    def test_restores_separate_showing_and_playing_playlists(self):
        store = self.RecordingStore(self.tmp_dir / "app_data")
        store.path.parent.mkdir()
        playlist_store = slopstream_playlist.PlaylistStore(store.path.parent)
        showing = playlist_store.create("Showing", str(self.media))
        playing = playlist_store.create("Playing", str(self.media))
        control, waiter = self.make_control(store)
        control.open_playlist(showing)
        control.play_playlist(str(playing))
        waiter.wait_for(lambda s: s.playlist_path == str(showing)
                        and s.playing_playlist_path == str(playing)
                        and s.state == "playing")
        control.save_state()
        store.wait_for(lambda s: s.playlist_path == str(showing)
                       and s.playing_playlist_path == str(playing))
        saved = store.load()
        self.assertEqual(saved.playlist_path, str(showing))
        self.assertEqual(saved.playing_playlist_path, str(playing))

        restored, restored_waiter = self.make_control(store)
        restored.restore_state(saved)
        restored_waiter.wait_for(lambda s: s.playlist_path == str(showing)
                                 and s.playing_playlist_path == str(playing)
                                 and s.playlist_timeline_visible
                                 and s.state == "stopped")

    def test_restores_shuffled_run_including_played_duplicate_entries(self):
        store = self.RecordingStore(self.tmp_dir / "app_data")
        store.path.parent.mkdir()
        second = self.tmp_dir / "second.mp3"
        last = self.tmp_dir / "last.mp3"
        second.write_bytes(b"second")
        last.write_bytes(b"last")
        playlist = slopstream_playlist.PlaylistStore(store.path.parent).create_from_files(
            "Mix", [str(self.media), str(second), str(self.media), str(last)]
        )
        with mock.patch("slopstream_control.probe_duration_seconds", return_value=60), \
                mock.patch("slopstream_control.random.SystemRandom.shuffle", lambda self, values: None):
            control, waiter = self.make_control(store)
            control.open_playlist(playlist)
            waiter.wait_for(lambda s: s.playlist_path == str(playlist))
            control.perform("random_play")
            control.play_playlist_entry(str(playlist), control.status().playlist_revision, 0)
            waiter.wait_for(lambda s: s.state == "playing" and s.playlist_duration_seconds == 240)
            control.seek_playlist(75, control.status().media_id, control.status().playback_request_id)
            waiter.wait_for(lambda s: s.media_path == str(last) and s.position_seconds >= 15
                            and s.playlist_position_base_seconds == 60 and s.state == "playing")
            control.pause()
            waiter.wait_for(lambda s: s.media_path == str(last) and s.state == "paused")
            control.save_state()
            store.wait_for(lambda s: s.random_position == 1 and s.media_path == str(last)
                           and s.media_position_seconds >= 15)
            saved = store.load()
            self.assertEqual([entry.index for entry in saved.random_order], [0, 3, 2, 1])
            with mock.patch("slopstream_control.random.SystemRandom.shuffle",
                            side_effect=AssertionError("saved order should not be reshuffled")):
                restored, restored_waiter = self.make_control(store)
                restored.restore_state(saved)
                restored_waiter.wait_for(lambda s: s.media_path == str(last) and s.position_seconds >= 15
                                         and s.playlist_position_base_seconds == 60 and s.state == "stopped")
                restored.play()
                restored_waiter.wait_for(lambda s: s.state == "playing" and s.media_path == str(last))
                restored.seek_playlist(125, restored.status().media_id, restored.status().playback_request_id)
                restored_waiter.wait_for(lambda s: s.media_path == str(self.media) and s.state == "playing"
                                         and s.playlist_position_base_seconds == 120)
                self.assertEqual(restored._playing_entry[1], 2)

    def test_resolves_changed_duplicate_index_from_saved_playlist_offset(self):
        store = self.RecordingStore(self.tmp_dir / "app_data")
        store.path.parent.mkdir()
        middle = self.tmp_dir / "middle.mp3"
        middle.write_bytes(b"middle")
        playlist = slopstream_playlist.PlaylistStore(store.path.parent).create_from_files(
            "Mix", [str(self.media), str(middle), str(self.media)]
        )
        state = slopstream_state.AppState(str(playlist), str(self.media), False, False, False, 10, 130, 9)
        with mock.patch("slopstream_control.probe_duration_seconds", return_value=60):
            control, waiter = self.make_control(store)
            control.restore_state(state)
            waiter.wait_for(lambda s: s.playlist_timeline_visible and s.position_seconds == 10
                            and s.playlist_position_base_seconds == 120)
            control.save_state()
            store.wait_for(lambda s: s.playlist_entry_index == 2 and s.playlist_position_seconds == 130)

    def test_restores_random_as_new_cycle_and_keeps_unrelated_media_detached(self):
        store = self.RecordingStore(self.tmp_dir / "app_data")
        store.path.parent.mkdir()
        second = self.tmp_dir / "second.mp3"
        second.write_bytes(b"second")
        playlist = slopstream_playlist.PlaylistStore(store.path.parent).create_from_files(
            "Mix", [str(self.media), str(second)]
        )
        state = slopstream_state.AppState(str(playlist), str(second), False, False, True, 10, 70, 1)
        with mock.patch("slopstream_control.probe_duration_seconds", return_value=60):
            control, waiter = self.make_control(store)
            control.restore_state(state)
            waiter.wait_for(lambda s: s.playlist_timeline_visible and s.position_seconds == 10
                            and s.playlist_position_base_seconds == 0 and s.random_play)
            detached, detached_waiter = self.make_control(store)
            detached.restore_state(dataclasses.replace(state, media_path=str(self.media),
                                                       playlist_entry_index=None, playlist_position_seconds=None))
            detached_waiter.wait_for(lambda s: s.media_path == str(self.media) and s.position_seconds == 10)
            self.assertFalse(detached.status().playlist_timeline_visible)

    def test_saves_when_web_interface_closes_and_reports_write_failure(self):
        store = self.RecordingStore(self.tmp_dir / "app_data")
        store.path.parent.mkdir()
        control, waiter = self.make_control(store)
        control.open_media(self.media)
        waiter.wait_for(lambda s: s.media_path == str(self.media))
        control.desktop_opened()
        control.web_client_connected()
        control.forward_10_seconds()
        waiter.wait_for(lambda s: s.position_seconds == 10)
        control.perform("random_play")
        waiter.wait_for(lambda s: s.random_play)
        control.web_client_disconnected()
        store.wait_for(lambda s: s.media_position_seconds == 10 and s.random_play)
        with mock.patch.object(store, "save", side_effect=OSError("disk full")):
            control.save_state()
            waiter.wait_for(lambda s: "Could not save player state: disk full" in s.app_status)
        with waiter._condition:
            previous_updates = len(waiter.history)
        control.save_state()
        with waiter._condition:
            self.assertTrue(waiter._condition.wait_for(
                lambda: any("Could not save player state" not in s.app_status and s.random_play
                            for s in waiter.history[previous_updates:]), WAIT_SECONDS))

    def test_missing_saved_files_are_reported_without_starting_playback(self):
        store = self.RecordingStore(self.tmp_dir / "app_data")
        store.path.parent.mkdir()
        state = slopstream_state.AppState(
            str(self.tmp_dir / "missing.playlist.json"), str(self.tmp_dir / "missing.mp3"),
            False, False, False, 10, 10, 0,
        )
        control, waiter = self.make_control(store)
        control.restore_state(state)
        waiter.wait_for(lambda s: "Playlist action failed" in s.app_status
                        and "not where it once was" in s.message)
        self.assertEqual(control.status().state, "no media")
        self.assertFalse(control.status().playlist_timeline_visible)

    def test_duplicate_entry_is_saved_when_playlist_duration_is_unknown(self):
        store = self.RecordingStore(self.tmp_dir / "app_data")
        store.path.parent.mkdir()
        second = self.tmp_dir / "second.mp3"
        second.write_bytes(b"second")
        playlist = slopstream_playlist.PlaylistStore(store.path.parent).create_from_files(
            "Mix", [str(self.media), str(second), str(self.media)]
        )
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def probe(path):
            started.set()
            if not release.wait(WAIT_SECONDS):
                raise TimeoutError("duration probe was not released")
            return None

        with mock.patch("slopstream_control.probe_duration_seconds", side_effect=probe):
            control, waiter = self.make_control(store)
            control.restore_state(slopstream_state.AppState(
                str(playlist), str(self.media), False, False, False, 10, 130, 2
            ))
            waiter.wait_for(lambda s: s.playlist_timeline_visible and s.position_seconds == 10)
            self.assertTrue(started.wait(WAIT_SECONDS))
            control.save_state()
            store.wait_for(lambda s: s.playlist_entry_index == 2 and s.playlist_position_seconds is None)
            saved = store.load()
            control.quit_all("test")
            self.assertTrue(control._exit_event.wait(WAIT_SECONDS))
            restored, restored_waiter = self.make_control(store)
            restored.restore_state(saved)
            restored_waiter.wait_for(lambda s: s.playlist_timeline_visible and s.media_path == str(self.media))
            self.assertEqual(restored._playing_entry[1], 2)
            release.set()
            for center in (control, restored):
                center._duration_cancel.set()
                center._duration_jobs.put(None)
                center._duration_thread.join(WAIT_SECONDS)
                self.assertFalse(center._duration_thread.is_alive())


class PlaylistStoreTest(TempDirTestCase):
    def test_remove_deletes_only_playlist_file(self):
        store = slopstream_playlist.PlaylistStore(self.tmp_dir)
        playlist = store.create("Mix", str(self.media))
        store.remove(playlist)
        self.assertFalse(playlist.exists())
        self.assertFalse(playlist.with_name(playlist.name + ".lock").exists())
        self.assertTrue(self.media.exists())
        self.assertEqual(store.list(), [])

    def test_read_racing_with_remove_does_not_recreate_lock(self):
        store = slopstream_playlist.PlaylistStore(self.tmp_dir)
        playlist = store.create("Mix", str(self.media))
        resolved, resume = threading.Event(), threading.Event()
        original_resolve = Path.resolve
        main_thread = threading.current_thread()

        def resolve(path, *args, **kwargs):
            result = original_resolve(path, *args, **kwargs)
            if path == playlist and threading.current_thread() is not main_thread:
                resolved.set()
                if not resume.wait(WAIT_SECONDS):
                    raise TimeoutError("reader was not resumed")
            return result

        with mock.patch.object(Path, "resolve", resolve), ThreadPoolExecutor(max_workers=1) as executor:
            reader = executor.submit(store.read, playlist)
            try:
                self.assertTrue(resolved.wait(WAIT_SECONDS))
                store.remove(playlist)
            finally:
                resume.set()
            with self.assertRaises(FileNotFoundError):
                reader.result(timeout=WAIT_SECONDS)
        self.assertFalse(playlist.with_name(playlist.name + ".lock").exists())

    def test_failed_remove_preserves_playlist_and_lock(self):
        store = slopstream_playlist.PlaylistStore(self.tmp_dir)
        playlist = store.create("Mix", str(self.media))
        with mock.patch.object(Path, "unlink", side_effect=PermissionError("access denied")):
            with self.assertRaises(PermissionError):
                store.remove(playlist)
        self.assertTrue(playlist.exists())
        self.assertTrue(playlist.with_name(playlist.name + ".lock").exists())
        self.assertEqual(store.read(playlist)["files"], [str(self.media)])

    def test_failed_rename_removes_destination_lock(self):
        store = slopstream_playlist.PlaylistStore(self.tmp_dir)
        playlist = store.create("Mix", str(self.media))
        destination = playlist.with_name("u.Renamed.0.playlist.json")
        with mock.patch.object(store, "_write_unlocked", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                store.rename(playlist, "Renamed")
        self.assertFalse(destination.exists())
        self.assertFalse(destination.with_name(destination.name + ".lock").exists())
        self.assertEqual(store.read(playlist)["name"], "Mix")

    def test_rename_preserves_data_and_resolves_collisions(self):
        store = slopstream_playlist.PlaylistStore(self.tmp_dir)
        path = store.create("First", str(self.media))
        store.create("Changed name", "other")
        with slopstream_config.locked_file(path):
            value = store._read_unlocked(path)
            value["extra"] = 7
            store._write_unlocked(path, value)
        path.chmod(0o640)
        renamed, value = store.rename(path, "Changed name")
        self.assertEqual(renamed.name, "u.Changed_name.1.playlist.json")
        self.assertFalse(path.exists())
        self.assertFalse(path.with_name(path.name + ".lock").exists())
        self.assertEqual(value, {"name": "Changed name", "files": [str(self.media)], "extra": 7})
        self.assertEqual(store.read(renamed), value)
        if os.name == "posix":  # Windows has no POSIX permission bits to preserve
            self.assertEqual(renamed.stat().st_mode & 0o777, 0o640)
        same_path, _ = store.rename(renamed, "Changed-name")
        self.assertEqual(same_path, renamed)
        internal = self.tmp_dir / "i.original.0.playlist.json"
        internal.write_text('{"name":"Internal","files":[]}', encoding="utf-8")
        self.assertEqual(store.rename(internal, "New")[0].name, "i.New.0.playlist.json")
        with self.assertRaises(ValueError):
            store.rename(same_path, "   ")
        self.assertTrue(same_path.exists())

    def test_create_collision_and_append_preserves_metadata(self):
        store = slopstream_playlist.PlaylistStore(self.tmp_dir)
        first = store.create("My First Playlist", str(self.media))
        second = store.create("My First Playlist", "another")
        self.assertEqual(first.name, "u.My_First_Playlist.0.playlist.json")
        self.assertEqual(second.name, "u.My_First_Playlist.1.playlist.json")
        value = json.loads(first.read_text(encoding="utf-8"))
        value["extra"] = {"saved": True}
        first.write_text(json.dumps(value), encoding="utf-8")
        first.chmod(0o640)
        store.append(first, "later")
        self.assertEqual(store.read(first), {
            "name": "My First Playlist", "files": [str(self.media), "later"], "extra": {"saved": True},
        })
        if os.name == "posix":  # Windows has no POSIX permission bits to preserve
            self.assertEqual(first.stat().st_mode & 0o777, 0o640)

    def test_concurrent_process_creation_and_updates(self):
        code = (
            "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
            "from slopstream_playlist import PlaylistStore; "
            "s=PlaylistStore(Path(sys.argv[2])); "
            "s.create('shared', sys.argv[4]) if sys.argv[3]=='create' "
            "else s.append(Path(sys.argv[3]), sys.argv[4])"
        )

        def run_workers(target):
            processes = [subprocess.Popen(
                [sys.executable, "-c", code, str(PROJECT_DIR / "src"), str(self.tmp_dir), target, str(i)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ) for i in range(6)]
            for process in processes:
                stdout, stderr = process.communicate(timeout=WAIT_SECONDS)
                self.assertEqual(process.returncode, 0, (stdout, stderr))

        run_workers("create")
        store = slopstream_playlist.PlaylistStore(self.tmp_dir)
        playlists = store.list()
        self.assertEqual(len(playlists), 6)
        path = Path(playlists[0]["path"])
        initial = store.read(path)["files"]
        run_workers(str(path))
        files = store.read(path)["files"]
        self.assertEqual(files[:1], initial)
        self.assertEqual(sorted(files[1:]), [str(i) for i in range(6)])

    def test_concurrent_renames_do_not_overwrite(self):
        store = slopstream_playlist.PlaylistStore(self.tmp_dir)
        paths = [store.create(name, name) for name in ("First", "Second")]
        code = (
            "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
            "from slopstream_playlist import PlaylistStore; "
            "PlaylistStore(Path(sys.argv[2])).rename(Path(sys.argv[3]), 'same')"
        )
        processes = [subprocess.Popen(
            [sys.executable, "-c", code, str(PROJECT_DIR / "src"), str(self.tmp_dir), str(path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) for path in paths]
        for process in processes:
            stdout, stderr = process.communicate(timeout=WAIT_SECONDS)
            self.assertEqual(process.returncode, 0, (stdout, stderr))
        entries = store.list()
        self.assertEqual({Path(entry["path"]).name for entry in entries},
                         {"u.same.0.playlist.json", "u.same.1.playlist.json"})
        self.assertEqual({store.read(Path(entry["path"]))["files"][0] for entry in entries}, {"First", "Second"})


class ControlChainTest(TempDirTestCase):
    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
    def test_xplayer_trim_2_removes_audio_and_recalculates_both_edges_in_place(self):
        source = self.tmp_dir / "trim-2-source.wav"
        with wave.open(str(source), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(8000)
            for seconds, amplitude in (
                (0.25, 0), (0.5, 5000), (0.2, 0), (2, 10000),
                (0.3, 0), (0.75, 20000), (0.2, 0),
            ):
                audio.writeframes(struct.pack("<h", amplitude) * round(seconds * 8000))
        recording = self.tmp_dir / "trim-2-recording.mp3"
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(source), str(recording)],
                       check=True, capture_output=True, timeout=WAIT_SECONDS)
        analysis = slopstream_recorder.analyze_recording(recording)
        control, waiter = self.start_control()
        control._commands.put(("xplayer_audio_result", "analyze", 0, str(recording), analysis, "", False, "", 0))
        waiter.wait_for(lambda s: s.xplayer_recorded_path == str(recording))
        status = control.status()
        self.assertEqual(status.xplayer_waveform_seconds, 5)
        self.assertAlmostEqual(status.xplayer_left_trim_2_seconds, 0.95, delta=0.1)
        self.assertAlmostEqual(status.xplayer_right_trim_2_seconds, 1.25, delta=0.1)
        original_identity = slopstream_recorder.recording_identity(recording)
        control.perform("xplayer_left_trim_2")
        waiter.wait_for(lambda s: (
            0 < s.xplayer_record_duration_seconds < analysis.duration_seconds - 0.8
            and not s.xplayer_trim_busy
        ))
        status = control.status()
        self.assertEqual(status.xplayer_recorded_path, str(recording))
        self.assertAlmostEqual(status.xplayer_record_duration_seconds, 3.25, delta=0.15)
        self.assertAlmostEqual(status.xplayer_left_trim_2_seconds, 2.3, delta=0.1)
        self.assertNotEqual(slopstream_recorder.recording_identity(recording), original_identity)
        control.perform("xplayer_right_trim_2")
        waiter.wait_for(lambda s: (
            0 < s.xplayer_record_duration_seconds < 2.2 and not s.xplayer_trim_busy
        ))
        status = control.status()
        self.assertEqual(status.xplayer_recorded_path, str(recording))
        self.assertAlmostEqual(status.xplayer_record_duration_seconds, 2, delta=0.15)
        self.assertEqual(status.xplayer_waveforms, slopstream_recorder.recording_waveforms(recording))
        control.clear_xplayer_recording()
        control.report("trim 2 cleared")
        waiter.wait_for(lambda s: "trim 2 cleared" in s.app_status and not s.xplayer_recorded_path)
        status = control.status()
        self.assertIsNone(status.xplayer_left_trim_2_seconds)
        self.assertIsNone(status.xplayer_right_trim_2_seconds)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
    def test_xplayer_trim_play_and_trim_rebuild_shared_state(self):
        source = self.tmp_dir / "trim-source.wav"
        with wave.open(str(source), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(8000)
            audio.writeframes(struct.pack("<h", 0) * 4000)
            audio.writeframes(struct.pack("<h", 10000) * 16000)
            audio.writeframes(struct.pack("<h", 0) * 4000)
        recording = self.tmp_dir / "trim-recording.mp3"
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(source), str(recording)],
                       check=True, capture_output=True, timeout=WAIT_SECONDS)
        analysis = slopstream_recorder.analyze_recording(recording)
        state_store = slopstream_state.StateStore(self.tmp_dir / "app_data")
        control, waiter = self.start_control(state_store=state_store)
        control._commands.put(("xplayer_audio_result", "analyze", 0, str(recording), analysis, "", False, "", 0))
        waiter.wait_for(lambda s: s.xplayer_recorded_path == str(recording))
        control.perform("xplayer_trim_play")
        waiter.wait_for(lambda s: s.state == "playing" and "preview-" in s.media_path)
        with wave.open(control.status().media_path, "rb") as preview:
            self.assertAlmostEqual(preview.getnframes() / preview.getframerate(), 6, delta=0.1)
        control.report("preview opened")
        waiter.wait_for(lambda s: "preview opened" in s.app_status)
        control.perform("loop_song")
        waiter.wait_for(lambda s: s.loop_song)
        control.save_state()
        control.report("preview setting saved")
        waiter.wait_for(lambda s: "preview setting saved" in s.app_status)
        self.assertEqual(state_store.load().media_path, str(recording))
        self.assertTrue(state_store.load().loop_song)
        control.perform("xplayer_left_trim_1")
        waiter.wait_for(lambda s: (
            s.xplayer_recorded_path == str(recording)
            and 0 < s.xplayer_record_duration_seconds < analysis.duration_seconds - 0.3
            and not s.xplayer_trim_busy
        ))
        self.assertTrue(recording.is_file())
        self.assertIsNone(control.status().xplayer_left_trim_seconds)
        self.assertIsNotNone(control.status().xplayer_right_trim_seconds)
        after_left_seconds = control.status().xplayer_record_duration_seconds
        control.perform("xplayer_right_trim_1")
        waiter.wait_for(lambda s: (
            0 < s.xplayer_record_duration_seconds < after_left_seconds - 0.3
            and not s.xplayer_trim_busy
        ))
        self.assertIsNone(control.status().xplayer_right_trim_seconds)

    def test_xplayer_trim_preview_does_not_override_later_player_action(self):
        control, waiter = self.start_control()
        analysis = slopstream_recorder.RecordingAnalysis(
            ((0.1,) * 128, (0.2,) * 128), 10, None, None,
            slopstream_recorder.recording_identity(self.media),
        )
        control._commands.put(("xplayer_audio_result", "analyze", 0, str(self.media), analysis, "", False, "", 0))
        waiter.wait_for(lambda s: s.xplayer_recorded_path == str(self.media))
        started = threading.Event()
        release = threading.Event()

        def delayed_preview(_source, output, _duration):
            started.set()
            if not release.wait(WAIT_SECONDS):
                raise TimeoutError("preview test timed out")
            output.write_bytes(b"preview")

        with mock.patch.object(slopstream_control, "make_trim_preview", side_effect=delayed_preview):
            try:
                control.perform("xplayer_trim_play")
                self.assertTrue(started.wait(WAIT_SECONDS))
                previous_id = control.status().media_id
                control.open_media(self.media)
                waiter.wait_for(lambda s: s.media_id > previous_id and s.media_path == str(self.media))
                release.set()
                control.report("preview superseded")
                waiter.wait_for(lambda s: "preview superseded" in s.app_status and not s.xplayer_trim_busy)
                self.assertEqual(control.status().media_path, str(self.media))
                self.assertFalse(control._trim_preview_paths)
            finally:
                release.set()

    def test_xplayer_record_does_not_take_over_an_existing_recording(self):
        class FakeRecorder:
            def __init__(inner, listener):
                inner.listener = listener
                inner.operations = []

            def start(inner):
                pass

            def shutdown(inner):
                pass

            def select_source(inner, source):
                inner.operations.append(("source", source))

            def record(inner, source):
                inner.operations.append(("record", source))
                inner.listener(slopstream_recorder.RecorderStatus(
                    state="recording", path=str(self.media),
                ))

            def stop(inner):
                inner.operations.append(("stop",))

        control, waiter = self.start_control(recorder_factory=FakeRecorder)
        with mock.patch.object(control._xplayer, "record_track"):
            control.perform("record")
            control.perform("xplayer_record")
            control._start_xplayer_recording()
            control._stop_xplayer_recording()
            control.report("checked recorder ownership")
            waiter.wait_for(lambda s: "checked recorder ownership" in s.app_status)
        self.assertEqual(control._recorder.operations, [("record", "input")])
        self.assertEqual(control.status().xplayer_recorded_path, "")

    def test_xplayer_recorded_result_is_scoped_and_cleared(self):
        class FakeRecorder:
            def __init__(inner, listener):
                inner.listener = listener

            def start(inner):
                pass

            def shutdown(inner):
                pass

            def select_source(inner, source):
                pass

            def record(inner, source):
                inner.listener(slopstream_recorder.RecorderStatus(
                    state="recording", path=str(self.media),
                ))

            def stop(inner):
                inner.listener(slopstream_recorder.RecorderStatus(
                    state="stopped", path=str(self.media), successful=True,
                ))

        control, waiter = self.start_control(recorder_factory=FakeRecorder)
        waveforms = ((0.1,) * 128, (0.8,) * 128)
        analysis = slopstream_recorder.RecordingAnalysis(waveforms, 10.0, None, None, (1, 2, 3, 4))
        with (
            mock.patch.object(control._xplayer, "record_track"),
            mock.patch.object(slopstream_control, "analyze_recording", return_value=analysis),
        ):
            control.perform("record")
            waiter.wait_for(lambda s: s.record_state == "recording")
            control.perform("stop_recording")
            waiter.wait_for(lambda s: s.record_successful)
            self.assertEqual(control.status().xplayer_recorded_path, "")

            control.perform("xplayer_record")
            control._start_xplayer_recording()
            control._stop_xplayer_recording()
            waiter.wait_for(lambda s: s.xplayer_recorded_path == str(self.media.resolve()))
            self.assertEqual(control.status().xplayer_waveforms, waveforms)
            control.perform("xplayer_record")
            control.report("new xplayer attempt")
            waiter.wait_for(lambda s: "new xplayer attempt" in s.app_status)
            self.assertEqual(control.status().xplayer_recorded_path, "")
            self.assertEqual(control.status().xplayer_waveforms, ())

            control._start_xplayer_recording()
            control._stop_xplayer_recording()
            control.report("second xplayer recording")
            waiter.wait_for(lambda s: (
                "second xplayer recording" in s.app_status
                and s.xplayer_recorded_path == str(self.media.resolve())
            ))
            control.clear_xplayer_recording()
            control.report("cleared xplayer")
            waiter.wait_for(lambda s: "cleared xplayer" in s.app_status)
            self.assertEqual(control.status().xplayer_recorded_path, "")
            self.assertEqual(control.status().xplayer_waveforms, ())

            control.perform("xplayer_record")
            control._start_xplayer_recording()
            control._stop_xplayer_recording()
            control.clear_xplayer_recording()
            control.report("cleared during completion")
            waiter.wait_for(lambda s: "cleared during completion" in s.app_status)
            self.assertEqual(control.status().xplayer_recorded_path, "")

            control.perform("xplayer_record")
            control.clear_xplayer_recording()
            control._start_xplayer_recording()
            control._stop_xplayer_recording()
            control.report("cleared before recording")
            waiter.wait_for(lambda s: "cleared before recording" in s.app_status and s.record_state == "recording")
            waiter.wait_for(lambda s: "cleared before recording" in s.app_status and s.record_successful)
            self.assertEqual(control.status().xplayer_recorded_path, "")

    def test_xplayer_has_no_default_selection_and_uses_worker_thread(self):
        control, waiter = self.start_control()
        self.assertEqual(slopstream_xplayer.feedback_update_seconds, 1.0)
        self.assertIsNone(control.status().xplayer_selected)
        self.assertEqual(control.status().xplayer1_availability, "availability unknown")
        self.assertEqual(control.status().xplayer2_availability, "availability unknown")
        control.perform("select_xplayer2")
        waiter.wait_for(lambda s: s.xplayer_selected == "xplayer2")
        self.assertTrue(control._xplayer._thread.is_alive())
        self.assertEqual(control._xplayer._thread.name, "XPlayerController")
        control.perform("select_xplayer1")
        waiter.wait_for(lambda s: s.xplayer_selected == "xplayer1")
        self.assertEqual(slopstream_xplayer.xplayer1_name, "fcbgvsl")
        self.assertEqual(slopstream_xplayer.xplayer2_name, "iyp")

    def test_xplayer_detection_runs_sequentially_and_tracks_matching_windows(self):
        from PIL import Image, ImageDraw

        statuses = queue.Queue()
        windows = [
            {"handle": 11, "process_id": 101,
             "title": codecs.decode(slopstream_xplayer.xplayer1_name, "rot_13").capitalize() + " — idle"},
            {"handle": 22, "process_id": 202,
             "title": "unrelated"},
        ]
        calls = []

        def provide_windows():
            calls.append(len(calls) + 1)
            return windows

        image = Image.new("RGB", (800, 700), "black")
        draw = ImageDraw.Draw(image)
        draw.ellipse((748, 32, 780, 64), fill=(30, 120, 245))
        draw.ellipse((150, 35, 174, 59), fill=(240, 240, 240))
        draw.ellipse((385, 570, 415, 600), fill=(240, 240, 240))
        captured = []

        def provide_image(window):
            captured.append(window["handle"])
            return image if window["handle"] == 11 else None

        clicks = []

        def click(window, x, y):
            clicks.append((window["handle"], x, y))
            draw.rectangle(
                (397, 578, 403, 592),
                fill="black" if len(clicks) % 2 else (240, 240, 240),
            )

        controller = slopstream_xplayer.XPlayerController(
            statuses.put, provide_windows, provide_image,
            click,
        )
        controller.start()
        self.addCleanup(controller.shutdown)
        controller.detect()
        self.assertEqual(
            statuses.get(timeout=WAIT_SECONDS).availability,
            ("availability unknown", "availability unknown"),
        )
        self.assertEqual(
            statuses.get(timeout=WAIT_SECONDS).availability,
            ("available", "availability unknown"),
        )
        self.assertEqual(
            statuses.get(timeout=WAIT_SECONDS).availability,
            ("available", "unavailable"),
        )
        self.assertEqual(calls, [1, 2])
        tracked = controller._tracked_windows["xplayer1"]
        self.assertEqual((tracked["handle"], tracked["process_id"]), (11, 101))
        self.assertTrue(tracked["preview_data_url"].startswith("data:image/png;base64,"))
        import base64
        import io

        from PIL import Image

        preview = Image.open(io.BytesIO(base64.b64decode(
            tracked["preview_data_url"].partition(",")[2],
        ))).convert("RGB")
        self.assertLessEqual(preview.width, 256)
        self.assertLessEqual(preview.height, 256)
        pixel_source = (
            preview.get_flattened_data() if hasattr(preview, "get_flattened_data")
            else preview.getdata()
        )
        self.assertTrue(list(pixel_source))
        self.assertEqual(captured, [11])
        controller.detect()
        time.sleep(0.05)
        self.assertEqual(calls, [1, 2])

        controller.select("xplayer1")
        selected = statuses.get(timeout=WAIT_SECONDS)
        self.assertEqual(selected.selected, "xplayer1")
        self.assertEqual(selected.preview_data_url, tracked["preview_data_url"])
        self.assertEqual(selected.playback_state, "playing")
        controller.control("pause")
        paused = statuses.get(timeout=WAIT_SECONDS)
        self.assertEqual(paused.playback_state, "paused")
        self.assertEqual(len(clicks), 1)
        controller.control("play")
        resumed = statuses.get(timeout=WAIT_SECONDS)
        self.assertEqual(resumed.playback_state, "playing")
        self.assertEqual(len(clicks), 2)
        controller.scan()
        reset = statuses.get(timeout=WAIT_SECONDS)
        self.assertIsNone(reset.selected)
        self.assertEqual(reset.availability, (
            "availability unknown", "availability unknown",
        ))
        self.assertEqual(reset.preview_data_url, "")
        scanning = statuses.get(timeout=WAIT_SECONDS)
        self.assertTrue(scanning.detection_started)
        self.assertEqual(statuses.get(timeout=WAIT_SECONDS).availability[0], "available")
        self.assertEqual(statuses.get(timeout=WAIT_SECONDS).availability[1], "unavailable")
        self.assertEqual(calls, [1, 2, 3, 4, 5, 6])

    def test_xplayer_feedback_tracks_closed_window_and_playback_state(self):
        statuses = queue.Queue()
        windows = [
            {"handle": 22, "process_id": 202,
             "title": codecs.decode(slopstream_xplayer.xplayer2_name, "rot_13").capitalize() + " window"},
        ]
        controller = slopstream_xplayer.XPlayerController(
            statuses.put, lambda: windows,
        )
        with mock.patch.object(slopstream_xplayer, "feedback_update_seconds", 0.02):
            controller.start()
            self.addCleanup(controller.shutdown)
            controller.detect()
            statuses.get(timeout=WAIT_SECONDS)
            statuses.get(timeout=WAIT_SECONDS)
            detected = statuses.get(timeout=WAIT_SECONDS)
            self.assertEqual(detected.availability[1], "available")
            controller.select("xplayer2")
            selected = statuses.get(timeout=WAIT_SECONDS)
            self.assertEqual(selected.selected, "xplayer2")
            windows.clear()
            closed = statuses.get(timeout=WAIT_SECONDS)
            self.assertIsNone(closed.selected)
            self.assertEqual(closed.availability[1], "unavailable")
            self.assertEqual(closed.playback_state, "unknown")

    def test_xplayer_feedback_refreshes_playback_state_from_contents(self):
        statuses = queue.Queue()
        state = {"playback": "playing"}

        with mock.patch.object(
            slopstream_xplayer, "xplayer1_detector_v1",
            side_effect=lambda *args: {
                "preview_data_url": state["playback"],
                "playback_state": state["playback"],
                "play_pause_box": (1, 1, 3, 3),
            },
        ):
            controller = slopstream_xplayer.XPlayerController(
                statuses.put, lambda: [{"handle": 11}],
            )
            with mock.patch.object(slopstream_xplayer, "feedback_update_seconds", 0.02):
                controller.start()
                self.addCleanup(controller.shutdown)
                controller.select("xplayer1")
                statuses.get(timeout=WAIT_SECONDS)
                state["playback"] = "paused"
                updated = statuses.get(timeout=WAIT_SECONDS)
                self.assertEqual(updated.selected, "xplayer1")
                self.assertEqual(updated.playback_state, "paused")

    def test_xplayer_feedback_keeps_selection_when_window_changes_state(self):
        controller = slopstream_xplayer.XPlayerController(
            lambda _status: None,
            lambda: [{"handle": 22}],
        )
        controller._tracked_windows["xplayer1"] = {
            "handle": 22, "search_box": (100, 20, 500, 60),
            "preview_data_url": "preview", "playback_state": "paused",
        }
        controller._status = dataclasses.replace(
            controller._status, selected="xplayer1",
            preview_data_url="preview", playback_state="paused", search_available=True,
        )
        with mock.patch.object(
            slopstream_xplayer, "xplayer1_detector", return_value=None,
        ):
            controller._update_selected_feedback()
        self.assertEqual(controller._status.selected, "xplayer1")
        self.assertTrue(controller._status.search_available)
        self.assertEqual(controller._status.availability[0], "available")

    def test_xplayer_search_replaces_existing_text_without_submitting(self):
        statuses = queue.Queue()
        clicks = []
        typed = []
        completed = threading.Event()
        window = {"handle": 11}
        match = {
            **window, "search_box": (100, 20, 500, 60),
            "preview_data_url": "", "playback_state": "paused",
            "xplayer1_state": "base", "play_pause_box": (385, 570, 415, 600),
        }
        controller = slopstream_xplayer.XPlayerController(
            statuses.put,
            lambda: [window],
            click_provider=lambda window, x, y: clicks.append((window["handle"], x, y)),
            type_provider=lambda window, text: (
                typed.append((window["handle"], text)), completed.set(),
            ),
            dismiss_provider=lambda _window: None,
        )
        with mock.patch.object(
            slopstream_xplayer, "xplayer1_detector", return_value=match,
        ), mock.patch.object(
            slopstream_xplayer.XPlayerController,
            "_wait_for_search_overlay", return_value=None,
        ):
            controller._tracked_windows["xplayer1"] = match
            controller.start()
            self.addCleanup(controller.shutdown)
            controller.select("xplayer1")
            selected = statuses.get(timeout=WAIT_SECONDS)
            self.assertTrue(selected.search_available)
            controller.search("Controller Query 901")
            self.assertTrue(completed.wait(WAIT_SECONDS))
            final = statuses.get(timeout=WAIT_SECONDS)
            self.assertTrue(final.input_active)
            final = statuses.get(timeout=WAIT_SECONDS)
            self.assertTrue(final.input_active)
            final = statuses.get(timeout=WAIT_SECONDS)
            self.assertFalse(final.input_active)
        self.assertEqual(clicks, [])
        self.assertEqual(typed, [(11, "Controller Query 901")])

    def test_linux_type_briefly_focuses_target_then_restores_focus(self):
        import utils_linux

        class Function:
            def __init__(self, implementation):
                self.implementation = implementation
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self.implementation(*args)

        keys = []
        focused = []
        warped = []
        fake_x11 = types.SimpleNamespace(
            XOpenDisplay=Function(lambda display_name: 1),
            XCloseDisplay=Function(lambda display: None),
            XKeysymToKeycode=Function(lambda display, keysym: keysym.value & 0xff),
            XGetInputFocus=Function(lambda display, focus, revert: (
                setattr(focus._obj, "value", 44) or 1
            )),
            XDefaultRootWindow=Function(lambda display: 9),
            XQueryPointer=Function(lambda display, window, root, child, root_x, root_y, child_x, child_y, mask: (
                setattr(root_x._obj, "value", 123),
                setattr(root_y._obj, "value", 456),
                1,
            )[-1]),
            XWarpPointer=Function(
                lambda display, source, destination, source_x, source_y, source_width,
                source_height, destination_x, destination_y:
                warped.append((destination_x, destination_y)) or 1
            ),
            XSetInputFocus=Function(
                lambda display, window, revert, time:
                focused.append(window.value) or 1
            ),
            XFlush=Function(lambda display: None),
        )
        fake_xtst = types.SimpleNamespace(
            XTestFakeKeyEvent=Function(
                lambda display, keycode, down, delay:
                keys.append((keycode, down)) or 1
            ),
        )
        with mock.patch(
            "ctypes.CDLL",
            side_effect=lambda name: fake_xtst if name == "libXtst.so.6" else fake_x11,
        ):
            utils_linux._type_desktop_window_child({"handle": 22}, "A")
        self.assertTrue(keys)
        self.assertEqual(focused, [22, 44])
        self.assertEqual(warped, [(123, 456)])

    def test_linux_dismisses_overlay_with_backdrop_click(self):
        import utils_linux

        clicks = []
        with mock.patch.object(
            utils_linux, "click_desktop_window",
            side_effect=lambda window, x, y: clicks.append((window["handle"], x, y)),
        ):
            utils_linux.dismiss_desktop_window({
                "handle": 22, "width": 1140, "height": 1002,
            })
        self.assertEqual(clicks, [(22, 1100, 501)])

    def test_xplayer1_detector_uses_contents_after_title_miss(self):
        from PIL import Image, ImageDraw

        invalid = Image.new("RGB", (800, 700), "black")
        draw = ImageDraw.Draw(invalid)
        draw.ellipse((748, 32, 780, 64), fill=(30, 120, 245))
        valid = invalid.copy()
        draw = ImageDraw.Draw(valid)
        draw.ellipse((150, 35, 174, 59), fill=(240, 240, 240))
        draw.ellipse((385, 570, 415, 600), fill=(240, 240, 240))
        windows = [
            {"handle": 1, "title": "unrelated"},
            {"handle": 2, "title": "also unrelated"},
        ]
        captures = []

        def image_for(window):
            captures.append(window["handle"])
            return invalid if window["handle"] == 1 else valid

        layout = {
            "header": (0, 0, 800, 80),
            "footer": (0, 620, 800, 700),
            "library": (0, 80, 80, 620),
            "main": (80, 80, 530, 620),
            "now_playing": (530, 80, 800, 620),
            "search": (270, 30, 580, 70),
        }
        with mock.patch.object(
            slopstream_xplayer, "_xplayer1_layout_v1", return_value=layout,
        ):
            match = slopstream_xplayer.xplayer1_detector_v1(
                windows, slopstream_xplayer.xplayer1_name, image_for,
            )
        self.assertEqual(match["handle"], windows[1]["handle"])
        self.assertEqual(captures, [1, 2])
        self.assertEqual(match["header_box"], (0, 0, 800, 80))
        import base64
        import io

        from PIL import Image

        preview = Image.open(io.BytesIO(base64.b64decode(
            match["preview_data_url"].partition(",")[2],
        ))).convert("RGB")
        colors = set(preview.getdata())
        for color in (
            (0, 255, 0), (255, 0, 0), (0, 128, 255),
            (255, 165, 0), (255, 255, 0), (255, 0, 255),
        ):
            self.assertIn(color, colors)

    def test_xplayer1_search_overlay_detection_and_feedback(self):
        from PIL import Image, ImageDraw, ImageEnhance

        window = {"handle": 11, "title": "unrelated"}
        background = Image.new("RGB", (800, 700), (24, 24, 24))
        draw = ImageDraw.Draw(background)
        draw.ellipse((748, 16, 780, 48), fill=(30, 120, 245))
        draw.ellipse((150, 18, 174, 42), fill=(240, 240, 240))
        draw.ellipse((385, 650, 415, 680), fill=(240, 240, 240))
        draw.polygon(((395, 657), (395, 673), (407, 665)), fill="black")

        for dimming, scale in ((0.2, 1), (0.3, 1.5), (0.45, 0.8)):
            with self.subTest(dimming=dimming, scale=scale):
                image = ImageEnhance.Brightness(background).enhance(dimming)
                draw = ImageDraw.Draw(image)
                draw.rectangle((160, 70, 640, 630), fill=(24, 24, 24))
                draw.rounded_rectangle((170, 82, 630, 115), radius=16, fill="white")
                draw.ellipse((183, 92, 195, 104), outline="black", width=2)
                draw.line((194, 103, 199, 108), fill="black", width=2)
                image = image.resize((round(800 * scale), round(700 * scale)))
                image_provider = lambda _window: image
                self.assertIsNone(slopstream_xplayer.xplayer1_detector_v1(
                    [window], slopstream_xplayer.xplayer1_name, image_provider,
                ))
                statuses = []
                controller = slopstream_xplayer.XPlayerController(
                    statuses.append, lambda: [window], image_provider,
                )
                controller._detect()
                self.assertEqual(controller._status.availability[0], "available")
                tracked = controller._tracked_windows["xplayer1"]
                left, top, right, bottom = tracked["search_box"]
                for actual, expected in zip(
                    (left, top, right, bottom), (170, 82, 631, 116),
                ):
                    self.assertAlmostEqual(actual / scale, expected, delta=2)
                self.assertEqual(tracked["playback_state"], "paused")
                import base64

                preview = Image.open(io.BytesIO(base64.b64decode(
                    tracked["preview_data_url"].partition(",")[2],
                )))
                self.assertLess(max(preview.getpixel((0, 0))), 20)
                controller._status = dataclasses.replace(
                    controller._status, selected="xplayer1", preview_data_url="old",
                )
                controller._update_selected_feedback()
                self.assertEqual(controller._status.selected, "xplayer1")
                self.assertTrue(controller._status.search_available)
                self.assertEqual(controller._status.playback_state, "paused")
                self.assertNotEqual(controller._status.preview_data_url, "old")

                for missing_box in (
                    (170, 82, 630, 115),
                    (748, 16, 780, 48),
                    (150, 18, 174, 42),
                    (385, 650, 415, 680),
                ):
                    with self.subTest(missing_box=missing_box):
                        invalid = image.copy()
                        ImageDraw.Draw(invalid).rectangle(
                            tuple(round(value * scale) for value in missing_box),
                            fill="black",
                        )
                        self.assertIsNone(slopstream_xplayer.xplayer1_detector(
                            [window], slopstream_xplayer.xplayer1_name,
                            lambda _window: invalid,
                        ))

    def test_xplayer1_tries_search_recognizer_only_after_first_misses(self):
        first_match = {"handle": 11}
        fallback_match = {"handle": 22}
        with (
            mock.patch.object(
                slopstream_xplayer, "xplayer1_detector_v1", return_value=first_match,
            ) as first,
            mock.patch.object(
                slopstream_xplayer, "xplayer1_detector_v2", return_value=fallback_match,
            ) as fallback,
        ):
            arguments = ([], slopstream_xplayer.xplayer1_name, mock.Mock())
            self.assertIs(slopstream_xplayer.xplayer1_detector(*arguments), first_match)
            fallback.assert_not_called()
            first.return_value = None
            self.assertIs(slopstream_xplayer.xplayer1_detector(*arguments), fallback_match)
            fallback.assert_called_once_with(*arguments)
            fallback.return_value = None
            self.assertIsNone(slopstream_xplayer.xplayer1_detector(*arguments))

    def test_xplayer1_detects_and_outlines_each_panel_state(self):
        from PIL import Image, ImageDraw

        image = Image.new("RGB", (800, 700), "black")
        draw = ImageDraw.Draw(image)
        draw.ellipse((748, 32, 780, 64), fill=(30, 120, 245))
        draw.ellipse((150, 35, 174, 59), fill=(240, 240, 240))
        draw.ellipse((385, 570, 415, 600), fill=(240, 240, 240))
        layout = {
            "header": (0, 0, 800, 80),
            "footer": (0, 620, 800, 700),
            "main": (80, 80, 530, 620),
            "search": (270, 30, 580, 70),
        }
        for state in ("album", "single", "compilation", "ep", "public_playlist"):
            with self.subTest(state=state), mock.patch.object(
                slopstream_xplayer, "_xplayer1_panel_marker",
                return_value=(state, (210, 130, 300, 145)),
            ), mock.patch.object(
                slopstream_xplayer, "_xplayer1_layout_v1", return_value=dict(layout),
            ):
                match = slopstream_xplayer.xplayer1_detector_v1(
                    [{"handle": 11}], slopstream_xplayer.xplayer1_name,
                    lambda _window: image,
                )
                self.assertEqual(match["xplayer1_state"], state)
                self.assertEqual(match[f"{state}_box"], layout["main"])
                from PIL import Image as PreviewImage
                import base64

                preview = PreviewImage.open(io.BytesIO(base64.b64decode(
                    match["preview_data_url"].partition(",")[2],
                ))).convert("RGB")
                self.assertIn((238, 130, 238), set(preview.getdata()))

    def test_xplayer1_detects_public_playlist_marker_words(self):
        from PIL import Image

        with mock.patch.object(
            slopstream_xplayer, "_ocr_text_boxes",
            return_value=[
                ("Public", (293, 127, 330, 137), 94),
                ("Playlist", (334, 127, 378, 140), 95),
            ],
        ):
            state, box = slopstream_xplayer._xplayer1_panel_marker(
                Image.new("RGB", (1140, 1002)),
            )
        self.assertEqual(state, "public_playlist")
        self.assertEqual(box, (293, 127, 378, 140))

    def test_xplayer1_operation_backs_out_of_panel_states(self):
        from PIL import Image

        window = {"handle": 11}
        public_playlist = {
            **window, "xplayer1_state": "public_playlist",
            "play_pause_box": (40, 60, 60, 80), "playback_state": "paused",
        }
        ep = {**public_playlist, "xplayer1_state": "ep"}
        compilation = {**ep, "xplayer1_state": "compilation"}
        single = {**ep, "xplayer1_state": "single"}
        album = {**ep, "xplayer1_state": "album"}
        base = {**ep, "xplayer1_state": "base"}
        clicks = []
        controller = slopstream_xplayer.XPlayerController(
            lambda _status: None, lambda: [window],
            image_provider=lambda _window: Image.new("RGB", (1140, 1002)),
            click_provider=lambda _window, x, y: clicks.append((x, y)),
        )
        controller._status = dataclasses.replace(
            controller._status, selected="xplayer1", playback_state="paused",
        )
        with (
            mock.patch.object(
                slopstream_xplayer, "xplayer1_detector",
                side_effect=[public_playlist, ep, compilation, single, album, base],
            ),
            mock.patch.object(
                slopstream_xplayer, "_xplayer1_back_button_bright",
                return_value=True,
            ),
            mock.patch.object(slopstream_xplayer.time, "sleep"),
        ):
            prepared = controller._prepare_operation("xplayer1")
        self.assertEqual(prepared["xplayer1_state"], "base")
        self.assertEqual(
            clicks, [(107, 32), (107, 32), (107, 32), (107, 32), (107, 32)],
        )

    def test_xplayer1_operation_dismisses_overlay_before_control(self):
        statuses = []
        operations = []
        window = {"handle": 11}
        overlay = {
            **window, "xplayer1_state": "search_overlay",
            "search_box": (100, 20, 500, 60), "play_pause_box": (40, 60, 60, 80),
            "playback_state": "playing", "preview_data_url": "overlay",
        }
        base = {
            **window, "xplayer1_state": "base",
            "search_box": (100, 20, 500, 60), "play_pause_box": (40, 60, 60, 80),
            "playback_state": "playing", "preview_data_url": "base",
        }
        controller = slopstream_xplayer.XPlayerController(
            statuses.append, lambda: [window],
            click_provider=lambda *args: operations.append(("click", args[1:])),
            dismiss_provider=lambda _window: operations.append(("dismiss",)),
        )
        controller._status = dataclasses.replace(
            controller._status, selected="xplayer1", playback_state="playing",
        )
        with mock.patch.object(
            slopstream_xplayer, "xplayer1_detector", side_effect=[overlay, base],
        ):
            controller._control("pause")
        self.assertEqual([operation[0] for operation in operations], ["dismiss", "click"])
        self.assertEqual(controller._status.xplayer1_state, "base")
        self.assertEqual(controller._status.playback_state, "paused")
        self.assertEqual([status.input_active for status in statuses], [True, True, False])

    def test_xplayer1_search_normalizes_overlay_and_restores_activity_state(self):
        statuses = []
        operations = []
        window = {"handle": 11}
        overlay = {
            **window, "xplayer1_state": "search_overlay",
            "search_box": (100, 20, 500, 60), "playback_state": "paused",
            "play_pause_box": (40, 60, 60, 80), "preview_data_url": "overlay",
        }
        base = {
            **overlay, "xplayer1_state": "base", "preview_data_url": "base",
        }
        controller = slopstream_xplayer.XPlayerController(
            statuses.append, lambda: [window],
            type_provider=lambda *args: operations.append(("type", args[1])),
            dismiss_provider=lambda _window: operations.append(("dismiss",)),
        )
        controller._status = dataclasses.replace(
            controller._status, selected="xplayer1", playback_state="paused",
        )
        with (
            mock.patch.object(
                slopstream_xplayer, "xplayer1_detector",
                side_effect=[overlay, base],
            ),
            mock.patch.object(
                slopstream_xplayer.XPlayerController,
                "_wait_for_search_overlay", return_value=None,
            ),
            mock.patch.object(
                slopstream_xplayer.XPlayerController,
                "_wait_for_base_state", return_value=base,
            ),
        ):
            controller._search("next query")
        self.assertEqual(
            [operation[0] for operation in operations], ["dismiss", "type", "dismiss"],
        )
        self.assertEqual(controller._status.xplayer1_state, "base")
        self.assertFalse(controller._status.input_active)
        self.assertEqual(statuses[0].input_active, True)
        self.assertFalse(statuses[-1].input_active)

    def test_xplayer1_search_selects_first_track_and_clears_after_album(self):
        from PIL import Image

        window = {"handle": 11}
        base = {
            **window, "xplayer1_state": "base", "search_box": (100, 20, 500, 60),
            "play_pause_box": (40, 60, 60, 80), "playback_state": "paused",
            "preview_data_url": "base",
        }
        overlay = {
            **base, "xplayer1_state": "search_overlay", "preview_data_url": "overlay",
        }
        album = {**base, "preview_data_url": "album"}
        operations = []
        statuses = []
        controller = slopstream_xplayer.XPlayerController(
            statuses.append, lambda: [window],
            image_provider=lambda _window: Image.new("RGB", (800, 700)),
            type_provider=lambda _window, text: operations.append(("type", text)),
            click_provider=lambda _window, x, y: operations.append(("click", x, y)),
        )
        controller._status = dataclasses.replace(
            controller._status, selected="xplayer1", playback_state="paused",
        )
        with (
            mock.patch.object(controller, "_prepare_operation", return_value=base),
            mock.patch.object(controller, "_pause_for_search", return_value=base),
            mock.patch.object(controller, "_wait_for_search_overlay", return_value=overlay),
            mock.patch.object(
                controller, "_search_overlay_track_box", return_value=(400, 220, 450, 240),
            ),
            mock.patch.object(controller, "_wait_for_album_pane", return_value=album),
        ):
            controller._search("hotel")
        self.assertEqual(operations, [("type", "hotel"), ("click", 425, 230)])
        self.assertEqual(controller._status.search_clear_revision, 1)
        self.assertTrue(statuses[0].input_active)
        self.assertFalse(statuses[-1].input_active)

    def test_xplayer1_search_without_track_dismisses_and_clears(self):
        window = {"handle": 11}
        base = {
            **window, "xplayer1_state": "base", "search_box": (100, 20, 500, 60),
            "play_pause_box": (40, 60, 60, 80), "playback_state": "paused",
            "preview_data_url": "base",
        }
        overlay = {**base, "xplayer1_state": "search_overlay"}
        dismissed = []
        controller = slopstream_xplayer.XPlayerController(
            lambda _status: None, lambda: [window],
            image_provider=lambda _window: None,
            type_provider=lambda _window, _text: None,
            dismiss_provider=lambda _window: dismissed.append(True),
        )
        controller._status = dataclasses.replace(
            controller._status, selected="xplayer1", playback_state="paused",
        )
        with (
            mock.patch.object(controller, "_prepare_operation", return_value=base),
            mock.patch.object(controller, "_pause_for_search", return_value=base),
            mock.patch.object(controller, "_wait_for_search_overlay", return_value=overlay),
            mock.patch.object(controller, "_search_overlay_track_box", return_value=None),
            mock.patch.object(controller, "_wait_for_base_state", return_value=base),
        ):
            controller._search("no track")
        self.assertEqual(dismissed, [True])
        self.assertEqual(controller._status.search_clear_revision, 1)

    def test_xplayer1_search_clears_line_when_overlay_never_appears(self):
        base = {
            "handle": 11, "xplayer1_state": "base",
            "search_box": (100, 20, 500, 60), "play_pause_box": (40, 60, 60, 80),
            "playback_state": "paused", "preview_data_url": "base",
        }
        statuses = []
        controller = slopstream_xplayer.XPlayerController(
            statuses.append, lambda: [base],
            type_provider=lambda _window, _text: None,
            dismiss_provider=lambda _window: None,
        )
        controller._status = dataclasses.replace(
            controller._status, selected="xplayer1", playback_state="paused",
        )
        with (
            mock.patch.object(controller, "_prepare_operation", return_value=base),
            mock.patch.object(controller, "_pause_for_search", return_value=base),
            mock.patch.object(controller, "_wait_for_search_overlay", return_value=None),
            mock.patch.object(controller, "_wait_for_base_state", return_value=base),
        ):
            controller._search("missing overlay")
        self.assertEqual(controller._status.search_clear_revision, 1)
        self.assertFalse(controller._status.input_active)

    def test_xplayer1_search_pauses_playback_before_typing(self):
        playing = {
            "handle": 11, "xplayer1_state": "base",
            "search_box": (100, 20, 500, 60), "play_pause_box": (40, 60, 60, 80),
            "playback_state": "playing", "preview_data_url": "playing",
        }
        paused = {**playing, "playback_state": "paused", "preview_data_url": "paused"}
        operations = []
        controller = slopstream_xplayer.XPlayerController(
            lambda _status: None,
            image_provider=lambda _window: None,
            click_provider=lambda _window, x, y: operations.append(("click", x, y)),
            type_provider=lambda _window, text: operations.append(("type", text)),
            dismiss_provider=lambda _window: None,
        )
        controller._status = dataclasses.replace(
            controller._status, selected="xplayer1", playback_state="playing",
        )
        with (
            mock.patch.object(controller, "_prepare_operation", return_value=playing),
            mock.patch.object(controller, "_refresh_selected_feedback", return_value=paused),
            mock.patch.object(controller, "_wait_for_search_overlay", return_value=None),
            mock.patch.object(controller, "_wait_for_base_state", return_value=paused),
            mock.patch.object(slopstream_xplayer.time, "sleep"),
        ):
            controller._search("pause first")
        self.assertEqual(operations, [("click", 50, 70), ("type", "pause first")])
        self.assertEqual(controller._status.search_clear_revision, 1)

    def test_xplayer1_record_track_coordinates_transport_and_recorder(self):
        playing = {
            "handle": 11, "width": 1140, "height": 1002,
            "xplayer1_state": "base", "search_box": (366, 26, 830, 54),
            "play_pause_box": (554, 930, 585, 961),
            "playback_state": "playing", "preview_data_url": "playing",
        }
        paused = {**playing, "playback_state": "paused"}
        clicks = []
        recording = []
        controller = slopstream_xplayer.XPlayerController(
            lambda _status: None,
            image_provider=lambda _window: object(),
            click_provider=lambda _window, x, y: clicks.append((x, y)),
        )
        controller.set_record_callbacks(
            lambda: recording.append("start"),
            lambda: recording.append("stop"),
        )
        controller._tracked_windows["xplayer1"] = paused
        controller._status = dataclasses.replace(
            controller._status, selected="xplayer1", playback_state="playing",
        )
        with (
            mock.patch.object(controller, "_prepare_operation", return_value=playing),
            mock.patch.object(controller, "_pause_for_search", return_value=paused),
            mock.patch.object(
                controller, "_refresh_selected_feedback", side_effect=[paused, playing],
            ),
            mock.patch.object(controller, "_wait_for_track_cycle", return_value=True),
            mock.patch.object(
                slopstream_xplayer, "_xplayer1_elapsed_seconds", side_effect=[10, 0],
            ),
            mock.patch.object(slopstream_xplayer, "_playback_state_v1", return_value="paused"),
        ):
            controller._record_track()
        self.assertEqual(clicks, [(522, 946), (569, 945), (569, 945)])
        self.assertEqual(recording, ["start", "stop"])
        self.assertFalse(controller._recording_active)
        self.assertFalse(controller._status.input_active)

    def test_xplayer1_record_rechecks_pause_and_position_after_previous(self):
        paused = {
            "handle": 11, "width": 1140, "height": 1002,
            "play_pause_box": (554, 930, 585, 961), "playback_state": "paused",
        }
        playing = {**paused, "playback_state": "playing"}
        for elapsed_values, expected_previous in (
            ([None, 0], 0),
            ([10, 0], 1),
        ):
            with self.subTest(elapsed_values=elapsed_values):
                operations = []
                controller = slopstream_xplayer.XPlayerController(
                    lambda _status: None,
                    image_provider=lambda _window: object(),
                    click_provider=lambda _window, x, y: operations.append(("click", x, y)),
                )
                controller._status = dataclasses.replace(controller._status, selected="xplayer1")
                controller.set_record_callbacks(
                    lambda: operations.append(("start",)),
                    lambda: operations.append(("stop",)),
                )

                def pause(_selected, tracked):
                    if tracked["playback_state"] == "playing":
                        operations.append(("pause",))
                    return paused

                with (
                    mock.patch.object(controller, "_prepare_operation", return_value=paused),
                    mock.patch.object(controller, "_pause_for_search", side_effect=pause),
                    mock.patch.object(controller, "_refresh_selected_feedback", return_value=playing),
                    mock.patch.object(controller, "_wait_for_track_cycle", return_value=True),
                    mock.patch.object(slopstream_xplayer, "_xplayer1_elapsed_seconds", side_effect=elapsed_values),
                    mock.patch.object(slopstream_xplayer, "_playback_state_v1", return_value="paused"),
                    mock.patch.object(slopstream_xplayer.time, "sleep"),
                ):
                    controller._record_track()
                start_index = operations.index(("start",))
                preparation = operations[:start_index]
                self.assertEqual(preparation.count(("click", 522, 946)), expected_previous)
                self.assertEqual(preparation.count(("pause",)), expected_previous)

    def test_xplayer1_record_does_not_navigate_when_elapsed_time_is_unreadable(self):
        paused = {
            "handle": 11, "width": 1140, "height": 1002,
            "play_pause_box": (554, 930, 585, 961), "playback_state": "paused",
        }
        controller = slopstream_xplayer.XPlayerController(
            lambda _status: None, image_provider=lambda _window: object(),
            click_provider=mock.Mock(),
        )
        controller._status = dataclasses.replace(controller._status, selected="xplayer1")
        start = mock.Mock()
        controller.set_record_callbacks(start, mock.Mock())
        with (
            mock.patch.object(controller, "_prepare_operation", return_value=paused),
            mock.patch.object(controller, "_pause_for_search", return_value=paused),
            mock.patch.object(controller, "_refresh_selected_feedback", return_value=paused),
            mock.patch.object(slopstream_xplayer, "_xplayer1_elapsed_seconds", return_value=None),
            mock.patch.object(slopstream_xplayer.time, "sleep"),
            self.assertLogs(slopstream_xplayer.log, level="WARNING"),
        ):
            controller._record_track()
        controller._click_provider.assert_not_called()
        start.assert_not_called()

    def test_xplayer1_rewind_uses_previous_delay_and_fresh_capture(self):
        paused = {
            "handle": 11, "width": 1140, "height": 1002, "playback_state": "paused",
        }
        refreshed = {**paused, "handle": 12}
        old_image, fresh_image = object(), object()
        capture = mock.Mock(side_effect=[old_image, fresh_image])
        click = mock.Mock()
        controller = slopstream_xplayer.XPlayerController(
            lambda _status: None, image_provider=capture, click_provider=click,
        )
        with (
            mock.patch.object(
                controller, "_pause_for_search", side_effect=lambda _selected, tracked: tracked,
            ),
            mock.patch.object(controller, "_refresh_selected_feedback", return_value=refreshed),
            mock.patch.object(
                slopstream_xplayer, "_xplayer1_elapsed_seconds", side_effect=[10, 0],
            ) as read_time,
            mock.patch.object(slopstream_xplayer.time, "sleep") as sleep,
        ):
            self.assertIs(controller._rewind_for_recording(paused), refreshed)
        click.assert_called_once_with(paused, 522, 946)
        sleep.assert_called_once_with(3.0)
        self.assertEqual(capture.call_args_list, [mock.call(paused), mock.call(refreshed)])
        self.assertEqual(read_time.call_args_list, [mock.call(old_image), mock.call(fresh_image)])

    def test_xplayer_control_does_not_toggle_when_live_state_already_matches(self):
        for action, stale_state, live_state in (
            ("play", "paused", "playing"), ("pause", "playing", "paused"),
        ):
            with self.subTest(action=action):
                controller = slopstream_xplayer.XPlayerController(
                    lambda _status: None, click_provider=mock.Mock(),
                )
                controller._status = dataclasses.replace(
                    controller._status, selected="xplayer1", playback_state=stale_state,
                )
                with mock.patch.object(controller, "_prepare_operation", return_value={
                    "play_pause_box": (554, 930, 585, 961), "playback_state": live_state,
                }):
                    controller._control(action)
                controller._click_provider.assert_not_called()

    def test_xplayer1_record_does_not_start_if_previous_cannot_be_paused(self):
        paused = {
            "handle": 11, "width": 1140, "height": 1002,
            "play_pause_box": (554, 930, 585, 961), "playback_state": "paused",
        }
        controller = slopstream_xplayer.XPlayerController(
            lambda _status: None, image_provider=lambda _window: object(),
            click_provider=mock.Mock(),
        )
        controller._status = dataclasses.replace(controller._status, selected="xplayer1")
        start = mock.Mock()
        controller.set_record_callbacks(start, mock.Mock())
        with (
            mock.patch.object(controller, "_prepare_operation", return_value=paused),
            mock.patch.object(controller, "_pause_for_search", side_effect=[paused, None]),
            mock.patch.object(
                controller, "_refresh_selected_feedback",
                return_value={**paused, "playback_state": "playing"},
            ),
            mock.patch.object(slopstream_xplayer, "_xplayer1_elapsed_seconds", return_value=10),
            mock.patch.object(slopstream_xplayer.time, "sleep"),
            self.assertLogs(slopstream_xplayer.log, level="WARNING"),
        ):
            controller._record_track()
        controller._click_provider.assert_called_once_with(paused, 522, 946)
        start.assert_not_called()
        self.assertFalse(controller._recording_active)
        self.assertFalse(controller._status.input_active)

    def test_xplayer1_record_skips_previous_when_elapsed_time_is_zero(self):
        paused = {
            "handle": 11, "width": 1140, "height": 1002,
            "xplayer1_state": "base", "search_box": (366, 26, 830, 54),
            "play_pause_box": (554, 930, 585, 961),
            "playback_state": "paused", "preview_data_url": "paused",
        }
        clicks = []
        controller = slopstream_xplayer.XPlayerController(
            lambda _status: None,
            image_provider=lambda _window: object(),
            click_provider=lambda _window, x, y: clicks.append((x, y)),
        )
        controller.set_record_callbacks(lambda: None, lambda: None)
        controller._tracked_windows["xplayer1"] = paused
        controller._status = dataclasses.replace(
            controller._status, selected="xplayer1", playback_state="paused",
        )
        with (
            mock.patch.object(controller, "_prepare_operation", return_value=paused),
            mock.patch.object(controller, "_pause_for_search", return_value=paused),
            mock.patch.object(
                controller, "_refresh_selected_feedback",
                return_value={**paused, "playback_state": "playing"},
            ),
            mock.patch.object(controller, "_wait_for_track_cycle", return_value=True),
            mock.patch.object(
                slopstream_xplayer, "_xplayer1_elapsed_seconds", return_value=0,
            ),
            mock.patch.object(slopstream_xplayer, "_playback_state_v1", return_value="paused"),
        ):
            controller._record_track()
        self.assertEqual(clicks, [(569, 945), (569, 945)])

    def test_xplayer1_record_recovers_stale_previous_before_starting_recording(self):
        paused = {
            "handle": 11, "width": 1140, "height": 1002,
            "play_pause_box": (554, 930, 585, 961), "playback_state": "paused",
        }
        playing = {**paused, "playback_state": "playing"}
        operations = []
        controller = slopstream_xplayer.XPlayerController(
            lambda _status: None, image_provider=lambda _window: object(),
            click_provider=lambda _window, x, y: operations.append(("click", x, y)),
        )
        controller._status = dataclasses.replace(controller._status, selected="xplayer1")
        controller.set_record_callbacks(
            lambda: operations.append(("start",)), lambda: operations.append(("stop",)),
        )
        with (
            mock.patch.object(controller, "_prepare_operation", return_value=paused),
            mock.patch.object(
                controller, "_refresh_selected_feedback",
                side_effect=[paused, playing, paused, paused, playing],
            ),
            mock.patch.object(
                controller, "_wait_for_track_cycle",
                side_effect=lambda: operations.append(("cycle",)) or True,
            ),
            mock.patch.object(slopstream_xplayer, "_xplayer1_elapsed_seconds", side_effect=[11, 11, 0]),
            mock.patch.object(slopstream_xplayer, "_playback_state_v1", return_value="paused"),
            mock.patch.object(slopstream_xplayer.time, "sleep"),
        ):
            controller._record_track()
        self.assertEqual(operations, [
            ("click", 522, 946), ("click", 569, 945), ("click", 569, 945),
            ("click", 522, 946), ("start",), ("click", 569, 945), ("cycle",),
            ("click", 569, 945), ("stop",),
        ])

    def test_xplayer1_record_does_not_continue_when_recovery_playback_is_unverified(self):
        paused = {
            "handle": 11, "width": 1140, "height": 1002,
            "play_pause_box": (554, 930, 585, 961), "playback_state": "paused",
        }
        click = mock.Mock()
        controller = slopstream_xplayer.XPlayerController(
            lambda _status: None, image_provider=lambda _window: object(), click_provider=click,
        )
        controller._status = dataclasses.replace(controller._status, selected="xplayer1")
        start = mock.Mock()
        controller.set_record_callbacks(start, mock.Mock())
        with (
            mock.patch.object(controller, "_prepare_operation", return_value=paused),
            mock.patch.object(controller, "_refresh_selected_feedback", return_value=paused),
            mock.patch.object(slopstream_xplayer, "_xplayer1_elapsed_seconds", side_effect=[11, 11]),
            mock.patch.object(slopstream_xplayer.time, "monotonic", side_effect=[0, 3]),
            mock.patch.object(slopstream_xplayer.time, "sleep"),
            self.assertLogs(slopstream_xplayer.log, level="WARNING"),
        ):
            controller._record_track()
        self.assertEqual(click.call_args_list, [
            mock.call(paused, 522, 946), mock.call(paused, 569, 945),
        ])
        start.assert_not_called()
        self.assertFalse(controller._recording_active)
        self.assertFalse(controller._status.input_active)

    def test_xplayer1_record_recovery_is_bounded_when_previous_never_reaches_zero(self):
        paused = {
            "handle": 11, "width": 1140, "height": 1002,
            "play_pause_box": (554, 930, 585, 961), "playback_state": "paused",
        }
        playing = {**paused, "playback_state": "playing"}
        click = mock.Mock()
        controller = slopstream_xplayer.XPlayerController(
            lambda _status: None, image_provider=lambda _window: object(), click_provider=click,
        )
        controller._status = dataclasses.replace(controller._status, selected="xplayer1")
        start = mock.Mock()
        controller.set_record_callbacks(start, mock.Mock())
        with (
            mock.patch.object(controller, "_prepare_operation", return_value=paused),
            mock.patch.object(
                controller, "_refresh_selected_feedback",
                side_effect=[paused, playing, paused, paused, playing, paused, paused],
            ),
            mock.patch.object(slopstream_xplayer, "_xplayer1_elapsed_seconds", return_value=11),
            mock.patch.object(slopstream_xplayer.time, "sleep"),
            self.assertLogs(slopstream_xplayer.log, level="WARNING"),
        ):
            controller._record_track()
        self.assertEqual(click.call_args_list, [
            mock.call(paused, 522, 946), mock.call(paused, 569, 945), mock.call(playing, 569, 945),
            mock.call(paused, 522, 946), mock.call(paused, 569, 945), mock.call(playing, 569, 945),
            mock.call(paused, 522, 946),
        ])
        start.assert_not_called()
        self.assertFalse(controller._recording_active)
        self.assertFalse(controller._status.input_active)

    def test_xplayer1_record_leaves_already_paused_player_paused(self):
        paused = {
            "handle": 11, "width": 1140, "height": 1002,
            "play_pause_box": (554, 930, 585, 961), "playback_state": "paused",
        }
        clicks = []
        controller = slopstream_xplayer.XPlayerController(
            lambda _status: None,
            image_provider=lambda _window: object(),
            click_provider=lambda _window, x, y: clicks.append((x, y)),
        )
        controller.set_record_callbacks(lambda: None, lambda: None)
        controller._tracked_windows["xplayer1"] = paused
        controller._status = dataclasses.replace(controller._status, selected="xplayer1")
        with (
            mock.patch.object(controller, "_prepare_operation", return_value=paused),
            mock.patch.object(controller, "_pause_for_search", return_value=paused),
            mock.patch.object(controller, "_refresh_selected_feedback", return_value=paused),
            mock.patch.object(controller, "_wait_for_track_cycle", return_value=True),
            mock.patch.object(slopstream_xplayer, "_xplayer1_elapsed_seconds", return_value=0),
            mock.patch.object(slopstream_xplayer, "_playback_state_v1", return_value="paused"),
        ):
            controller._record_track()
        self.assertEqual(clicks, [(569, 945)])

    def test_xplayer1_record_does_not_pause_playback_started_during_record_start(self):
        paused = {
            "handle": 11, "width": 1140, "height": 1002,
            "play_pause_box": (554, 930, 585, 961), "playback_state": "paused",
        }
        playing = {**paused, "playback_state": "playing"}
        operations = []
        controller = slopstream_xplayer.XPlayerController(
            lambda _status: None,
            image_provider=lambda _window: object(),
            click_provider=lambda _window, x, y: operations.append(("click", x, y)),
        )
        controller.set_record_callbacks(
            lambda: operations.append(("start",)),
            lambda: operations.append(("stop",)),
        )
        controller._tracked_windows["xplayer1"] = paused
        controller._status = dataclasses.replace(controller._status, selected="xplayer1")
        with (
            mock.patch.object(controller, "_prepare_operation", return_value=paused),
            mock.patch.object(controller, "_pause_for_search", return_value=paused),
            mock.patch.object(controller, "_refresh_selected_feedback", return_value=playing),
            mock.patch.object(controller, "_wait_for_track_cycle", return_value=True),
            mock.patch.object(slopstream_xplayer, "_xplayer1_elapsed_seconds", return_value=0),
            mock.patch.object(slopstream_xplayer, "_playback_state_v1", return_value="playing"),
        ):
            controller._record_track()
        self.assertEqual(operations, [
            ("start",), ("click", 569, 945), ("stop",),
        ])

    def test_xplayer1_record_pauses_and_stops_if_playback_image_is_unavailable(self):
        paused = {
            "handle": 11, "width": 1140, "height": 1002,
            "play_pause_box": (554, 930, 585, 961), "playback_state": "paused",
        }
        operations = []
        controller = slopstream_xplayer.XPlayerController(
            lambda _status: None,
            image_provider=mock.Mock(side_effect=[object(), None]),
            click_provider=lambda _window, x, y: operations.append(("click", x, y)),
        )
        controller.set_record_callbacks(
            lambda: operations.append(("start",)),
            lambda: operations.append(("stop",)),
        )
        controller._status = dataclasses.replace(controller._status, selected="xplayer1")
        with (
            mock.patch.object(controller, "_prepare_operation", return_value=paused),
            mock.patch.object(controller, "_pause_for_search", return_value=paused),
            mock.patch.object(
                controller, "_refresh_selected_feedback",
                return_value={**paused, "playback_state": "playing"},
            ),
            mock.patch.object(slopstream_xplayer, "_xplayer1_elapsed_seconds", return_value=0),
            self.assertLogs(slopstream_xplayer.log, level="WARNING"),
        ):
            controller._record_track()
        self.assertEqual(operations, [
            ("start",), ("click", 569, 945), ("stop",),
        ])

    def test_xplayer1_record_pauses_when_cycle_is_interrupted(self):
        paused = {
            "handle": 11, "width": 1140, "height": 1002,
            "play_pause_box": (554, 930, 585, 961), "playback_state": "paused",
        }
        playing = {**paused, "playback_state": "playing"}
        operations = []
        controller = slopstream_xplayer.XPlayerController(
            lambda _status: None,
            image_provider=lambda _window: object(),
            click_provider=lambda _window, x, y: operations.append(("click", x, y)),
        )
        controller.set_record_callbacks(
            lambda: operations.append(("start",)),
            lambda: operations.append(("stop",)),
        )
        controller._tracked_windows["xplayer1"] = paused
        controller._status = dataclasses.replace(controller._status, selected="xplayer1")
        with (
            mock.patch.object(controller, "_prepare_operation", return_value=paused),
            mock.patch.object(controller, "_pause_for_search", return_value=paused),
            mock.patch.object(controller, "_refresh_selected_feedback", return_value=playing),
            mock.patch.object(controller, "_wait_for_track_cycle", return_value=False),
            mock.patch.object(slopstream_xplayer, "_xplayer1_elapsed_seconds", return_value=0),
            mock.patch.object(slopstream_xplayer, "_playback_state_v1", return_value="paused"),
        ):
            controller._record_track()
        self.assertEqual(operations, [
            ("start",), ("click", 569, 945), ("click", 569, 945), ("stop",),
        ])

    def test_xplayer1_record_elapsed_time_requires_observed_progress(self):
        controller = slopstream_xplayer.XPlayerController(
            lambda _status: None,
            image_provider=lambda _window: object(),
        )
        controller._tracked_windows["xplayer1"] = {"handle": 11}
        with (
            mock.patch.object(
                slopstream_xplayer, "_xplayer1_elapsed_seconds",
                side_effect=[0, 1, 0],
            ),
            mock.patch.object(slopstream_xplayer.time, "sleep"),
        ):
            self.assertTrue(controller._wait_for_track_cycle())

    def test_xplayer1_record_poll_avoids_full_panel_detector(self):
        controller = slopstream_xplayer.XPlayerController(
            lambda _status: None,
            image_provider=lambda _window: object(),
        )
        controller._tracked_windows["xplayer1"] = {"handle": 11}
        with (
            mock.patch.object(
                slopstream_xplayer, "xplayer1_detector",
                side_effect=AssertionError("full detector must not run"),
            ),
            mock.patch.object(
                slopstream_xplayer, "_xplayer1_elapsed_seconds",
                side_effect=[1, 0],
            ),
            mock.patch.object(slopstream_xplayer.time, "sleep") as sleep,
        ):
            self.assertTrue(controller._wait_for_track_cycle())
        sleep.assert_called_with(slopstream_xplayer.record_cycle_poll_seconds)

    def test_xplayer1_elapsed_time_ocr(self):
        from PIL import Image, ImageDraw, ImageFont

        image = Image.new("RGB", (1140, 1002), "black")
        ImageDraw.Draw(image).text(
            (350, 975), "0:10",
            fill="white", font=ImageFont.load_default(size=18),
        )
        for text, expected in ((b"0:10", 10), (b"0-11", 11), (b"0-61", None)):
            with self.subTest(text=text):
                completed = subprocess.CompletedProcess(
                    ["tesseract"], 0, stdout=text, stderr=b"",
                )
                with mock.patch.object(slopstream_xplayer.subprocess, "run", return_value=completed):
                    self.assertEqual(slopstream_xplayer._xplayer1_elapsed_seconds(image), expected)

    def test_xplayer1_elapsed_time_ocr_excludes_transport_and_progress_bar(self):
        from PIL import Image, ImageChops, ImageDraw, ImageFont

        image = Image.new("RGB", (1140, 1002), "black")
        draw = ImageDraw.Draw(image)
        draw.text(
            (359, 971), "0:04", fill="white", font=ImageFont.load_default(size=10),
        )
        draw.rectangle((394, 976, 746, 980), fill="green")
        draw.ellipse((554, 930, 585, 961), fill="red")
        completed = subprocess.CompletedProcess(
            ["tesseract"], 0, stdout=b"0:04", stderr=b"",
        )
        with mock.patch.object(
            slopstream_xplayer.subprocess, "run", return_value=completed,
        ) as recognize:
            self.assertEqual(slopstream_xplayer._xplayer1_elapsed_seconds(image), 4)
        crop = Image.open(io.BytesIO(recognize.call_args.kwargs["input"])).convert("RGB")
        red, green, blue = crop.split()
        self.assertIsNone(ImageChops.difference(red, green).getbbox())
        self.assertIsNone(ImageChops.difference(green, blue).getbbox())
        self.assertIsNotNone(crop.getbbox())

    def test_xplayer1_search_chooses_topmost_track_label(self):
        from PIL import Image

        controller = slopstream_xplayer.XPlayerController(
            lambda _status: None,
            image_provider=lambda _window: Image.new("RGB", (800, 700)),
        )
        with mock.patch.object(
            slopstream_xplayer, "_ocr_text_boxes",
            return_value=[
                ("Track", (650, 320, 690, 332), 96),
                ("Track", (650, 180, 690, 192), 96),
                ("Album", (650, 250, 690, 262), 96),
                ("Track", (650, 120, 690, 132), 40),
            ],
        ):
            self.assertEqual(
                controller._search_overlay_track_box({"handle": 11}),
                (650, 180, 690, 192),
            )

    def test_xplayer1_state_is_unknown_when_recognizers_miss(self):
        controller = slopstream_xplayer.XPlayerController(lambda _status: None)
        controller._status = dataclasses.replace(
            controller._status, selected="xplayer1", xplayer1_state="base",
        )
        with mock.patch.object(
            slopstream_xplayer, "xplayer1_detector", return_value=None,
        ):
            controller._update_selected_feedback()
        self.assertEqual(controller._status.xplayer1_state, "unknown")

    def test_xplayer1_tracks_named_window_sections_and_optional_now_playing(self):
        from PIL import Image, ImageDraw

        image = Image.new("RGB", (800, 700), (0, 0, 0))
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 90, 799, 626), fill=(18, 18, 18))
        draw.rectangle((0, 86, 799, 89), fill=(0, 0, 0))
        draw.rectangle((0, 627, 799, 630), fill=(0, 0, 0))
        draw.rectangle((70, 90, 73, 626), fill=(0, 0, 0))
        draw.rectangle((520, 90, 523, 626), fill=(0, 0, 0))
        draw.rectangle((270, 34, 579, 74), fill=(31, 31, 31))
        draw.ellipse((280, 40, 299, 59), outline=(220, 220, 220), width=2)

        layout = slopstream_xplayer._xplayer1_layout_v1(image)
        self.assertEqual(layout["header"], (0, 0, 800, 90))
        self.assertEqual(layout["footer"], (0, 627, 800, 700))
        self.assertEqual(layout["library"], (0, 90, 74, 627))
        self.assertEqual(layout["main"], (74, 90, 524, 627))
        self.assertEqual(layout["now_playing"], (524, 90, 800, 627))
        self.assertIsNotNone(layout["search"])

        draw.rectangle((520, 90, 523, 626), fill=(18, 18, 18))
        layout_without_now_playing = slopstream_xplayer._xplayer1_layout_v1(image)
        self.assertNotIn("now_playing", layout_without_now_playing)
        self.assertEqual(layout_without_now_playing["main"], (74, 90, 800, 627))

    def test_xplayer1_layout_detects_single_pixel_separators_in_large_window(self):
        from PIL import Image, ImageDraw

        image = Image.new("RGB", (2560, 1600), (0, 0, 0))
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 0, 2559, 119), fill=(18, 18, 18))
        draw.rectangle((0, 120, 2559, 1459), fill=(18, 18, 18))
        draw.rectangle((0, 1460, 2559, 1599), fill=(18, 18, 18))
        draw.line((0, 120, 2559, 120), fill=(0, 0, 0))
        draw.line((0, 1460, 2559, 1460), fill=(0, 0, 0))
        draw.line((230, 121, 230, 1459), fill=(0, 0, 0))
        draw.line((1610, 121, 1610, 1459), fill=(0, 0, 0))
        draw.rectangle((850, 35, 1500, 100), fill=(31, 31, 31))
        draw.ellipse((870, 48, 900, 78), outline=(220, 220, 220), width=2)

        layout = slopstream_xplayer._xplayer1_layout_v1(image)
        self.assertEqual(layout["header"], (0, 0, 2560, 121))
        self.assertEqual(layout["footer"], (0, 1460, 2560, 1600))
        self.assertEqual(layout["library"], (0, 121, 231, 1460))
        self.assertEqual(layout["main"], (231, 121, 1611, 1460))
        self.assertEqual(layout["now_playing"], (1611, 121, 2560, 1460))
        self.assertIn("search", layout)

        for scale in (1.5, 2, 3):
            reference = slopstream_xplayer._xplayer1_layout_v1(
                Image.open(
                    "/home/jph/.config/Code/agentSessionData/"
                    "bf107426-830b-40ad-a112-b90858c8c472/attachments/"
                    "1714bd61-dc6c-4c51-907b-d36d5cf5c034/lines.png",
                ).convert("RGB").resize(
                    (int(845 * scale), int(768 * scale)),
                ),
            )
            self.assertIn("main", reference)
            self.assertIn("header", reference)
            self.assertIn("footer", reference)

    def test_xplayer_feedback_section_boxes_use_distinct_nonoverlapping_lines(self):
        layout = {
            "header": (0, 0, 800, 100),
            "footer": (0, 600, 800, 700),
            "library": (0, 100, 100, 600),
            "main": (100, 100, 500, 600),
            "now_playing": (500, 100, 800, 600),
            "search": (200, 30, 400, 70),
        }
        boxes = {
            name: slopstream_xplayer._feedback_section_box(box, (800, 700), (256, 224))
            for name, box in layout.items()
        }
        outlines = {}
        for name, box in boxes.items():
            self.assertIsNotNone(box)
            left, top, right, bottom = box
            outlines[name] = {
                (x, y)
                for y in range(top, bottom + 1)
                for x in range(left, right + 1)
                if x in (left, right) or y in (top, bottom)
            }
        names = list(outlines)
        for index, first in enumerate(names):
            for second in names[index + 1:]:
                self.assertFalse(outlines[first] & outlines[second], (first, second))

    def test_linux_window_parser_separates_client_from_title(self):
        listing = (
            "0x04e00004  0 2997113 3880 1033 800 813  cat Fcbgvsl Cerzvhz\n"
        )
        with mock.patch(
            "utils_linux.subprocess.run",
            return_value=types.SimpleNamespace(returncode=0, stdout=listing),
        ):
            windows = utils_os.desktop_windows()
        self.assertEqual(windows[0]["client"], "cat")
        self.assertEqual(windows[0]["title"], "Fcbgvsl Cerzvhz")

    @unittest.skipUnless(os.name == "posix", "needs Linux X11 coordinate helper")
    def test_linux_click_sends_events_without_moving_pointer(self):
        import ctypes
        import utils_linux

        class Function:
            def __init__(self, implementation):
                self.implementation = implementation
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self.implementation(*args)

        sent = []
        operations = []
        timestamps = iter((1000, 1010))

        def geometry(display, window, root, x, y, width, height, border, depth):
            root._obj.value = 100
            return 1

        def translate(display, window, root, x, y, root_x, root_y, child):
            root_x._obj.value = 3879 + x
            root_y._obj.value = 40 + y
            return 1

        def pointer(display, root, returned_root, child, root_x, root_y, x, y, mask):
            mask._obj.value = 4
            return 1

        def timestamp(display, window, mask, event):
            event._obj.xproperty.type = 28
            event._obj.xproperty.atom = 99
            event._obj.xproperty.time = next(timestamps)
            return 0

        def send(display, window, propagate, mask, event):
            button = getattr(event._obj, "xbutton", event._obj)
            sent.append({
                name: getattr(button, name)
                for name in ("type", "window", "root", "subwindow", "time",
                             "x", "y", "x_root", "y_root", "state", "button", "same_screen")
            })
            operations.append(button.type)
            return 1

        fake_x11 = types.SimpleNamespace(
            XOpenDisplay=Function(lambda _: 1),
            XCloseDisplay=Function(lambda display: None),
            XGetGeometry=Function(geometry),
            XTranslateCoordinates=Function(translate),
            XQueryPointer=Function(pointer),
            XCreateSimpleWindow=Function(lambda *args: 77),
            XDestroyWindow=Function(lambda display, window: operations.append("destroy")),
            XSelectInput=Function(lambda *args: None),
            XInternAtom=Function(lambda *args: 99),
            XChangeProperty=Function(lambda *args: None),
            XWindowEvent=Function(timestamp),
            XSendEvent=Function(send),
            XFlush=Function(lambda display: None),
            XSync=Function(lambda display, discard: operations.append("sync")),
            XDefaultRootWindow=Function(lambda display: 100),
        )
        with (
            mock.patch("ctypes.CDLL", return_value=fake_x11),
            mock.patch.object(utils_linux.time, "sleep", side_effect=lambda seconds: operations.append(seconds)),
        ):
            utils_linux.click_desktop_window(
                {"handle": 22, "x": 100, "y": 200}, 10, 20,
            )
        self.assertEqual(fake_x11.XCloseDisplay.argtypes, [ctypes.c_void_p])
        self.assertEqual(sent, [
            {"type": event_type, "window": 22, "root": 100, "subwindow": 0,
             "time": timestamp_ms, "x": 10, "y": 20, "x_root": 3889, "y_root": 60,
             "state": state, "button": 1, "same_screen": 1}
            for event_type, timestamp_ms, state in ((4, 1000, 4), (5, 1010, 4 | 256))
        ])
        self.assertEqual(operations, [4, "sync", .010, 5, "sync", "destroy"])

        fake_x11.XTranslateCoordinates = Function(lambda *args: 0)
        fake_x11.XCloseDisplay.implementation = lambda display: operations.append("close")
        sent.clear()
        operations.clear()
        with (
            mock.patch("ctypes.CDLL", return_value=fake_x11),
            self.assertRaisesRegex(RuntimeError, "translate.*coordinates"),
        ):
            utils_linux.click_desktop_window({"handle": 22}, 10, 20)
        self.assertEqual(sent, [])
        self.assertEqual(operations, ["destroy", "close"])

        fake_x11.XTranslateCoordinates = Function(translate)
        timestamps = iter((2000, 2010))
        operations.clear()
        with (
            mock.patch("ctypes.CDLL", return_value=fake_x11),
            mock.patch.object(utils_linux.time, "sleep", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            utils_linux.click_desktop_window({"handle": 22}, 10, 20)
        self.assertEqual([event["type"] for event in sent], [4, 5])
        self.assertEqual(operations, [4, "sync", 5, "sync", "destroy", "close"])

    @unittest.skipUnless(os.name == "nt", "needs Windows click helper")
    def test_windows_click_uses_client_coordinates_modifiers_and_hold(self):
        import ctypes
        import utils_windows

        def rectangle(handle, output):
            output._obj.left, output._obj.top = 100, 200
            return 1

        def client(handle, point):
            point._obj.x -= 108
            point._obj.y -= 230
            return 1

        sent = []
        user32 = mock.Mock(
            GetWindowRect=mock.Mock(side_effect=rectangle),
            ScreenToClient=mock.Mock(side_effect=client),
            GetAsyncKeyState=mock.Mock(side_effect=lambda key: 0x8000 if key == 0x11 else 0),
            PostMessageW=mock.Mock(side_effect=lambda *args: sent.append(args) or 1),
        )
        with (
            mock.patch("ctypes.WinDLL", return_value=user32),
            mock.patch.object(utils_windows.time, "sleep") as sleep,
        ):
            utils_windows.click_desktop_window({"handle": 22}, 10, 40)
        position = (10 << 16) | 2
        self.assertEqual(sent, [(22, 0x0201, 9, position), (22, 0x0202, 8, position)])
        sleep.assert_called_once_with(.010)
        self.assertEqual(user32.PostMessageW.argtypes[0], ctypes.wintypes.HWND)

    def test_record_source_selection_is_shared_and_exclusive(self):
        control, waiter = self.start_control()
        self.assertEqual(control.status().record_source, "input")
        control.perform("select_record_monitor")
        waiter.wait_for(lambda s: s.record_source == "monitor")
        self.assertEqual(control.status().record_source, "monitor")
        control.perform("select_record_input")
        control.report("record source selected")
        waiter.wait_for(lambda s: "record source selected" in s.app_status)
        self.assertEqual(control.status().record_source, "input")
        self.assertEqual(control.status().state, "stopped")

    def test_recording_controls_publish_state_and_open_completed_file(self):
        class FakeRecorder:
            def __init__(inner_self, listener):
                inner_self.listener = listener
                inner_self.number = -1
                inner_self.path = ""
                inner_self.state = "stopped"

            def start(inner_self):
                pass

            def shutdown(inner_self):
                pass

            def select_source(inner_self, source):
                pass

            def record(inner_self, source):
                if inner_self.state != "paused":
                    inner_self.number += 1
                    inner_self.path = str(self.tmp_dir / f"recording_{inner_self.number}.mp3")
                    Path(inner_self.path).write_bytes(b"recording")
                inner_self.state = "recording"
                inner_self.listener(slopstream_recorder.RecorderStatus(
                    state="recording", path=inner_self.path,
                ))

            def pause(inner_self):
                inner_self.state = "paused"
                inner_self.listener(slopstream_recorder.RecorderStatus(
                    state="paused", path=inner_self.path,
                ))

            def stop(inner_self):
                inner_self.state = "stopped"
                inner_self.listener(slopstream_recorder.RecorderStatus(
                    state="stopped", path=inner_self.path, successful=True,
                ))

        control, waiter = self.start_control(recorder_factory=FakeRecorder)
        playlist = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data").create_from_files(
            "Mix", [str(self.media)],
        )
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        self.assertEqual(control.status().record_state, "stopped")
        control.perform("record")
        waiter.wait_for(lambda s: s.record_state == "recording")
        control.perform("pause_recording")
        waiter.wait_for(lambda s: s.record_state == "paused")
        control.perform("record")
        waiter.wait_for(lambda s: s.record_state == "recording" and s.record_path.endswith("recording_0.mp3"))
        control.perform("stop_recording")
        waiter.wait_for(lambda s: s.record_state == "stopped" and s.record_successful)
        completed_path = control.status().record_path
        control.perform("done_recording")
        waiter.wait_for(lambda s: (
            s.media_path == completed_path and s.state == "stopped" and not s.record_path
        ))
        self.assertFalse(control.status().record_successful)
        self.assertFalse(control.status().playlist_playback_detached)
        self.assertFalse(control.status().to_dict()["playlist_playback_active"])
        self.assertEqual(control.status().to_dict()["playlist_status_text"], "playing playlist: no list selected")
        control.perform("record")
        control.report("new recording")
        waiter.wait_for(lambda s: "new recording" in s.app_status and s.record_path.endswith("recording_1.mp3"))
        self.assertFalse(control.status().record_successful)

    def test_delete_browse_files_updates_current_media_and_playlist_slots(self):
        control, waiter = self.start_control()
        playlist = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data").create_from_files(
            "Mix", [str(self.media)],
        )
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        control.play()
        waiter.wait_for(lambda s: s.state == "playing")
        completed = threading.Event()
        errors = []
        control.delete_browse_file(
            self.media, "media", lambda error: (errors.append(error), completed.set()),
        )
        waiter.wait_for(lambda s: s.state == "no media")
        self.assertTrue(completed.wait(WAIT_SECONDS))
        self.assertEqual(errors, [""])
        self.assertFalse(self.media.exists())

        second = self.tmp_dir / "second.playlist.json"
        second.write_text('{"name":"Second","files":[]}', encoding="utf-8")
        control.open_playlist(second)
        waiter.wait_for(lambda s: s.playlist_path == str(second))
        completed.clear()
        errors.clear()
        control.delete_browse_file(second, "playlist", lambda error: (
            errors.append(error), completed.set(),
        ))
        self.assertTrue(completed.wait(WAIT_SECONDS))
        self.assertEqual(errors, [""])
        waiter.wait_for(lambda s: not s.playlist_path)
        self.assertFalse(second.exists())
        self.assertFalse(control.status().to_dict()["playlist_playback_active"])
        self.assertEqual(control.status().to_dict()["playlist_status_text"], "playing playlist: no list selected")

    def test_restart_and_navigation_follow_random_run_without_known_durations(self):
        paths = [self.media, self.tmp_dir / "second.mp3", self.tmp_dir / "third.mp3"]
        for path in paths[1:]:
            path.write_bytes(b"media")
        with mock.patch("slopstream_control.probe_duration_seconds", return_value=None), \
                mock.patch("slopstream_control.random.SystemRandom.shuffle", lambda self, values: None):
            control, waiter = self.start_control(duration_seconds=None)
            playlist = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data").create_from_files(
                "Mix", [str(path) for path in paths]
            )
            control.open_playlist(playlist)
            waiter.wait_for(lambda s: s.playlist_path == str(playlist))
            control.perform("random_play")
            control.perform("loop_playlist")
            control.play_playlist(str(playlist))
            waiter.wait_for(lambda s: s.state == "playing" and s.playlist_timeline_visible)
            first = control.status()
            self.assertIsNone(first.playlist_duration_seconds)
            control.perform("prev")
            control.report("checked first boundary")
            waiter.wait_for(lambda s: "checked first boundary" in s.app_status)
            self.assertEqual(control.status().media_id, first.media_id)
            control.perform("next")
            waiter.wait_for(lambda s: s.media_path == str(paths[2]) and s.state == "playing")
            control.pause()
            waiter.wait_for(lambda s: s.media_path == str(paths[2]) and s.state == "paused")
            control.forward_10_seconds()
            waiter.wait_for(lambda s: s.media_path == str(paths[2]) and s.position_seconds >= 10)
            control.perform("restart")
            waiter.wait_for(lambda s: s.media_path == str(paths[2]) and s.state == "paused"
                            and s.position_seconds == 0 and s.seek_revision > 1)
            control.perform("prev")
            waiter.wait_for(lambda s: s.media_path == str(paths[0]) and s.state == "paused"
                            and s.media_id > first.media_id)
            control.perform("next")
            waiter.wait_for(lambda s: s.media_path == str(paths[2]) and s.state == "paused" and s.media_id > 3)
            control.stop()
            waiter.wait_for(lambda s: s.media_path == str(paths[2]) and s.state == "stopped" and s.media_id > 3)
            control.perform("next")
            waiter.wait_for(lambda s: s.media_path == str(paths[1]) and s.state == "stopped")
            last = control.status()
            control.perform("next")
            control.report("checked last boundary")
            waiter.wait_for(lambda s: "checked last boundary" in s.app_status)
            self.assertEqual(control.status().media_id, last.media_id)

    def test_navigation_without_playlist_reports_unavailable(self):
        control, waiter = self.start_control()
        control.forward_10_seconds()
        waiter.wait_for(lambda s: s.position_seconds == 10)
        control.perform("restart")
        waiter.wait_for(lambda s: s.position_seconds == 0 and s.seek_revision > 1)
        control.perform("next")
        waiter.wait_for(lambda s: "Playlist navigation failed: no active playlist entry" in s.app_status)

    def test_playlist_navigation_availability_at_run_boundaries(self):
        control, waiter = self.start_control()
        second = self.tmp_dir / "Second.mp3"
        second.write_bytes(b"second")
        playlist = slopstream_playlist.PlaylistStore(
            self.tmp_dir / "app_data",
        ).create_from_files("Mix", [str(self.media), str(second)])
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        control.play_playlist_entry(str(playlist), control.status().playlist_revision, 0)
        waiter.wait_for(lambda s: s.playlist_timeline_visible and s.playlist_next_available
                        and not s.playlist_previous_available)
        control.next()
        waiter.wait_for(lambda s: s.media_path == str(second)
                        and s.playlist_previous_available and not s.playlist_next_available)
        control.prev()
        waiter.wait_for(lambda s: s.media_path == str(self.media)
                        and s.playlist_next_available and not s.playlist_previous_available)

    def test_navigation_distinguishes_duplicates_and_skips_removed_history(self):
        last = self.tmp_dir / "last.mp3"
        last.write_bytes(b"last")
        control, waiter = self.start_control()
        playlist = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data").create_from_files(
            "Mix", [str(self.media), str(self.media), str(last)]
        )
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        control.play_playlist(str(playlist))
        waiter.wait_for(lambda s: s.state == "playing" and s.playlist_timeline_visible)
        first_id = control.status().media_id
        control.perform("next")
        waiter.wait_for(lambda s: s.media_path == str(self.media) and s.media_id > first_id
                        and s.playlist_timeline_visible)
        current = control.status()
        control.remove_playlist_entry(str(playlist), current.playlist_revision, 0)
        waiter.wait_for(lambda s: s.playlist_files == (str(self.media), str(last)))
        control.perform("prev")
        control.report("removed history checked")
        waiter.wait_for(lambda s: "removed history checked" in s.app_status)
        self.assertEqual(control.status().media_id, current.media_id)
        control.perform("next")
        waiter.wait_for(lambda s: s.media_path == str(last) and s.state == "playing")
        control.perform("prev")
        waiter.wait_for(lambda s: s.media_path == str(self.media) and s.media_id > current.media_id
                        and s.state == "playing")

    def test_absolute_timeline_seek_preserves_state_and_follows_run_order(self):
        paths = [self.media, self.tmp_dir / "second.mp3", self.tmp_dir / "third.mp3"]
        for path in paths[1:]:
            path.write_bytes(b"media")
        with mock.patch("slopstream_control.probe_duration_seconds", return_value=60):
            control, waiter = self.start_control(duration_seconds=60)
            playlist = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data").create_from_files(
                "Mix", [str(path) for path in paths]
            )
            control.open_playlist(playlist)
            waiter.wait_for(lambda s: s.playlist_path == str(playlist))
            control.play_playlist(str(playlist))
            waiter.wait_for(lambda s: s.state == "playing" and s.playlist_duration_seconds == 180)
            status = control.status()
            control.seek_media(3.5, status.media_id)
            waiter.wait_for(lambda s: s.media_id == status.media_id and s.seek_revision > 0
                            and s.position_seconds >= 3.5)
            control.pause()
            waiter.wait_for(lambda s: s.state == "paused" and s.media_id == status.media_id)
            current = control.status()
            control.seek_playlist(135, current.media_id, current.playback_request_id)
            waiter.wait_for(lambda s: s.media_path == str(paths[2]) and s.state == "paused"
                            and s.position_seconds == 15 and s.playlist_position_base_seconds == 120
                            and s.seek_revision > 0)
            current = control.status()
            control.seek_playlist(30, current.media_id, current.playback_request_id)
            waiter.wait_for(lambda s: s.media_path == str(paths[0]) and s.state == "paused"
                            and s.position_seconds == 30 and s.playlist_position_base_seconds == 0)
            control.play()
            waiter.wait_for(lambda s: s.media_path == str(paths[0]) and s.state == "playing" and s.media_id > 2)
            current = control.status()
            control.seek_media(60, current.media_id)
            waiter.wait_for(lambda s: s.media_path == str(paths[1]) and s.state == "playing")

    def test_playlist_seek_rejects_unknown_duration_and_removed_history(self):
        second = self.tmp_dir / "second.mp3"
        second.write_bytes(b"second")
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def probe(path):
            started.set()
            if not release.wait(WAIT_SECONDS):
                raise TimeoutError("duration probe was not released")
            return 60

        with mock.patch("slopstream_control.probe_duration_seconds", side_effect=probe):
            control, waiter = self.start_control(duration_seconds=60)
            playlist = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data").create_from_files(
                "Mix", [str(self.media), str(second)]
            )
            control.open_playlist(playlist)
            waiter.wait_for(lambda s: s.playlist_path == str(playlist))
            control.play_playlist(str(playlist))
            waiter.wait_for(lambda s: s.state == "playing" and s.playlist_timeline_visible)
            self.assertTrue(started.wait(WAIT_SECONDS))
            current = control.status()
            control.seek_playlist(70, current.media_id, current.playback_request_id)
            waiter.wait_for(lambda s: "playlist or duration changed" in s.app_status)
            self.assertEqual(control.status().media_path, str(self.media))
            release.set()
            waiter.wait_for(lambda s: s.playlist_duration_seconds == 120)
            current = control.status()
            control.seek_playlist(75, current.media_id, current.playback_request_id)
            waiter.wait_for(lambda s: s.media_path == str(second) and s.state == "playing")
            current = control.status()
            control.remove_playlist_entry(str(playlist), current.playlist_revision, 0)
            waiter.wait_for(lambda s: s.playlist_files == (str(second),))
            current = control.status()
            control.seek_playlist(30, current.media_id, current.playback_request_id)
            waiter.wait_for(lambda s: "entry was removed" in s.app_status)
            self.assertEqual(control.status().media_path, str(second))

    def test_playlist_timeline_is_async_and_follows_random_play_order(self):
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        paths = [self.media, self.tmp_dir / "Second.mp3", self.tmp_dir / "Third.mp3"]
        for path in paths[1:]:
            path.write_bytes(b"media")
        lengths = {str(path): seconds for path, seconds in zip(paths, (10.0, 20.0, 30.0))}

        def probe(path):
            started.set()
            if not release.wait(WAIT_SECONDS):
                raise TimeoutError("duration probe was not released")
            return lengths[str(path)]

        with mock.patch("slopstream_control.probe_duration_seconds", side_effect=probe), \
                mock.patch("slopstream_control.random.SystemRandom.shuffle", lambda self, values: None):
            control, waiter = self.start_control(duration_seconds=None)
            store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
            playlist = store.create_from_files("Mix", [str(path) for path in paths])
            control.open_playlist(playlist)
            waiter.wait_for(lambda s: s.playlist_path == str(playlist))
            control.perform("random_play")
            control.play_playlist_entry(str(playlist), control.status().playlist_revision, 1)
            waiter.wait_for(lambda s: s.state == "playing" and s.media_id == 2 and s.playlist_timeline_visible)
            self.assertTrue(started.wait(WAIT_SECONDS))
            self.assertIsNone(control.status().playlist_duration_seconds)
            self.assertEqual(control.status().playlist_position_base_seconds, 0)
            release.set()
            waiter.wait_for(lambda s: s.media_id == 2 and s.playlist_duration_seconds == 60)
            control.media_finished(2)
            waiter.wait_for(lambda s: s.media_id == 3 and s.state == "playing" and
                            s.playlist_position_base_seconds == 20)
            self.assertEqual(control.status().media_path, str(paths[2]))
            self.assertEqual(control.status().playlist_duration_seconds, 60)
            control.media_finished(3)
            waiter.wait_for(lambda s: s.media_id == 4 and s.state == "playing" and
                            s.playlist_position_base_seconds == 50)
            self.assertEqual(control.status().media_path, str(paths[0]))
            control.media_finished(4)
            waiter.wait_for(lambda s: s.media_id == 4 and s.message == "finished" and
                            s.playlist_position_base_seconds == 60)

    def test_playlist_timeline_starts_at_selected_entry_and_wraps_with_loop(self):
        paths = [self.media, self.tmp_dir / "Second.mp3", self.tmp_dir / "Third.mp3"]
        for path in paths[1:]:
            path.write_bytes(b"media")
        lengths = {str(path): seconds for path, seconds in zip(paths, (10.0, 20.0, 30.0))}
        with mock.patch("slopstream_control.probe_duration_seconds", side_effect=lambda path: lengths[str(path)]):
            control, waiter = self.start_control(duration_seconds=None)
            store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
            playlist = store.create_from_files("Mix", [str(path) for path in paths])
            control.open_playlist(playlist)
            waiter.wait_for(lambda s: s.playlist_path == str(playlist))
            control.perform("loop_playlist")
            control.play_playlist_entry(str(playlist), control.status().playlist_revision, 1)
            waiter.wait_for(lambda s: s.state == "playing" and s.media_id == 2 and s.playlist_duration_seconds == 50)
            control.media_finished(2)
            waiter.wait_for(lambda s: s.state == "playing" and s.media_id == 3 and
                            s.playlist_position_base_seconds == 20)
            control.media_finished(3)
            waiter.wait_for(lambda s: s.state == "playing" and s.media_id == 4 and
                            s.playlist_position_base_seconds == 0 and s.playlist_duration_seconds == 60)
            control.open_and_play(self.media)
            waiter.wait_for(lambda s: s.state == "playing" and s.media_id == 5)
            self.assertFalse(control.status().playlist_timeline_visible)

    def test_playlist_timeline_discards_results_from_an_old_playlist(self):
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        second_media = self.tmp_dir / "Second.mp3"
        second_media.write_bytes(b"second")

        def probe(path):
            if path == self.media:
                started.set()
                if not release.wait(WAIT_SECONDS):
                    raise TimeoutError("duration probe was not released")
                return 100.0
            return 25.0

        with mock.patch("slopstream_control.probe_duration_seconds", side_effect=probe):
            control, waiter = self.start_control(duration_seconds=None)
            store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
            first = store.create("First", str(self.media))
            second = store.create("Second", str(second_media))
            control.open_playlist(first)
            control.play_playlist(str(first))
            waiter.wait_for(lambda s: s.state == "playing" and s.media_id == 2 and s.playlist_timeline_visible)
            self.assertTrue(started.wait(WAIT_SECONDS))
            control.open_playlist(second)
            control.play_playlist(str(second))
            waiter.wait_for(lambda s: s.state == "playing" and s.media_id == 3 and s.playlist_timeline_visible)
            self.assertIsNone(control.status().playlist_duration_seconds)
            release.set()
            waiter.wait_for(lambda s: s.media_id == 3 and s.playlist_duration_seconds == 25)
            self.assertEqual(control.status().playlist_position_base_seconds, 0)

    def test_unknown_playlist_entry_duration_keeps_total_and_later_position_unknown(self):
        second = self.tmp_dir / "Second.mp3"
        second.write_bytes(b"second")
        probed = threading.Event()

        def probe(path):
            if path == second:
                probed.set()
                return 20.0
            return None

        with mock.patch("slopstream_control.probe_duration_seconds", side_effect=probe):
            control, waiter = self.start_control(duration_seconds=None)
            store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
            playlist = store.create_from_files("Mix", [str(self.media), str(second)])
            control.open_playlist(playlist)
            control.play_playlist(str(playlist))
            waiter.wait_for(lambda s: s.state == "playing" and s.media_id == 2 and s.playlist_timeline_visible)
            self.assertTrue(probed.wait(WAIT_SECONDS))
            control.media_finished(2)
            waiter.wait_for(lambda s: s.state == "playing" and s.media_id == 3)
            self.assertIsNone(control.status().playlist_duration_seconds)
            self.assertIsNone(control.status().playlist_position_base_seconds)
            self.assertIsNone(control.status().to_dict()["playlist_position_seconds"])

    def test_playlist_duration_calculation_status_tracks_pending_probes(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def probe(path):
            started.set()
            release.wait(WAIT_SECONDS)
            return 60

        with mock.patch("slopstream_control.probe_duration_seconds", side_effect=probe):
            control, waiter = self.start_control(duration_seconds=60)
            playlist = slopstream_playlist.PlaylistStore(
                self.tmp_dir / "app_data",
            ).create_from_files("Mix", [str(self.media), str(self.media)])
            control.open_playlist(playlist)
            waiter.wait_for(lambda s: s.playlist_path == str(playlist))
            control.play_playlist(str(playlist))
            self.assertTrue(started.wait(WAIT_SECONDS))
            waiter.wait_for(lambda s: s.playlist_duration_calculating)
            release.set()
            waiter.wait_for(lambda s: not s.playlist_duration_calculating)

    def test_seek_clamps_and_preserves_playback_state(self):
        control, waiter = self.start_control(duration_seconds=25.0)
        control.forward_10_seconds()
        waiter.wait_for(lambda s: s.state == "stopped" and s.position_seconds == 10.0)
        with waiter._condition:
            history_start = len(waiter.history)
        control.back_10_seconds()
        with waiter._condition:
            self.assertTrue(waiter._condition.wait_for(
                lambda: any(s.state == "stopped" and s.position_seconds == 0.0
                            for s in waiter.history[history_start:]), WAIT_SECONDS))
        control.play()
        waiter.wait_for(lambda s: s.state == "playing")
        control.pause()
        waiter.wait_for(lambda s: s.state == "paused")
        control.forward_10_seconds()
        waiter.wait_for(lambda s: s.state == "paused" and s.position_seconds >= 10)
        control.forward_10_seconds()
        control.forward_10_seconds()
        waiter.wait_for(lambda s: s.state == "paused" and s.position_seconds == 25.0)
        control.play()
        waiter.wait_for(lambda s: s.message == "finished")
        self.assertEqual(control.status().state, "stopped")

    def test_seek_updates_desktop_and_finishes_at_end_while_playing(self):
        events = slopstream_backend.BackendEvents(report=mock.Mock(), post=mock.Mock())
        backend = make_backend_class(25.0)(events, 640, 480)
        backend.open(self.media)
        backend.set_desktop_output(True)
        with mock.patch.object(backend, "_start_desktop", return_value="") as start, \
                mock.patch.object(backend, "_stop_desktop") as stop:
            backend.play()
            backend.seek_relative_seconds(10)
            self.assertEqual(start.call_count, 2)
            self.assertGreaterEqual(backend.position_seconds(), 10)
            backend.pause()
            backend.seek_relative_seconds(-10)
            self.assertEqual(start.call_count, 2)
            backend.play()
            self.assertEqual(start.call_count, 3)
            backend.seek_relative_seconds(30)
            self.assertEqual(backend._state, slopstream_common.STATE_STOPPED)
            self.assertEqual(events.report.call_args.args[1], "finished")
            self.assertGreaterEqual(stop.call_count, 3)

    def test_seek_with_unknown_duration_does_not_invent_an_end(self):
        control, waiter = self.start_control(duration_seconds=None)
        control.forward_10_seconds()
        waiter.wait_for(lambda s: s.position_seconds == 10 and s.duration_seconds is None)
        self.assertEqual(control.status().state, "stopped")

    def test_seek_to_end_while_playing_honors_loop_song(self):
        control, waiter = self.start_control(duration_seconds=25)
        control.perform("loop_song")
        control.play()
        waiter.wait_for(lambda s: s.loop_song and s.state == "playing")
        for _ in range(3):
            control.forward_10_seconds()
        with waiter._condition:
            self.assertTrue(waiter._condition.wait_for(
                lambda: any(s.message == "finished" for s in waiter.history)
                and waiter.history[-1].state == "playing" and waiter.history[-1].position_seconds < 1,
                WAIT_SECONDS))

    def test_loop_song_repeats_standalone_and_takes_priority_over_playlist_loop(self):
        control, waiter = self.start_control(duration_seconds=None)
        control.perform("loop_song")
        control.play()
        waiter.wait_for(lambda s: s.loop_song and s.state == "playing")
        control.media_finished(1)
        waiter.wait_for(lambda s: sum(h.state == "playing" and h.media_id == 1 for h in waiter.history) >= 2)
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        playlist = store.create_from_files("Mix", [str(self.media), str(self.media)])
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        control.perform("loop_playlist")
        control.play_playlist(str(playlist))
        waiter.wait_for(lambda s: s.state == "playing" and s.media_id == 2 and s.loop_playlist)
        control.media_finished(2)
        waiter.wait_for(lambda s: sum(h.state == "playing" and h.media_id == 2 for h in waiter.history) >= 2)
        self.assertEqual(control.status().media_id, 2)
        control.perform("loop_song")
        waiter.wait_for(lambda s: not s.loop_song and s.loop_playlist)
        control.media_finished(2)
        waiter.wait_for(lambda s: s.state == "playing" and s.media_id == 3)
        control.media_finished(3)
        waiter.wait_for(lambda s: s.state == "playing" and s.media_id == 4)
        self.assertEqual(store.read(playlist)["files"], [str(self.media), str(self.media)])

    def test_random_play_shuffles_once_per_cycle_without_changing_playlist(self):
        control, waiter = self.start_control(duration_seconds=None)
        files = [self.media, self.tmp_dir / "Second.mp3", self.tmp_dir / "Third.mp3"]
        for path in files[1:]:
            path.write_bytes(b"media")
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        playlist = store.create_from_files("Mix", [str(path) for path in files])
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        control.perform("random_play")
        waiter.wait_for(lambda s: s.random_play)
        with mock.patch("slopstream_control.random.SystemRandom.shuffle", lambda self, values: None):
            control.play_playlist_entry(str(playlist), control.status().playlist_revision, 1)
            waiter.wait_for(lambda s: s.state == "playing" and s.media_id == 2)
            for old_id, expected in ((2, files[2]), (3, files[0])):
                control.media_finished(old_id)
                waiter.wait_for(lambda s: s.state == "playing" and s.media_id == old_id + 1)
                self.assertEqual(control.status().media_path, str(expected))
            control.media_finished(4)
            waiter.wait_for(lambda s: s.state == "stopped" and s.media_id == 4 and s.message == "finished")
            control.perform("loop_playlist")
            control.play_playlist(str(playlist))
            waiter.wait_for(lambda s: s.state == "playing" and s.media_id == 5 and s.loop_playlist)
            for media_id in (5, 6, 7):
                control.media_finished(media_id)
                waiter.wait_for(lambda s: s.state == "playing" and s.media_id == media_id + 1)
        self.assertEqual(store.read(playlist)["files"], [str(path) for path in files])

    def test_removing_playing_playlist_clears_playing_slot(self):
        control, waiter = self.start_control(duration_seconds=None)
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        playlist = store.create("Mix", str(self.media))
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        control.perform("loop_song")
        control.play_playlist(str(playlist))
        waiter.wait_for(lambda s: s.state == "playing" and s.media_id == 2 and s.loop_song)
        control.remove_playlist(str(playlist))
        waiter.wait_for(lambda s: not s.playlist_path and s.state == "playing" and s.media_id == 2)
        control.media_finished(2)
        control.report("finished checked")
        waiter.wait_for(lambda s: "finished checked" in s.app_status)
        self.assertFalse(control.status().playing_playlist_path)

    def test_stale_finish_does_not_restart_song_that_is_still_playing(self):
        control, waiter = self.start_control(duration_seconds=None)
        control.perform("loop_song")
        control.play()
        waiter.wait_for(lambda s: s.loop_song and s.state == "playing")
        old_status = control.status()
        with mock.patch.object(control._player, "play") as play:
            control._player_status_changed(dataclasses.replace(old_status, state="stopped", message="finished"))
            control.report("stale finish checked")
            waiter.wait_for(lambda s: "stale finish checked" in s.app_status)
            play.assert_not_called()

    def test_random_play_tracks_remaining_entries_after_removal_and_append(self):
        control, waiter = self.start_control(duration_seconds=None)
        second, third = self.tmp_dir / "Second.mp3", self.tmp_dir / "Third.mp3"
        second.write_bytes(b"second")
        third.write_bytes(b"third")
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        playlist = store.create_from_files("Mix", [str(self.media), str(second), str(third)])
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        control.perform("random_play")
        waiter.wait_for(lambda s: s.random_play)
        with mock.patch("slopstream_control.random.SystemRandom.shuffle", lambda self, values: None):
            control.play_playlist_entry(str(playlist), control.status().playlist_revision, 1)
            waiter.wait_for(lambda s: s.state == "playing" and s.media_id == 2)
            control.remove_playlist_entry(str(playlist), control.status().playlist_revision, 0)
            waiter.wait_for(lambda s: s.playlist_files == (str(second), str(third)))
            control.add_to_playlist()
            waiter.wait_for(lambda s: s.playlist_files == (str(second), str(third), str(second)))
            control.media_finished(2)
            waiter.wait_for(lambda s: s.state == "playing" and s.media_id == 3)
            self.assertEqual(control.status().media_path, str(second))
            control.media_finished(3)
            waiter.wait_for(lambda s: s.state == "playing" and s.media_id == 4)
            self.assertEqual(control.status().media_path, str(third))
            control.media_finished(4)
            waiter.wait_for(lambda s: s.state == "stopped" and s.media_id == 4 and s.message == "finished")

    def test_play_playlist_keeps_showing_slot_and_starts_first_entry(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        previous = store.create("Previous", str(self.media))
        selected = store.create("Selected", str(self.media))
        control.open_playlist(previous)
        waiter.wait_for(lambda s: s.playlist_path == str(previous))
        control.play_playlist(str(selected))
        waiter.wait_for(lambda s: s.playing_playlist_path == str(selected) and s.state == "playing")
        status = control.status()
        self.assertEqual(status.playlist_path, str(previous))
        self.assertIsNone(status.playlist_a)
        self.assertEqual(status.to_dict()["playlist_status_text"], "playing playlist: Selected")

    def test_selecting_showing_playlist_keeps_unrelated_playback(self):
        control, waiter = self.start_control()
        playlist = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data").create(
            "Mix", str(self.media),
        )
        control.play()
        waiter.wait_for(lambda s: s.state == "playing")
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist) and s.state == "playing")
        self.assertEqual(control.status().media_path, str(self.media))
        self.assertFalse(control.status().playing_playlist_path)

    def test_selecting_playlist_stops_play_already_queued_on_player(self):
        control, waiter = self.start_control()
        playlist = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data").create(
            "Mix", str(self.media),
        )
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        backend = control._player._backend
        original_play = backend.play

        def delayed_play():
            started.set()
            if not release.wait(WAIT_SECONDS):
                raise TimeoutError("play was not released")
            original_play()

        with mock.patch.object(backend, "play", side_effect=delayed_play):
            control.play()
            self.assertTrue(started.wait(WAIT_SECONDS))
            control.open_playlist(playlist)
            control.report("playlist selected")
            waiter.wait_for(lambda s: "playlist selected" in s.app_status)
            release.set()
            waiter.wait_for(lambda s: s.playlist_path == str(playlist) and s.state == "playing")
            waiter.wait_for(lambda s: s.playlist_path == str(playlist) and s.state == "playing"
                            and "playlist selected" in s.app_status)

    def test_selecting_same_current_playlist_does_not_stop_playback(self):
        control, waiter = self.start_control()
        playlist = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data").create(
            "Mix", str(self.media),
        )
        control.open_playlist(playlist)
        control.play_playlist(str(playlist))
        waiter.wait_for(lambda s: s.playlist_path == str(playlist) and s.state == "playing")
        control.open_playlist(playlist)
        control.report("same playlist selected")
        waiter.wait_for(lambda s: "same playlist selected" in s.app_status)
        self.assertEqual(control.status().state, "playing")

    def test_stopping_for_playlist_change_with_no_open_media_has_no_error(self):
        reports = mock.Mock()
        player = slopstream_player.MediaPlayer(reports)
        player.start()
        self.addCleanup(player.shutdown)
        completed = threading.Event()
        player.stop_if_open(completed.set)
        self.assertTrue(completed.wait(WAIT_SECONDS))
        reports.assert_not_called()

    def test_creating_showing_playlist_keeps_playing_media(self):
        control, waiter = self.start_control()
        control.play()
        waiter.wait_for(lambda s: s.state == "playing")
        control.add_to_playlist()
        waiter.wait_for(lambda s: s.playlist_path and s.state == "playing")
        self.assertEqual(control.status().playlist_files, (str(self.media),))
        self.assertEqual(control.status().media_path, str(self.media))

    def test_remove_showing_playing_playlist_promotes_slots_without_stopping_media(self):
        control, waiter = self.start_control(duration_seconds=0.4)
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        first = store.create("First", str(self.media))
        second = store.create("Second", str(self.media))
        third = store.create_from_files("Third", [str(self.media), str(self.media)])
        for path in (first, second, third):
            control.open_playlist(path)
        waiter.wait_for(lambda s: s.playlist_path == str(third) and s.playlist_b == (str(first), "First"))
        control.play_playlist(str(third))
        waiter.wait_for(lambda s: s.state == "playing" and s.media_id > 1)
        control.remove_playlist(str(third))
        waiter.wait_for(lambda s: s.playlist_path == str(second) and s.state == "playing"
                        and s.playlist_a == (str(first), "First")
                        and ("Third", str(third)) not in s.playlists)
        status = control.status()
        self.assertIsNone(status.playlist_b)
        self.assertEqual(status.state, "playing")
        self.assertEqual(status.to_dict()["playlist_status_text"], "playing playlist: no list selected")
        self.assertFalse(third.exists())
        self.assertTrue(self.media.exists())
        self.assertNotIn(("Third", str(third)), status.playlists)
        self.assertEqual(control.status().media_id, 2)

    def test_remove_playlist_clears_duplicate_slots_and_promotes_remaining(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        first = store.create("First", str(self.media))
        second = store.create("Second", str(self.media))
        control.open_playlist(first)
        control.open_playlist(second)
        control.open_playlist(first)
        control.open_playlist(second)
        waiter.wait_for(lambda s: s.playlist_path == str(second) and s.playlist_b == (str(second), "Second"))
        control.remove_playlist(str(second))
        waiter.wait_for(lambda s: s.playlist_path == str(first) and s.playlist_a is None and s.playlist_b is None
                        and ("Second", str(second)) not in s.playlists)
        self.assertFalse(second.exists())
        control.remove_playlist(str(first))
        control.report("removed final playlist")
        waiter.wait_for(lambda s: "removed final playlist" in s.app_status)
        self.assertFalse(control.status().playlist_path)
        self.assertEqual(control.status().playlists, ())
        self.assertFalse(first.exists())

    def test_clear_playlist_slots_preserves_lists_and_playback(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        first = store.create("First", str(self.media))
        second = store.create("Second", str(self.media))
        third = store.create("Third", str(self.media))
        for playlist in (first, second, third):
            control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(third)
                        and s.playlist_a == (str(second), "Second")
                        and s.playlist_b == (str(first), "First"))
        control.play_playlist(str(third))
        waiter.wait_for(lambda s: s.state == "playing" and s.media_id > 1)

        control.clear_a_playlist_slot()
        control.clear_b_playlist_slot()
        waiter.wait_for(lambda s: s.playlist_a is None and s.playlist_b is None)
        self.assertEqual(control.status().playlist_path, str(third))
        self.assertEqual(control.status().state, "playing")

        control.clear_current_playlist_slot()
        waiter.wait_for(lambda s: not s.playlist_path and s.state == "playing" and s.media_id > 1)
        self.assertEqual(control.status().playing_playlist_path, str(third))
        self.assertEqual(control.status().media_path, str(self.media))
        self.assertTrue(all(playlist.exists() for playlist in (first, second, third)))
        self.assertEqual({path for _, path in control.status().playlists},
                         {str(first), str(second), str(third)})

    def test_clear_showing_playlist_slot_keeps_unrelated_media(self):
        control, waiter = self.start_control()
        playlist = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data").create(
            "Mix", str(self.media),
        )
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        control.play()
        waiter.wait_for(lambda s: s.playlist_path == str(playlist) and s.state == "playing")
        control.clear_current_playlist_slot()
        control.report("current slot cleared")
        waiter.wait_for(lambda s: "current slot cleared" in s.app_status and not s.playlist_path
                        and s.state == "playing")
        self.assertEqual(control.status().state, "playing")
        self.assertEqual(control.status().media_path, str(self.media))
        self.assertTrue(playlist.exists())
        self.assertTrue(self.media.exists())

    def test_set_playlist_slots_from_playlist_path(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        current = store.create("Current", str(self.media))
        selected = store.create("Selected", str(self.media))
        control.open_playlist(current)
        control.play_playlist(str(current))
        waiter.wait_for(lambda s: s.playlist_path == str(current) and s.state == "playing")

        control.set_playlist_slot("a", str(selected))
        control.set_playlist_slot("b", str(selected))
        waiter.wait_for(lambda s: s.playlist_a == (str(selected), "Selected")
                        and s.playlist_b == (str(selected), "Selected"))
        self.assertEqual(control.status().playlist_path, str(current))
        self.assertEqual(control.status().state, "playing")

        control.set_playlist_slot("current", str(selected))
        waiter.wait_for(lambda s: s.playlist_path == str(selected) and s.state == "playing"
                        and s.playing_playlist_path == str(current))
        self.assertEqual(control.status().to_dict()["playlist_status_text"], "playing playlist: Current")
        self.assertTrue(current.exists())
        self.assertTrue(selected.exists())

    def test_setting_same_showing_playlist_keeps_playback(self):
        control, waiter = self.start_control()
        playlist = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data").create(
            "Mix", str(self.media),
        )
        control.open_playlist(playlist)
        control.play_playlist(str(playlist))
        waiter.wait_for(lambda s: s.playlist_path == str(playlist) and s.state == "playing")
        control.set_playlist_slot("current", str(playlist))
        waiter.wait_for(lambda s: s.playlist_path == str(playlist) and s.state == "playing")
        self.assertFalse(control.status().playlist_playback_detached)
        self.assertEqual(control.status().to_dict()["playlist_status_text"], "playing playlist: Mix")

    def test_append_a_to_showing_creates_or_updates_playlist(self):
        control, waiter = self.start_control()
        second = self.tmp_dir / "Second.mp3"
        second.write_bytes(b"second")
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        a = store.create_from_files("A list", [str(second)])
        control.set_playlist_slot("a", str(a))
        waiter.wait_for(lambda s: s.playlist_a == (str(a), "A list"))

        control.append_a_to_showing()
        waiter.wait_for(lambda s: s.playlist_path and s.playlist_name == "unnamed"
                        and s.playlist_files == (str(second),))
        created = Path(control.status().playlist_path)
        self.assertEqual(store.read(created)["files"], [str(second)])
        self.assertEqual(control.status().playlist_a, (str(a), "A list"))

        original = store.create("Original", str(self.media))
        control.open_playlist(original)
        waiter.wait_for(lambda s: s.playlist_path == str(original))
        control.set_playlist_slot("a", str(a))
        waiter.wait_for(lambda s: s.playlist_a == (str(a), "A list"))
        control.append_a_to_showing()
        waiter.wait_for(lambda s: s.playlist_files == (str(self.media), str(second)))
        self.assertEqual(store.read(original)["files"], [str(self.media), str(second)])
        self.assertEqual(control.status().playlist_a, (str(a), "A list"))

    def test_append_empty_a_to_empty_showing_creates_empty_playlist(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        a = store.create_from_files("Empty A", [])
        control.set_playlist_slot("a", str(a))
        waiter.wait_for(lambda s: s.playlist_a == (str(a), "Empty A"))
        control.append_a_to_showing()
        waiter.wait_for(lambda s: s.playlist_path and s.playlist_name == "unnamed")
        self.assertEqual(store.read(Path(control.status().playlist_path))["files"], [])

    def test_swap_playlist_slots_changes_showing_without_stopping_playback(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        other_media = self.tmp_dir / "Other.mp3"
        other_media.write_bytes(b"other")
        first = store.create("First", str(other_media))
        second = store.create("Second", str(other_media))
        third = store.create("Third", str(self.media))
        for playlist in (first, second, third):
            control.open_playlist(playlist)
        control.play_playlist(str(third))
        waiter.wait_for(lambda s: s.playlist_path == str(third) and s.state == "playing")
        media_id = control.status().media_id

        control.swap_current_and_a()
        waiter.wait_for(lambda s: s.playlist_path == str(second) and s.state == "playing"
                        and s.playlist_a == (str(third), "Third"))
        status = control.status()
        self.assertEqual(status.playlist_files, (str(other_media),))
        self.assertTrue(status.playlist_revision)
        self.assertEqual((status.state, status.media_path, status.media_id), ("playing", str(self.media), media_id))
        self.assertEqual(status.playing_playlist_path, str(third))

        control.report("playing after first swap")
        control.play()
        waiter.wait_for(lambda s: s.playlist_path == str(second) and s.state == "playing"
                        and "playing after first swap" in s.app_status)
        control.swap_current_and_b()
        waiter.wait_for(lambda s: s.playlist_path == str(first) and s.state == "playing"
                        and s.playlist_b == (str(second), "Second"))
        control.report("playing after second swap")
        control.play()
        waiter.wait_for(lambda s: s.playlist_path == str(first) and s.state == "playing"
                        and "playing after second swap" in s.app_status)
        control.swap_a_and_b()
        waiter.wait_for(lambda s: s.playlist_a == (str(second), "Second") and s.playlist_b == (str(third), "Third"))
        self.assertEqual(control.status().playlist_path, str(first))
        self.assertEqual((control.status().state, control.status().media_id), ("playing", media_id))
        self.assertTrue(all(path.exists() for path in (first, second, third)))

    def test_swap_with_empty_showing_slot_keeps_playback(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        playlist = store.create("Mix", str(self.media))
        control.open_playlist(playlist)
        control.play_playlist(str(playlist))
        waiter.wait_for(lambda s: s.playlist_path == str(playlist) and s.state == "playing")
        media_id = control.status().media_id
        control.swap_current_and_a()
        waiter.wait_for(lambda s: not s.playlist_path and s.state == "playing"
                        and s.playlist_a == (str(playlist), "Mix"))
        self.assertEqual((control.status().state, control.status().media_id), ("playing", media_id))
        control.report("playing after empty swap")
        control.play()
        waiter.wait_for(lambda s: not s.playlist_path and s.state == "playing"
                        and "playing after empty swap" in s.app_status)
        control.swap_a_and_b()
        waiter.wait_for(lambda s: s.playlist_a is None and s.playlist_b == (str(playlist), "Mix"))
        self.assertEqual(control.status().state, "playing")
        control.swap_current_and_b()
        control.report("swap complete")
        waiter.wait_for(lambda s: s.playlist_path == str(playlist) and s.state == "playing"
                        and s.playlist_b is None and "swap complete" in s.app_status)
        status = control.status()
        self.assertEqual((status.playlist_path, status.playlist_a, status.playlist_b), (str(playlist), None, None))
        self.assertEqual((status.state, status.media_id), ("playing", media_id))

    def test_swap_with_unavailable_playlist_leaves_slots_unchanged(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        first = store.create("First", str(self.media))
        second = store.create("Second", str(self.media))
        control.open_playlist(first)
        control.open_playlist(second)
        waiter.wait_for(lambda s: s.playlist_path == str(second) and s.playlist_a == (str(first), "First"))
        first.unlink()
        control.swap_current_and_a()
        waiter.wait_for(lambda s: "Playlist action failed" in s.app_status)
        self.assertEqual((control.status().playlist_path, control.status().playlist_a),
                         (str(second), (str(first), "First")))

    def test_swapping_identical_current_playlist_does_not_stop_playback(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        first = store.create("First", str(self.media))
        second = store.create("Second", str(self.media))
        control.open_playlist(first)
        control.open_playlist(second)
        control.open_playlist(first)
        control.open_playlist(second)
        control.play_playlist(str(second))
        waiter.wait_for(lambda s: s.playlist_path == str(second) and s.state == "playing"
                        and s.playlist_b == (str(second), "Second"))
        control.swap_current_and_b()
        control.report("same playlist swapped")
        waiter.wait_for(lambda s: "same playlist swapped" in s.app_status)
        self.assertEqual(control.status().state, "playing")
        self.assertTrue(control.status().to_dict()["playlist_playback_active"])

    def test_swap_back_loads_changed_playlist(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        playlist = store.create("Mix", str(self.media))
        control.open_playlist(playlist)
        control.play_playlist(str(playlist))
        waiter.wait_for(lambda s: s.playlist_path == str(playlist) and s.state == "playing")
        control.swap_current_and_a()
        waiter.wait_for(lambda s: not s.playlist_path and s.state == "playing"
                        and s.playlist_a == (str(playlist), "Mix"))
        store.append(playlist, str(self.media))
        control.swap_current_and_a()
        waiter.wait_for(lambda s: s.playlist_path == str(playlist)
                        and s.playlist_files == (str(self.media), str(self.media)))
        self.assertEqual(control.status().playlist_files, (str(self.media), str(self.media)))
        self.assertEqual(control.status().state, "playing")

    def test_remove_selected_playlist_and_failed_remove_keep_other_slots(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        first = store.create("First", str(self.media))
        second = store.create("Second", str(self.media))
        third = store.create("Third", str(self.media))
        control.open_playlist(first)
        control.open_playlist(second)
        control.open_playlist(third)
        waiter.wait_for(lambda s: s.playlist_path == str(third) and s.playlist_b == (str(first), "First"))
        with mock.patch.object(control._playlist_store, "remove", side_effect=OSError("cannot delete")):
            control.remove_playlist(str(second))
            waiter.wait_for(lambda s: "cannot delete" in s.app_status)
        self.assertEqual(control.status().playlist_a, (str(second), "Second"))
        self.assertTrue(second.exists())
        control.remove_playlist(str(second))
        waiter.wait_for(lambda s: s.playlist_path == str(third) and s.playlist_a == (str(first), "First")
                        and s.playlist_b is None)
        self.assertFalse(second.exists())
        self.assertTrue(third.exists())

    def test_removing_b_playlist_does_not_stop_playback(self):
        control, waiter = self.start_control(duration_seconds=None)
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        first = store.create_from_files("First", [str(self.media), str(self.media)])
        second = store.create("Second", str(self.media))
        third = store.create("Third", str(self.media))
        control.open_playlist(first)
        control.play_playlist(str(first))
        waiter.wait_for(lambda s: s.state == "playing" and s.media_id > 1)
        control.open_playlist(second)
        control.open_playlist(third)
        waiter.wait_for(lambda s: s.playlist_path == str(third) and s.state == "playing"
                        and s.playlist_b == (str(first), "First"))
        control.report("playing before B removal")
        control.play()
        waiter.wait_for(lambda s: s.playlist_path == str(third) and s.state == "playing"
                        and "playing before B removal" in s.app_status)
        control.remove_playlist(str(first))
        waiter.wait_for(lambda s: s.playlist_path == str(third) and s.playlist_b is None
                        and ("First", str(first)) not in s.playlists)
        self.assertEqual(control.status().playlist_a, (str(second), "Second"))
        self.assertEqual(control.status().state, "playing")
        control.media_finished(2)
        waiter.wait_for(lambda s: s.state == "stopped" and s.message == "finished" and s.media_id > 1)
        self.assertEqual(control.status().media_id, 2)

    def test_remove_current_fails_before_deletion_if_promotion_cannot_be_read(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        first = store.create("First", str(self.media))
        second = store.create("Second", str(self.media))
        control.open_playlist(first)
        control.open_playlist(second)
        waiter.wait_for(lambda s: s.playlist_path == str(second) and s.playlist_a == (str(first), "First"))
        with mock.patch.object(control._playlist_store, "read_snapshot", side_effect=OSError("cannot promote")):
            control.remove_playlist(str(second))
            waiter.wait_for(lambda s: "cannot promote" in s.app_status)
        self.assertTrue(second.exists())
        self.assertEqual(control.status().playlist_path, str(second))
        self.assertEqual(control.status().playlist_a, (str(first), "First"))

    @unittest.skipUnless(SYMLINKS_AVAILABLE, SYMLINK_SKIP_REASON)
    def test_selecting_showing_playlist_keeps_playing_or_paused_media(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        first = store.create("First", str(self.media))
        other = self.tmp_dir / "Other.mp3"
        other.write_bytes(b"other")
        second = store.create("Second", str(other))
        alias = self.tmp_dir / "alias.mp3"
        alias.symlink_to(self.media)
        third = store.create("Third", str(alias))
        control.open_playlist(first)
        waiter.wait_for(lambda s: s.playlist_path == str(first))
        control.play_playlist_entry(str(first), control.status().playlist_revision, 0)
        waiter.wait_for(lambda s: s.state == "playing" and s.media_id > 1)

        control.open_playlist(second)
        waiter.wait_for(lambda s: s.playlist_path == str(second) and s.state == "playing")
        status = control.status()
        self.assertEqual(status.state, "playing")
        self.assertEqual(status.media_path, str(self.media))
        self.assertEqual(status.playlist_a, (str(first), "First"))
        self.assertEqual(status.to_dict()["playlist_status_text"], "playing playlist: First")

        control.play()
        waiter.wait_for(lambda s: s.state == "playing" and s.playlist_path == str(second))
        control.pause()
        waiter.wait_for(lambda s: s.state == "paused" and s.playlist_path == str(second))
        self.assertEqual(control.status().to_dict()["playlist_status_text"], "playing playlist: First")

        control.open_playlist(third)
        waiter.wait_for(lambda s: s.playlist_path == str(third) and s.state == "paused")
        self.assertEqual(control.status().media_path, str(self.media))

    def test_starting_media_after_playlist_selection_updates_status(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        playlist = store.create_from_files("Empty", [])
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        control.play()
        waiter.wait_for(lambda s: s.state == "playing" and s.playlist_path == str(playlist))
        self.assertEqual(control.status().to_dict()["playlist_status_text"], "playing playlist: no list selected")

    def test_create_playlist_from_directory_media_and_playlist_shifts_slots(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        previous = store.create("Previous", str(self.media))
        current = store.create("Current", str(self.media))
        control.open_playlist(previous)
        waiter.wait_for(lambda s: s.playlist_path == str(previous))
        control.open_playlist(current)
        waiter.wait_for(lambda s: s.playlist_path == str(current))
        folder = self.tmp_dir / "songs"
        folder.mkdir()
        (folder / "sub").mkdir()
        (folder / "sub" / "hidden.mp3").write_bytes(b"nested")
        (folder / "b.MP3").write_bytes(b"b")
        (folder / "A.mp3").write_bytes(b"a")
        (folder / "notes.txt").write_text("notes", encoding="utf-8")

        control.create_playlist(folder)
        waiter.wait_for(lambda s: s.playlist_name == "unnamed" and s.playlist_b == (str(previous), "Previous"))
        first = control.status()
        self.assertEqual(first.playlist_a, (str(current), "Current"))
        self.assertEqual(first.playlist_files, (str(folder / "A.mp3"), str(folder / "b.MP3")))
        self.assertEqual(store.read(Path(first.playlist_path))["files"], list(first.playlist_files))

        control.create_playlist(self.media)
        waiter.wait_for(lambda s: s.playlist_a == (first.playlist_path, "unnamed")
                        and s.playlist_files == (str(self.media),))
        second = control.status()
        self.assertEqual(second.playlist_a, (first.playlist_path, "unnamed"))
        self.assertEqual(second.playlist_b, (str(current), "Current"))
        control.create_playlist(Path(first.playlist_path))
        waiter.wait_for(lambda s: s.playlist_a == (second.playlist_path, "unnamed")
                        and s.playlist_files == first.playlist_files)
        self.assertEqual(control.status().playlist_a, (second.playlist_path, "unnamed"))

    def test_playlist_playback_advances_from_selected_item_and_stops_at_end(self):
        control, waiter = self.start_control(duration_seconds=0.15)
        second = self.tmp_dir / "Second.mp3"
        second.write_bytes(b"second")
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        playlist = store.create_from_files("Mix", [str(self.media), str(second), str(self.media)])
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        control.play_playlist_entry(str(playlist), control.status().playlist_revision, 1)
        waiter.wait_for(lambda s: s.media_path == str(second) and s.state == "playing")
        waiter.wait_for(lambda s: s.media_path == str(self.media) and s.state == "playing" and s.media_id > 2)
        waiter.wait_for(lambda s: s.media_id > 2 and s.state == "stopped" and s.message == "finished")
        self.assertEqual(control.status().to_dict()["playlist_status_text"], "playing playlist: Mix")
        playing = {s.media_id: s.media_path for s in waiter.history if s.state == "playing"}
        self.assertEqual(list(playing.values()), [str(second), str(self.media)])

    def test_unknown_duration_browser_end_advances_only_current_playing_media(self):
        control, waiter = self.start_control(duration_seconds=None)
        second = self.tmp_dir / "Second.mp3"
        second.write_bytes(b"second")
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        playlist = store.create_from_files("Mix", [str(self.media), str(second)])
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        control.play_playlist_entry(str(playlist), control.status().playlist_revision, 0)
        waiter.wait_for(lambda s: s.state == "playing" and s.media_id == 2)
        control.media_finished(1)
        control.pause()
        waiter.wait_for(lambda s: s.state == "paused" and s.media_id == 2)
        control.play()
        waiter.wait_for(lambda s: sum(h.state == "playing" and h.media_id == 2 for h in waiter.history) >= 2)
        control.media_finished(2)
        waiter.wait_for(lambda s: s.state == "playing" and s.media_path == str(second))
        control.media_finished(2)
        control.pause()
        waiter.wait_for(lambda s: s.state == "paused" and s.media_id == 3)
        control.media_finished(3)
        control.play()
        waiter.wait_for(lambda s: sum(h.state == "playing" and h.media_id == 3 for h in waiter.history) >= 2)
        control.media_finished(3)
        waiter.wait_for(lambda s: s.state == "stopped" and s.media_id == 3 and s.message == "finished")

    def test_playlist_stop_does_not_advance_and_play_resumes_sequence(self):
        control, waiter = self.start_control(duration_seconds=0.4)
        second = self.tmp_dir / "Second.mp3"
        second.write_bytes(b"second")
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        playlist = store.create_from_files("Mix", [str(self.media), str(second)])
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        control.play_playlist_entry(str(playlist), control.status().playlist_revision, 0)
        waiter.wait_for(lambda s: s.state == "playing" and s.media_id > 1)
        control.stop()
        waiter.wait_for(lambda s: s.state == "stopped" and s.media_id > 1)
        threading.Event().wait(0.5)
        self.assertEqual(control.status().media_path, str(self.media))
        control.play()
        waiter.wait_for(lambda s: s.state == "playing" and s.media_path == str(second))

    def test_playlist_does_not_advance_after_external_change(self):
        control, waiter = self.start_control(duration_seconds=0.2)
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        playlist = store.create_from_files("Mix", [str(self.media), str(self.media)])
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        control.play_playlist_entry(str(playlist), control.status().playlist_revision, 0)
        waiter.wait_for(lambda s: s.state == "playing" and s.media_id > 1)
        store.append(playlist, str(self.media))
        waiter.wait_for(lambda s: "playlist changed; refresh it" in s.app_status)
        self.assertFalse(control.status().playing_playlist_path)
        self.assertEqual(control.status().media_id, 2)

    def test_stale_finish_cannot_advance_a_new_playlist_request(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        playlist = store.create_from_files("Mix", [str(self.media), str(self.media), str(self.media)])
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        revision = control.status().playlist_revision
        control.play_playlist_entry(str(playlist), revision, 0)
        waiter.wait_for(lambda s: s.state == "playing" and s.media_id == 2)
        old_status = control.status()
        control.play_playlist_entry(str(playlist), revision, 1)
        waiter.wait_for(lambda s: s.state == "playing" and s.media_id == 3)
        with mock.patch.object(control._player, "open_and_play_playlist") as open_next:
            control._player_status_changed(dataclasses.replace(old_status, state="stopped", message="finished"))
            control.report("stale finish checked")
            waiter.wait_for(lambda s: "stale finish checked" in s.app_status)
            open_next.assert_not_called()

    @unittest.skipUnless(SYMLINKS_AVAILABLE, SYMLINK_SKIP_REASON)
    def test_browsed_media_clears_playing_playlist_slot(self):
        control, waiter = self.start_control()
        other = self.tmp_dir / "Other.mp3"
        other.write_bytes(b"other")
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        files = [str(self.tmp_dir / "missing.mp3"), str(self.media)]
        playlist = store.create_from_files("Mix", files)
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist))

        control.open_and_play(other)
        waiter.wait_for(lambda s: s.media_path == str(other) and s.state == "playing")
        status = control.status()
        self.assertEqual(status.playlist_path, str(playlist))
        self.assertEqual(status.playlist_files, tuple(files))
        self.assertEqual(status.to_dict()["playlist_status_text"], "playing playlist: no list selected")

        control.open_and_play(self.media)
        waiter.wait_for(lambda s: s.media_path == str(self.media) and s.state == "playing")
        self.assertEqual(control.status().to_dict()["playlist_status_text"], "playing playlist: no list selected")

        alias = self.tmp_dir / "alias.mp3"
        alias.symlink_to(self.media)
        control.open_and_play(alias)
        waiter.wait_for(lambda s: s.media_path == str(alias) and s.state == "playing")
        self.assertEqual(control.status().to_dict()["playlist_status_text"], "playing playlist: no list selected")

    def test_play_and_remove_duplicate_playlist_entries(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        other = self.tmp_dir / "Other.mp3"
        other.write_bytes(b"other")
        files = [str(self.media), str(other), str(self.media)]
        playlist = store.create_from_files("Duplicates", files)
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        revision = control.status().to_dict()["playlist_revision"]
        control.play_playlist_entry(str(playlist), revision, 2)
        waiter.wait_for(lambda s: s.state == "playing" and s.media_id > 1)
        control.remove_playlist_entry(str(playlist), revision, 0)
        waiter.wait_for(lambda s: s.playlist_files == (str(other), str(self.media)))
        self.assertEqual(control.status().to_dict()["playlist_status_text"], "playing playlist: Duplicates")
        revision = control.status().to_dict()["playlist_revision"]
        control.remove_playlist_entry(str(playlist), revision, 1)
        waiter.wait_for(lambda s: s.playlist_playback_detached)
        status = control.status()
        self.assertEqual(status.state, "playing")
        self.assertEqual(status.playlist_path, str(playlist))
        self.assertEqual(status.to_dict()["playlist_status_text"], "playing playlist: no list selected")
        self.assertEqual(store.read(playlist)["files"], [str(other)])
        self.assertTrue(self.media.exists())

    def test_shuffle_tracks_playing_entry_and_creates_new_playlist(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        files = [str(self.media), "/music/second.mp3", str(self.media), "/music/fourth.mp3"]
        playlist = store.create_from_files("Original", files)
        earlier = store.create("Earlier", str(self.media))
        existing = store.create("unnamed", "existing")
        control.open_playlist(earlier)
        waiter.wait_for(lambda s: s.playlist_path == str(earlier))
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist) and s.playlist_a is not None)
        revision = control.status().to_dict()["playlist_revision"]
        control.play_playlist_entry(str(playlist), revision, 0)
        waiter.wait_for(lambda s: s.state == "playing" and s.media_id > 1)
        with mock.patch("slopstream_playlist.random.SystemRandom") as rng:
            rng.return_value.shuffle.side_effect = lambda order: order.reverse()
            control.randomize_playlist(str(playlist), revision)
            waiter.wait_for(lambda s: s.playlist_files == tuple(reversed(files)))
            revision = control.status().to_dict()["playlist_revision"]
            control.randomize_playlist(str(playlist), revision, True)
            waiter.wait_for(lambda s: s.playlist_a is not None and s.playlist_a[1] == "unnamed")
        status = control.status()
        new_path = Path(status.playlist_a[0])
        self.assertNotEqual(new_path, existing)
        self.assertEqual(status.playlist_b, (str(earlier), "Earlier"))
        self.assertEqual(store.read(new_path)["files"], files)
        self.assertEqual(store.read(existing)["files"], ["existing"])
        self.assertEqual(store.read(playlist)["files"], list(reversed(files)))
        control.remove_playlist_entry(str(playlist), revision, 3)
        waiter.wait_for(lambda s: s.playlist_playback_detached)
        self.assertEqual(control.status().state, "playing")

    def test_stale_playlist_revision_does_not_remove_entry(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        playlist = store.create_from_files("Race", [str(self.media)])
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        revision = control.status().to_dict()["playlist_revision"]
        store.append(playlist, "new entry")
        control.remove_playlist_entry(str(playlist), revision, 0)
        waiter.wait_for(lambda s: "playlist changed; refresh it" in s.app_status)
        self.assertEqual(store.read(playlist)["files"], [str(self.media), "new entry"])
        self.assertTrue(self.media.exists())

    def test_same_order_shuffle_invalidates_stale_selection(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        playlist = store.create_from_files("Duplicates", [str(self.media), str(self.media)])
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        revision = control.status().playlist_revision
        control.play_playlist_entry(str(playlist), revision, 0)
        waiter.wait_for(lambda s: s.state == "playing" and s.media_id > 1)
        with mock.patch("slopstream_playlist.random.SystemRandom") as rng:
            rng.return_value.shuffle.side_effect = lambda order: None
            control.randomize_playlist(str(playlist), revision)
            waiter.wait_for(lambda s: s.playlist_path == str(playlist) and s.playlist_revision != revision)
        new_revision = control.status().playlist_revision
        self.assertEqual(control.status().playlist_files, (str(self.media), str(self.media)))
        self.assertFalse(control.status().playlist_playback_detached)
        control.remove_playlist_entry(str(playlist), revision, 0)
        waiter.wait_for(lambda s: "playlist changed; refresh it" in s.app_status)
        self.assertEqual(len(store.read(playlist)["files"]), 2)
        control.remove_playlist_entry(str(playlist), new_revision, 0)
        waiter.wait_for(lambda s: s.playlist_playback_detached)
        self.assertEqual(control.status().state, "playing")

    def test_shuffle_empty_playlist_creates_empty_copy(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        playlist = store.create_from_files("Empty", [])
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        control.randomize_playlist(str(playlist), control.status().to_dict()["playlist_revision"], True)
        waiter.wait_for(lambda s: s.playlist_a is not None)
        self.assertEqual(store.read(Path(control.status().playlist_a[0]))["files"], [])

    def test_playlist_slots_shift_and_rename_all_matching_slots(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        first, second, third = [store.create(name, str(self.media)) for name in ("One", "Two", "Three")]
        control.open_playlist(first)
        waiter.wait_for(lambda s: s.playlist_path == str(first))
        control.open_playlist(second)
        waiter.wait_for(lambda s: s.playlist_path == str(second) and s.playlist_a == (str(first), "One"))
        control.open_playlist(third)
        waiter.wait_for(lambda s: s.playlist_path == str(third) and s.playlist_b == (str(first), "One"))
        control.open_playlist(second)
        waiter.wait_for(lambda s: s.playlist_path == str(second) and s.playlist_b == (str(second), "Two"))
        self.assertEqual(control.status().playlist_a, (str(third), "Three"))
        control.open_playlist(second)
        control.report("same selection checked")
        waiter.wait_for(lambda s: "same selection checked" in s.app_status)
        self.assertEqual(control.status().playlist_a, (str(third), "Three"))
        self.assertEqual(control.status().playlist_b, (str(second), "Two"))
        control.rename_playlist(second, "Two renamed")
        renamed = second.with_name("u.Two_renamed.0.playlist.json")
        waiter.wait_for(lambda s: s.playlist_path == str(renamed) and s.playlist_b == (str(renamed), "Two renamed"))
        self.assertIn(("Two renamed", str(renamed)), control.status().playlists)
        control.rename_playlist(third, "Three renamed")
        renamed_third = third.with_name("u.Three_renamed.0.playlist.json")
        waiter.wait_for(lambda s: s.playlist_a == (str(renamed_third), "Three renamed"))
        self.assertEqual(store.read(renamed_third)["files"], [str(self.media)])
        self.assertEqual(control.status().to_dict()["playlist_b"], {"path": str(renamed), "name": "Two renamed"})

    def test_actions_travel_down_and_status_travels_up(self):
        control, waiter = self.start_control()
        self.assertEqual(control.status().media_path, str(self.media))
        for action, state in (("play", "playing"), ("pause", "paused"), ("stop", "stopped")):
            control.perform(action)
            waiter.wait_for(lambda s, state=state: s.state == state)
        with self.assertRaises(ValueError):
            control.perform("explode")

    def test_play_without_media_reports_message(self):
        control = slopstream_control.ControlCenter(lambda on_status: slopstream_player.MediaPlayer(on_status))
        waiter = StatusWaiter()
        control.add_listener(waiter)
        control.start()
        self.addCleanup(control.shutdown)
        control.play()
        waiter.wait_for(lambda s: "no media is open" in s.message)

    def test_add_to_playlist_and_open_moved_playlist(self):
        control, waiter = self.start_control()
        control.add_to_playlist()
        waiter.wait_for(lambda s: s.playlist_name == "unnamed" and s.playlist_files == (str(self.media),))
        path = Path(control.status().playlist_path)
        self.assertEqual(path.name, "u.unnamed.0.playlist.json")
        control.add_to_playlist()
        waiter.wait_for(lambda s: s.playlist_files == (str(self.media),) * 2)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["files"], [str(self.media)] * 2)
        moved = self.tmp_dir / "moved.playlist.json"
        moved.write_text('{"name": "Moved", "files": [], "extra": 7}', encoding="utf-8")
        control.open_playlist(moved)
        waiter.wait_for(lambda s: s.playlist_name == "Moved" and s.playlist_files == ())
        control.add_to_playlist()
        waiter.wait_for(lambda s: s.playlist_name == "Moved" and s.playlist_files == (str(self.media),))
        self.assertEqual(json.loads(moved.read_text(encoding="utf-8"))["extra"], 7)
        self.assertEqual(len(control.status().playlists), 1)

    def test_add_to_playlist_slots_creates_and_appends_without_changing_current(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        control.perform("add_to_playlist_b")
        waiter.wait_for(lambda s: s.playlist_b is not None)
        status = control.status()
        b_path = Path(status.playlist_b[0])
        self.assertEqual(status.playlist_b[1], "unnamed")
        self.assertIsNone(status.playlist_a)
        self.assertEqual(status.playlist_path, "")
        self.assertEqual(store.read(b_path)["files"], [str(self.media)])
        control.add_to_playlist_a()
        waiter.wait_for(lambda s: s.playlist_a is not None)
        a_path = Path(control.status().playlist_a[0])
        self.assertNotEqual(a_path, b_path)
        self.assertEqual(store.read(a_path)["files"], [str(self.media)])
        current = store.create("Current", str(self.media))
        control.open_playlist(current)
        waiter.wait_for(lambda s: s.playlist_path == str(current))
        control.add_to_playlist_a()
        control.add_to_playlist_b()
        control.report("slot adds complete")
        waiter.wait_for(lambda s: "slot adds complete" in s.app_status)
        self.assertEqual(store.read(a_path)["files"], [str(self.media)] * 2)
        self.assertEqual(store.read(b_path)["files"], [str(self.media)] * 2)
        self.assertEqual(store.read(current)["files"], [str(self.media)])
        self.assertEqual(control.status().playlist_path, str(current))

    def test_add_to_slot_shared_with_current_keeps_playback_tracking(self):
        control, waiter = self.start_control()
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        first = store.create("First", str(self.media))
        second = store.create("Second", str(self.media))
        control.open_playlist(first)
        waiter.wait_for(lambda s: s.playlist_path == str(first))
        control.open_playlist(second)
        waiter.wait_for(lambda s: s.playlist_path == str(second))
        control.open_playlist(first)
        waiter.wait_for(lambda s: s.playlist_path == str(first) and s.playlist_b == (str(first), "First"))
        control.perform("random_play")
        control.play_playlist(str(first))
        waiter.wait_for(lambda s: s.state == "playing" and s.playlist_timeline_visible)
        control.add_to_playlist_b()
        waiter.wait_for(lambda s: s.playlist_files == (str(self.media), str(self.media))
                        and s.playlist_timeline_visible)
        status = control.status()
        self.assertEqual(status.playlist_path, str(first))
        self.assertEqual(status.playlist_a, (str(second), "Second"))
        self.assertEqual(status.playlist_b, (str(first), "First"))
        control.perform("next")
        waiter.wait_for(lambda s: s.media_id > status.media_id and s.state == "playing"
                        and s.playlist_timeline_visible)

    def test_add_to_missing_slot_playlist_reports_error_without_replacing_slot(self):
        control, waiter = self.start_control()
        control.add_to_playlist_a()
        waiter.wait_for(lambda s: s.playlist_a is not None)
        slot = control.status().playlist_a
        Path(slot[0]).unlink()
        control.add_to_playlist_a()
        waiter.wait_for(lambda s: "Playlist action failed" in s.app_status)
        self.assertEqual(control.status().playlist_a, slot)
        self.assertEqual(list((self.tmp_dir / "app_data").glob("*.playlist.json")), [])

    def test_playlist_refresh_updates_ordered_file_snapshot(self):
        control, waiter = self.start_control()
        playlist = self.tmp_dir / "external.playlist.json"
        files = [str(self.media), str(self.tmp_dir / "other" / "Second.mp4"), str(self.media)]
        playlist.write_text(json.dumps({"name": "External", "files": files}), encoding="utf-8")
        control.open_playlist(playlist)
        waiter.wait_for(lambda s: s.playlist_files == tuple(files))
        self.assertEqual(control.status().to_dict()["playlist_file_names"], ["My Song.mp3", "Second.mp4", "My Song.mp3"])
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        store.append(playlist, "/elsewhere/Third.mp3")
        control.refresh_playlists()
        waiter.wait_for(lambda s: s.playlist_files == (*files, "/elsewhere/Third.mp3"))
        self.assertEqual(control.status().to_dict()["playlist_file_names"][-1], "Third.mp3")
        with slopstream_config.locked_file(playlist):
            playlist.write_text("invalid", encoding="utf-8")
        control.refresh_playlists()
        waiter.wait_for(lambda s: "Playlist action failed" in s.app_status)
        self.assertEqual(control.status().playlist_files, (*files, "/elsewhere/Third.mp3"))

    def test_add_without_media_and_invalid_playlist_report_errors(self):
        data_dir = self.tmp_dir / "app_data"
        data_dir.mkdir()
        control = slopstream_control.ControlCenter(
            lambda on_status: slopstream_player.MediaPlayer(on_status),
            playlist_store=slopstream_playlist.PlaylistStore(data_dir),
        )
        waiter = StatusWaiter()
        control.add_listener(waiter)
        control.start()
        self.addCleanup(control.shutdown)
        control.report("another message")
        control.add_to_playlist()
        waiter.wait_for(lambda s: "no media is open" in s.app_status and "another message" in s.app_status)
        control.add_to_playlist_a()
        control.add_to_playlist_b()
        control.report("another message; slot errors checked")
        waiter.wait_for(lambda s: "slot errors checked" in s.app_status and "no media is open" in s.app_status)
        self.assertEqual(list(data_dir.glob("*.playlist.json")), [])
        malformed = self.tmp_dir / "broken.playlist.json"
        malformed.write_text("not JSON", encoding="utf-8")
        control.open_playlist(malformed)
        waiter.wait_for(lambda s: "Playlist action failed" in s.app_status and "Expecting value" in s.app_status)
        self.assertEqual(control.status().playlist_path, "")
        control.refresh_playlists()
        control.open_media(self.media)
        waiter.wait_for(lambda s: s.media_path == str(self.media))
        self.assertIn("Playlist action failed", control.status().app_status)
        control.add_to_playlist()
        waiter.wait_for(lambda s: s.playlist_name == "unnamed")
        self.assertIn("another message", control.status().app_status)
        self.assertNotIn("Playlist action failed", control.status().app_status)

    def test_application_status_line(self):
        control, waiter = self.start_control(player_executable="true")
        control.desktop_opened()
        control.web_client_connected()
        control.web_client_connected()
        waiter.wait_for(lambda s: s.app_status == "desktop and 2 web interfaces open")
        control.report("hello")
        waiter.wait_for(lambda s: s.app_status == "desktop and 2 web interfaces open \u2014 hello")
        self.assertEqual(control.status().message, "", "reports stay off the player status line")
        control.web_client_disconnected()
        control.desktop_closed()
        waiter.wait_for(lambda s: s.app_status == "1 web interface open \u2014 hello")
        control.quit_all("test")
        waiter.wait_for(lambda s: s.app_status == "exiting: quit all from the test")

    def test_clock_reaches_end_without_desktop(self):
        control, waiter = self.start_control(duration_seconds=0.2)
        control.play()
        waiter.wait_for(lambda s: s.state == "stopped" and s.message == "finished")

    def test_desktop_audio_follows_desktop_ui(self):
        launch_positions_seconds = []  # clock position, in seconds, at each desktop player launch

        class RecordingBackend(make_backend_class(60.0, player_executable="true")):
            def _start_desktop(self):
                launch_positions_seconds.append(self.position_seconds())
                return super()._start_desktop()

        control = slopstream_control.ControlCenter(
            lambda on_status: slopstream_player.MediaPlayer(
                on_status, backend_factory=lambda path, events, w, h: RecordingBackend(events, w, h)
            )
        )
        waiter = StatusWaiter()
        control.add_listener(waiter)
        control.start()
        self.addCleanup(control.shutdown)
        control.open_media(self.media)
        control.web_client_connected()  # keeps an interface open after the desktop closes

        # Player commands run in order, so each status below means earlier commands are done.
        control.play()
        waiter.wait_for(lambda s: s.state == "playing")
        self.assertEqual(launch_positions_seconds, [], "no desktop, so nothing plays on the speakers")

        control.desktop_opened()
        control.pause()
        waiter.wait_for(lambda s: s.state == "paused")
        self.assertEqual(len(launch_positions_seconds), 1)
        self.assertGreater(launch_positions_seconds[0], 0.0, "desktop audio joins at the clock position")

        control.desktop_closed()
        # Count before resuming: starting the missing "true" player adds an extra
        # playing report on Windows, so an absolute count would not be portable.
        playing_count_before_resume = [h.state for h in waiter.history].count("playing")
        control.play()
        waiter.wait_for(
            lambda s: [h.state for h in waiter.history].count("playing") > playing_count_before_resume
        )
        self.assertEqual(len(launch_positions_seconds), 1, "desktop closed, so the speakers stay silent")


class InterfaceLossTest(TempDirTestCase):
    def test_playing_pauses_then_stops_and_exits(self):
        control, waiter = self.start_control(no_interface_timeout_seconds=SHORT_TIMEOUT_SECONDS)
        control.desktop_opened()
        control.play()
        waiter.wait_for(lambda s: s.state == "playing")
        control.desktop_closed()
        waiter.wait_for(lambda s: s.state == "paused")
        self.assertFalse(control.exit_requested())
        waiter.wait_for(lambda s: s.state == "stopped")
        self.assertTrue(control._exit_event.wait(WAIT_SECONDS))

    def test_stopped_stays_stopped(self):
        control, waiter = self.start_control(no_interface_timeout_seconds=SHORT_TIMEOUT_SECONDS)
        control.web_client_connected()
        control.web_client_disconnected()
        self.assertTrue(control._exit_event.wait(WAIT_SECONDS))
        self.assertNotIn("paused", [s.state for s in waiter.history])

    def test_returning_interface_cancels_exit(self):
        control, waiter = self.start_control(no_interface_timeout_seconds=SHORT_TIMEOUT_SECONDS)
        control.web_client_connected()
        control.play()
        waiter.wait_for(lambda s: s.state == "playing")
        control.web_client_disconnected()
        waiter.wait_for(lambda s: s.state == "paused")
        control.web_client_connected()
        self.assertFalse(control._exit_event.wait(SHORT_TIMEOUT_SECONDS * 3))
        self.assertEqual(control.status().state, "paused")

    def test_no_timeout_waits_for_returning_interface(self):
        control, waiter = self.start_control(no_interface_timeout_seconds=None)
        control.web_client_connected()
        control.play()
        waiter.wait_for(lambda s: s.state == "playing")
        control.web_client_disconnected()
        waiter.wait_for(lambda s: s.state == "paused")
        self.assertFalse(control._exit_event.wait(SHORT_TIMEOUT_SECONDS * 3))
        control.web_client_connected()
        waiter.wait_for(lambda s: s.app_status == "1 web interface open")
        self.assertFalse(control.exit_requested())

    def test_without_web_desktop_close_stops_and_exits(self):
        control, waiter = self.start_control(web_enabled=False)
        control.desktop_opened()
        control.play()
        waiter.wait_for(lambda s: s.state == "playing")
        control.desktop_closed()
        self.assertTrue(control._exit_event.wait(WAIT_SECONDS))
        waiter.wait_for(lambda s: s.state == "stopped")
        self.assertNotIn("paused", [s.state for s in waiter.history])


class ByteRangeTest(unittest.TestCase):
    def test_parse(self):
        parse = slopstream_web.parse_byte_range
        self.assertEqual(parse("bytes=0-", 100), (0, 99))
        self.assertEqual(parse("bytes=10-19", 100), (10, 19))
        self.assertEqual(parse("bytes=90-500", 100), (90, 99))
        self.assertEqual(parse("bytes=-30", 100), (70, 99))
        self.assertIsNone(parse("bytes=5-1", 100))
        self.assertIsNone(parse("bytes=a-b", 100))
        self.assertIsNone(parse("bytes=0-1,5-6", 100))
        with self.assertRaises(ValueError):
            parse("bytes=100-", 100)


class AuthManagerTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.auth = slopstream_auth.AuthManager(self.tmp_dir, slopstream_config.load_config(self.tmp_dir))
        self.local = ("127.0.0.1", None, True)
        self.remote = ("192.0.2.10", "02:11:22:33:44:55", False)
        self.unknown = ("192.0.2.11", None, False)

    def test_enforcement_allowlist_active_clients_and_persistence(self):
        self.assertTrue(self.auth.permitted(self.remote, None))
        self.auth.update(password="secret", enforcing=True)
        self.assertTrue(self.auth.permitted(self.local, None))
        self.assertFalse(self.auth.permitted(self.remote, None))
        self.assertFalse(self.auth.permitted(self.unknown, None))
        self.auth.connected("first", self.remote, None)
        self.auth.connected("second", self.remote, None)
        self.auth.connected("unknown", self.unknown, None)
        self.auth.connected("local", ("192.0.2.12", "02:aa:bb:cc:dd:ee", True), None)
        view = self.auth.snapshot()
        self.assertEqual(view["active_macs"], [self.remote[1]])
        self.assertEqual(view["unknown_ips"], [self.unknown[0]])
        self.auth.update(add=self.remote[1])
        self.assertTrue(self.auth.permitted(self.remote, None))
        self.assertEqual(self.auth.snapshot()["active_macs"], [])
        self.auth.update(remove=self.remote[1])
        self.assertEqual(self.auth.snapshot()["active_macs"], [self.remote[1]])
        self.auth.disconnected("first")
        self.assertEqual(self.auth.snapshot()["active_macs"], [self.remote[1]])
        self.auth.disconnected("second")
        self.assertEqual(self.auth.snapshot()["active_macs"], [])
        self.auth.update(password="")
        self.assertTrue(self.auth.permitted(self.unknown, None))
        config = slopstream_config.load_config(self.tmp_dir)
        self.assertEqual(config.auth_password, "")
        self.assertTrue(config.auth_enforcing)
        self.assertEqual(config.auth_allowed_macs, [])

    def test_existing_session_remains_valid_across_changes(self):
        token = self.auth.new_session(self.remote[0])
        self.auth.connected("client", self.remote, token)
        self.auth.update(password="secret", enforcing=True)
        self.assertTrue(self.auth.permitted(self.remote, token))
        self.assertFalse(self.auth.permitted(self.unknown, token))
        self.assertFalse(self.auth.permitted(self.remote, None))
        self.auth.disconnected("client")
        self.assertFalse(self.auth.permitted(self.remote, token))

    def test_inactive_session_expires_but_active_session_does_not(self):
        with mock.patch.object(slopstream_auth.time, "monotonic", return_value=100):
            inactive = self.auth.new_session(self.remote[0])
            active = self.auth.new_session(self.remote[0])
            self.auth.connected("client", self.remote, active)
        with mock.patch.object(slopstream_auth.time, "monotonic", return_value=221):
            self.assertFalse(self.auth.has_session(self.remote[0], inactive))
            self.assertTrue(self.auth.has_session(self.remote[0], active))

    def test_failed_save_does_not_change_live_settings(self):
        with mock.patch.object(slopstream_auth, "save_auth_config", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.auth.update(password="secret", enforcing=True)
        self.assertEqual(self.auth.snapshot()["password"], "")
        self.assertFalse(self.auth.snapshot()["enforcing"])

    def test_multiple_instances_merge_changes_and_refresh_before_authorizing(self):
        other = slopstream_auth.AuthManager(self.tmp_dir, slopstream_config.load_config(self.tmp_dir))
        token = self.auth.new_session(self.remote[0])
        self.auth.connected("client", self.remote, token)
        other.update(password="secret")
        self.auth.update(enforcing=True)
        self.assertEqual(self.auth.snapshot()["password"], "secret")
        self.assertTrue(self.auth.permitted(self.remote, token))
        self.assertFalse(self.auth.permitted(self.remote, None))
        self.assertFalse(other.permitted(self.remote, None))
        self.assertTrue(other.snapshot()["enforcing"])

    def test_legacy_config_and_incomplete_auth_config(self):
        path = self.tmp_dir / slopstream_config.CONFIG_NAME
        values = json.loads(path.read_text(encoding="utf-8"))
        for key in ("auth_password", "auth_enforcing", "auth_allowed_macs"):
            del values[key]
        path.write_text(json.dumps(values), encoding="utf-8")
        self.assertEqual(slopstream_config.load_config(self.tmp_dir).auth_password, "")
        values["auth_enforcing"] = True
        path.write_text(json.dumps(values), encoding="utf-8")
        with self.assertRaises(ValueError):
            slopstream_config.load_config(self.tmp_dir)

    def test_local_interfaces_and_neighbor_identity(self):
        entries = {
            "connected": [
                types.SimpleNamespace(family=socket.AF_INET, address="192.0.2.1"),
                types.SimpleNamespace(family=slopstream_auth.psutil.AF_LINK, address="02:aa:bb:cc:dd:ee"),
            ],
            "no-ip": [types.SimpleNamespace(family=slopstream_auth.psutil.AF_LINK, address="02:11:22:33:44:55")],
        }
        with mock.patch.object(slopstream_auth.psutil, "net_if_addrs", return_value=entries), \
             mock.patch.object(slopstream_auth, "neighbor_mac", return_value="02:11:22:33:44:55") as lookup:
            addresses, macs = slopstream_auth.local_interfaces()
            self.assertIn("192.0.2.1", addresses)
            self.assertEqual(macs, {"02:aa:bb:cc:dd:ee"})
            self.assertEqual(self.auth.identity("192.0.2.1"), ("192.0.2.1", None, True))
            self.assertEqual(self.auth.identity("::ffff:192.0.2.10"), self.remote)
            lookup.assert_called_once_with("192.0.2.10")
            lookup.return_value = "00:00:00:00:00:00"
            self.assertEqual(self.auth.identity("192.0.2.11"), self.unknown)

    @unittest.skipIf(os.name == "nt", "Linux neighbor lookup")
    def test_linux_neighbor_lookup_handles_ipv6_and_ambiguous_neighbors(self):
        import utils_linux

        entries = [
            {"dst": "2001:db8::1", "lladdr": "02:11:22:33:44:55", "state": ["REACHABLE"]},
            {"dst": "2001:db8::1", "lladdr": "02:11:22:33:44:66", "state": ["FAILED"]},
        ]
        result = subprocess.CompletedProcess([], 0, stdout=json.dumps(entries), stderr="")
        with mock.patch.object(utils_linux.subprocess, "run", return_value=result) as run:
            self.assertEqual(utils_linux.neighbor_mac("2001:db8::1"), "02:11:22:33:44:55")
            self.assertEqual(run.call_args.args[0], ["ip", "-j", "neighbour", "show", "to", "2001:db8::1"])
            entries[1]["state"] = ["REACHABLE"]
            result.stdout = json.dumps(entries)
            self.assertIsNone(utils_linux.neighbor_mac("2001:db8::1"))


class AuthWebTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        control, _ = self.start_control(no_interface_timeout_seconds=WAIT_SECONDS * 10)
        data_dir = self.tmp_dir / "auth_data"
        self.auth = slopstream_auth.AuthManager(data_dir, slopstream_config.load_config(data_dir))
        self.auth.update(password="secret", enforcing=True)
        identity = mock.patch.object(self.auth, "identity", return_value=("192.0.2.10", None, False))
        identity.start()
        self.addCleanup(identity.stop)
        self.web = slopstream_web.WebUI(control, port=0, data_dir=data_dir, auth=self.auth, http_enabled=True)
        with tarfile.open(data_dir / slopstream_tls.ARCHIVE_NAME, "r:gz") as archive:
            with archive.extractfile(codecs.encode(slopstream_tls.CERTIFICATE_NAME, "rot_13")) as member:
                certificate = codecs.decode(member.read().decode("ascii"), "rot_13")
        self.context = ssl.create_default_context(cadata=certificate)
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=self.context), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )
        self.web.start()
        self.addCleanup(self.web.shutdown)
        self.base_url = f"https://127.0.0.1:{self.web.port}"

    def request(self, path, data=None, headers=None, opener=None):
        request = urllib.request.Request(self.base_url + path, data=data, headers=headers or {})
        return (opener or self.opener).open(request, timeout=WAIT_SECONDS)

    def test_password_required_for_all_routes_and_in_page_login(self):
        for path in ("/", "/api/status", "/api/events", "/media/1/test"):
            with self.subTest(path=path), self.assertRaises(urllib.error.HTTPError) as error:
                self.request(path)
            self.assertEqual(error.exception.code, 401)
            if path == "/":
                self.assertIn(b"Enter the password", error.exception.read())
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request("/api/play", b"")
        self.assertEqual(error.exception.code, 401)
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request("/api/login", b"password=wrong")
        self.assertEqual(error.exception.code, 401)
        with self.request("/api/login", b"password=secret") as response:
            self.assertEqual(response.status, 200)
        with self.request("/api/status") as response:
            self.assertEqual(json.load(response)["auth"]["password"], "secret")
        with self.request("/api/auth", json.dumps({"password": "new secret"}).encode(),
                          headers={"Content-Type": "application/json"}) as response:
            self.assertEqual(response.status, 200)
        self.assertEqual(slopstream_config.load_config(self.tmp_dir / "auth_data").auth_password, "new secret")
        with self.request("/api/status") as response:
            self.assertEqual(response.status, 200)
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request("/api/play", b"", headers={"Origin": "https://evil.example"})
        self.assertEqual(error.exception.code, 403)

    def test_http_and_https_sessions_and_origins_are_independent(self):
        http_url = f"http://127.0.0.1:{self.web.port + 1}"
        with self.request("/api/login", b"password=secret") as response:
            self.assertEqual(response.status, 200)
        http_login = urllib.request.Request(http_url + "/api/login", data=b"password=secret")
        with self.opener.open(http_login, timeout=WAIT_SECONDS) as response:
            self.assertEqual(response.status, 200)
        jar = next(handler.cookiejar for handler in self.opener.handlers
                   if isinstance(handler, urllib.request.HTTPCookieProcessor))
        cookies = {cookie.name: cookie for cookie in jar}
        self.assertTrue(cookies[slopstream_web.AUTH_COOKIE_NAME].secure)
        self.assertFalse(cookies[slopstream_web.HTTP_AUTH_COOKIE_NAME].secure)
        for base_url in (self.base_url, http_url):
            with self.opener.open(base_url + "/api/status", timeout=WAIT_SECONDS) as response:
                self.assertEqual(response.status, 200)
            request = urllib.request.Request(
                base_url + "/api/play", data=b"", headers={"Origin": base_url},
            )
            with self.opener.open(request, timeout=WAIT_SECONDS) as response:
                self.assertEqual(response.status, 202)
        wrong_origin = urllib.request.Request(
            http_url + "/api/play", data=b"", headers={"Origin": f"https://127.0.0.1:{self.web.port + 1}"},
        )
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.opener.open(wrong_origin, timeout=WAIT_SECONDS)
        self.assertEqual(error.exception.code, 403)
        wrong_origin = urllib.request.Request(
            self.base_url + "/api/play", data=b"", headers={"Origin": f"http://127.0.0.1:{self.web.port}"},
        )
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.opener.open(wrong_origin, timeout=WAIT_SECONDS)
        self.assertEqual(error.exception.code, 403)

    def test_existing_session_remains_authorized_and_new_connection_is_challenged(self):
        self.auth.update(enforcing=False)
        with self.request("/") as response:
            self.assertEqual(response.status, 200)
        self.auth.update(enforcing=True)
        with self.request("/api/status") as response:
            self.assertEqual(response.status, 200)
        new_opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=self.context))
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request("/api/status", opener=new_opener)
        self.assertEqual(error.exception.code, 401)
        self.auth.update(password="")
        with self.request("/api/status", opener=new_opener) as response:
            self.assertEqual(response.status, 200)

    def test_unreadable_config_does_not_disable_enforcement(self):
        path = self.tmp_dir / "auth_data" / slopstream_config.CONFIG_NAME
        path.unlink()
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request("/api/status")
        self.assertEqual(error.exception.code, 503)
        self.assertFalse(path.exists())

    def test_active_stream_moves_between_mac_lists(self):
        mac = "02:11:22:33:44:55"
        with mock.patch.object(self.auth, "identity", return_value=("192.0.2.10", mac, False)):
            self.auth.update(enforcing=False)
            with self.request("/") as response:
                self.assertEqual(response.status, 200)
            with self.request("/api/events") as stream:
                self.assertIn(b"data:", stream.readline())
                self.assertEqual(self.auth.snapshot()["active_macs"], [mac])
                with self.request("/api/auth", json.dumps({"add": mac}).encode(),
                                  headers={"Content-Type": "application/json"}) as response:
                    self.assertEqual(response.status, 200)
                self.assertEqual(self.auth.snapshot()["allowed_macs"], [mac])
                self.assertEqual(self.auth.snapshot()["active_macs"], [])
                with self.request("/api/auth", json.dumps({"remove": mac}).encode(),
                                  headers={"Content-Type": "application/json"}) as response:
                    self.assertEqual(response.status, 200)
                self.assertEqual(self.auth.snapshot()["active_macs"], [mac])

    @unittest.skipUnless(shutil.which("node"), "needs Node.js to test web authentication rendering")
    def test_auth_controls_render_state_and_preserve_selection(self):
        page = slopstream_web.WEB_PAGE
        start = page.index("function renderAuth(auth)")
        end = page.index("\n}\n\nasync function updateAuth", start) + len("\n}")
        script = """
const assert = require("node:assert/strict");
const nodes = {};
for (const id of ["auth_password", "auth_enforcing", "auth_local", "auth_allowed",
                  "auth_active", "auth_remove", "auth_add", "auth_unknown"]) {
  nodes[id] = {value: "", options: [], disabled: false, textContent: "",
    classList: {toggle(name, value) { nodes[id].highlighted = value; }},
    setAttribute(name, value) { this[name] = value; },
    replaceChildren(...options) { this.options = options; }};
}
const byId = id => nodes[id];
const document = {activeElement: null, createElement: () => ({})};
""" + page[start:end] + """
const auth = {password: "secret", enforcing: true, local_macs: ["local"],
  allowed_macs: ["allowed"], active_macs: ["active"], unknown_ips: ["192.0.2.1"]};
renderAuth(auth);
assert.equal(nodes.auth_password.value, "secret");
assert.equal(nodes.auth_enforcing["aria-pressed"], "true");
assert.equal(nodes.auth_enforcing.highlighted, true);
assert.deepEqual(nodes.auth_active.options.map(option => option.value), ["active"]);
assert.match(nodes.auth_unknown.textContent, /192\\.0\\.2\\.1/);
nodes.auth_active.value = "active";
renderAuth(auth);
assert.equal(nodes.auth_add.disabled, false);
document.activeElement = nodes.auth_password;
nodes.auth_password.value = "editing";
renderAuth(auth);
assert.equal(nodes.auth_password.value, "editing");
"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=WAIT_SECONDS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class TLSCertificateTest(TempDirTestCase):
    def archived_files(self, data_dir=None):
        data_dir = self.tmp_dir if data_dir is None else data_dir
        with tarfile.open(data_dir / slopstream_tls.ARCHIVE_NAME, "r:gz") as archive:
            result = {}
            for name in (slopstream_tls.CERTIFICATE_NAME, slopstream_tls.PRIVATE_KEY_NAME):
                with archive.extractfile(codecs.encode(name, "rot_13")) as member:
                    result[name] = codecs.decode(member.read().decode("ascii"), "rot_13").encode("ascii")
            return result

    def test_discovers_all_interface_addresses_and_hostnames(self):
        interface_addresses = {
            "first": [
                types.SimpleNamespace(family=socket.AF_INET, address="192.0.2.10"),
                types.SimpleNamespace(family=socket.AF_INET6, address="2001:db8::10"),
            ],
            "second": [
                types.SimpleNamespace(family=socket.AF_INET, address="198.51.100.20"),
                types.SimpleNamespace(family=socket.AF_INET6, address="fe80::20%second"),
            ],
        }
        with mock.patch.object(slopstream_tls.psutil, "net_if_addrs", return_value=interface_addresses), \
             mock.patch.object(slopstream_tls.socket, "gethostname", return_value="player"), \
             mock.patch.object(slopstream_tls.socket, "getfqdn", return_value="player.example"), \
             mock.patch.object(slopstream_tls.socket, "gethostbyname_ex", return_value=(
                 "player.example", ["music.example"], ["192.0.2.10"],
             )):
            self.assertEqual(slopstream_tls.certificate_identities(), {
                *[x509.IPAddress(ipaddress.ip_address(address)) for address in (
                    "127.0.0.1", "::1", "192.0.2.10", "2001:db8::10", "198.51.100.20", "fe80::20",
                )],
                *[x509.DNSName(name) for name in ("localhost", "player", "player.example", "music.example")],
            })

    def test_certificate_reuse_and_new_address_renewal_preserve_key(self):
        identities = {x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))}
        with mock.patch.object(slopstream_tls, "certificate_identities", side_effect=lambda: set(identities)):
            certificate_path, key_path = slopstream_tls._ensure_certificate(self.tmp_dir)
            certificate_bytes, key_bytes = certificate_path.read_bytes(), key_path.read_bytes()
            slopstream_tls._ensure_certificate(self.tmp_dir)
            self.assertEqual(certificate_path.read_bytes(), certificate_bytes)
            identities.add(x509.IPAddress(ipaddress.ip_address("2001:db8::42")))
            slopstream_tls._ensure_certificate(self.tmp_dir)
        certificate = x509.load_pem_x509_certificate(certificate_path.read_bytes())
        certificate.verify_directly_issued_by(certificate)
        self.assertEqual(set(certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value),
                         identities)
        self.assertNotEqual(certificate_path.read_bytes(), certificate_bytes)
        self.assertEqual(key_path.read_bytes(), key_bytes)
        if os.name == "posix":
            self.assertEqual(key_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(self.tmp_dir.glob(".tls-*")), [])

    def test_expired_certificate_is_renewed_with_existing_key(self):
        with mock.patch.object(slopstream_tls, "datetime") as clock:
            clock.now.return_value = datetime.now(timezone.utc) - timedelta(days=366)
            certificate_path, key_path = slopstream_tls._ensure_certificate(self.tmp_dir)
        key_bytes = key_path.read_bytes()
        slopstream_tls._ensure_certificate(self.tmp_dir)
        certificate = x509.load_pem_x509_certificate(certificate_path.read_bytes())
        self.assertGreater(certificate.not_valid_after_utc, datetime.now(timezone.utc))
        self.assertEqual(key_path.read_bytes(), key_bytes)

    def test_missing_certificate_is_recreated_but_corrupt_certificate_is_rejected(self):
        certificate_path, key_path = slopstream_tls._ensure_certificate(self.tmp_dir)
        key_bytes = key_path.read_bytes()
        certificate_path.unlink()
        slopstream_tls._ensure_certificate(self.tmp_dir)
        self.assertEqual(key_path.read_bytes(), key_bytes)
        certificate_path.write_bytes(b"invalid certificate")
        with self.assertRaises(ValueError):
            slopstream_tls._ensure_certificate(self.tmp_dir)
        self.assertEqual(certificate_path.read_bytes(), b"invalid certificate")

    def test_mismatched_private_key_is_rejected_without_overwriting_certificate(self):
        certificate_path, key_path = slopstream_tls._ensure_certificate(self.tmp_dir)
        certificate_bytes = certificate_path.read_bytes()
        (self.tmp_dir / "other").mkdir()
        _, other_key_path = slopstream_tls._ensure_certificate(self.tmp_dir / "other")
        key_path.write_bytes(other_key_path.read_bytes())
        with self.assertRaisesRegex(ValueError, "do not match"):
            slopstream_tls._ensure_certificate(self.tmp_dir)
        self.assertEqual(certificate_path.read_bytes(), certificate_bytes)

    def test_encrypted_private_key_is_rejected_without_prompting(self):
        _, key_path = slopstream_tls._ensure_certificate(self.tmp_dir)
        key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
        key_path.write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(b"test-only-password"),
        ))
        with self.assertRaisesRegex(ValueError, "must not require a password"):
            slopstream_tls._ensure_certificate(self.tmp_dir)

    def test_archive_migrates_reuses_and_renews_existing_identity(self):
        identities = {x509.DNSName("localhost")}
        with mock.patch.object(slopstream_tls, "certificate_identities", side_effect=lambda: set(identities)):
            certificate_path, key_path = slopstream_tls._ensure_certificate(self.tmp_dir)
            original = {path.name: path.read_bytes() for path in (certificate_path, key_path)}
            slopstream_tls.create_server_context(self.tmp_dir)
            self.assertEqual(self.archived_files(), original)
            archive_path = self.tmp_dir / slopstream_tls.ARCHIVE_NAME
            with tarfile.open(archive_path, "r:gz") as archive:
                self.assertEqual(set(archive.getnames()), {
                    codecs.encode(name, "rot_13") for name in original
                })
                for member in archive:
                    with archive.extractfile(member) as file:
                        self.assertNotIn(b"-----BEGIN", file.read())
            if os.name == "posix":
                self.assertEqual(archive_path.stat().st_mode & 0o777, 0o600)
            self.assertFalse(certificate_path.exists())
            self.assertFalse(key_path.exists())
            slopstream_tls.create_server_context(self.tmp_dir)
            self.assertEqual(self.archived_files(), original)
            identities.add(x509.IPAddress(ipaddress.ip_address("127.0.0.1")))
            slopstream_tls.create_server_context(self.tmp_dir)
        renewed = self.archived_files()
        self.assertEqual(renewed[slopstream_tls.PRIVATE_KEY_NAME], original[slopstream_tls.PRIVATE_KEY_NAME])
        self.assertNotEqual(renewed[slopstream_tls.CERTIFICATE_NAME], original[slopstream_tls.CERTIFICATE_NAME])
        certificate = x509.load_pem_x509_certificate(renewed[slopstream_tls.CERTIFICATE_NAME])
        self.assertEqual(set(certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value),
                         identities)
        self.assertFalse(certificate_path.exists())
        self.assertFalse(key_path.exists())

    def test_archive_recovers_from_leftover_pem_files(self):
        slopstream_tls.create_server_context(self.tmp_dir)
        original = self.archived_files()
        for name in original:
            (self.tmp_dir / name).write_bytes(b"interrupted startup")
        slopstream_tls.create_server_context(self.tmp_dir)
        self.assertEqual(self.archived_files(), original)
        for name in original:
            self.assertFalse((self.tmp_dir / name).exists())

    def test_corrupt_archive_fails_without_replacing_identity(self):
        archive_path = self.tmp_dir / slopstream_tls.ARCHIVE_NAME
        archive_path.parent.mkdir()
        archive_path.write_bytes(b"invalid archive")
        with self.assertRaisesRegex(ValueError, "invalid TLS identity archive"):
            slopstream_tls.create_server_context(self.tmp_dir)
        self.assertEqual(archive_path.read_bytes(), b"invalid archive")
        self.assertFalse((self.tmp_dir / slopstream_tls.PRIVATE_KEY_NAME).exists())

    def test_archive_write_failure_preserves_legacy_files(self):
        certificate_path, key_path = slopstream_tls._ensure_certificate(self.tmp_dir)
        original = certificate_path.read_bytes(), key_path.read_bytes()
        with mock.patch.object(slopstream_tls, "_save_archive", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                slopstream_tls.create_server_context(self.tmp_dir)
        self.assertEqual((certificate_path.read_bytes(), key_path.read_bytes()), original)

    def test_archive_write_failure_preserves_existing_archive(self):
        slopstream_tls.create_server_context(self.tmp_dir)
        original = self.archived_files()
        with mock.patch.object(slopstream_tls, "_save_archive", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                slopstream_tls.create_server_context(self.tmp_dir)
        self.assertEqual(self.archived_files(), original)
        for name in original:
            self.assertFalse((self.tmp_dir / name).exists())
        slopstream_tls.create_server_context(self.tmp_dir)
        self.assertEqual(self.archived_files(), original)

    def test_load_failure_removes_pem_files_after_archiving(self):
        with mock.patch.object(slopstream_tls.ssl, "SSLContext", side_effect=OSError("TLS failure")):
            with self.assertRaisesRegex(OSError, "TLS failure"):
                slopstream_tls.create_server_context(self.tmp_dir)
        self.assertTrue((self.tmp_dir / slopstream_tls.ARCHIVE_NAME).exists())
        self.assertFalse((self.tmp_dir / slopstream_tls.CERTIFICATE_NAME).exists())
        self.assertFalse((self.tmp_dir / slopstream_tls.PRIVATE_KEY_NAME).exists())
        slopstream_tls.create_server_context(self.tmp_dir)

    def test_concurrent_startup_uses_one_certificate(self):
        code = (
            "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
            "from slopstream_tls import create_server_context; "
            "create_server_context(Path(sys.argv[2]))"
        )
        processes = [subprocess.Popen(
            [sys.executable, "-c", code, str(PROJECT_DIR / "src"), str(self.tmp_dir)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) for _ in range(4)]
        for process in processes:
            stdout, stderr = process.communicate(timeout=WAIT_SECONDS)
            self.assertEqual(process.returncode, 0, (stdout, stderr))
        original = self.archived_files()
        slopstream_tls.create_server_context(self.tmp_dir)
        self.assertEqual(self.archived_files(), original)
        self.assertFalse((self.tmp_dir / slopstream_tls.CERTIFICATE_NAME).exists())
        self.assertFalse((self.tmp_dir / slopstream_tls.PRIVATE_KEY_NAME).exists())


class WebUITest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.control, self.waiter = self.start_control(no_interface_timeout_seconds=WAIT_SECONDS * 10)
        data_dir = self.tmp_dir / "app_data"
        self.web = slopstream_web.WebUI(self.control, port=0, data_dir=data_dir, http_enabled=True)
        with tarfile.open(data_dir / slopstream_tls.ARCHIVE_NAME, "r:gz") as archive:
            with archive.extractfile(codecs.encode(slopstream_tls.CERTIFICATE_NAME, "rot_13")) as member:
                certificate = codecs.decode(member.read().decode("ascii"), "rot_13")
        self.tls_context = ssl.create_default_context(cadata=certificate)
        self.urlopen = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=self.tls_context),
        ).open
        self.web.start()
        self.addCleanup(self.web.shutdown)
        self.waiter.wait_for(lambda s: s.web_url == self.web.url)
        self.base_url = f"https://127.0.0.1:{self.web.port}"

    def test_record_tab_source_api(self):
        with self.urlopen(self.base_url + "/", timeout=WAIT_SECONDS) as response:
            page = response.read().decode("utf-8")
        self.assertIn('id="page_record" data-tab="record"', page)
        self.assertIn('id="record_controls"', page)
        self.assertIn('id="record_path"', page)
        self.assertIn('id="record_completion"', page)
        with self.urlopen(self.base_url + "/api/status", timeout=WAIT_SECONDS) as response:
            status = json.load(response)
        self.assertIn('id="page_xplayer" data-tab="xplayer"', page)
        self.assertIn('id="xplayer_window_state"', page)
        self.assertIn('id="xplayer_recorded_path" type="text" readonly', page)
        self.assertIn('id="xplayer_waveform_first" width="128" height="64"', page)
        self.assertIn('id="xplayer_waveform_last" width="128" height="64"', page)
        for action in slopstream_common.XPLAYER_TRIM_ACTIONS:
            self.assertIn(f'id="{action}" disabled', page)
        self.assertIn('aria-label="First five seconds"', page)
        self.assertIn('aria-label="Last five seconds"', page)
        self.assertEqual(status["tabs"][-3:], ["auth", "record", "xplayer"])
        self.assertEqual(status["record_source"], "input")
        self.assertEqual(status["xplayer_waveform_seconds"], 5)
        self.assertIsNone(status["xplayer_left_trim_2_seconds"])
        self.assertIsNone(status["xplayer_right_trim_2_seconds"])
        self.assertEqual(status["record_source_controls"], ["select_record_input", "select_record_monitor"])
        self.assertEqual(status["record_controls"], ["record", "pause_recording", "stop_recording"])
        self.assertEqual(status["record_state"], "stopped")
        self.assertEqual(status["record_completion_controls"], ["done_recording"])
        self.assertEqual(status["xplayer_controls"], ["select_xplayer1", "select_xplayer2"])
        self.assertEqual(
            status["xplayer_control_actions"],
            ["xplayer_play", "xplayer_pause", "xplayer_stop", "xplayer_record"],
        )
        self.assertIsNone(status["xplayer_selected"])
        self.assertEqual(status["xplayer1_availability"], "availability unknown")
        self.assertEqual(status["xplayer2_availability"], "availability unknown")
        self.assertEqual(status["xplayer_preview_data_url"], "")
        self.assertEqual(status["xplayer1_state"], "unknown")
        self.assertFalse(status["xplayer_input_active"])
        self.assertEqual(status["xplayer_search_clear_revision"], 0)
        self.assertEqual(status["xplayer_recorded_path"], "")
        self.assertEqual(status["xplayer_waveforms"], [])
        for action, source in (("select_record_monitor", "monitor"), ("select_record_input", "input")):
            with self.urlopen(urllib.request.Request(
                self.base_url + "/api/" + action, data=b"", method="POST",
            ), timeout=WAIT_SECONDS) as response:
                self.assertEqual(response.status, 202)
            self.control.report(action)
            self.waiter.wait_for(lambda s: action in s.app_status)
            with self.urlopen(self.base_url + "/api/status", timeout=WAIT_SECONDS) as response:
                self.assertEqual(json.load(response)["record_source"], source)
        with self.urlopen(urllib.request.Request(
            self.base_url + "/api/select_xplayer2", data=b"", method="POST",
        ), timeout=WAIT_SECONDS) as response:
            self.assertEqual(response.status, 202)
        self.waiter.wait_for(lambda s: s.xplayer_selected == "xplayer2")

    def test_xplayer_clear_recording_api(self):
        with mock.patch.object(self.control, "clear_xplayer_recording") as clear:
            with self.urlopen(urllib.request.Request(
                self.base_url + "/api/clear_xplayer_recording", data=b"", method="POST",
            ), timeout=WAIT_SECONDS) as response:
                self.assertEqual(response.status, 202)
            clear.assert_called_once_with()

    def test_xplayer_trim_actions_api(self):
        with mock.patch.object(self.control, "perform") as perform:
            for action in slopstream_common.XPLAYER_TRIM_ACTIONS:
                with self.urlopen(urllib.request.Request(
                    self.base_url + "/api/" + action, data=b"", method="POST",
                ), timeout=WAIT_SECONDS) as response:
                    self.assertEqual(response.status, 202)
                perform.assert_called_with(action)

    @unittest.skipUnless(shutil.which("node"), "needs Node.js to test web trim rendering")
    def test_xplayer_trim_markers_and_buttons_match_five_second_windows(self):
        page = slopstream_web.WEB_PAGE
        start = page.index('  byId("xplayer_recorded_path").value')
        end = page.index("  if (s.xplayer_search_clear_revision", start)
        script = """
const assert = require("node:assert/strict");
const nodes = {};
const byId = id => nodes[id] ??= {
  width: 128, height: 64, rectangles: [],
  getContext() { return {
    fillStyle: "",
    clearRect: () => { this.rectangles = []; },
    fillRect(x, y, width, height) { nodes[id].rectangles.push([x, y, width, height, this.fillStyle]); }
  }; }
};
const getComputedStyle = () => ({getPropertyValue: () => "#123456"});
function renderTrim(s) {
""" + page[start:end] + """
}
const s = {
  xplayer_recorded_path: "recording.mp3",
  xplayer_waveforms: [Array(128).fill(0.5), Array(128).fill(0.25)],
  xplayer_waveform_seconds: 5, xplayer_record_duration_seconds: 3, xplayer_trim_busy: false,
  xplayer_left_trim_seconds: 0.4, xplayer_right_trim_seconds: 0.75,
  xplayer_left_trim_2_seconds: 1.2, xplayer_right_trim_2_seconds: 1.5
};
renderTrim(s);
assert.deepEqual(nodes.xplayer_waveform_first.rectangles.slice(128),
                 [[10, 0, 1, 64, "#ff0000"], [31, 0, 1, 64, "#ff0000"]]);
assert.deepEqual(nodes.xplayer_waveform_last.rectangles.slice(128),
                 [[58, 0, 1, 64, "#ff0000"], [38, 0, 1, 64, "#ff0000"]]);
assert.equal(nodes.xplayer_left_trim_2.disabled, false);
assert.equal(nodes.xplayer_right_trim_2.disabled, false);
renderTrim({...s, xplayer_left_trim_seconds: null, xplayer_right_trim_seconds: null});
assert.equal(nodes.xplayer_left_trim_1.disabled, true);
assert.equal(nodes.xplayer_right_trim_1.disabled, true);
assert.equal(nodes.xplayer_left_trim_2.disabled, false);
assert.deepEqual(nodes.xplayer_waveform_first.rectangles.slice(128), [[31, 0, 1, 64, "#ff0000"]]);
renderTrim({...s, xplayer_left_trim_2_seconds: null, xplayer_right_trim_2_seconds: 3});
assert.equal(nodes.xplayer_left_trim_2.disabled, true);
assert.equal(nodes.xplayer_right_trim_2.disabled, true);
renderTrim({...s, xplayer_recorded_path: "", xplayer_waveforms: []});
assert.equal(nodes.xplayer_trim_play.disabled, true);
assert.equal(nodes.xplayer_left_trim_2.disabled, true);
assert.deepEqual(nodes.xplayer_waveform_first.rectangles, []);
assert.deepEqual(nodes.xplayer_waveform_last.rectangles, []);
"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=WAIT_SECONDS)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_xplayer_search_api(self):
        with mock.patch.object(self.control, "search_xplayer") as search:
            request = urllib.request.Request(
                self.base_url + "/api/xplayer_search",
                data=json.dumps({"text": "API Query 902"}).encode(),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with self.urlopen(request, timeout=WAIT_SECONDS) as response:
                self.assertEqual(response.status, 202)
            search.assert_called_once_with("API Query 902")

    def read_event(self, events):
        line = events.readline().decode("utf-8")
        events.readline()  # blank line that ends the event
        return json.loads(line.removeprefix("data: "))

    def test_one_certificate_verifies_ipv4_ipv6_and_localhost(self):
        hosts = ["127.0.0.1", "localhost"]
        if socket.has_dualstack_ipv6():
            hosts.append("::1")
        certificates = []
        for host in hosts:
            with self.subTest(host=host), socket.create_connection(
                (host, self.web.port), timeout=WAIT_SECONDS,
            ) as connection:
                with self.tls_context.wrap_socket(connection, server_hostname=host) as secured:
                    certificates.append(secured.getpeercert(binary_form=True))
        self.assertTrue(all(certificate == certificates[0] for certificate in certificates))

    def test_classical_tls_uses_ephemeral_exchange(self):
        self.tls_context.maximum_version = ssl.TLSVersion.TLSv1_2
        with socket.create_connection(("127.0.0.1", self.web.port), timeout=WAIT_SECONDS) as connection:
            with self.tls_context.wrap_socket(connection, server_hostname="127.0.0.1") as secured:
                self.assertEqual(secured.version(), "TLSv1.2")
                self.assertTrue(secured.cipher()[0].startswith("ECDHE-"))
        if ssl.HAS_TLSv1_3:
            self.tls_context.maximum_version = ssl.TLSVersion.TLSv1_3
            with socket.create_connection(("127.0.0.1", self.web.port), timeout=WAIT_SECONDS) as connection:
                with self.tls_context.wrap_socket(connection, server_hostname="127.0.0.1") as secured:
                    self.assertEqual(secured.version(), "TLSv1.3")

    def test_untrusted_certificate_is_rejected(self):
        with self.assertRaises(urllib.error.URLError) as error:
            urllib.request.urlopen(self.base_url, timeout=WAIT_SECONDS)
        self.assertIsInstance(error.exception.reason, ssl.SSLCertVerificationError)

    def test_plain_http_is_not_served_and_stalled_handshake_does_not_block_https(self):
        with socket.create_connection(("127.0.0.1", self.web.port), timeout=WAIT_SECONDS) as connection:
            with self.urlopen(self.base_url + "/api/status", timeout=WAIT_SECONDS) as response:
                self.assertEqual(response.status, 200)
            connection.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
            try:
                reply = connection.recv(4096)
            except ConnectionResetError:
                reply = b""
            self.assertFalse(reply.startswith(b"HTTP/"))

    def test_http_service_shares_status_with_https(self):
        http_url = f"http://127.0.0.1:{self.web.port + 1}"
        with urllib.request.urlopen(http_url + "/api/status", timeout=WAIT_SECONDS) as response:
            self.assertEqual(json.load(response)["web_url"], self.web.url)
        with urllib.request.urlopen(http_url + "/api/events", timeout=WAIT_SECONDS) as events:
            self.assertEqual(self.read_event(events)["state"], "stopped")
            request = urllib.request.Request(self.base_url + "/api/play", method="POST")
            with self.urlopen(request, timeout=WAIT_SECONDS) as response:
                self.assertEqual(response.status, 202)
            while self.read_event(events)["state"] != "playing":
                pass

    @unittest.skipUnless(shutil.which("node"), "needs Node.js to test web spinner behavior")
    def test_spinner_toggles_svg_hidden_attribute(self):
        page = slopstream_web.WEB_PAGE
        start = page.index("function updateActivitySpinner()")
        end = page.index("\n}", start) + len("\n}")
        script = """
const assert = require("node:assert/strict");
// SVG's hidden property does not reflect its hidden attribute.
const attributes = new Map([
  ["activity_spinner", new Set(["hidden"])],
  ["xplayer_pointer", new Set(["hidden"])],
]);
const icon = id => ({
  toggleAttribute(name, force) {
    if (force) { attributes.get(id).add(name); }
    else { attributes.get(id).delete(name); }
  }
});
const byId = id => {
  assert.ok(attributes.has(id));
  return icon(id);
};
let latest = null;
let selectedTab = "player";
const busySearchTabs = new Set();
""" + page[start:end] + """
function expectHidden(hidden) {
  updateActivitySpinner();
  assert.equal(attributes.get("activity_spinner").has("hidden"), hidden);
}
expectHidden(true);
latest = {playlist_duration_calculating: true, playlist_duration_seconds: null};
expectHidden(false);
for (const tab of ["playlist", "playlists", "file_browse"]) {
  selectedTab = tab;
  expectHidden(true);
  busySearchTabs.add(tab);
  expectHidden(false);
  busySearchTabs.delete(tab);
  expectHidden(true);
}
selectedTab = "player";
expectHidden(false);
latest.playlist_duration_calculating = false;
expectHidden(true);
latest.xplayer_input_active = true;
updateActivitySpinner();
assert.equal(attributes.get("activity_spinner").has("hidden"), false);
assert.equal(attributes.get("xplayer_pointer").has("hidden"), false);
latest.xplayer_input_active = false;
updateActivitySpinner();
assert.equal(attributes.get("xplayer_pointer").has("hidden"), true);
"""
        result = subprocess.run(
            ["node", "-e", script], capture_output=True, text=True, timeout=WAIT_SECONDS,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_timeline_seek_api_validates_inputs_and_seeks_media(self):
        def request(path, data):
            return self.urlopen(urllib.request.Request(
                self.base_url + path, data=json.dumps(data).encode(), method="POST",
                headers={"Content-Type": "application/json"},
            ), timeout=WAIT_SECONDS)

        status = self.control.status()
        with request("/api/seek_media", {"media_id": status.media_id, "position_seconds": 2.5}) as response:
            self.assertEqual(response.status, 202)
        self.waiter.wait_for(lambda s: s.position_seconds == 2.5 and s.seek_revision > 0)
        for path, body in (("/api/seek_media", {"media_id": status.media_id, "position_seconds": -1}),
                           ("/api/seek_playlist", {"media_id": status.media_id, "position_seconds": 10}),
                           ("/api/seek_media", {"media_id": True, "position_seconds": 10})):
            with self.assertRaises(urllib.error.HTTPError) as error:
                request(path, body)
            self.assertEqual(error.exception.code, 400)
            error.exception.close()

    def test_navigation_api(self):
        for action in ("restart", "prev", "next"):
            with self.urlopen(urllib.request.Request(
                    self.base_url + "/api/" + action, data=b"", method="POST"), timeout=WAIT_SECONDS) as response:
                self.assertEqual(response.status, 202)
        with self.urlopen(self.base_url + "/api/status", timeout=WAIT_SECONDS) as response:
            status = json.load(response)
        self.assertEqual(status["navigation_controls"], ["prev", "restart", "next"])

    def test_add_to_playlist_slot_api(self):
        for action in ("add_to_playlist_a", "add_to_playlist_b"):
            with self.urlopen(urllib.request.Request(
                    self.base_url + "/api/" + action, data=b"", method="POST"), timeout=WAIT_SECONDS) as response:
                self.assertEqual(response.status, 202)
        self.waiter.wait_for(lambda s: s.playlist_a is not None and s.playlist_b is not None)
        with self.urlopen(self.base_url + "/api/status", timeout=WAIT_SECONDS) as response:
            status = json.load(response)
        self.assertEqual(status["playlist_slot_add_controls"], ["add_to_playlist_a", "add_to_playlist_b"])
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        for slot in ("playlist_a", "playlist_b"):
            self.assertEqual(store.read(Path(status[slot]["path"]))["files"], [str(self.media)])
        self.assertEqual(status["playlist_path"], "")

    def test_clear_playlist_slot_api(self):
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        first = store.create("First", str(self.media))
        second = store.create("Second", str(self.media))
        for playlist in (first, second):
            self.control.open_playlist(playlist)
        self.waiter.wait_for(lambda s: s.playlist_path == str(second) and s.playlist_a == (str(first), "First"))
        for action in ("clear_a_playlist_slot", "clear_current_playlist_slot", "clear_b_playlist_slot"):
            with self.urlopen(urllib.request.Request(
                self.base_url + "/api/" + action, data=b"", method="POST",
            ), timeout=WAIT_SECONDS) as response:
                self.assertEqual(response.status, 202)
        self.waiter.wait_for(lambda s: not s.playlist_path and s.playlist_a is None and s.playlist_b is None)
        self.assertEqual(self.control.status().state, "stopped")
        self.assertTrue(first.exists())
        self.assertTrue(second.exists())

    def test_set_playlist_slot_api_and_controls(self):
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        current = store.create("Current", str(self.media))
        selected = store.create("Selected", str(self.media))
        self.control.open_playlist(current)
        self.waiter.wait_for(lambda s: s.playlist_path == str(current))

        def set_slot(slot, path):
            return self.urlopen(urllib.request.Request(
                self.base_url + "/api/set_playlist_slot",
                data=json.dumps({"slot": slot, "path": str(path)}).encode(),
                headers={"Content-Type": "application/json"}, method="POST",
            ), timeout=WAIT_SECONDS)

        with self.assertRaises(urllib.error.HTTPError) as error:
            set_slot("invalid", selected)
        self.assertEqual(error.exception.code, 400)
        error.exception.close()
        with set_slot("a", selected) as response:
            self.assertEqual(response.status, 202)
        self.waiter.wait_for(lambda s: s.playlist_a == (str(selected), "Selected"))
        self.assertEqual(self.control.status().playlist_path, str(current))

        with self.urlopen(self.base_url + "/api/status", timeout=WAIT_SECONDS) as response:
            status = json.load(response)
        self.assertEqual(status["playlist_slot_set_controls"],
                         ["set_slot_current", "set_slot_a", "set_slot_b"])
        self.assertEqual(
            [status["button_labels"][action] for action in status["playlist_slot_set_controls"]],
            ["set slot showing", "set slot A", "set slot B"],
        )
        with self.urlopen(self.base_url, timeout=WAIT_SECONDS) as response:
            page = response.read().decode("utf-8")
        first_row = page.split('<div id="playlist_list_actions">', 1)[1].split("</div>", 1)[0]
        for action in (*status["playlist_slot_set_controls"], "play_playlist"):
            self.assertIn(f'id="{action}"', first_row)
        clear_row = page.split('<div id="playlist_slot_clear_actions">', 1)[1].split("</div>", 1)[0]
        for action in status["playlist_slot_clear_controls"]:
            self.assertIn(f'id="{action}"', clear_row)

    def test_append_a_to_showing_api(self):
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        a = store.create("A list", str(self.media))
        self.control.set_playlist_slot("a", str(a))
        self.waiter.wait_for(lambda s: s.playlist_a == (str(a), "A list"))
        with self.urlopen(urllib.request.Request(
            self.base_url + "/api/append_a_to_showing", data=b"", method="POST",
        ), timeout=WAIT_SECONDS) as response:
            self.assertEqual(response.status, 202)
        self.waiter.wait_for(lambda s: s.playlist_name == "unnamed"
                              and s.playlist_files == (str(self.media),))

    def test_swap_playlist_slot_api(self):
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        playlist = store.create("Mix", str(self.media))
        self.control.open_playlist(playlist)
        self.waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        self.control.play()
        self.waiter.wait_for(lambda s: s.playlist_path == str(playlist) and s.state == "playing")
        for action, expected in (
            ("swap_current_and_a", (None, (str(playlist), "Mix"), None)),
            ("swap_a_and_b", (None, None, (str(playlist), "Mix"))),
            ("swap_current_and_b", (str(playlist), None, None)),
        ):
            with self.urlopen(urllib.request.Request(
                self.base_url + "/api/" + action, data=b"", method="POST",
            ), timeout=WAIT_SECONDS) as response:
                self.assertEqual(response.status, 202)
            self.control.report(action)
            self.waiter.wait_for(lambda s: action in s.app_status)
            status = self.control.status()
            self.assertEqual((status.playlist_path or None, status.playlist_a, status.playlist_b), expected)
        with self.urlopen(self.base_url + "/api/status", timeout=WAIT_SECONDS) as response:
            status = json.load(response)
        self.assertEqual(status["playlist_slot_swap_controls"],
                         ["swap_current_and_a", "swap_current_and_b", "swap_a_and_b"])
        self.assertEqual(status["playlist_slot_append_controls"], ["append_a_to_showing"])
        self.assertEqual(
            [status["button_labels"][action] for action in status["playlist_slot_swap_controls"]],
            ["swap showing and A", "swap showing and B", "swap A and B"],
        )
        self.assertEqual(
            [status["button_labels"][action] for action in status["playlist_slot_clear_controls"]],
            ["clear slot showing", "clear slot A", "clear slot B"],
        )
        with self.urlopen(self.base_url, timeout=WAIT_SECONDS) as response:
            page = response.read().decode("utf-8")
        action_row = page.split('<div id="playlist_slot_clear_actions">', 1)[1].split("</div>", 1)[0]
        for action in status["playlist_slot_swap_controls"]:
            self.assertIn(f'id="{action}"', action_row)
        append_row = page.split('<div id="playlist_slot_append_actions">', 1)[1].split("</div>", 1)[0]
        self.assertIn('id="append_a_to_showing"', append_row)

    @unittest.skipUnless(shutil.which("node"), "needs Node.js to test web playlist buttons")
    def test_swap_playlist_buttons_follow_slot_state(self):
        page = slopstream_web.WEB_PAGE
        start = page.index("function updatePlaylistListButtons()")
        end = page.index("\nfunction renderPlaylists", start)
        script = """
const assert = require("node:assert/strict");
const nodes = {};
const byId = id => nodes[id] ??= {};
let selectedPath = "";
const selectedPlaylistPath = () => selectedPath || (latest ? latest.playlist_path : "");
const selectedPlaylistEntryPath = () => selectedPath;
let latest = null;
let closedMessage = "";
""" + page[start:end] + """
function check(current, a, b, expected) {
  latest = {playlist_path: current, playlist_a: a, playlist_b: b};
  updatePlaylistListButtons();
  assert.deepEqual(["swap_current_and_a", "swap_current_and_b", "swap_a_and_b"]
    .map(id => !byId(id).disabled), expected);
}
check("", null, null, [false, false, false]);
check("current", null, null, [true, true, false]);
check("", {path: "a"}, null, [true, false, true]);
check("", null, {path: "b"}, [false, true, true]);
assert.equal(byId("append_a_to_showing").disabled, true);
assert.deepEqual(["set_slot_current", "set_slot_a", "set_slot_b"].map(id => byId(id).disabled),
  [true, true, true]);
selectedPath = "selected";
check("", null, null, [false, false, false]);
assert.deepEqual(["set_slot_current", "set_slot_a", "set_slot_b"].map(id => byId(id).disabled),
  [false, false, false]);
check("", {path: "a"}, null, [true, false, true]);
assert.equal(byId("append_a_to_showing").disabled, false);
closedMessage = "closed";
check("current", {path: "a"}, {path: "b"}, [false, false, false]);
assert.deepEqual(["set_slot_current", "set_slot_a", "set_slot_b"].map(id => byId(id).disabled),
  [true, true, true]);
"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=WAIT_SECONDS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_add_from_browse_api_resolves_directory_and_recursive_files(self):
        self.web._browser = slopstream_browse.FileBrowser([self.tmp_dir])
        nested = self.tmp_dir / "nested"
        nested.mkdir()
        deep = nested / "deep"
        deep.mkdir()
        direct = nested / "Direct.mp3"
        direct.write_bytes(b"direct")
        recursive = deep / "Recursive.ogg"
        recursive.write_bytes(b"recursive")

        def add(target, selected, recursive_flag):
            request = urllib.request.Request(
                self.base_url + "/api/add_from_browse",
                data=json.dumps({
                    "location": str(nested), "selected": selected,
                    "recursive": recursive_flag, "target": target,
                }).encode(),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with self.urlopen(request, timeout=WAIT_SECONDS) as response:
                self.assertEqual(response.status, 202)

        add("current", None, False)
        self.waiter.wait_for(lambda s: s.playlist_files == (str(direct),))
        add("a", None, True)
        self.waiter.wait_for(lambda s: s.playlist_a is not None)
        a_path = Path(self.control.status().playlist_a[0])
        self.assertEqual(
            self.control._playlist_store.read(a_path)["files"],
            [str(recursive), str(direct)],
        )
        playlist = slopstream_playlist.PlaylistStore(
            self.tmp_dir / "app_data",
        ).create("Other", str(self.media))
        invalid = urllib.request.Request(
            self.base_url + "/api/add_from_browse",
            data=json.dumps({
                "location": str(nested), "selected": str(playlist),
                "recursive": False, "target": "b",
            }).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.urlopen(invalid, timeout=WAIT_SECONDS)
        self.assertEqual(error.exception.code, 400)
        error.exception.close()

    def test_delete_from_browse_api_removes_selected_file(self):
        self.web._browser = slopstream_browse.FileBrowser([self.tmp_dir])
        deletable = self.tmp_dir / "delete.mp3"
        deletable.write_bytes(b"delete")
        request = urllib.request.Request(
            self.base_url + "/api/delete_from_browse",
            data=json.dumps({
                "location": str(self.tmp_dir),
                "path": str(deletable),
                "kind": "media",
            }).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with self.urlopen(request, timeout=WAIT_SECONDS) as response:
            self.assertEqual(response.status, 202)
        self.assertFalse(deletable.exists())

    def test_browse_search_api_supports_local_recursive_and_root_scope(self):
        self.web._browser = slopstream_browse.FileBrowser([self.tmp_dir])
        nested = self.tmp_dir / "nested"
        nested.mkdir()
        local = self.tmp_dir / "find-local.mp3"
        child = nested / "find-child.mp3"
        local.write_bytes(b"local")
        child.write_bytes(b"child")

        def search(path, recursive):
            query = urllib.parse.urlencode({
                "path": str(path), "terms": "find", "recursive": str(recursive).lower(),
            })
            with self.urlopen(
                self.base_url + "/api/browse_search?" + query, timeout=WAIT_SECONDS,
            ) as response:
                return json.load(response)["results"]

        self.assertEqual(
            [item["path"] for item in search(self.tmp_dir, False)], [str(local)],
        )
        self.assertEqual(
            [item["path"] for item in search(self.tmp_dir, True)], [str(local), str(child)],
        )
        self.assertEqual(
            [item["path"] for item in search(nested, True)], [str(child)],
        )
        query = urllib.parse.urlencode({
            "path": str(nested), "terms": "find", "recursive": "true",
        })
        with self.urlopen(
            self.base_url + "/api/browse_search?" + query, timeout=WAIT_SECONDS,
        ) as response:
            payload = json.load(response)
        self.assertEqual(payload["roots"], [str(nested.resolve())])
        home = str(self.tmp_dir.resolve())
        query = urllib.parse.urlencode({"selected": home, "terms": "find", "recursive": "true"})
        with self.urlopen(
            self.base_url + "/api/browse_search?" + query, timeout=WAIT_SECONDS,
        ) as response:
            payload = json.load(response)
        self.assertEqual(payload["roots"], [home])
        self.assertEqual(
            [item["path"] for item in payload["results"]],
            [str(Path(home, local.name)), str(Path(home, "nested", child.name))],
        )

    def test_seek_and_playback_toggle_api(self):
        def action(name):
            with self.urlopen(urllib.request.Request(
                    self.base_url + "/api/" + name, data=b"", method="POST"), timeout=WAIT_SECONDS) as response:
                self.assertEqual(response.status, 202)

        for name in ("loop_song", "loop_playlist", "random_play"):
            action(name)
        action("forward_10_seconds")
        self.waiter.wait_for(lambda s: s.loop_song and s.loop_playlist and s.random_play and s.position_seconds == 10)
        with self.urlopen(self.base_url + "/api/status", timeout=WAIT_SECONDS) as response:
            status = json.load(response)
        self.assertEqual(status["toggles"], {"loop_song": True, "loop_playlist": True, "random_play": True})
        self.assertEqual(status["position_seconds"], 10)
        action("back_10_seconds")
        action("loop_song")
        self.waiter.wait_for(lambda s: not s.loop_song and s.loop_playlist and s.position_seconds == 0)

    def test_play_and_remove_playlist_api(self):
        store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
        playlist = store.create("Mix", str(self.media))
        self.control.refresh_playlists()
        self.waiter.wait_for(lambda s: ("Mix", str(playlist)) in s.playlists)

        def action(name, path):
            return self.urlopen(urllib.request.Request(
                self.base_url + "/api/" + name, data=json.dumps({"path": path}).encode(),
                headers={"Content-Type": "application/json"}, method="POST",
            ), timeout=WAIT_SECONDS)

        with self.assertRaises(urllib.error.HTTPError) as error:
            action("remove_playlist", "")
        self.assertEqual(error.exception.code, 400)
        with action("play_playlist", str(playlist)) as response:
            self.assertEqual(response.status, 202)
        self.waiter.wait_for(lambda s: s.playing_playlist_path == str(playlist)
                              and not s.playlist_path and s.state == "playing")
        with action("remove_playlist", str(playlist)) as response:
            self.assertEqual(response.status, 202)
        self.control.report("playlist removed")
        self.waiter.wait_for(lambda s: "playlist removed" in s.app_status
                              and not s.playing_playlist_path and ("Mix", str(playlist)) not in s.playlists)
        self.assertFalse(playlist.exists())
        self.assertTrue(self.media.exists())

    def test_selecting_unrelated_playlist_updates_player_status_api(self):
        playlist = self.tmp_dir / "mix.playlist.json"
        playlist.write_text('{"name": "mix", "files": []}', encoding="utf-8")
        self.control.play()
        self.waiter.wait_for(lambda s: s.state == "playing")
        request = urllib.request.Request(
            self.base_url + "/api/open_playlist", data=json.dumps({"path": str(playlist)}).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with self.urlopen(request, timeout=WAIT_SECONDS) as response:
            self.assertEqual(response.status, 202)
        self.waiter.wait_for(lambda s: s.playlist_path == str(playlist) and s.state == "playing")
        with self.urlopen(self.base_url + "/api/status", timeout=WAIT_SECONDS) as response:
            status = json.load(response)
        self.assertEqual(status["playlist_path"], str(playlist))
        self.assertEqual(status["state"], "playing")
        self.assertEqual(status["playlist_status_text"], "playing playlist: no list selected")

    def test_create_playlist_api_for_browse_sources(self):
        self.web._browser = slopstream_browse.FileBrowser([self.tmp_dir])
        folder = self.tmp_dir / "folder"
        folder.mkdir()
        song = folder / "song.mp3"
        song.write_bytes(b"song")
        original = self.tmp_dir / "original.playlist.json"
        original.write_text(json.dumps({"name": "Original", "files": [str(song), str(self.media)]}),
                            encoding="utf-8")

        def create(location, selected):
            request = urllib.request.Request(
                self.base_url + "/api/create_playlist",
                data=json.dumps({"location": location, "selected": selected}).encode(),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            return self.urlopen(request, timeout=WAIT_SECONDS)

        expected = [str(self.media)]
        for location, selected, files in (
            (None, str(song), expected),
            (str(self.tmp_dir), None, expected),
            (str(self.tmp_dir), str(folder), [str(song)]),
            (str(self.tmp_dir), str(self.media), expected),
            (str(self.tmp_dir), str(original), [str(song), str(self.media)]),
        ):
            previous_path = self.control.status().playlist_path
            with create(location, selected) as response:
                self.assertEqual(response.status, 202)
            self.waiter.wait_for(lambda s: s.playlist_path != previous_path and s.playlist_files == tuple(files)
                                 and (not previous_path or s.playlist_a == (previous_path, "unnamed")))
            self.assertEqual(self.control.status().playlist_name, "unnamed")
        with self.assertRaises(urllib.error.HTTPError) as error:
            create(str(self.tmp_dir), str(folder / "song.mp3"))
        self.assertEqual(error.exception.code, 400)

    def test_create_playlist_api_waits_for_completion_and_reports_failure(self):
        started = threading.Event()
        release = threading.Event()
        store = self.control._playlist_store
        assert store is not None
        create = store.create_from_files

        def delayed_create(name, files):
            started.set()
            if not release.wait(WAIT_SECONDS):
                raise TimeoutError("test did not release playlist creation")
            return create(name, files)

        def request():
            return self.urlopen(urllib.request.Request(
                self.base_url + "/api/create_playlist",
                data=json.dumps({"location": str(self.tmp_dir), "selected": str(self.media)}).encode(),
                headers={"Content-Type": "application/json"}, method="POST",
            ), timeout=WAIT_SECONDS)

        with mock.patch.object(store, "create_from_files", side_effect=delayed_create):
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(request)
                try:
                    self.assertTrue(started.wait(WAIT_SECONDS))
                    self.assertFalse(future.done())
                    self.assertEqual(self.control.status().playlist_path, "")
                finally:
                    release.set()
                with future.result(timeout=WAIT_SECONDS) as response:
                    self.assertEqual(response.status, 202)
                    self.assertEqual(self.control.status().playlist_files, (str(self.media),))

        with mock.patch.object(store, "create_from_files", side_effect=OSError("disk full")):
            with self.assertRaises(urllib.error.HTTPError) as error:
                request()
            self.assertEqual(error.exception.code, 500)
            self.assertIn("disk full", error.exception.read().decode())

    def test_media_finished_api_validates_media_id(self):
        def finish(media_id):
            request = urllib.request.Request(
                self.base_url + "/api/media_finished", data=json.dumps({"media_id": media_id}).encode(),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            return self.urlopen(request, timeout=WAIT_SECONDS)

        with self.assertRaises(urllib.error.HTTPError) as error:
            finish(True)
        self.assertEqual(error.exception.code, 400)
        with finish(self.control.status().media_id) as response:
            self.assertEqual(response.status, 202)

    def test_playlist_entry_actions_api(self):
        playlist = self.tmp_dir / "mix.playlist.json"
        playlist.write_text(json.dumps({"name": "mix", "files": [str(self.media)]}), encoding="utf-8")
        self.control.open_playlist(playlist)
        self.waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        revision = self.control.status().to_dict()["playlist_revision"]

        def action(name, index):
            payload = {"path": str(playlist), "revision": revision, "index": index}
            return self.urlopen(urllib.request.Request(
                self.base_url + "/api/" + name, data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"}, method="POST",
            ), timeout=WAIT_SECONDS)

        with self.assertRaises(urllib.error.HTTPError) as error:
            action("remove_playlist_entry", True)
        self.assertEqual(error.exception.code, 400)
        with action("play_playlist_entry", 0) as response:
            self.assertEqual(response.status, 202)
        self.waiter.wait_for(lambda s: s.state == "playing" and s.media_id > 1)
        with action("remove_playlist_entry", 0) as response:
            self.assertEqual(response.status, 202)
        self.waiter.wait_for(lambda s: s.playlist_playback_detached)
        self.assertEqual(self.control.status().state, "playing")
        self.assertTrue(self.media.exists())

    def test_rename_playlist_api(self):
        playlist = self.tmp_dir / "mix.playlist.json"
        playlist.write_text(json.dumps({"name": "mix", "files": [str(self.media)]}), encoding="utf-8")
        self.control.open_playlist(playlist)
        self.waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        self.control.play_playlist(str(playlist))
        self.waiter.wait_for(lambda s: s.playlist_path == str(playlist) and s.state == "playing")

        def request(name):
            return urllib.request.Request(
                self.base_url + "/api/rename_playlist",
                data=json.dumps({"path": str(playlist), "name": name}).encode(),
                headers={"Content-Type": "application/json"}, method="POST",
            )

        with self.assertRaises(urllib.error.HTTPError) as error:
            self.urlopen(request(" "), timeout=WAIT_SECONDS)
        self.assertEqual(error.exception.code, 400)
        with self.urlopen(request("new mix"), timeout=WAIT_SECONDS) as response:
            self.assertEqual(response.status, 202)
        self.waiter.wait_for(lambda s: s.playlist_name == "new mix")
        self.assertEqual(Path(self.control.status().playlist_path).name, "u.new_mix.0.playlist.json")
        with self.urlopen(self.base_url + "/api/status", timeout=WAIT_SECONDS) as response:
            status = json.load(response)
        self.assertEqual(status["state"], "playing")
        self.assertEqual(status["playlist_status_text"], "playing playlist: new mix")

    def test_page_status_events_and_actions(self):
        with self.urlopen(self.base_url + "/", timeout=WAIT_SECONDS) as response:
            page = response.read().decode("utf-8")
        self.assertIn("slopstream", page)
        self.assertIn("<audio", page)
        self.assertIn('id="copy_url"', page)
        self.assertIn('id="activity_spinner"', page)
        self.assertIn('<div id="interface_controls"><a id="web_url"', page)
        self.assertIn(
            'renderButtons(byId("interface_controls"), s.interface_controls, '
            "s.button_labels, interfaceAction, 2);",
            page,
        )
        self.assertIn("browseSearchRequest", page)
        self.assertIn('id="tab_panel"', page)
        self.assertIn('id="page_playlist" data-tab="playlist"', page)
        self.assertIn('id="page_playlists" data-tab="playlists"', page)
        self.assertNotIn('id="browse_create"', page)
        self.assertIn('id="browse_recursive"', page)
        self.assertIn('id="browse_add_current"', page)
        self.assertIn('id="browse_search_terms"', page)
        self.assertIn('id="browse_search_start_recursive"', page)
        self.assertIn('id="playlist_file_search_terms"', page)
        self.assertIn('id="playlist_list_search_terms"', page)
        self.assertEqual(page.count(">showing playlist</button>"), 2)
        self.assertIn('id="playing_playlist_name"', page)
        self.assertEqual(page.count(">playing playlist</button>"), 1)
        self.assertNotRegex(page, r"/\*[A-Z_]+\*/")  # every placeholder was filled in

        with self.urlopen(self.base_url + "/api/status", timeout=WAIT_SECONDS) as response:
            status = json.load(response)
        self.assertEqual(status["display_media_name"], "My Song")
        self.assertEqual(status["version_text"], f"version {slopstream_version.__version__}")
        self.assertEqual(status["controls"], ["play", "pause", "back_10_seconds", "forward_10_seconds", "stop"])
        self.assertEqual(status["playlist_file_names"], [])
        self.assertEqual(status["playlist_status_text"], "playing playlist: no list selected")
        self.assertEqual(status["web_url"], self.web.url)
        self.assertTrue(self.web.url.endswith(f":{self.web.port}/"))

        events = self.urlopen(self.base_url + "/api/events", timeout=WAIT_SECONDS)
        pushed = [self.read_event(events)]
        self.assertEqual(pushed[0]["state"], "stopped")

        request = urllib.request.Request(self.base_url + "/api/play", method="POST")
        with self.urlopen(request, timeout=WAIT_SECONDS) as response:
            self.assertEqual(response.status, 202)
        while pushed[-1]["state"] != "playing":
            pushed.append(self.read_event(events))
        # Connecting changed the application status line, which every interface is sent.
        self.assertIn("1 web interface open", [event["app_status_text"] for event in pushed])
        self.assertEqual(pushed[-1]["active_control"], "play")

        # Closing the only browser is losing every interface: playback pauses.
        events.close()
        self.waiter.wait_for(lambda s: s.state == "paused")

        bad = urllib.request.Request(self.base_url + "/api/explode", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.urlopen(bad, timeout=WAIT_SECONDS)
        self.assertEqual(caught.exception.code, 404)
        caught.exception.close()

    def test_browse_and_open_media_and_playlist(self):
        playlist = self.tmp_dir / "mix.playlist.json"
        playlist.write_text('{"name": "mix", "files": []}', encoding="utf-8")
        location = urllib.parse.urlencode({"path": str(self.tmp_dir)})
        with self.urlopen(self.base_url + "/api/browse?" + location, timeout=WAIT_SECONDS) as response:
            listing = json.load(response)
        self.assertEqual(listing["location"], str(self.tmp_dir))
        kinds = {entry["name"]: entry["kind"] for entry in listing["entries"]}
        self.assertEqual(kinds[self.media.name], "media")
        self.assertEqual(kinds[playlist.name], "playlist")

        def open_file(action, path):
            request = urllib.request.Request(
                self.base_url + "/api/open_" + action, data=json.dumps({"path": str(path)}).encode(),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            return self.urlopen(request, timeout=WAIT_SECONDS)

        with open_file("playlist", playlist) as response:
            self.assertEqual(response.status, 202)
        self.waiter.wait_for(lambda s: s.playlist_path == str(playlist))
        with open_file("media", self.media) as response:
            self.assertEqual(response.status, 202)
        self.waiter.wait_for(lambda s: s.state == "playing" and s.media_path == str(self.media)
                             and s.playlist_path == str(playlist))
        with self.urlopen(self.base_url + "/api/status", timeout=WAIT_SECONDS) as response:
            self.assertEqual(json.load(response)["playlist_status_text"], "playing playlist: no list selected")
        request = urllib.request.Request(self.base_url + "/api/add_to_playlist", data=b"", method="POST")
        with self.urlopen(request, timeout=WAIT_SECONDS) as response:
            self.assertEqual(response.status, 202)
        self.waiter.wait_for(lambda s: s.playlist_files == (str(self.media),))
        with self.urlopen(self.base_url + "/api/status", timeout=WAIT_SECONDS) as response:
            self.assertEqual(json.load(response)["playlist_file_names"], [self.media.name])
        with self.assertRaises(urllib.error.HTTPError) as error:
            open_file("media", playlist)
        self.assertEqual(error.exception.code, 400)
        with self.assertRaises(urllib.error.HTTPError):
            self.urlopen(self.base_url + "/api/browse?path=relative", timeout=WAIT_SECONDS)

    def test_media_served_with_ranges(self):
        media_url = self.base_url + self.control.status().media_url()
        with self.urlopen(media_url, timeout=WAIT_SECONDS) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Content-Type"], "audio/mpeg")
            self.assertEqual(response.read(), self.media.read_bytes())

        ranged = urllib.request.Request(media_url, headers={"Range": "bytes=10-19"})
        with self.urlopen(ranged, timeout=WAIT_SECONDS) as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(response.headers["Content-Range"], f"bytes 10-19/{self.media.stat().st_size}")
            self.assertEqual(response.read(), self.media.read_bytes()[10:20])

        with self.urlopen(self.base_url + "/slopstream.jpeg", timeout=WAIT_SECONDS) as response:
            self.assertEqual(response.headers["Content-Type"], "image/jpeg")
            self.assertEqual(response.read(), slopstream_common.find_app_image().read_bytes())

        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.urlopen(self.base_url + "/media/999/other.mp3", timeout=WAIT_SECONDS)
        self.assertEqual(caught.exception.code, 404)
        caught.exception.close()

    def test_quit_all_closes_every_browser_and_exits(self):
        events = self.urlopen(self.base_url + "/api/events", timeout=WAIT_SECONDS)
        first = self.read_event(events)
        self.assertEqual(first["interface_controls"], ["quit", "quit_all"])
        self.assertIn("quit", first["button_labels"]["quit"])

        request = urllib.request.Request(self.base_url + "/api/quit_all", method="POST")
        with self.urlopen(request, timeout=WAIT_SECONDS) as response:
            self.assertEqual(response.status, 202)
        self.assertTrue(self.control._exit_event.wait(WAIT_SECONDS))

        # Shutting the web interface down tells each browser not to reconnect.
        self.web.shutdown()
        lines = events.read().decode("utf-8").splitlines()
        events.close()
        self.assertIn("event: close", lines)

    @unittest.skipUnless(shutil.which("node"), "needs Node.js to test browser window closing")
    def test_web_quit_tries_to_close_browser_window_once(self):
        page = slopstream_web.WEB_PAGE
        start = page.index("function closeInterface(")
        end = page.index("\nfunction interfaceAction", start)
        script = """
const assert = require("node:assert/strict");
let closedMessage = "";
let timelineFrame = null;
let closeCalls = 0;
const finishPlaylistEdit = () => {};
const events = {close() {}};
const audio = {pause() {}, removeAttribute() {}, load() {}};
const document = {querySelectorAll() { return [{disabled: false}]; }};
const renderStatusText = () => {};
const window = {close() { closeCalls++; }};
""" + page[start:end] + """
closeInterface("closed");
closeInterface("closed again");
assert.equal(closeCalls, 1);
"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=WAIT_SECONDS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


@unittest.skipIf(os.name == "nt", "tests the Linux pactl implementation, which needs POSIX pipes")
class DesktopVolumeTest(unittest.TestCase):
    def test_tracks_default_output_events_and_sets_volume_without_losing_balance(self):
        read_fd, write_fd = os.pipe()
        process = mock.MagicMock()
        process.stdout = os.fdopen(read_fd, "rb")
        process.poll.return_value = None
        process.terminate.side_effect = lambda: os.close(write_fd)
        outputs = {"first": ([50, 25], False), "second": ([70, 70], True)}
        default = ["first"]
        fail_read = [False]
        updates = []
        condition = threading.Condition()

        def notify(percent, message, generation):
            with condition:
                updates.append((percent, message, generation))
                condition.notify_all()

        def command(args, **kwargs):
            action, *arguments = args[1:]
            if fail_read[0] and action == "get-sink-volume":
                raise subprocess.CalledProcessError(1, args)
            if action == "get-default-sink":
                result = default[0]
            elif action == "get-sink-volume":
                channels = outputs[arguments[0]][0]
                result = "Volume: " + ", ".join(f"channel: 0 / {value}% / 0 dB" for value in channels)
            elif action == "get-sink-mute":
                result = "Mute: " + ("yes" if outputs[arguments[0]][1] else "no")
            elif action == "set-sink-volume":
                sink, *values = arguments
                outputs[sink] = ([int(value.removesuffix("%")) for value in values], outputs[sink][1])
                result = ""
            elif action == "set-sink-mute":
                sink, _ = arguments
                outputs[sink] = (outputs[sink][0], False)
                result = ""
            else:
                raise AssertionError(f"Unexpected pactl command: {args}")
            return subprocess.CompletedProcess(args, 0, stdout=result, stderr="")

        def wait_for(predicate):
            with condition:
                self.assertTrue(condition.wait_for(lambda: any(predicate(item) for item in updates), WAIT_SECONDS))

        with mock.patch("slopstream_volume_linux.subprocess.Popen", return_value=process), \
                mock.patch("slopstream_volume_linux.subprocess.run", side_effect=command):
            volume = slopstream_volume_linux.DesktopVolume(notify)
            volume.start()
            try:
                wait_for(lambda item: item == (50, "", 0))
                outputs["first"] = ([30, 15], False)
                os.write(write_fd, b"Event 'change' on sink #1\n")
                wait_for(lambda item: item == (30, "", 0))
                default[0] = "second"
                os.write(write_fd, b"Event 'change' on server #0\n")
                wait_for(lambda item: item == (0, "", 0))
                generation = volume.set(40)
                wait_for(lambda item: item == (40, "", generation))
                self.assertEqual(outputs["second"], ([40, 40], False))
                default[0] = "first"
                os.write(write_fd, b"Event 'change' on server #0\n")
                wait_for(lambda item: item == (30, "", generation))
                generation = volume.set(80)
                wait_for(lambda item: item == (80, "", generation))
                self.assertEqual(outputs["first"], ([80, 40], False))
                fail_read[0] = True
                os.write(write_fd, b"Event 'change' on sink #1\n")
                wait_for(lambda item: item[0] is None and "Desktop volume unavailable" in item[1])
                fail_read[0] = False
                outputs["first"] = ([60, 30], False)
                os.write(write_fd, b"Event 'change' on sink #1\n")
                wait_for(lambda item: item == (60, "", generation))
            finally:
                volume.close()
        process.terminate.assert_called_once()
        self.assertTrue(process.stdout.closed)

    def test_reports_unavailable_subscription(self):
        updates = []
        notified = threading.Event()

        def notify(*args):
            updates.append(args)
            notified.set()

        with mock.patch("slopstream_volume_linux.subprocess.Popen", side_effect=FileNotFoundError("pactl")):
            volume = slopstream_volume_linux.DesktopVolume(notify)
            volume.start()
            self.assertTrue(notified.wait(WAIT_SECONDS))
            volume.close()
        self.assertIsNone(updates[0][0])
        self.assertIn("pactl", updates[0][1])


@unittest.skipUnless(os.name == "nt" or os.environ.get("DISPLAY"), "needs a display for the desktop UI")
class DesktopQuitTest(TempDirTestCase):
    def tearDown(self):
        # Reclaim destroyed Tk interpreters on their owning thread between tests.
        gc.collect()

    def make_desktop(self):
        control, waiter = self.start_control(no_interface_timeout_seconds=WAIT_SECONDS * 10)
        control.web_client_connected()  # a browser stays open, so closing the desktop alone keeps running
        with mock.patch("slopstream_desktop.DesktopVolume"):
            desktop = slopstream_desktop.DesktopUI(control, 640, 480)
        return control, waiter, desktop

    def test_xplayer_recorded_display_and_tab_clear(self):
        control, _, desktop = self.make_desktop()
        try:
            with mock.patch.object(control, "detect_xplayers"), mock.patch.object(
                control, "clear_xplayer_recording",
            ) as clear:
                desktop._select_tab("xplayer")
                desktop._root.update()
                waveforms = ((0.5,) * 128, (0.25,) * 128)
                desktop._render(dataclasses.replace(
                    control.status(), xplayer_recorded_path=str(self.media), xplayer_waveforms=waveforms,
                ))
                self.assertEqual(desktop._xplayer_recorded_path.get(), str(self.media))
                for canvas in desktop._xplayer_waveform_canvases:
                    self.assertEqual((canvas.winfo_width(), canvas.winfo_height()), (128, 64))
                    self.assertEqual(len(canvas.find_all()), 128)
                    self.assertLessEqual(
                        canvas.winfo_rooty() + canvas.winfo_height(),
                        desktop._tab_pages["xplayer"].winfo_rooty()
                        + desktop._tab_pages["xplayer"].winfo_height(),
                    )
                desktop._render(dataclasses.replace(
                    control.status(), xplayer_recorded_path=str(self.media), xplayer_waveforms=waveforms,
                    xplayer_record_duration_seconds=3, xplayer_left_trim_seconds=0.4,
                    xplayer_right_trim_seconds=0.75, xplayer_left_trim_2_seconds=1.2,
                    xplayer_right_trim_2_seconds=1.5,
                ))
                for canvas, expected_positions in zip(desktop._xplayer_waveform_canvases, ((10, 31), (58, 38))):
                    markers = canvas.find_all()[128:]
                    self.assertEqual(len(markers), 2)
                    for marker, expected_x in zip(markers, expected_positions):
                        self.assertEqual(canvas.itemcget(marker, "fill"), "#ff0000")
                        self.assertEqual(canvas.coords(marker), [expected_x, 0, expected_x, 64])
                self.assertTrue(all(
                    str(button["state"]) == "normal" for button in desktop._xplayer_trim_buttons.values()
                ))
                with mock.patch.object(control, "perform") as perform:
                    for action in slopstream_common.XPLAYER_TRIM_ACTIONS:
                        desktop._xplayer_trim_buttons[action].invoke()
                        perform.assert_called_with(action)
                desktop._render(dataclasses.replace(
                    control.status(), xplayer_recorded_path=str(self.media), xplayer_waveforms=waveforms,
                    xplayer_record_duration_seconds=1, xplayer_left_trim_seconds=1, xplayer_right_trim_seconds=1,
                    xplayer_left_trim_2_seconds=1, xplayer_right_trim_2_seconds=1,
                ))
                self.assertEqual(str(desktop._xplayer_trim_buttons["xplayer_left_trim_1"]["state"]), "disabled")
                self.assertEqual(str(desktop._xplayer_trim_buttons["xplayer_right_trim_1"]["state"]), "disabled")
                self.assertEqual(str(desktop._xplayer_trim_buttons["xplayer_left_trim_2"]["state"]), "disabled")
                self.assertEqual(str(desktop._xplayer_trim_buttons["xplayer_right_trim_2"]["state"]), "disabled")
                self.assertEqual(str(desktop._xplayer_trim_buttons["xplayer_trim_play"]["state"]), "normal")
                desktop._select_tab("record")
                clear.assert_called_once_with()
                desktop._render(control.status())
                self.assertEqual(desktop._xplayer_recorded_path.get(), "")
                self.assertTrue(all(not canvas.find_all() for canvas in desktop._xplayer_waveform_canvases))
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_record_tab_shows_shared_exclusive_source(self):
        control, waiter, desktop = self.make_desktop()
        try:
            self.assertEqual(list(desktop._tab_buttons)[-3:], ["auth", "record", "xplayer"])
            desktop._select_tab("record")
            desktop._render(control.status())
            buttons = desktop._record_source_buttons
            self.assertEqual(buttons["select_record_input"].cget("text"), "input")
            self.assertEqual(buttons["select_record_monitor"].cget("text"), "monitor")
            self.assertEqual(str(buttons["select_record_input"]["relief"]), "sunken")
            self.assertIsNone(control.status().xplayer_selected)
            self.assertEqual(
                desktop._xplayer_status_labels["select_xplayer1"].cget("text"),
                "availability unknown",
            )
            self.assertEqual(
                desktop._xplayer_status_labels["select_xplayer2"].cget("text"),
                "availability unknown",
            )
            self.assertEqual(desktop._xplayer_scan_button.cget("text"), "scan")
            self.assertEqual(str(desktop._xplayer_search_entry["state"]), "disabled")
            self.assertEqual(desktop._xplayer_window_state_label.cget("text"), "state: unknown")
            self.assertEqual(
                list(desktop._xplayer_control_buttons),
                ["xplayer_play", "xplayer_pause", "xplayer_stop", "xplayer_record"],
            )
            desktop._show_images()
            with mock.patch.object(
                desktop._control,
                "status",
                return_value=dataclasses.replace(
                    control.status(),
                    xplayer_preview_data_url=(
                        "data:image/png;base64,"
                        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
                    ),
                ),
            ):
                desktop._render(desktop._control.status())
            self.assertIsNotNone(desktop._xplayer_preview_photo)
            desktop._select_tab("xplayer")
            desktop._root.update()
            desktop._render(dataclasses.replace(
                control.status(), xplayer_selected="xplayer1", xplayer1_state="album",
            ))
            self.assertEqual(desktop._xplayer_window_state_label.cget("text"), "state: album")
            page_height = desktop._tab_pages["xplayer"].winfo_height()
            first_y = desktop._xplayer_buttons["select_xplayer1"].winfo_rooty()
            second_y = desktop._xplayer_buttons["select_xplayer2"].winfo_rooty()
            page_y = desktop._tab_pages["xplayer"].winfo_rooty()
            self.assertLess(first_y - page_y, page_height / 4)
            self.assertLess(first_y, second_y)
            desktop._xplayer_buttons["select_xplayer2"].invoke()
            waiter.wait_for(lambda s: s.xplayer_selected == "xplayer2")
            with mock.patch.object(control, "search_xplayer") as search:
                desktop._xplayer_search_entry.configure(state=desktop._tk.NORMAL)
                desktop._xplayer_search_entry.delete(0, "end")
                desktop._xplayer_search_entry.insert(0, "Desktop Query 903")
                desktop._xplayer_search_entry.focus_force()
                desktop._root.update()
                with mock.patch.object(desktop._root, "quit") as quit_window:
                    desktop._xplayer_search_entry.event_generate("<Return>")
                    desktop._root.update()
                    quit_window.assert_not_called()
                search.assert_called_once_with("Desktop Query 903")
            desktop._render(dataclasses.replace(
                control.status(), xplayer_search_clear_revision=1,
            ))
            self.assertEqual(desktop._xplayer_search_entry.get(), "")
            desktop._select_tab("xplayer")
            waiter.wait_for(lambda s: s.xplayer1_availability != "availability unknown"
                            and s.xplayer2_availability != "availability unknown")
            self.assertEqual(str(buttons["select_record_monitor"]["relief"]), "raised")
            self.assertEqual(desktop._record_buttons["record"]["state"], "normal")
            self.assertEqual(desktop._record_buttons["pause_recording"]["state"], "disabled")
            self.assertEqual(desktop._record_buttons["stop_recording"]["state"], "disabled")
            self.assertEqual(desktop._record_buttons["done_recording"]["state"], "disabled")
            buttons["select_record_monitor"].invoke()
            waiter.wait_for(lambda s: s.record_source == "monitor")
            desktop._render(control.status())
            self.assertEqual(str(buttons["select_record_input"]["relief"]), "raised")
            self.assertEqual(str(buttons["select_record_monitor"]["relief"]), "sunken")
            control.perform("select_record_input")
            control.report("input selected")
            waiter.wait_for(lambda s: "input selected" in s.app_status)
            desktop._render(control.status())
            self.assertEqual(str(buttons["select_record_input"]["relief"]), "sunken")
            completed = self.tmp_dir / "recording_9.mp3"
            completed.write_bytes(b"recording")
            control._recorder_status_changed(slopstream_recorder.RecorderStatus(
                state="stopped", path=str(completed), successful=True,
            ))
            waiter.wait_for(lambda s: s.record_successful and s.record_path == str(completed))
            desktop._render(control.status())
            self.assertEqual(desktop._record_path_label.cget("text"), str(completed))
            desktop._select_tab("player")
            desktop._select_tab("record")
            self.assertEqual(desktop._record_path_label.cget("text"), "")
            desktop._record_buttons["done_recording"].invoke()
            self.assertEqual(desktop._selected_tab, "player")
            waiter.wait_for(lambda s: not s.record_path and s.media_path == str(completed))
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_auth_tab_updates_password_toggle_and_mac_lists(self):
        control, _ = self.start_control(no_interface_timeout_seconds=WAIT_SECONDS * 10)
        data_dir = self.tmp_dir / "app_data"
        auth = slopstream_auth.AuthManager(data_dir, slopstream_config.load_config(data_dir))
        with mock.patch("slopstream_desktop.DesktopVolume"):
            desktop = slopstream_desktop.DesktopUI(control, 640, 480, auth=auth)
        try:
            desktop._select_tab("auth")
            desktop._auth_password.insert(0, "test password")
            desktop._auth_save_password(None)
            desktop._auth_executor.submit(lambda: None).result(timeout=WAIT_SECONDS)
            self.assertEqual(auth.snapshot()["password"], "test password")
            desktop._auth_enforcing.invoke()
            desktop._auth_executor.submit(lambda: None).result(timeout=WAIT_SECONDS)
            self.assertTrue(auth.snapshot()["enforcing"])
            mac = "02:11:22:33:44:55"
            auth.connected("test", ("192.0.2.10", mac, False), None)
            desktop._render(control.status())
            desktop._auth_lists["active"].selection_set(0)
            desktop._auth_list_action("active", "add")
            desktop._auth_executor.submit(lambda: None).result(timeout=WAIT_SECONDS)
            desktop._render(control.status())
            self.assertEqual(auth.snapshot()["allowed_macs"], [mac])
            desktop._auth_lists["allowed"].selection_set(0)
            desktop._auth_list_action("allowed", "remove")
            desktop._auth_executor.submit(lambda: None).result(timeout=WAIT_SECONDS)
            self.assertEqual(auth.snapshot()["active_macs"], [mac])
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_playlist_timeline_and_local_volume_slider(self):
        control, waiter, desktop = self.make_desktop()
        try:
            desktop._root.update_idletasks()
            status = dataclasses.replace(control.status(), state="paused", position_seconds=5,
                                         playlist_timeline_visible=True, playlist_position_base_seconds=20,
                                         playlist_duration_seconds=None)
            desktop._render(status)
            desktop._root.update_idletasks()
            self.assertTrue(desktop._playlist_timeline_frame.winfo_ismapped())
            self.assertEqual(desktop._playlist_timeline_elapsed["text"], "25")
            self.assertEqual(desktop._playlist_timeline_duration["text"], "--:--:--")
            self.assertEqual(len(desktop._playlist_timeline_canvas.find_all()), 3)
            desktop._render(dataclasses.replace(status, playlist_duration_seconds=100))
            self.assertEqual(desktop._playlist_timeline_duration["text"], "01:40")
            self.assertEqual(len(desktop._playlist_timeline_canvas.find_all()), 5)
            desktop._render(dataclasses.replace(status, playlist_timeline_visible=False))
            self.assertFalse(desktop._playlist_timeline_frame.winfo_ismapped())

            volume = desktop._volume_canvas
            desktop._on_volume(50, "", 0)
            desktop._root.update()
            self.assertEqual(desktop._volume_percent, 50)
            with mock.patch.object(control, "perform") as perform:
                desktop._system_volume.set.side_effect = (1, 2, 3, 4)
                desktop._volume_drag(types.SimpleNamespace(y=volume.winfo_height() // 2))
                self.assertAlmostEqual(desktop._volume_percent, 50, delta=1)
                midpoint = desktop._volume_percent
                desktop._volume_drag(types.SimpleNamespace(y=-100))
                self.assertEqual(desktop._volume_percent, 100)
                desktop._volume_drag(types.SimpleNamespace(y=volume.winfo_height() + 100))
                self.assertEqual(desktop._volume_percent, 0)
                desktop._change_volume(1)
                self.assertEqual(desktop._volume_percent, 1)
                perform.assert_not_called()
                self.assertEqual(desktop._system_volume.set.call_args_list,
                                 [mock.call(midpoint), mock.call(100), mock.call(0), mock.call(1)])
            desktop._on_volume(70, "", 3)
            desktop._root.update()
            self.assertEqual(desktop._volume_percent, 1)
            desktop._on_volume(25, "", 4)
            desktop._root.update()
            self.assertEqual(desktop._volume_percent, 25)
            desktop._on_volume(None, "Desktop volume unavailable", 4)
            desktop._root.update()
            self.assertIsNone(desktop._volume_percent)
            self.assertEqual(desktop._volume_message["text"], "Desktop volume unavailable")
            desktop._volume_drag(types.SimpleNamespace(y=0))
            self.assertEqual(desktop._system_volume.set.call_count, 4)
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_playlist_tabs_support_local_search_navigation_and_wrap(self):
        control, waiter, desktop = self.make_desktop()
        try:
            second = self.tmp_dir / "needle-second.mp3"
            second.write_bytes(b"second")
            store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
            first = store.create_from_files("First", [str(self.media), str(second)])
            target = store.create("needle playlist", str(self.media))
            control.open_playlist(first)
            control.refresh_playlists()
            waiter.wait_for(lambda s: s.playlist_path == str(first)
                            and ("needle playlist", str(target)) in s.playlists)
            desktop._render(control.status())

            file_search = desktop._playlist_searches["files"]
            file_search["entry"].insert(0, "needle")
            desktop._playlist_search_action("files", "search")
            self.assertEqual(file_search["status"]["text"], "item found")
            self.assertEqual(desktop._playlist_file_list.curselection(), (1,))
            desktop._playlist_search_action("files", "search_next")
            self.assertEqual(file_search["status"]["text"], "no items found")
            self.assertEqual(desktop._playlist_file_list.curselection(), ())
            desktop._playlist_search_action("files", "search_wrap")
            desktop._playlist_search_action("files", "search_next")
            self.assertEqual(file_search["status"]["text"], "item found")
            self.assertEqual(desktop._playlist_file_list.curselection(), (1,))

            playlist_search = desktop._playlist_searches["playlists"]
            playlist_search["entry"].insert(0, "needle")
            desktop._playlist_search_action("playlists", "search")
            self.assertEqual(playlist_search["status"]["text"], "item found")
            self.assertEqual(
                desktop._playlist_entries[desktop._playlist_list.curselection()[0]][1],
                str(target),
            )
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_timeline_drag_previews_then_seeks_and_disables_unknown_playlist(self):
        control, waiter, desktop = self.make_desktop()
        try:
            desktop._root.update_idletasks()
            status = dataclasses.replace(control.status(), state="paused", position_seconds=5,
                                         duration_seconds=60, playlist_timeline_visible=True,
                                         playlist_position_base_seconds=60, playlist_duration_seconds=180,
                                         playback_request_id=9)
            desktop._render(status)
            desktop._root.update_idletasks()
            media = desktop._timeline_canvas
            left, right = 8, media.winfo_width() - 8
            with mock.patch.object(control, "seek_media") as seek_media, \
                    mock.patch.object(control, "seek_playlist") as seek_playlist:
                desktop._timeline_drag_start("media", types.SimpleNamespace(x=left))
                desktop._timeline_drag_move(types.SimpleNamespace(x=(left + right) / 2))
                self.assertEqual(desktop._timeline_elapsed["text"], "30")
                seek_media.assert_not_called()
                desktop._timeline_drag_end(types.SimpleNamespace(x=right))
                seek_media.assert_called_once_with(60, status.media_id)
                playlist = desktop._playlist_timeline_canvas
                right = playlist.winfo_width() - 8
                desktop._timeline_drag_start("playlist", types.SimpleNamespace(x=8))
                desktop._timeline_drag_end(types.SimpleNamespace(x=right))
                seek_playlist.assert_called_once_with(180, status.media_id, 9)
                desktop._render(dataclasses.replace(status, playlist_duration_seconds=None))
                desktop._timeline_drag_start("playlist", types.SimpleNamespace(x=100))
                desktop._timeline_drag_end(types.SimpleNamespace(x=100))
                seek_playlist.assert_called_once()
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_playlist_and_media_timelines_align_for_different_time_widths(self):
        control, waiter, desktop = self.make_desktop()
        try:
            status = dataclasses.replace(control.status(), state="paused", position_seconds=5,
                                         playlist_timeline_visible=True, playlist_position_base_seconds=0)
            for media_duration, playlist_duration in ((9, 90061), (90061, None), (120, 400000000)):
                desktop._render(dataclasses.replace(status, duration_seconds=media_duration,
                                                    playlist_duration_seconds=playlist_duration))
                desktop._root.update_idletasks()
                media = desktop._timeline_canvas
                playlist = desktop._playlist_timeline_canvas
                self.assertEqual(media.winfo_rootx(), playlist.winfo_rootx())
                self.assertEqual(media.winfo_width(), playlist.winfo_width())
                self.assertEqual(media.coords(media.find_all()[0]), playlist.coords(playlist.find_all()[0]))

            desktop._render(dataclasses.replace(status, duration_seconds=9, playlist_timeline_visible=False))
            desktop._root.update_idletasks()
            self.assertEqual(desktop._timeline_elapsed_width["text"], "09")
            self.assertEqual(desktop._timeline_duration["text"], "09")
            self.assertEqual(desktop._timeline_frame.grid_columnconfigure(0)["minsize"], 0)
            self.assertEqual(desktop._timeline_frame.grid_columnconfigure(2)["minsize"], 0)
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_timeline_position_duration_and_animation(self):
        control, waiter, desktop = self.make_desktop()
        try:
            desktop._root.update_idletasks()
            status = dataclasses.replace(control.status(), state="paused", position_seconds=3661,
                                         duration_seconds=7322)
            desktop._render(status)
            self.assertEqual(desktop._timeline_elapsed["text"], "01:01:01")
            self.assertEqual(desktop._timeline_duration["text"], "02:02:02")
            canvas = desktop._timeline_canvas
            lines = canvas.find_all()
            self.assertEqual(len(lines), 5)
            left, _, right, _ = canvas.coords(lines[0])
            self.assertAlmostEqual(canvas.coords(lines[3])[0], (left + right) / 2)
            self.assertEqual(canvas.coords(lines[3])[1:], [33.5, (left + right) / 2, 17.0])
            self.assertEqual(canvas.coords(lines[4])[3], 17.0)

            for position_seconds, expected_pixels in ((0, left), (7322, right)):
                desktop._render(dataclasses.replace(status, position_seconds=position_seconds))
                self.assertAlmostEqual(canvas.coords(canvas.find_all()[3])[0], expected_pixels)
            timeline_positions = []
            for position_seconds, expected_text in ((0, "00"), (61, "01:01"), (3661, "01:01:01")):
                desktop._render(dataclasses.replace(status, position_seconds=position_seconds))
                desktop._root.update_idletasks()
                self.assertEqual(desktop._timeline_elapsed["text"], expected_text)
                self.assertEqual(desktop._timeline_elapsed_width["text"], "02:02:02")
                timeline_positions.append(canvas.winfo_x())
            self.assertEqual(len(set(timeline_positions)), 1)
            for duration_seconds, expected_text in ((9, "09"), (59, "59"), (60, "01:00"),
                                                    (3599, "59:59"), (3600, "01:00:00"),
                                                    (86399, "23:59:59"), (86400, "01:00:00:00"),
                                                    (90061, "01:01:01:01"), (8640000, "100:00:00:00")):
                desktop._render(dataclasses.replace(status, position_seconds=0, duration_seconds=duration_seconds))
                self.assertEqual(desktop._timeline_duration["text"], expected_text)
            desktop._render(dataclasses.replace(status, position_seconds=86401, duration_seconds=90061))
            self.assertEqual(desktop._timeline_elapsed["text"], "01:00:00:01")
            self.assertEqual(desktop._timeline_elapsed_width["text"], "01:01:01:01")
            desktop._render(dataclasses.replace(status, duration_seconds=None))
            self.assertEqual(desktop._timeline_duration["text"], "--:--:--")
            self.assertEqual(desktop._timeline_elapsed_width["text"], "--:--:--")
            self.assertEqual(len(canvas.find_all()), 3)
            playing = dataclasses.replace(status, state="playing", position_seconds=0,
                                          position_monotonic_seconds=100, duration_seconds=10)
            with mock.patch("slopstream_common.time.monotonic", return_value=105):
                desktop._render(playing)
                self.assertEqual(desktop._timeline_elapsed["text"], "05")
                self.assertIsNotNone(desktop._timeline_job)
                lines = canvas.find_all()
                left, _, right, _ = canvas.coords(lines[0])
                self.assertAlmostEqual(canvas.coords(lines[3])[0], (left + right) / 2)
            desktop._root.after_cancel(desktop._timeline_job)
            desktop._timeline_job = None
            with mock.patch("slopstream_common.time.monotonic", return_value=108):
                desktop._tick_timeline()
                self.assertEqual(desktop._timeline_elapsed["text"], "08")
                self.assertIsNotNone(desktop._timeline_job)
            desktop._render(status)
            self.assertIsNone(desktop._timeline_job)
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_player_toggle_and_seek_buttons(self):
        control, waiter, desktop = self.make_desktop()
        try:
            desktop._buttons["loop_song"].invoke()
            waiter.wait_for(lambda s: s.loop_song)
            desktop._render(control.status())
            self.assertEqual(str(desktop._buttons["loop_song"]["relief"]), "sunken")
            desktop._buttons["loop_song"].invoke()
            control.report("toggle checked")
            waiter.wait_for(lambda s: not s.loop_song and "toggle checked" in s.app_status)
            desktop._render(control.status())
            self.assertEqual(str(desktop._buttons["loop_song"]["relief"]), "raised")
            desktop._buttons["forward_10_seconds"].invoke()
            waiter.wait_for(lambda s: s.position_seconds == 10)
            self.assertEqual(control.status().state, "stopped")
            self.assertEqual([button["text"] for button in desktop._buttons["random_play"].master.winfo_children()],
                             ["▶ play", "⏸ pause", "⏹ stop",
                              "loop song", "loop playlist", "random play"])
            self.assertEqual([button["text"] for button in desktop._buttons["next"].master.winfo_children()],
                             ["prev", "restart", "next", "-10s", "+10s"])
            self.assertEqual(
                [button["text"] for button in desktop._add_to_playlist_button.master.winfo_children()],
                ["➕ add to showing playlist", "add to A playlist", "add to B playlist"],
            )
            self.assertIn("add to showing playlist", desktop._add_to_playlist_button["text"])
            desktop._buttons["add_to_playlist_a"].invoke()
            waiter.wait_for(lambda s: s.playlist_a is not None)
            desktop._buttons["add_to_playlist_b"].invoke()
            waiter.wait_for(lambda s: s.playlist_b is not None)
            desktop._buttons["restart"].invoke()
            waiter.wait_for(lambda s: s.position_seconds == 0 and s.seek_revision > 1)
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_player_navigation_buttons_disable_at_playlist_edges(self):
        control, waiter, desktop = self.make_desktop()
        try:
            second = self.tmp_dir / "Second.mp3"
            second.write_bytes(b"second")
            playlist = slopstream_playlist.PlaylistStore(
                self.tmp_dir / "app_data",
            ).create_from_files("Mix", [str(self.media), str(second)])
            control.open_playlist(playlist)
            waiter.wait_for(lambda s: s.playlist_path == str(playlist))
            control.play_playlist_entry(str(playlist), control.status().playlist_revision, 0)
            waiter.wait_for(lambda s: s.playlist_next_available and not s.playlist_previous_available)
            desktop._render(control.status())
            self.assertEqual(str(desktop._buttons["prev"]["state"]), "disabled")
            self.assertEqual(str(desktop._buttons["next"]["state"]), "normal")
            control.next()
            waiter.wait_for(lambda s: s.media_path == str(second)
                            and not s.playlist_next_available and s.playlist_previous_available)
            desktop._render(control.status())
            self.assertEqual(str(desktop._buttons["prev"]["state"]), "normal")
            self.assertEqual(str(desktop._buttons["next"]["state"]), "disabled")
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_player_spinner_follows_playlist_duration_calculation(self):
        control, waiter, desktop = self.make_desktop()
        try:
            desktop._root.update()
            desktop._render(dataclasses.replace(control.status(), playlist_duration_calculating=True))
            self.assertIsNotNone(desktop._spinner_job)
            desktop._root.update_idletasks()
            self.assertTrue(desktop._spinner_canvas.winfo_ismapped())
            desktop._render(dataclasses.replace(control.status(), playlist_duration_calculating=False))
            self.assertIsNone(desktop._spinner_job)
            self.assertFalse(desktop._spinner_canvas.winfo_ismapped())
            desktop._render(dataclasses.replace(control.status(), xplayer_input_active=True))
            desktop._root.update_idletasks()
            self.assertTrue(desktop._spinner_canvas.winfo_ismapped())
            self.assertTrue(desktop._pointer_canvas.winfo_ismapped())
            desktop._render(dataclasses.replace(control.status(), xplayer_input_active=False))
            desktop._root.update_idletasks()
            self.assertFalse(desktop._pointer_canvas.winfo_ismapped())
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_playlist_list_buttons_play_and_remove(self):
        control, waiter, desktop = self.make_desktop()
        try:
            desktop._select_tab("playlists")
            desktop._render(control.status())
            self.assertEqual(
                desktop._playing_playlist_label.master.grid_slaves(row=0, column=0)[0].cget("text"),
                "playing playlist",
            )
            self.assertEqual(
                desktop._playlist_name_label.master.grid_slaves(row=1, column=0)[0].cget("text"),
                "showing playlist",
            )
            page = desktop._tab_pages["playlists"]
            self.assertEqual(page.grid_rowconfigure(0)["weight"], 0)
            self.assertEqual(page.grid_rowconfigure(2)["weight"], 0)
            self.assertEqual(page.grid_rowconfigure(3)["weight"], 0)
            self.assertEqual(page.grid_rowconfigure(4)["weight"], 1)
            self.assertEqual(
                desktop._playlist_detail_name.master.winfo_children()[0].cget("text"),
                "showing playlist",
            )
            self.assertTrue(all(str(button["state"]) == "disabled"
                                for button in desktop._playlist_list_buttons.values()))
            store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
            playlist = store.create("Mix", str(self.media))
            control.refresh_playlists()
            waiter.wait_for(lambda s: ("Mix", str(playlist)) in s.playlists)
            desktop._render(control.status())
            index = next(i for i, entry in enumerate(desktop._playlist_entries) if entry[1] == str(playlist))
            desktop._playlist_list.selection_set(index)
            desktop._playlist_selected(None)
            self.assertFalse(control.status().playlist_path)
            self.assertTrue(all(
                str(desktop._playlist_list_buttons[action]["state"]) == "normal"
                for action in slopstream_common.PLAYLIST_SLOT_SET_ACTIONS
            ))
            self.assertEqual(str(desktop._playlist_list_buttons["play_playlist"]["state"]), "normal")
            self.assertEqual(str(desktop._playlist_list_buttons["remove_playlist"]["state"]), "normal")
            self.assertTrue(all(
                str(desktop._playlist_list_buttons[action]["state"]) == "disabled"
                for action in slopstream_common.PLAYLIST_SLOT_CLEAR_ACTIONS
            ))
            desktop._playlist_list_buttons["play_playlist"].invoke()
            self.assertEqual(desktop._selected_tab, "player")
            waiter.wait_for(lambda s: s.playing_playlist_path == str(playlist)
                            and not s.playlist_path and s.state == "playing")
            desktop._render(control.status())
            self.assertEqual(desktop._playing_playlist_label.cget("text"), "Mix")

            desktop._select_tab("playlists")
            desktop._render(control.status())
            self.assertEqual(
                str(desktop._playlist_list_buttons["clear_current_playlist_slot"]["state"]), "disabled",
            )
            self.assertTrue(all(
                str(desktop._playlist_list_buttons[action]["state"]) == "disabled"
                for action in ("clear_a_playlist_slot", "clear_b_playlist_slot")
            ))
            desktop._playlist_list_buttons["remove_playlist"].invoke()
            control.report("playlist removed")
            waiter.wait_for(lambda s: "playlist removed" in s.app_status
                            and not s.playlist_path and ("Mix", str(playlist)) not in s.playlists)
            desktop._render(control.status())
            self.assertEqual(
                [action for action, button in desktop._playlist_list_buttons.items()
                 if str(button["state"]) == "normal"],
                [],
                (desktop._playlist_entries, desktop._playlist_list.curselection(),
                 control.status().playlists),
            )
            self.assertFalse(playlist.exists())
            self.assertTrue(self.media.exists())
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_playlist_slot_swap_buttons(self):
        control, waiter, desktop = self.make_desktop()
        try:
            playlist = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data").create("Mix", str(self.media))
            control.open_playlist(playlist)
            waiter.wait_for(lambda s: s.playlist_path == str(playlist))
            control.play()
            waiter.wait_for(lambda s: s.playlist_path == str(playlist) and s.state == "playing")
            desktop._select_tab("playlists")
            desktop._render(control.status())
            buttons = desktop._playlist_list_buttons
            self.assertEqual(buttons["clear_current_playlist_slot"].cget("text"), "clear slot showing")
            self.assertEqual(buttons["clear_a_playlist_slot"].cget("text"), "clear slot A")
            self.assertEqual(buttons["clear_b_playlist_slot"].cget("text"), "clear slot B")
            self.assertEqual(buttons["swap_current_and_a"].cget("text"), "swap showing and A")
            self.assertEqual(buttons["swap_current_and_b"].cget("text"), "swap showing and B")
            self.assertEqual(buttons["swap_a_and_b"].cget("text"), "swap A and B")
            self.assertEqual(len({buttons[action].winfo_parent()
                                  for action in slopstream_common.PLAYLIST_SLOT_SWAP_ACTIONS}), 1)
            self.assertEqual(
                buttons["append_a_to_showing"].cget("text"), "append A to showing",
            )
            self.assertNotEqual(
                buttons["append_a_to_showing"].winfo_parent(),
                buttons["swap_current_and_a"].winfo_parent(),
            )
            self.assertEqual(
                buttons["swap_current_and_a"].winfo_parent(),
                buttons["clear_b_playlist_slot"].winfo_parent(),
            )
            self.assertEqual(str(buttons["swap_current_and_a"]["state"]), "normal")
            self.assertEqual(str(buttons["swap_a_and_b"]["state"]), "disabled")
            buttons["swap_current_and_a"].invoke()
            waiter.wait_for(lambda s: not s.playlist_path and s.state == "playing"
                            and s.playlist_a == (str(playlist), "Mix"))
            desktop._render(control.status())
            self.assertEqual(str(buttons["swap_current_and_b"]["state"]), "disabled")
            self.assertEqual(str(buttons["swap_a_and_b"]["state"]), "normal")
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_append_a_to_showing_button_updates_playlist_tab(self):
        control, waiter, desktop = self.make_desktop()
        try:
            store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
            a = store.create("A list", str(self.media))
            control.set_playlist_slot("a", str(a))
            waiter.wait_for(lambda s: s.playlist_a == (str(a), "A list"))
            desktop._select_tab("playlists")
            desktop._render(control.status())
            button = desktop._playlist_list_buttons["append_a_to_showing"]
            self.assertEqual(str(button["state"]), "normal")
            button.invoke()
            waiter.wait_for(lambda s: s.playlist_name == "unnamed"
                            and s.playlist_files == (str(self.media),))
            self.assertEqual(desktop._selected_tab, "playlists")

            desktop._select_tab("playlist")
            desktop._render(control.status())
            self.assertEqual(
                desktop._playlist_file_list.get(0, "end"), (self.media.name,),
            )
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_selected_list_items_can_be_deselected(self):
        control, waiter = self.start_control(no_interface_timeout_seconds=WAIT_SECONDS * 10)
        control.web_client_connected()
        desktop = slopstream_desktop.DesktopUI(
            control, 640, 480, browser=slopstream_browse.FileBrowser([self.tmp_dir])
        )
        try:
            store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
            playlist = store.create("Mix", str(self.media))
            control.open_playlist(playlist)
            waiter.wait_for(lambda s: s.playlist_path == str(playlist))

            def click(listbox, index, timestamp):
                desktop._root.update()
                bounds = listbox.bbox(index)
                self.assertIsNotNone(bounds)
                for event in ("<ButtonPress-1>", "<ButtonRelease-1>"):
                    listbox.event_generate(event, x=5, y=bounds[1] + 1, time=timestamp)
                    desktop._root.update()

            desktop._select_tab("playlist")
            desktop._render(control.status())
            click(desktop._playlist_file_list, 0, 1000)
            self.assertEqual(desktop._playlist_file_list.curselection(), (0,))
            self.assertEqual(str(desktop._playlist_detail_buttons["remove_entry"]["state"]), "normal")
            click(desktop._playlist_file_list, 0, 2000)
            self.assertEqual(desktop._playlist_file_list.curselection(), ())
            self.assertEqual(str(desktop._playlist_detail_buttons["remove_entry"]["state"]), "disabled")

            desktop._select_tab("playlists")
            desktop._render(control.status())
            index = next(i for i, entry in enumerate(desktop._playlist_entries) if entry[1] == str(playlist))
            click(desktop._playlist_list, index, 3000)
            self.assertEqual(desktop._playlist_list.curselection(), (index,))
            click(desktop._playlist_list, index, 4000)
            self.assertEqual(desktop._playlist_list.curselection(), ())
            self.assertEqual(control.status().playlist_path, str(playlist))

            desktop._select_tab("file_browse")
            desktop._browse_show(str(self.tmp_dir))
            index = next(i for i, entry in enumerate(desktop._browse_entries) if entry.path == str(self.media))
            click(desktop._browse_list, index, 5000)
            self.assertEqual(desktop._browse_list.curselection(), (index,))
            self.assertEqual(str(desktop._browse_buttons["media"]["state"]), "normal")
            click(desktop._browse_list, index, 6000)
            self.assertEqual(desktop._browse_list.curselection(), ())
            self.assertEqual(str(desktop._browse_buttons["media"]["state"]), "disabled")
            self.assertEqual(str(desktop._browse_buttons["add_current"]["state"]), "normal")
            self.assertNotIn("create", desktop._browse_buttons)
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_double_clicking_selected_browse_and_playlist_items_still_opens_them(self):
        control, waiter = self.start_control(no_interface_timeout_seconds=WAIT_SECONDS * 10)
        control.web_client_connected()
        desktop = slopstream_desktop.DesktopUI(
            control, 640, 480, browser=slopstream_browse.FileBrowser([self.tmp_dir])
        )
        try:
            second = self.tmp_dir / "Second.mp3"
            second.write_bytes(b"second")
            playlist = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data").create_from_files(
                "Mix", [str(self.media), str(second)]
            )

            def double_click(listbox, index, timestamp):
                desktop._root.update()
                bounds = listbox.bbox(index)
                self.assertIsNotNone(bounds)
                for offset in (0, 100):
                    for event in ("<ButtonPress-1>", "<ButtonRelease-1>"):
                        listbox.event_generate(event, x=5, y=bounds[1] + 1, time=timestamp + offset)
                        desktop._root.update()

            desktop._select_tab("file_browse")
            desktop._browse_show(str(self.tmp_dir))
            index = next(i for i, entry in enumerate(desktop._browse_entries) if entry.path == str(self.media))
            desktop._browse_list.selection_set(index)
            double_click(desktop._browse_list, index, 1000)
            self.assertEqual(desktop._selected_tab, "player")
            waiter.wait_for(lambda s: s.state == "playing" and s.media_path == str(self.media))

            control.open_playlist(playlist)
            waiter.wait_for(lambda s: s.playlist_path == str(playlist))
            desktop._select_tab("playlist")
            desktop._render(control.status())
            desktop._playlist_file_list.selection_set(1)
            double_click(desktop._playlist_file_list, 1, 3000)
            self.assertEqual(desktop._selected_tab, "player")
            waiter.wait_for(lambda s: s.state == "playing" and s.media_path == str(second))
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_quit_closes_only_the_desktop(self):
        control, waiter, desktop = self.make_desktop()
        desktop._root.after_idle(desktop._buttons["quit"].invoke)
        desktop.run()
        self.assertFalse(control._exit_event.wait(SHORT_TIMEOUT_SECONDS))

    def test_quit_all_exits(self):
        control, waiter, desktop = self.make_desktop()
        control.add_exit_listener(desktop.request_quit)
        desktop._root.after_idle(desktop._buttons["quit_all"].invoke)
        desktop.run()
        self.assertTrue(control._exit_event.wait(WAIT_SECONDS))

    def test_file_browser_navigation_and_open_actions(self):
        playlist = self.tmp_dir / "mix.playlist.json"
        playlist.write_text('{"name": "mix", "files": []}', encoding="utf-8")
        (self.tmp_dir / "notes.txt").write_text("notes", encoding="utf-8")
        control, waiter = self.start_control(no_interface_timeout_seconds=WAIT_SECONDS * 10)
        control.web_client_connected()
        desktop = slopstream_desktop.DesktopUI(
            control, 640, 480, browser=slopstream_browse.FileBrowser([self.tmp_dir])
        )
        try:
            desktop._select_tab("file_browse")
            self.assertEqual(str(desktop._browse_buttons["home"]["state"]), "disabled")
            desktop._browse_list.selection_set(0)
            desktop._browse_selection_changed()
            self.assertEqual(str(desktop._browse_buttons["select"]["state"]), "normal")
            desktop._browse_action("select")
            self.assertEqual(desktop._browse_location, str(self.tmp_dir))
            desktop._select_tab("player")
            desktop._select_tab("file_browse")
            self.assertEqual(desktop._browse_location, str(self.tmp_dir))

            def choose(name):
                index = next(i for i, entry in enumerate(desktop._browse_entries) if entry.name == name)
                desktop._browse_list.selection_clear(0, "end")
                desktop._browse_list.selection_set(index)
                desktop._browse_selection_changed()

            choose("notes.txt")
            self.assertEqual(str(desktop._browse_buttons["media"]["state"]), "disabled")
            self.assertEqual(str(desktop._browse_buttons["playlist"]["state"]), "disabled")
            choose(playlist.name)
            self.assertEqual(str(desktop._browse_buttons["playlist"]["state"]), "normal")
            desktop._root.update()
            bounds = desktop._browse_list.bbox(desktop._browse_list.curselection()[0])
            self.assertIsNotNone(bounds)
            desktop._browse_double_click(types.SimpleNamespace(y=bounds[1] + 1))
            self.assertEqual(desktop._selected_tab, "playlist")
            waiter.wait_for(lambda s: s.playlist_path == str(playlist))

            desktop._select_tab("file_browse")
            choose(self.media.name)
            self.assertEqual(str(desktop._browse_buttons["media"]["state"]), "normal")
            self.assertEqual(str(desktop._browse_buttons["delete_media"]["state"]), "normal")
            self.assertEqual(str(desktop._browse_buttons["delete_playlist"]["state"]), "disabled")
            desktop._browse_action("media")
            self.assertEqual(desktop._selected_tab, "player")
            waiter.wait_for(lambda s: s.media_path == str(self.media) and s.state == "playing")
            desktop._render(control.status())
            self.assertEqual(desktop._player_playlist_label.cget("text"), "playing playlist: no list selected")
            self.assertEqual(control.status().playlist_path, str(playlist))
            desktop._select_tab("file_browse")
            choose(self.media.name)
            desktop._browse_buttons["delete_media"].invoke()
            waiter.wait_for(lambda s: s.state == "no media")
            desktop._root.update()
            self.assertFalse(self.media.exists())
            self.assertNotIn(self.media.name, [entry.name for entry in desktop._browse_entries])
            desktop._browse_action("home")
            self.assertIsNone(desktop._browse_location)
            self.assertEqual(str(desktop._browse_buttons["home"]["state"]), "disabled")
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_browse_add_buttons_create_or_append_playlist_from_selection(self):
        control, waiter = self.start_control()
        desktop = slopstream_desktop.DesktopUI(
            control, 640, 480, browser=slopstream_browse.FileBrowser([self.tmp_dir])
        )
        try:
            desktop._select_tab("file_browse")
            self.assertEqual(str(desktop._browse_buttons["add_current"]["state"]), "disabled")
            desktop._browse_list.selection_set(0)
            desktop._browse_selection_changed()
            self.assertEqual(str(desktop._browse_buttons["add_current"]["state"]), "normal")
            desktop._browse_list.selection_clear(0, "end")
            desktop._browse_selection_changed()
            desktop._browse_show(str(self.tmp_dir))
            self.assertEqual(str(desktop._browse_buttons["add_current"]["state"]), "normal")
            desktop._browse_buttons["add_current"].invoke()
            waiter.wait_for(lambda s: s.playlist_files == (str(self.media),))
            self.assertEqual(desktop._selected_tab, "file_browse")
            first = control.status().playlist_path
            index = next(i for i, entry in enumerate(desktop._browse_entries) if entry.path == str(self.media))
            desktop._browse_list.selection_set(index)
            desktop._browse_selection_changed()
            desktop._browse_buttons["add_a"].invoke()
            waiter.wait_for(lambda s: s.playlist_a is not None)
            self.assertEqual(control.status().playlist_path, first)
            self.assertEqual(control.status().playlist_files, (str(self.media),))
            a_path = Path(control.status().playlist_a[0])
            self.assertEqual(control._playlist_store.read(a_path)["files"], [str(self.media)])
            desktop._browse_buttons["add_current"].invoke()
            waiter.wait_for(lambda s: s.playlist_files == (str(self.media), str(self.media)))
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_browse_add_buttons_follow_selection_rules_and_recursive_toggle(self):
        control, waiter = self.start_control()
        desktop = slopstream_desktop.DesktopUI(
            control, 640, 480, browser=slopstream_browse.FileBrowser([self.tmp_dir])
        )
        try:
            nested = self.tmp_dir / "nested"
            nested.mkdir()
            deep = nested / "deep"
            deep.mkdir()
            second = nested / "Second.mp3"
            second.write_bytes(b"second")
            third = deep / "Third.mp3"
            third.write_bytes(b"third")
            playlist = self.tmp_dir / "mix.playlist.json"
            playlist.write_text('{"name":"mix","files":[]}', encoding="utf-8")
            desktop._select_tab("file_browse")
            desktop._browse_show(str(self.tmp_dir))

            def choose(name):
                index = next(i for i, entry in enumerate(desktop._browse_entries) if entry.name == name)
                desktop._browse_list.selection_clear(0, "end")
                desktop._browse_list.selection_set(index)
                desktop._browse_selection_changed()
                return desktop._browse_entries[index]

            choose(playlist.name)
            self.assertEqual(str(desktop._browse_buttons["add_current"]["state"]), "disabled")
            choose("nested")
            self.assertEqual(str(desktop._browse_buttons["add_current"]["state"]), "normal")
            desktop._browse_buttons["add_current"].invoke()
            waiter.wait_for(lambda s: s.playlist_files == (str(second),))
            desktop._browse_buttons["recursive"].invoke()
            desktop._browse_buttons["add_b"].invoke()
            waiter.wait_for(lambda s: s.playlist_b is not None)
            b_path = Path(control.status().playlist_b[0])
            self.assertEqual(control._playlist_store.read(b_path)["files"], [str(third), str(second)])
            desktop._browse_action("select")
            desktop._browse_selection_changed()
            if any(entry.name == ".." for entry in desktop._browse_entries):
                choose("..")
                self.assertEqual(str(desktop._browse_buttons["add_current"]["state"]), "disabled")
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_file_browse_search_local_recursive_navigation_and_wrap(self):
        control, waiter = self.start_control()
        nested = self.tmp_dir / "nested"
        nested.mkdir()
        first = self.tmp_dir / "find-one.mp3"
        second = nested / "find-two.mp3"
        first.write_bytes(b"first")
        second.write_bytes(b"second")
        desktop = slopstream_desktop.DesktopUI(
            control, 640, 480, browser=slopstream_browse.FileBrowser([self.tmp_dir])
        )
        try:
            desktop._select_tab("file_browse")
            desktop._browse_show(str(self.tmp_dir))
            desktop._browse_search_entry.insert(0, "find")

            def wait_search():
                deadline = time.monotonic() + WAIT_SECONDS
                while "file_browse" in desktop._busy_search_tabs and time.monotonic() < deadline:
                    desktop._root.update()
                    threading.Event().wait(0.01)
                desktop._root.update()

            desktop._browse_search_action("search")
            self.assertIn("file_browse", desktop._busy_search_tabs)
            self.assertIsNotNone(desktop._spinner_job)
            wait_search()
            self.assertIsNone(desktop._spinner_job)
            self.assertEqual(desktop._browse_error_label["text"], "item found")
            self.assertEqual(
                desktop._browse_entries[desktop._browse_list.curselection()[0]].path, str(first),
            )
            desktop._browse_search_action("search_recursive")
            wait_search()
            self.assertEqual(desktop._browse_error_label["text"], "item found")
            desktop._browse_search_action("search_next")
            self.assertEqual(desktop._browse_error_label["text"], "item found")
            self.assertEqual(desktop._browse_location, str(nested))
            self.assertEqual(
                desktop._browse_entries[desktop._browse_list.curselection()[0]].path, str(second),
            )
            desktop._browse_search_action("search_next")
            self.assertEqual(desktop._browse_list.curselection(), ())
            self.assertEqual(desktop._browse_error_label["text"], "no items found")
            desktop._browse_search_action("search_wrap")
            self.assertEqual(
                desktop._browse_error_label["text"], "search recursive search next wrap",
            )
            desktop._browse_search_action("search_next")
            self.assertEqual(desktop._browse_location, str(self.tmp_dir))
            self.assertEqual(
                desktop._browse_entries[desktop._browse_list.curselection()[0]].path, str(first),
            )
            desktop._browse_search_action("search_prev")
            self.assertEqual(desktop._browse_error_label["text"], "item found")
            self.assertEqual(desktop._browse_location, str(nested))
            self.assertEqual(
                desktop._browse_entries[desktop._browse_list.curselection()[0]].path, str(second),
            )
            outside = self.tmp_dir.parent / "outside.mp3"
            desktop._browse_search_matches.append({
                "location": str(outside.parent), "path": str(outside),
                "name": outside.name, "kind": "media", "root": str(outside.parent),
            })
            desktop._browse_search_index = len(desktop._browse_search_matches) - 2
            desktop._browse_search_action("search_next")
            self.assertNotEqual(desktop._browse_location, str(outside.parent))
            self.assertEqual(desktop._browse_error_label["text"], "no items found")
            # Home lists overlapping roots; a selected home directory scopes a recursive search.
            desktop._browser._home_paths = (nested.resolve(), self.tmp_dir.resolve())
            desktop._browse_search_action("search_wrap")
            desktop._browse_show(None)
            desktop._browse_list.selection_set(0)
            desktop._browse_selection_changed()
            desktop._browse_search_action("search_recursive")
            wait_search()
            self.assertEqual(desktop._browse_error_label["text"], "item found")
            self.assertEqual(
                desktop._browse_entries[desktop._browse_list.curselection()[0]].path, str(second),
            )
            desktop._browse_search_action("search_next")
            self.assertEqual(desktop._browse_error_label["text"], "no items found")
            self.assertEqual(desktop._browse_list.curselection(), ())
            self.assertEqual(desktop._browse_location, str(nested))
            self.assertEqual(
                [item["path"] for item in desktop._browser.search(None, "find-two", True)], [str(second)],
            )
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_playlists_tab_and_add_button(self):
        control, waiter = self.start_control()
        control.web_client_connected()
        desktop = slopstream_desktop.DesktopUI(control, 640, 480)
        try:
            desktop._render(control.status())
            self.assertEqual(desktop._player_playlist_label.cget("text"), "playing playlist: no list selected")
            self.assertEqual(desktop._playlist_name_label.cget("text"), "no list selected")
            self.assertEqual(desktop._playlist_list.get(0), "no playlists")
            self.assertEqual(desktop._playlist_detail_name.cget("text"), "no list selected")
            self.assertEqual(desktop._playlist_file_list.size(), 0)
            self.assertTrue(all(str(button["state"]) == "disabled"
                                for button in desktop._playlist_detail_buttons.values()))
            desktop._select_tab("playlist")
            desktop._root.update()
            page = desktop._tab_pages["playlist"]
            for button in desktop._playlist_detail_buttons.values():
                self.assertTrue(button.winfo_ismapped())
                self.assertGreaterEqual(button.winfo_width(), button.winfo_reqwidth())
                self.assertLessEqual(button.winfo_rootx() + button.winfo_width(),
                                     page.winfo_rootx() + page.winfo_width())
            self.assertIs(desktop._playlist_list.master.master, desktop._tab_pages["playlists"])
            desktop._add_to_playlist_button.invoke()
            waiter.wait_for(lambda s: s.playlist_name == "unnamed")
            desktop._render(control.status())
            self.assertEqual(desktop._playlist_name_label.cget("text"), "unnamed")
            self.assertEqual(desktop._player_playlist_label.cget("text"), "playing playlist: no list selected")
            self.assertEqual(desktop._playlist_list.get(0), "unnamed")
            self.assertEqual(desktop._playlist_detail_name.cget("text"), "unnamed")
            self.assertEqual(desktop._playlist_file_list.get(0, "end"), (self.media.name,))
            desktop._playlist_file_list.selection_set(0)
            desktop._render(control.status())
            self.assertEqual(desktop._playlist_file_list.curselection(), (0,))
            current_path = control.status().playlist_path
            other = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data").create("Other", str(self.media))
            desktop._select_tab("playlists")
            waiter.wait_for(lambda s: len(s.playlists) == 2)
            desktop._render(control.status())
            index = next(i for i, entry in enumerate(desktop._playlist_entries) if entry[1] == str(other))
            desktop._playlist_list.selection_set(index)
            desktop._playlist_selected(None)
            self.assertEqual(control.status().playlist_path, current_path)
            desktop._playlist_list_buttons["set_slot_current"].invoke()
            waiter.wait_for(lambda s: s.playlist_path == str(other))
            slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data").append(other, "/somewhere/Second.mp4")
            desktop._select_tab("playlist")
            waiter.wait_for(lambda s: s.playlist_path == str(other) and len(s.playlist_files) == 2)
            desktop._render(control.status())
            self.assertEqual(desktop._playlist_detail_name.cget("text"), "Other")
            self.assertEqual(desktop._playlist_file_list.get(0, "end"), (self.media.name, "Second.mp4"))
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_selecting_unrelated_playlist_does_not_change_current_slot(self):
        control, waiter, desktop = self.make_desktop()
        try:
            playlist = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data").create_from_files("Empty", [])
            control.play()
            waiter.wait_for(lambda s: s.state == "playing")
            control.refresh_playlists()
            waiter.wait_for(lambda s: ("Empty", str(playlist)) in s.playlists)
            desktop._select_tab("playlists")
            desktop._render(control.status())
            index = next(i for i, entry in enumerate(desktop._playlist_entries) if entry[1] == str(playlist))
            desktop._playlist_list.selection_set(index)
            desktop._playlist_selected(None)
            desktop._render(control.status())
            self.assertEqual(control.status().playlist_path, "")
            self.assertEqual(control.status().state, "playing")
            self.assertEqual(desktop._player_playlist_label.cget("text"), "playing playlist: no list selected")
            self.assertEqual(desktop._playlist_name_label.cget("text"), "no list selected")
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_click_slot_names_renames_selected_playlists(self):
        control, waiter, desktop = self.make_desktop()
        try:
            store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
            first = store.create("First", str(self.media))
            second = store.create("Second", str(self.media))
            control.open_playlist(first)
            waiter.wait_for(lambda s: s.playlist_path == str(first))
            control.open_playlist(second)
            waiter.wait_for(lambda s: s.playlist_path == str(second) and s.playlist_a is not None)
            desktop._select_tab("playlists")
            desktop._render(control.status())
            desktop._root.update()
            self.assertEqual(desktop._playlist_slot_labels["a"].cget("text"), "First")
            desktop._playlist_slot_labels["a"].event_generate("<Button-1>")
            editor = desktop._playlist_editor
            self.assertIsNotNone(editor)
            desktop._root.update()
            editor.delete(0, "end")
            editor.insert(0, "First renamed")
            desktop._render(control.status())
            self.assertEqual(editor.get(), "First renamed")
            editor.focus_force()
            desktop._root.update()
            editor.event_generate("<Return>")
            waiter.wait_for(lambda s: s.playlist_a is not None and s.playlist_a[1] == "First renamed")
            desktop._select_tab("playlist")
            desktop._root.update()
            desktop._playlist_detail_name.event_generate("<Button-1>")
            editor = desktop._playlist_editor
            desktop._root.update()
            editor.delete(0, "end")
            editor.insert(0, "Discarded")
            editor.focus_force()
            desktop._root.update()
            editor.event_generate("<Escape>")
            self.assertIsNone(desktop._playlist_editor)
            self.assertEqual(control.status().playlist_name, "Second")
            desktop._playlist_detail_name.event_generate("<Button-1>")
            editor = desktop._playlist_editor
            editor.delete(0, "end")
            editor.insert(0, "Second renamed")
            editor.event_generate("<FocusOut>")
            waiter.wait_for(lambda s: s.playlist_name == "Second renamed")
            desktop._render(control.status())
            self.assertEqual(desktop._player_playlist_label.cget("text"), "playing playlist: no list selected")
            desktop._playlist_detail_name.event_generate("<Button-1>")
            editor = desktop._playlist_editor
            editor.delete(0, "end")
            editor.insert(0, "Uncommitted")
            third = store.create("Third", str(self.media))
            control.open_playlist(third)
            waiter.wait_for(lambda s: s.playlist_path == str(third))
            desktop._render(control.status())
            self.assertIsNone(desktop._playlist_editor)
            self.assertEqual(desktop._player_playlist_label.cget("text"), "playing playlist: no list selected")
            waiter.wait_for(lambda s: "Playlist changed; rename canceled" in s.app_status)
            self.assertEqual(store.read(third)["name"], "Third")
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_playlist_entry_selection_play_and_remove(self):
        control, waiter, desktop = self.make_desktop()
        try:
            playlist = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data").create("Mix", str(self.media))
            control.open_playlist(playlist)
            waiter.wait_for(lambda s: s.playlist_path == str(playlist))
            desktop._select_tab("playlist")
            desktop._render(control.status())
            desktop._root.update()
            self.assertEqual(str(desktop._playlist_detail_buttons["remove_entry"]["state"]), "disabled")
            self.assertEqual(str(desktop._playlist_detail_buttons["randomize_order"]["state"]), "normal")
            self.assertEqual(str(desktop._playlist_detail_buttons["randomize_new"]["state"]), "normal")
            desktop._playlist_file_list.selection_set(0)
            desktop._playlist_file_selected()
            self.assertEqual(str(desktop._playlist_detail_buttons["remove_entry"]["state"]), "normal")
            bounds = desktop._playlist_file_list.bbox(0)
            self.assertIsNotNone(bounds)
            desktop._playlist_file_double_click(types.SimpleNamespace(y=bounds[1] + 1))
            self.assertEqual(desktop._selected_tab, "player")
            waiter.wait_for(lambda s: s.state == "playing" and s.media_id > 1)
            desktop._select_tab("playlist")
            desktop._render(control.status())
            desktop._playlist_detail_buttons["remove_entry"].invoke()
            waiter.wait_for(lambda s: s.playlist_playback_detached)
            self.assertEqual(control.status().state, "playing")
            self.assertTrue(self.media.exists())
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()

    def test_playlist_play_button_uses_selected_or_first_entry(self):
        control, waiter, desktop = self.make_desktop()
        try:
            second = self.tmp_dir / "Second.mp3"
            second.write_bytes(b"second")
            store = slopstream_playlist.PlaylistStore(self.tmp_dir / "app_data")
            playlist = store.create_from_files("Mix", [str(self.media), str(second)])
            control.open_playlist(playlist)
            waiter.wait_for(lambda s: s.playlist_path == str(playlist))
            desktop._select_tab("playlist")
            desktop._render(control.status())
            self.assertEqual(str(desktop._playlist_detail_buttons["play_entry"]["state"]), "normal")
            desktop._playlist_detail_buttons["play_entry"].invoke()
            self.assertEqual(desktop._selected_tab, "player")
            waiter.wait_for(lambda s: s.media_path == str(self.media) and s.state == "playing")
            self.assertEqual(control.status().to_dict()["playlist_status_text"], "playing playlist: Mix")
            self.assertEqual(control.status().playing_playlist_path, str(playlist))
            desktop._select_tab("playlist")
            desktop._playlist_file_list.selection_set(1)
            desktop._playlist_detail_buttons["play_entry"].invoke()
            self.assertEqual(desktop._selected_tab, "player")
            waiter.wait_for(lambda s: s.media_path == str(second) and s.state == "playing")
            self.assertEqual(control.status().playing_playlist_path, str(playlist))
        finally:
            desktop._root.after_idle(desktop._root.quit)
            desktop.run()


class WebUrlTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "needs Node.js to test web record controls")
    def test_record_buttons_render_and_select_exclusively(self):
        page = slopstream_web.WEB_PAGE
        start = page.index("function renderButtons(")
        end = page.index("\nfunction render(s)", start)
        script = """
const assert = require("node:assert/strict");
const shownButtons = new Map();
const containers = new Map();
const makeContainer = id => ({
  id, textContent: "", children: [],
  appendChild(button) { this.children.push(button); },
  get lastChild() { return this.children.at(-1); }
});
const byId = id => {
  if (!containers.has(id)) containers.set(id, makeContainer(id));
  return containers.get(id);
};
const document = {createElement() {
  return {
    dataset: {}, attributes: {}, disabled: false,
    classList: {toggle(name, active) { this.active = active; }},
    setAttribute(name, value) { this.attributes[name] = value; },
    addEventListener(name, callback) { this.click = callback; }
  };
}};
let selected = "";
const perform = action => { selected = action; };
let selectedTab = "";
let latest = null;
let dismissedRecordPath = "";
const selectTab = tab => { selectedTab = tab; };
""" + page[start:end] + """
const status = {
  record_source_controls: ["select_record_input", "select_record_monitor"],
  button_labels: {select_record_input: "input", select_record_monitor: "monitor"},
  record_source: "input",
  record_controls: ["record", "pause_recording", "stop_recording"],
  record_completion_controls: ["done_recording"],
  record_state: "stopped", record_path: "/tmp/recording_0.mp3", record_successful: true,
  button_labels: {select_record_input: "input", select_record_monitor: "monitor",
    record: "record", pause_recording: "pause", stop_recording: "stop",
    done_recording: "done recording"}
};
latest = status;
renderRecordSources(status);
const sources = byId("record_sources");
assert.deepEqual(sources.children.map(b => b.attributes["aria-pressed"]), ["true", "false"]);
assert.deepEqual(sources.children.map(b => b.classList.active), [true, false]);
sources.children[1].click();
assert.equal(selected, "select_record_monitor");
status.record_source = "monitor";
renderRecordSources(status);
assert.deepEqual(sources.children.map(b => b.attributes["aria-pressed"]), ["false", "true"]);
assert.deepEqual(sources.children.map(b => b.classList.active), [false, true]);
assert.deepEqual(sources.children.map(b => b.textContent), ["input", "monitor"]);
assert.deepEqual(byId("record_controls").children.map(b => b.textContent), ["record", "pause", "stop"]);
assert.deepEqual(byId("record_controls").children.map(b => b.disabled), [false, true, true]);
assert.equal(byId("record_path").textContent, "/tmp/recording_0.mp3");
assert.equal(byId("record_completion").children[0].disabled, false);
byId("record_completion").children[0].click();
assert.equal(selected, "done_recording");
assert.equal(selectedTab, "player");
assert.equal(byId("record_path").textContent, "");
"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=WAIT_SECONDS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "needs Node.js to test web URL rendering")
    def test_browser_url_uses_its_own_origin(self):
        page = slopstream_web.WEB_PAGE
        start = page.index('  const webUrl = byId("web_url");')
        end = page.index('  renderButtons(byId("interface_controls")', start)
        copy_start = page.index("function copyWebUrl()")
        copy_end = page.index('\nbyId("copy_url").addEventListener', copy_start)
        script = """
const assert = require("node:assert/strict");
const nodes = {
  web_url: {href: null, textContent: "", hidden: false,
    getAttribute(name) { return this[name]; }},
  copy_url: {hidden: false, textContent: ""}
};
const byId = id => nodes[id];
const window = {location: {origin: ""}};
const navigator = {};
let copyFeedbackTimer = null;
let copied = "";
let scratch;
const document = {
  createElement() { scratch = {style: {}, setAttribute() {}, select() {}, remove() {}}; return scratch; },
  body: {appendChild() {}},
  execCommand() { copied = scratch.value; return true; }
};
const latest = {button_labels: {copy_url: "copy", copied: "copied"}};
const COPIED_FEEDBACK_MILLISECONDS = 1000;
const renderStatusText = () => {};
const clearTimeout = () => {};
const setTimeout = () => 1;
let localAppMessage = "";
function renderUrl(s) {
""" + page[start:end] + """
}
""" + page[copy_start:copy_end] + """
const status = {web_url: "https://192.0.2.1:61616/", button_labels: {copy_url: "copy"}};
for (const origin of ["https://192.0.2.2:61616", "https://[2001:db8::2]:61616",
                      "https://localhost:61616", "http://192.0.2.2:61617"]) {
  window.location.origin = origin;
  renderUrl(status);
  assert.equal(nodes.web_url.href, origin + "/");
  assert.equal(nodes.web_url.textContent, origin + "/");
  assert.equal(nodes.web_url.hidden, false);
  assert.equal(nodes.copy_url.hidden, false);
  copyWebUrl();
  assert.equal(copied, origin + "/");
}
status.web_url = "";
renderUrl(status);
assert.equal(nodes.web_url.hidden, true);
assert.equal(nodes.copy_url.hidden, true);
"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=WAIT_SECONDS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_format(self):
        self.assertEqual(slopstream_web.make_web_url("192.168.1.5", 61616), "https://192.168.1.5:61616/")
        self.assertEqual(slopstream_web.make_web_url("2001:db8::5", 61616), "https://[2001:db8::5]:61616/")
        self.assertEqual(slopstream_web.make_web_url("2001:db8::5", 61617, "http"), "http://[2001:db8::5]:61617/")

    def test_prefers_external_ipv4_then_ipv6(self):
        probed = {socket.AF_INET: "127.0.0.1", socket.AF_INET6: "2001:db8::5"}  # no external IPv4

        class FakeSocket:
            def __init__(self, family, kind):
                self.family = family

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def connect(self, address):
                pass

            def getsockname(self):
                return (probed[self.family], 0)

        with mock.patch.object(slopstream_web.socket, "socket", FakeSocket):
            self.assertEqual(slopstream_web.external_ip_address(), "2001:db8::5")
            probed[socket.AF_INET] = "10.1.2.3"
            self.assertEqual(slopstream_web.external_ip_address(), "10.1.2.3")


class MainTest(unittest.TestCase):
    def test_no_gui_and_no_web_protocols_just_exits(self):
        with tempfile.TemporaryDirectory(dir=PROJECT_DIR / "tmp") as directory:
            with mock.patch.object(slopstream, "DATA_DIR", Path(directory) / "data"):
                self.assertEqual(slopstream.main(["--no-gui", "--no-http", "--no-https"]), 0)
                self.assertTrue((Path(directory) / "data" / slopstream_config.CONFIG_NAME).is_file())

    def test_removed_no_web_flag_is_rejected(self):
        with self.assertRaises(SystemExit):
            slopstream.parse_args(["--no-web"])

    def test_help_marks_default_options(self):
        output = io.StringIO()
        with mock.patch.object(sys, "stdout", output):
            with self.assertRaises(SystemExit) as caught:
                slopstream.parse_args(["--help"])
        self.assertEqual(caught.exception.code, 0)
        help_text = output.getvalue()
        for option in ("--no-http", "--https", "--no-dns"):
            line = next(line for line in help_text.splitlines() if line.lstrip().startswith(option))
            self.assertTrue(line.endswith("(default)"), line)

    def test_disabling_both_protocols_does_not_start_web(self):
        with tempfile.TemporaryDirectory(dir=PROJECT_DIR / "tmp") as directory:
            with mock.patch.object(slopstream, "DATA_DIR", Path(directory) / "data"), \
                 mock.patch.object(slopstream, "WebUI") as web:
                for options in (
                    ["--no-https"], ["--http", "--no-http", "--no-https"], ["--https", "--no-https"],
                ):
                    with self.subTest(options=options):
                        self.assertEqual(slopstream.main(["--no-gui", *options]), 0)
                        web.assert_not_called()

    def test_disabling_both_protocols_runs_desktop_only(self):
        thread = threading.current_thread()
        self.addCleanup(setattr, thread, "name", thread.name)
        with tempfile.TemporaryDirectory(dir=PROJECT_DIR / "tmp") as directory:
            with mock.patch.object(slopstream, "DATA_DIR", Path(directory) / "data"), \
                 mock.patch.object(slopstream, "ControlCenter") as center, \
                 mock.patch.object(slopstream, "DesktopUI") as desktop, \
                 mock.patch.object(slopstream, "WebUI") as web, \
                 mock.patch.object(slopstream.signal, "signal"):
                self.assertEqual(slopstream.main(["--no-http", "--no-https"]), 0)
                self.assertFalse(center.call_args.kwargs["web_enabled"])
                desktop.return_value.run.assert_called_once_with()
                web.assert_not_called()


class WebProtocolsTest(TempDirTestCase):
    def test_http_only_uses_base_port_plus_one(self):
        server = mock.Mock()
        server.server_address = ("0.0.0.0", 61617)
        server._tls_context = None
        with mock.patch.object(slopstream_web, "_WebServer", return_value=server) as server_class:
            web = slopstream_web.WebUI(mock.Mock(), port=61616, http_enabled=True, https_enabled=False)
        self.assertEqual(server_class.call_count, 1)
        self.assertEqual(server_class.call_args.args[0][1], 61617)
        self.assertEqual(web.port, 61617)
        self.assertTrue(web.url.startswith("http://"))

    def test_http_only_does_not_create_tls_identity(self):
        control, _ = self.start_control(no_interface_timeout_seconds=WAIT_SECONDS * 10)
        data_dir = self.tmp_dir / "http_only"
        with mock.patch.object(slopstream_web, "create_server_context") as create_context:
            web = slopstream_web.WebUI(control, port=0, data_dir=data_dir, http_enabled=True, https_enabled=False)
        create_context.assert_not_called()
        web.start()
        self.addCleanup(web.shutdown)
        self.assertTrue(web.url.startswith("http://"))
        with urllib.request.urlopen(f"http://127.0.0.1:{web.port}/api/status", timeout=WAIT_SECONDS) as response:
            self.assertEqual(response.status, 200)

    def test_https_only_does_not_create_http_listener(self):
        control, _ = self.start_control(no_interface_timeout_seconds=WAIT_SECONDS * 10)
        web = slopstream_web.WebUI(control, port=0, data_dir=self.tmp_dir / "tls")
        web.start()
        self.addCleanup(web.shutdown)
        self.assertEqual(len(web.urls), 1)
        self.assertTrue(web.url.startswith("https://"))

    def test_http_requires_valid_next_port_and_cleans_up_failed_bind(self):
        with self.assertRaisesRegex(ValueError, "below 65535"):
            slopstream_web.WebUI(mock.Mock(), port=65535, http_enabled=True)
        first_server = mock.Mock()
        with mock.patch.object(slopstream_web, "create_server_context"), \
             mock.patch.object(slopstream_web, "_WebServer", side_effect=[first_server, OSError("port in use")]):
            with self.assertRaisesRegex(OSError, "port in use"):
                slopstream_web.WebUI(mock.Mock(), port=61616, http_enabled=True)
        first_server.server_close.assert_called_once_with()


class ConfigTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        dns = mock.patch.object(slopstream, "DNSService")
        self.dns = dns.start()
        self.addCleanup(dns.stop)

    def test_dns_flags_control_service(self):
        with mock.patch.object(slopstream, "DATA_DIR", self.tmp_dir / "data"), \
             mock.patch.object(slopstream, "ControlCenter"), \
             mock.patch.object(slopstream, "WebUI"), \
             mock.patch.object(slopstream.signal, "signal"):
            for options, enabled in (
                ([], False), (["--dns"], True), (["--no-dns"], False),
                (["--dns", "--no-dns"], False), (["--no-dns", "--dns"], True),
            ):
                with self.subTest(options=options):
                    self.dns.reset_mock()
                    self.assertEqual(slopstream.main(["--no-gui", *options]), 0)
                    if enabled:
                        self.dns.return_value.start.assert_called_once_with()
                        self.dns.return_value.shutdown.assert_called_once_with()
                    else:
                        self.dns.assert_not_called()

    def test_dns_port_conflict_does_not_stop_application(self):
        with mock.patch.object(slopstream, "DATA_DIR", self.tmp_dir / "data"), \
             mock.patch.object(slopstream, "ControlCenter"), \
             mock.patch.object(slopstream, "WebUI"), \
             mock.patch.object(slopstream.signal, "signal"):
            self.dns.side_effect = OSError("address in use")
            with self.assertLogs(slopstream.log, level="WARNING") as logs:
                self.assertEqual(slopstream.main(["--no-gui", "--dns"]), 0)
            self.assertTrue(any("address in use" in entry for entry in logs.output))

    def test_protocol_options_are_passed_to_web_service(self):
        data_dir = self.tmp_dir / "data"
        with mock.patch.object(slopstream, "DATA_DIR", data_dir), \
             mock.patch.object(slopstream, "ControlCenter"), \
             mock.patch.object(slopstream, "WebUI") as web, \
             mock.patch.object(slopstream.signal, "signal"):
            for options, http_enabled, https_enabled in (
                ([], False, True), (["--http"], True, True), (["--no-http"], False, True),
                (["--http", "--no-http"], False, True), (["--no-http", "--http"], True, True),
                (["--http", "--no-https"], True, False),
                (["--https"], False, True), (["--no-https", "--https"], False, True),
                (["--http", "--https", "--no-https"], True, False),
            ):
                with self.subTest(options=options):
                    self.assertEqual(slopstream.main(["--no-gui", *options]), 0)
                    self.assertEqual(web.call_args.kwargs["http_enabled"], http_enabled)
                    self.assertEqual(web.call_args.kwargs["https_enabled"], https_enabled)

    def test_no_reconnect_timeout_passes_unlimited_wait_to_control(self):
        with mock.patch.object(slopstream, "DATA_DIR", self.tmp_dir / "data"), \
             mock.patch.object(slopstream, "ControlCenter") as center, \
             mock.patch.object(slopstream, "WebUI"), \
             mock.patch.object(slopstream.signal, "signal"):
            self.assertEqual(slopstream.main(["--no-gui", "--no-reconnect-timeout"]), 0)
            self.assertIsNone(center.call_args.kwargs["no_interface_timeout_seconds"])

    def test_reconnect_timeout_options_are_mutually_exclusive(self):
        with self.assertRaises(SystemExit):
            slopstream.parse_args(["--reconnect-timeout", "5", "--no-reconnect-timeout"])

    def test_invalid_tls_identity_stops_startup_cleanly(self):
        with mock.patch.object(slopstream, "DATA_DIR", self.tmp_dir / "data"), \
             mock.patch.object(slopstream, "ControlCenter") as center, \
             mock.patch.object(slopstream, "WebUI", side_effect=ValueError("invalid TLS identity")):
            self.assertEqual(slopstream.main(["--no-gui"]), 1)
            center.return_value.shutdown.assert_called_once_with()

    def test_startup_uses_saved_empty_state_instead_of_default_media(self):
        data_dir = self.tmp_dir / "data"
        state = slopstream_state.AppState(None, None, False, True, False, 0, None, None)
        slopstream_state.StateStore(data_dir).save(state)
        with mock.patch.object(slopstream, "DATA_DIR", data_dir), \
             mock.patch.object(slopstream, "ControlCenter") as center, \
             mock.patch.object(slopstream, "WebUI"), \
             mock.patch.object(slopstream.signal, "signal"):
            self.assertEqual(slopstream.main(["--no-gui"]), 0)
            center.return_value.restore_state.assert_called_once_with(state)
            center.return_value.open_media.assert_not_called()

    def test_invalid_state_stops_startup_without_overwriting_it(self):
        data_dir = self.tmp_dir / "data"
        data_dir.mkdir()
        state_path = data_dir / slopstream_state.STATE_NAME
        state_path.write_text("{invalid", encoding="utf-8")
        with mock.patch.object(slopstream, "DATA_DIR", data_dir):
            self.assertEqual(slopstream.main(["--no-gui"]), 1)
        self.assertEqual(state_path.read_text(encoding="utf-8"), "{invalid")

    def test_existing_config_and_cli_overrides_do_not_change_file(self):
        data_dir = self.tmp_dir / "data"
        config = slopstream_config.load_config(data_dir)
        path = data_dir / slopstream_config.CONFIG_NAME
        values = json.loads(path.read_text(encoding="utf-8"))
        values.update(default_port=12345, default_width_pixels=800, default_height_pixels=600,
                      media_directories=["./media", str(self.tmp_dir)], reconnect_timeout_seconds=8)
        path.write_text(json.dumps(values), encoding="utf-8")
        before = path.read_bytes()
        self.assertEqual(config.default_port, 61616)
        self.assertEqual((config.default_width_pixels, config.default_height_pixels), (1024, 768))

        with mock.patch.object(slopstream, "DATA_DIR", data_dir), \
             mock.patch.object(slopstream, "ControlCenter") as center, \
             mock.patch.object(slopstream, "WebUI") as web, \
             mock.patch.object(slopstream.signal, "signal"), \
             mock.patch.object(slopstream, "resolve_media_dirs", return_value=[self.tmp_dir]) as resolve:
            web.return_value.port = 7777
            web.return_value.url = "https://example/"
            self.assertEqual(slopstream.main([
                "--no-gui", "--port", "7777", "--size", "320x240",
                "--reconnect-timeout", "0", "--mediadir", str(self.tmp_dir),
            ]), 0)
            self.assertEqual(center.call_args.kwargs["no_interface_timeout_seconds"], 0)
            self.assertEqual(web.call_args.args[1], 7777)
            player = center.call_args.args[0](lambda status: None)
            self.assertEqual((player._width_pixels, player._height_pixels), (320, 240))
            resolve.assert_called_once_with([str(self.tmp_dir), str(self.tmp_dir)])
            center.return_value.open_media.assert_not_called()
        self.assertEqual(path.read_bytes(), before)

        with mock.patch.object(slopstream, "DATA_DIR", data_dir), \
             mock.patch.object(slopstream, "ControlCenter") as center, \
             mock.patch.object(slopstream, "WebUI") as web, \
             mock.patch.object(slopstream.signal, "signal"), \
             mock.patch.object(slopstream, "resolve_media_dirs", return_value=[self.tmp_dir]) as resolve:
            self.assertEqual(slopstream.main(["--no-gui"]), 0)
            self.assertEqual(center.call_args.kwargs["no_interface_timeout_seconds"], 8)
            self.assertEqual(web.call_args.args[1], 12345)
            player = center.call_args.args[0](lambda status: None)
            self.assertEqual((player._width_pixels, player._height_pixels), (800, 600))
            resolve.assert_called_once_with([str(self.tmp_dir)])
            center.return_value.open_media.assert_not_called()
        self.assertEqual(path.read_bytes(), before)

    def test_concurrent_startup_creates_one_complete_config(self):
        command = [sys.executable, str(PROJECT_DIR / "slopstream.py"), "--no-gui", "--no-http", "--no-https"]
        processes = [subprocess.Popen(command, cwd=self.tmp_dir, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                     for _ in range(6)]
        for process in processes:
            stdout, stderr = process.communicate(timeout=WAIT_SECONDS)
            self.assertEqual(process.returncode, 0, (stdout, stderr))
        path = self.tmp_dir / "data" / slopstream_config.CONFIG_NAME
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["media_directories"], ["./media"])
        self.assertEqual(slopstream_config.load_config(path.parent), slopstream_config.AppConfig())

    def test_invalid_config_fails_without_replacing_it(self):
        data_dir = self.tmp_dir / "data"
        slopstream_config.load_config(data_dir)
        path = data_dir / slopstream_config.CONFIG_NAME
        path.write_text('{"default_port": false}', encoding="utf-8")
        with mock.patch.object(slopstream, "DATA_DIR", data_dir):
            self.assertEqual(slopstream.main(["--no-gui", "--no-http", "--no-https"]), 1)
        self.assertEqual(path.read_text(encoding="utf-8"), '{"default_port": false}')

    def test_creation_does_not_persist_command_line_overrides(self):
        data_dir = self.tmp_dir / "data"
        with mock.patch.object(slopstream, "DATA_DIR", data_dir):
            self.assertEqual(slopstream.main([
                "--no-gui", "--no-http", "--no-https", "--port", "42", "--size", "200x300",
                "--reconnect-timeout", "7", "--mediadir", str(self.tmp_dir),
            ]), 0)
        self.assertEqual(slopstream_config.load_config(data_dir), slopstream_config.AppConfig())

    def test_invalid_field_values_are_rejected(self):
        data_dir = self.tmp_dir / "data"
        slopstream_config.load_config(data_dir)
        path = data_dir / slopstream_config.CONFIG_NAME
        defaults = json.loads(path.read_text(encoding="utf-8"))
        for field, value in (("default_port", True), ("default_port", 65536),
                             ("default_width_pixels", 0), ("media_directories", [1]),
                             ("reconnect_timeout_seconds", float("nan")),
                             ("reconnect_timeout_seconds", 10 ** 400)):
            with self.subTest(field=field, value=value):
                path.write_text(json.dumps({**defaults, field: value}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    slopstream_config.load_config(data_dir)

    def test_obsolete_xplayer_option_is_ignored_without_changing_config(self):
        data_dir = self.tmp_dir / "data"
        slopstream_config.load_config(data_dir)
        path = data_dir / slopstream_config.CONFIG_NAME
        values = json.loads(path.read_text(encoding="utf-8"))
        self.assertNotIn("xplayer_record_use_progress_bar", values)
        for setting in (False, True):
            with self.subTest(setting=setting):
                values["xplayer_record_use_progress_bar"] = setting
                path.write_text(json.dumps(values), encoding="utf-8")
                before = path.read_bytes()
                with self.assertLogs(slopstream_config.log, level="WARNING") as warnings:
                    config = slopstream_config.load_config(data_dir)
                self.assertEqual(config, slopstream_config.AppConfig())
                self.assertIn("xplayer always uses Previous", warnings.output[0])
                self.assertEqual(path.read_bytes(), before)
        values["unknown_option"] = True
        path.write_text(json.dumps(values), encoding="utf-8")
        with self.assertLogs(slopstream_config.log, level="WARNING"), self.assertRaises(ValueError):
            slopstream_config.load_config(data_dir)


if __name__ == "__main__":
    unittest.main()
