#!/usr/bin/env python3
"""Unit tests for slopstream."""

import json
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

import slopstream  # noqa: E402

WAIT_SECONDS = 5.0  # seconds to wait for a status change before failing


class FakeBackend(slopstream.MediaPlayerInterface):
    """Backend that reports state changes without playing anything."""

    def __init__(self, path, on_state, width_pixels, height_pixels):
        self._on_state = on_state

    def open(self, path):
        self._on_state(slopstream.STATE_STOPPED, "")

    def play(self):
        self._on_state(slopstream.STATE_PLAYING, "")

    def pause(self):
        self._on_state(slopstream.STATE_PAUSED, "")

    def stop(self):
        self._on_state(slopstream.STATE_STOPPED, "")

    def record(self, output_path):
        raise slopstream.UnsupportedActionError("no recording")

    def close(self):
        pass


class StatusWaiter:
    """Status listener that lets a test wait for a particular state."""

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


def make_control():
    return slopstream.ControlCenter(
        lambda on_status: slopstream.MediaPlayer(on_status, backend_factory=FakeBackend)
    )


class TempDirTestCase(unittest.TestCase):
    def setUp(self):
        tmp_root = PROJECT_DIR / "tmp"
        tmp_root.mkdir(exist_ok=True)
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="test-", dir=tmp_root))
        self.addCleanup(shutil.rmtree, self.tmp_dir, ignore_errors=True)


class MediaDiscoveryTest(TempDirTestCase):
    def test_order_and_filter(self):
        (self.tmp_dir / "sub").mkdir()
        for name in ("b.MP3", "a.mp4", "notes.txt", "sub/0.mp3", "C.ogg"):
            (self.tmp_dir / name).write_bytes(b"")
        names = [p.relative_to(self.tmp_dir).as_posix() for p in slopstream.iter_media_files(self.tmp_dir)]
        self.assertEqual(names, ["a.mp4", "b.MP3", "C.ogg", "sub/0.mp3"])

    def test_default_media_skips_empty_directories(self):
        empty, full = self.tmp_dir / "empty", self.tmp_dir / "full"
        empty.mkdir()
        full.mkdir()
        (full / "song.mp3").write_bytes(b"")
        self.assertEqual(slopstream.find_default_media([empty, full]), full / "song.mp3")


class ControlChainTest(TempDirTestCase):
    def test_actions_travel_down_and_status_travels_up(self):
        media = self.tmp_dir / "My Song.mp3"
        media.write_bytes(b"")
        control = make_control()
        waiter = StatusWaiter()
        control.add_listener(waiter)
        control.start()
        self.addCleanup(control.shutdown)

        control.open_media(media)
        waiter.wait_for(lambda s: s.state == slopstream.STATE_STOPPED and s.media_name == "My Song")
        self.assertEqual(control.status().media_path, str(media))
        for action, state in (("play", "playing"), ("pause", "paused"), ("stop", "stopped")):
            control.perform(action)
            waiter.wait_for(lambda s, state=state: s.state == state)
        with self.assertRaises(ValueError):
            control.perform("explode")

    def test_play_without_media_reports_message(self):
        control = make_control()
        waiter = StatusWaiter()
        control.add_listener(waiter)
        control.start()
        self.addCleanup(control.shutdown)
        control.play()
        waiter.wait_for(lambda s: "no media is open" in s.message)


class WebUITest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        media = self.tmp_dir / "Web Song.mp3"
        media.write_bytes(b"")
        self.control = make_control()
        self.waiter = StatusWaiter()
        self.control.add_listener(self.waiter)
        self.control.start()
        self.addCleanup(self.control.shutdown)
        self.control.open_media(media)
        self.waiter.wait_for(lambda s: s.media_name == "Web Song")
        self.web = slopstream.WebUI(self.control, port=0)
        self.web.start()
        self.addCleanup(self.web.shutdown)
        self.base_url = f"http://127.0.0.1:{self.web.port}"

    def read_event(self, events):
        line = events.readline().decode("utf-8")
        events.readline()  # blank line that ends the event
        return json.loads(line.removeprefix("data: "))

    def test_page_status_events_and_actions(self):
        with urllib.request.urlopen(self.base_url + "/", timeout=WAIT_SECONDS) as response:
            self.assertIn("slopstream", response.read().decode("utf-8"))

        with urllib.request.urlopen(self.base_url + "/api/status", timeout=WAIT_SECONDS) as response:
            status = json.load(response)
        self.assertEqual(status["display_media_name"], "Web Song")
        self.assertEqual(status["version_text"], f"version {slopstream.__version__}")
        self.assertEqual(status["controls"], ["play", "pause", "stop"])

        events = urllib.request.urlopen(self.base_url + "/api/events", timeout=WAIT_SECONDS)
        self.addCleanup(events.close)
        self.assertEqual(self.read_event(events)["state"], "stopped")

        request = urllib.request.Request(self.base_url + "/api/play", method="POST")
        with urllib.request.urlopen(request, timeout=WAIT_SECONDS) as response:
            self.assertEqual(response.status, 202)
        pushed = self.read_event(events)
        self.assertEqual(pushed["state"], "playing")
        self.assertEqual(pushed["active_control"], "play")

        bad = urllib.request.Request(self.base_url + "/api/explode", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(bad, timeout=WAIT_SECONDS)
        self.assertEqual(caught.exception.code, 404)
        caught.exception.close()


if __name__ == "__main__":
    unittest.main()
