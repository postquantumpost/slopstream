# slopstream
Yet another media player application

Plays media such as mp3 audio and mp4 video (with audio). A local desktop
window (Tk) and any number of web browsers control the same player at the same
time.

- Desktop: while the desktop window is open, media plays on the desktop
  speakers (and screen, for video) with `ffplay`. With the window closed or
  `--no-gui`, nothing plays on the desktop.
- Web: every connected browser plays the audio itself, kept in step with the
  player position.

## Requirements

- Python 3.10 or newer with tkinter (desktop interface)
- `ffplay` and `ffprobe` (FFmpeg) on `PATH`

## Running

```bash
./slopstream.py [--mediadir DIR ...] [--port PORT] [--size WIDTHxHEIGHT] [--no-gui] [--no-web]
```

- Media directories: `./media/` if present, plus every `--mediadir DIR` (may be
  repeated). The first media file of the first media directory is opened in the
  stopped state.
- Web interface: `http://<host>:61616/` on all network interfaces (`--port` to change).
- Desktop interface: 640x480 pixels by default (`--size` to change). The web
  interface follows the browser window size. `--no-gui` runs web only,
  `--no-web` runs desktop only, and both together just exit.
- When every interface is closed (desktop window closed and no browser
  connected), playing media pauses; stopped or paused media stays as it is. If
  no interface returns within one minute, the player stops and slopstream
  exits. With `--no-web` nothing can return, so closing the desktop window
  stops the player and exits at once.

Both interfaces show the same lines: application name with the quit and quit
all buttons at its right, media name, full path, player controls (play, pause,
stop), status, and the version on the bottom line.

- **quit** closes only that interface: the desktop window (browsers stay
  connected) or that one browser (other browsers and the desktop stay). The
  interface-loss rules above still apply. Reload the page to reconnect.
- **quit all** closes every interface and exits cleanly.

## Web API

- `GET /api/status` - current status as JSON
- `GET /api/events` - status changes as Server-Sent Events; an `event: close`
  message means slopstream is exiting and the browser should not reconnect
- `POST /api/play`, `POST /api/pause`, `POST /api/stop`
- `POST /api/quit_all` - close every interface and exit
- `GET /media/<media id>/<file name>` - the current media file (byte ranges supported)

## Design

Four main threads: `DesktopUI` (main thread), `WebUI`, `ControlCenter`
(command and control) and `MediaPlayer`. Commands flow
UI -> `ControlCenter` -> `MediaPlayer` -> media type backend (`AudioBackend`,
`VideoBackend`), all implementing `MediaPlayerInterface`. Status flows back up
the same chain to every interface. The backend owns the playback clock; the
desktop `ffplay` process and the browsers follow it.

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
