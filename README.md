# slopstream
Yet another media player application

Plays media such as mp3 audio and mp4 video (with audio) using `ffplay` from
FFmpeg. A local desktop window (Tk) and any number of web browsers control the
same player at the same time.

## Requirements

- Python 3.10 or newer with tkinter (desktop interface)
- `ffplay` (FFmpeg) on `PATH`

## Running

```bash
./slopstream.py [--mediadir DIR ...] [--port PORT] [--size WIDTHxHEIGHT] [--no-gui]
```

- Media directories: `./media/` if present, plus every `--mediadir DIR` (may be
  repeated). The first media file of the first media directory is opened in the
  stopped state.
- Web interface: `http://<host>:61616/` on all network interfaces (`--port` to change).
- Desktop interface: 640x480 pixels by default (`--size` to change). The web
  interface follows the browser window size. `--no-gui` runs web only.

Both interfaces show the same lines: application name, media name, full path,
player controls (play, pause, stop), status, and the version on the bottom line.

## Web API

- `GET /api/status` - current status as JSON
- `GET /api/events` - status changes as Server-Sent Events
- `POST /api/play`, `POST /api/pause`, `POST /api/stop`

## Design

Four main threads: `DesktopUI` (main thread), `WebUI`, `ControlCenter`
(command and control) and `MediaPlayer`. Commands flow
UI -> `ControlCenter` -> `MediaPlayer` -> media type backend (`AudioBackend`,
`VideoBackend`), all implementing `MediaPlayerInterface`. Status flows back up
the same chain to every interface.

## Version and packaging

The version (initially `1.0.0.0`) has a single source: `__version__` in
`slopstream.py`. `pyproject.toml` reads it at build time.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip wheel --no-deps -w dist .     # builds slopstream-<version>-py3-none-any.whl
pip install .                     # installs the `slopstream` command
slopstream --version
```

## Tests

```bash
timeout 120 python3 -m unittest discover -s tests -v
```
