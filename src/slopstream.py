#!/usr/bin/env python3
"""slopstream - yet another media player application. This is the main application.

Thread layout, one module each:
    1. DesktopUI      (slopstream_desktop) - local Tk desktop interface, on the main thread.
    2. WebUI          (slopstream_web)     - HTTP server for the web interface (all network interfaces).
    3. ControlCenter  (slopstream_control) - command and control; every user interface action is a method.
    4. MediaPlayer    (slopstream_player)  - generic media player; delegates to a media type
                                             specific backend (slopstream_backend).

Control flows down:  UI -> ControlCenter -> MediaPlayer -> backend (audio/video).
Status flows up:     backend -> MediaPlayer -> ControlCenter -> every UI listener.

The backend keeps the playback clock. Audio follows that clock in two places:
the desktop speakers (an ffplay process, only while the desktop UI is open) and
every connected web browser (an HTML audio element fed from the web server).
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading

from slopstream_common import APP_NAME, DEFAULT_HEIGHT_PIXELS, DEFAULT_PORT, DEFAULT_WIDTH_PIXELS, log
from slopstream_control import ControlCenter
from slopstream_desktop import DesktopUI
from slopstream_media import DEFAULT_MEDIA_DIR, find_default_media, resolve_media_dirs
from slopstream_player import MediaPlayer
from slopstream_version import __version__
from slopstream_web import WebUI


def parse_geometry(text: str) -> tuple[int, int]:
    """Parse WIDTHxHEIGHT in pixels."""
    try:
        width_text, height_text = text.lower().split("x")
        width_pixels, height_pixels = int(width_text), int(height_text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected WIDTHxHEIGHT in pixels, got {text!r}") from None
    if width_pixels <= 0 or height_pixels <= 0:
        raise argparse.ArgumentTypeError(f"size must be positive, got {text!r}")
    return width_pixels, height_pixels


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog=APP_NAME, description="Yet another media player application.")
    parser.add_argument(
        "--mediadir", action="append", default=[], metavar="DIR",
        help=f"additional media directory; may be given multiple times (./{DEFAULT_MEDIA_DIR}/ is used if present)",
    )
    parser.add_argument(
        "--port", type=int, default=DEFAULT_PORT,
        help=f"web interface TCP port on all network interfaces (default {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--size", type=parse_geometry, default=(DEFAULT_WIDTH_PIXELS, DEFAULT_HEIGHT_PIXELS),
        metavar="WIDTHxHEIGHT",
        help=f"desktop interface size in pixels (default {DEFAULT_WIDTH_PIXELS}x{DEFAULT_HEIGHT_PIXELS})",
    )
    parser.add_argument(
        "--no-gui", action="store_true",
        help="do not open the desktop interface; nothing plays on the desktop speakers",
    )
    parser.add_argument("--no-web", action="store_true", help="do not start the web interface")
    parser.add_argument("--verbose", action="store_true", help="log debug messages")
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {__version__}")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(threadName)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    if args.no_gui and args.no_web:
        log.info("No window, no web \u2014 / no one is left to listen / %s rests quietly", APP_NAME)
        return 0
    width_pixels, height_pixels = args.size
    media_dirs = resolve_media_dirs(args.mediadir)

    control = ControlCenter(
        lambda on_status: MediaPlayer(on_status, width_pixels, height_pixels),
        web_enabled=not args.no_web,
    )
    control.start()
    first_media = find_default_media(media_dirs)
    if first_media is not None:
        control.open_media(first_media)
    else:
        searched = ", ".join(str(d) for d in media_dirs) or "no media directories"
        control.report(f"Silence fills the room / no media files were found / in {searched}")

    web: WebUI | None = None
    if not args.no_web:
        try:
            web = WebUI(control, args.port)
        except OSError as error:
            log.error("Port %d is taken / another listener waits there / choose a new --port (%s)", args.port, error)
            control.shutdown()
            return 1
        web.start()
        log.info("web interface on port %d (all network interfaces): %s", web.port, web.url)

    desktop: DesktopUI | None = None
    if not args.no_gui:
        try:
            desktop = DesktopUI(control, width_pixels, height_pixels)
        except Exception as error:  # ImportError or TclError when there is no display
            log.warning("No window can open / the desktop sleeps without light / (%s)", error)
            if web is None:
                log.error("No desktop and no web / slopstream has no one to serve / try without --no-web")
                control.shutdown()
                return 1

    def handle_signal(signum: int, frame: object) -> None:
        # Hand off to a thread: a signal handler must not take locks the main thread may hold.
        threading.Thread(
            target=control.request_exit, args=(signal.Signals(signum).name,), name="signal", daemon=True
        ).start()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    try:
        if desktop is not None:
            control.add_exit_listener(desktop.request_quit)
            if control.exit_requested():
                desktop.request_quit()  # the exit came before the listener was added
            threading.current_thread().name = "DesktopUI"
            desktop.run()
        control.wait_for_exit()
    finally:
        if web is not None:
            web.shutdown()
        control.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
