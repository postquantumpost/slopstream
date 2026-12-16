#!/usr/bin/env python3
"""slopstream - yet another media player application. This is the main application.

Thread layout, one module each:
    1. DesktopUI      (slopstream_desktop) - local Tk desktop interface, on the main thread.
    2. WebUI          (slopstream_web)     - HTTP/HTTPS servers for the web interface (all network interfaces).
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
import math
import signal
import sys
import threading
from pathlib import Path

from slopstream_common import APP_NAME, DEFAULT_HEIGHT_PIXELS, DEFAULT_PORT, DEFAULT_WIDTH_PIXELS, log
from slopstream_auth import AuthManager
from slopstream_browse import FileBrowser
from slopstream_config import DATA_DIR, load_config
from slopstream_control import ControlCenter
from slopstream_desktop import DesktopUI
from slopstream_dns import DNSService
from slopstream_media import DEFAULT_MEDIA_DIR, resolve_media_dirs
from slopstream_player import MediaPlayer
from slopstream_playlist import PlaylistStore
from slopstream_state import StateStore
from slopstream_version import __version__
from slopstream_web import WebUI
from utils_os import os_description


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


def parse_port(text: str) -> int:
    try:
        port = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("port must be an integer from 0 to 65535") from None
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be an integer from 0 to 65535")
    return port


def parse_timeout(text: str) -> float:
    try:
        timeout_seconds = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("timeout must be a finite non-negative number of seconds") from None
    if not math.isfinite(timeout_seconds) or not 0 <= timeout_seconds <= threading.TIMEOUT_MAX:
        raise argparse.ArgumentTypeError(f"timeout must be between 0 and {threading.TIMEOUT_MAX} seconds")
    return timeout_seconds


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog=APP_NAME, description="Yet another media player application.")
    parser.add_argument(
        "--mediadir", action="append", default=[], metavar="DIR",
        help=f"additional media directory; may be given multiple times (./{DEFAULT_MEDIA_DIR}/ is used if present)",
    )
    parser.add_argument(
        "--port", type=parse_port,
        help=f"HTTPS base port; HTTP uses the next port (config default {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--size", type=parse_geometry,
        metavar="WIDTHxHEIGHT",
        help=f"desktop interface size in pixels (config default {DEFAULT_WIDTH_PIXELS}x{DEFAULT_HEIGHT_PIXELS})",
    )
    reconnect_timeout_group = parser.add_mutually_exclusive_group()
    reconnect_timeout_group.add_argument(
        "--reconnect-timeout", type=parse_timeout, metavar="SECONDS",
        help="seconds to wait for an interface to reconnect (config default 60)",
    )
    reconnect_timeout_group.add_argument(
        "--no-reconnect-timeout", action="store_true",
        help="wait indefinitely for an interface to reconnect",
    )
    parser.add_argument(
        "--no-gui", action="store_true",
        help="do not open the desktop interface; nothing plays on the desktop speakers",
    )
    parser.add_argument("--no-web", action="store_true", help="do not start the web interface")
    parser.add_argument("--http", dest="http_enabled", action="store_true", help="start the HTTP service")
    parser.add_argument("--no-http", dest="http_enabled", action="store_false", help="do not start the HTTP service")
    parser.add_argument("--https", dest="https_enabled", action="store_true", default=True, help="start the HTTPS service")
    parser.add_argument("--no-https", dest="https_enabled", action="store_false", help="do not start the HTTPS service")
    parser.add_argument("--dns", dest="dns_enabled", action="store_true", help="start the DNS service")
    parser.add_argument("--no-dns", dest="dns_enabled", action="store_false", help="do not start the DNS service")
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
    log.info("Operating system: %s", os_description())
    try:
        config = load_config(DATA_DIR)
    except (OSError, ValueError) as error:
        log.error("The config can't load / its settings remain unread / %s: %s", DATA_DIR, error)
        return 1
    web_enabled = not args.no_web and (args.http_enabled or args.https_enabled)
    if args.no_gui and not web_enabled:
        log.info("No window, no web \u2014 / no one is left to listen / %s rests quietly", APP_NAME)
        return 0
    state_store = StateStore(DATA_DIR)
    try:
        saved_state = state_store.load()
    except (OSError, ValueError) as error:
        log.error("The player state can't load / its settings remain unread / %s: %s", state_store.path, error)
        return 1
    width_pixels, height_pixels = args.size or (config.default_width_pixels, config.default_height_pixels)
    port = args.port if args.port is not None else config.default_port
    timeout_seconds = None if args.no_reconnect_timeout else (
        args.reconnect_timeout if args.reconnect_timeout is not None else config.reconnect_timeout_seconds
    )
    configured_dirs = [name for name in config.media_directories if Path(name) != DEFAULT_MEDIA_DIR]
    media_dirs = resolve_media_dirs(configured_dirs + args.mediadir)
    browser = FileBrowser(media_dirs)
    auth = AuthManager(DATA_DIR, config)

    control = ControlCenter(
        lambda on_status: MediaPlayer(on_status, width_pixels, height_pixels),
        web_enabled=web_enabled,
        no_interface_timeout_seconds=timeout_seconds,
        playlist_store=PlaylistStore(DATA_DIR),
        state_store=state_store,
    )
    control.start()
    if saved_state is not None:
        control.restore_state(saved_state)
    else:
        control.report("Silence fills the room / no media selected")
        control.save_state()

    web: WebUI | None = None
    if web_enabled:
        try:
            web = WebUI(control, port, browser=browser, data_dir=DATA_DIR, auth=auth,
                        http_enabled=args.http_enabled, https_enabled=args.https_enabled)
        except (OSError, ValueError) as error:
            log.error("The web cannot start / check its keys and listening ports / base port %d: %s", port, error)
            control.shutdown()
            return 1
        web.start()
        for url in web.urls:
            log.info("web interface on all network interfaces: %s", url)

    desktop: DesktopUI | None = None
    if not args.no_gui:
        try:
            desktop = DesktopUI(control, width_pixels, height_pixels, browser=browser, auth=auth)
        except Exception as error:  # ImportError or TclError when there is no display
            log.warning("No window can open / the desktop sleeps without light / (%s)", error)
            if web is None:
                log.error("No desktop and no web / slopstream has no one to serve / enable a web service")
                control.shutdown()
                return 1

    dns: DNSService | None = None
    if args.dns_enabled:
        try:
            dns = DNSService()
            dns.start()
        except (OSError, RuntimeError, ValueError) as error:
            log.warning("DNS service unavailable on port 53: %s", error)
            dns = None
        else:
            log.info("DNS service on port %d (all network interfaces)", dns.port)

    def handle_signal(signum: int, frame: object) -> None:
        # Hand off to a thread: a signal handler must not take locks the main thread may hold.
        threading.Thread(
            target=control.request_exit, args=(signal.Signals(signum).name,), name="signal", daemon=True
        ).start()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)  # on Windows SIGTERM is accepted but never delivered
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, handle_signal)  # Windows Ctrl+Break

    try:
        if desktop is not None:
            control.add_exit_listener(desktop.request_quit)
            if control.exit_requested():
                desktop.request_quit()  # the exit came before the listener was added
            threading.current_thread().name = "DesktopUI"
            desktop.run()
        control.wait_for_exit()
    finally:
        if dns is not None:
            dns.shutdown()
        if web is not None:
            web.shutdown()
        control.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
