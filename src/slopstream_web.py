"""HTTP and HTTPS servers, status event streams and media for browsers."""

from __future__ import annotations

import collections
import ipaddress
import json
import math
import mimetypes
import os
import select
import socket
import ssl
import threading
import urllib.parse
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from slopstream_browse import FileBrowser
from slopstream_auth import AuthManager
from slopstream_common import (
    APP_IMAGE_NAME,
    APP_NAME,
    CONTROL_ACTIONS,
    NAVIGATION_ACTIONS,
    PLAYLIST_SLOT_ADD_ACTIONS,
    PLAYLIST_SLOT_APPEND_ACTIONS,
    PLAYLIST_SLOT_CLEAR_ACTIONS,
    PLAYLIST_SLOT_SWAP_ACTIONS,
    RECORD_ACTIONS,
    RECORD_COMPLETION_ACTIONS,
    RECORD_SOURCE_ACTIONS,
    TOGGLE_ACTIONS,
    XPLAYER_CONTROL_ACTIONS,
    XPLAYER_TRIM_ACTIONS,
    XPLAYER_ACTIONS,
    DEFAULT_PORT,
    PlayerStatus,
    find_app_image,
    log,
)
from slopstream_control import ControlCenter
from slopstream_config import DATA_DIR
from slopstream_tls import create_server_context
from slopstream_version import __version__
from slopstream_web_page import WEB_PAGE

SSE_KEEPALIVE_SECONDS = 15.0  # seconds between keepalive comments on idle event streams
SSE_CLIENT_QUEUE_SIZE = 32  # pending status messages per web client before dropping old ones
MEDIA_CHUNK_BYTES = 64 * 1024  # bytes per write when sending a media file to a browser
CLOSE_TIMEOUT_SECONDS = 2.0  # seconds to wait for event streams to deliver their close event
CREATE_PLAYLIST_TIMEOUT_SECONDS = 30.0  # seconds to wait for a playlist creation result
TLS_HANDSHAKE_TIMEOUT_SECONDS = 5.0  # seconds allowed for a new client's TLS handshake
AUTH_COOKIE_NAME = "slopstream_session"
HTTP_AUTH_COOKIE_NAME = "slopstream_session_http"
LOGIN_PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>slopstream</title>
<style>body {{ background:#000; color:#4da6ff; font-family:sans-serif; padding:1em; }}
input, button {{ background:#0d1a26; color:#4da6ff; border:1px solid #4da6ff; font:inherit; }}</style>
</head><body><h1>slopstream</h1><p>Enter the password to connect.</p>
<form method="post" action="/api/login"><label>password <input type="password" name="password"
autocomplete="current-password" autofocus></label> <button type="submit">connect</button></form>
<p role="status">{message}</p></body></html>"""


def parse_byte_range(header: str, size_bytes: int) -> tuple[int, int] | None:
    """Parse a single-range HTTP Range header into inclusive (first, last) byte offsets.

    Returns None when the header should be ignored (malformed or multiple ranges).
    Raises ValueError when the range can not be satisfied.
    """
    unit, _, spec = header.partition("=")
    if unit.strip().lower() != "bytes" or "," in spec:
        return None
    first_text, dash, last_text = (part.strip() for part in spec.partition("-"))
    if not dash or not (first_text or last_text):
        return None
    if (first_text and not first_text.isdigit()) or (last_text and not last_text.isdigit()):
        return None
    if not first_text:
        suffix_bytes = int(last_text)
        if suffix_bytes == 0 or size_bytes == 0:
            raise ValueError("empty suffix range")
        return max(0, size_bytes - suffix_bytes), size_bytes - 1
    first = int(first_text)
    last = int(last_text) if last_text else size_bytes - 1
    if first >= size_bytes:
        raise ValueError("range starts past the end")
    if last < first:
        return None
    return first, min(last, size_bytes - 1)


class _EventClient:
    """Pending status messages for one browser event stream.

    A connected socket pair signals new messages so the handler thread can wait
    for either a message or the browser closing the connection, without polling.
    Sockets rather than a pipe, because select() only accepts sockets on Windows.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()  # guards _pending and the socket pair
        self._pending: collections.deque = collections.deque(maxlen=SSE_CLIENT_QUEUE_SIZE)
        read_socket, write_socket = socket.socketpair()
        read_socket.setblocking(False)
        write_socket.setblocking(False)
        self._read_socket: socket.socket | None = read_socket
        self._write_socket: socket.socket | None = write_socket

    def fileno(self) -> int:
        assert self._read_socket is not None
        return self._read_socket.fileno()

    def push(self, item: str | None) -> None:
        """Queue a payload; None ends the stream. Drops the oldest payload when full."""
        with self._lock:
            if self._write_socket is None:
                return
            self._pending.append(item)
            try:
                self._write_socket.send(b"!")
            except BlockingIOError:
                pass  # the socket buffer is full, so a wakeup is already pending

    def take(self) -> list[str | None]:
        with self._lock:
            if self._read_socket is not None:
                try:
                    while self._read_socket.recv(4096):
                        pass
                except BlockingIOError:
                    pass
            items = list(self._pending)
            self._pending.clear()
        return items

    def close(self) -> None:
        with self._lock:
            for wake_socket in (self._read_socket, self._write_socket):
                if wake_socket is not None:
                    wake_socket.close()
            self._read_socket = self._write_socket = None


class _WebServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple, handler: type, family: int, context: ssl.SSLContext | None) -> None:
        self.address_family = family
        self._tls_context = context
        super().__init__(address, handler)

    def server_bind(self) -> None:
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()

    def process_request_thread(self, request: socket.socket, client_address: tuple) -> None:
        if self._tls_context is None:
            super().process_request_thread(request, client_address)
            return
        try:
            request.settimeout(TLS_HANDSHAKE_TIMEOUT_SECONDS)
            secured_request = self._tls_context.wrap_socket(request, server_side=True)
        except OSError as error:
            log.debug("TLS handshake from %s ended: %s", client_address, error)
            request.close()
            return
        secured_request.settimeout(None)
        super().process_request_thread(secured_request, client_address)


def _is_external(address: str) -> bool:
    """True for an address another machine on the network could reach."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    return not (ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast)


# Documentation-only addresses (RFC 5737, RFC 3849); connecting a UDP socket to them
# picks the local address of the default route without sending anything.
_ROUTE_PROBE_ADDRESSES = {socket.AF_INET: "192.0.2.1", socket.AF_INET6: "2001:db8::1"}


def external_ip_address(families: tuple[int, ...] = (socket.AF_INET, socket.AF_INET6)) -> str:
    """An address of this computer reachable from the network: IPv4 first, then IPv6.

    Falls back to the loopback address when the computer has no external address.
    """
    for family in families:
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as probe:
                probe.connect((_ROUTE_PROBE_ADDRESSES[family], 9))
                address = probe.getsockname()[0]
        except OSError:
            continue
        if _is_external(address):
            return address
    try:
        host_addresses = socket.getaddrinfo(socket.gethostname(), None, type=socket.SOCK_STREAM)
    except OSError:
        host_addresses = []
    for family in families:
        for entry_family, _, _, _, sockaddr in host_addresses:
            if entry_family == family and _is_external(sockaddr[0]):
                return sockaddr[0]
    return "127.0.0.1"


def make_web_url(address: str, port: int, scheme: str = "https") -> str:
    host = f"[{address}]" if ":" in address else address
    return f"{scheme}://{host}:{port}/"


class WebUI:
    """Web interface served on every network interface.

    Each serving thread accepts connections; each request runs on its own thread.
    Status changes are pushed to browsers with Server-Sent Events. Each open event
    stream is one active web interface. Browsers play the current media themselves
    from /media/<media id>/<file name>, following the player clock.
    """

    def __init__(
        self, control: ControlCenter, port: int = DEFAULT_PORT, browser: FileBrowser | None = None,
        *, data_dir: Path = DATA_DIR, auth: AuthManager | None = None,
        http_enabled: bool = False, https_enabled: bool = True,
    ) -> None:
        if not http_enabled and not https_enabled:
            raise ValueError("at least one web protocol must be enabled")
        if http_enabled and port == 65535:
            raise ValueError("HTTP needs a base port below 65535")
        self._control = control
        self._auth = auth
        self._browser = browser if browser is not None else FileBrowser([])
        self._clients_lock = threading.Lock()  # guards _clients and _closing
        self._clients_changed = threading.Condition(self._clients_lock)  # notified when a client leaves
        self._clients: set[_EventClient] = set()
        self._closing = False
        handler = self._make_handler()
        context = create_server_context(data_dir) if https_enabled else None
        if socket.has_dualstack_ipv6():
            bind_host, family = "::", socket.AF_INET6
            families = (socket.AF_INET, socket.AF_INET6)
        else:
            bind_host, family = "0.0.0.0", socket.AF_INET
            families = (socket.AF_INET,)
        address = external_ip_address(families)
        self._servers: list[_WebServer] = []
        self.urls: list[str] = []
        try:
            if https_enabled:
                self._servers.append(_WebServer((bind_host, port), handler, family, context))
            if http_enabled:
                base_port = self._servers[0].server_address[1] if port == 0 and https_enabled else port
                if base_port == 65535:
                    raise ValueError("HTTP needs a base port below 65535")
                http_port = base_port + 1 if base_port else 0
                self._servers.append(_WebServer((bind_host, http_port), handler, family, None))
        except (OSError, ValueError):
            for server in self._servers:
                server.server_close()
            raise
        for server in self._servers:
            scheme = "https" if server._tls_context is not None else "http"
            self.urls.append(make_web_url(address, server.server_address[1], scheme))
        self.url = self.urls[0]
        self._threads = [threading.Thread(target=server.serve_forever, name=f"WebUI-{index}")
                         for index, server in enumerate(self._servers)]

    @property
    def port(self) -> int:
        return self._servers[0].server_address[1]

    def start(self) -> None:
        self._control.set_web_url(self.url)
        self._control.add_listener(self._on_status)
        if self._auth is not None:
            self._auth.add_listener(self._on_auth)
        for thread in self._threads:
            thread.start()

    def shutdown(self) -> None:
        """Close every browser event stream, then stop serving."""
        self._control.remove_listener(self._on_status)
        if self._auth is not None:
            self._auth.remove_listener(self._on_auth)
        with self._clients_changed:
            self._closing = True
            for client in self._clients:
                client.push(None)
            # Let each stream deliver its close event before the process exits.
            if not self._clients_changed.wait_for(lambda: not self._clients, CLOSE_TIMEOUT_SECONDS):
                log.warning("%d web event streams did not close in time", len(self._clients))
        for server in self._servers:
            server.shutdown()
        for thread in self._threads:
            thread.join()
        for server in self._servers:
            server.server_close()

    def _on_status(self, status: PlayerStatus) -> None:
        payload = json.dumps(self._status_dict(status))
        with self._clients_lock:
            for client in self._clients:
                client.push(payload)

    def _status_dict(self, status: PlayerStatus) -> dict:
        value = status.to_dict()
        if self._auth is not None:
            value["auth"] = self._auth.snapshot()
        return value

    def _on_auth(self) -> None:
        self._on_status(self._control.status())

    def _register_client(
        self, identity: tuple[str, str | None, bool] | None = None, token: str | None = None,
    ) -> _EventClient | None:
        client = _EventClient()
        with self._clients_lock:
            if self._closing:
                client.close()
                return None
            self._clients.add(client)
        self._control.web_client_connected()
        if self._auth is not None and identity is not None:
            self._auth.connected(client, identity, token)
        return client

    def _unregister_client(self, client: _EventClient) -> None:
        with self._clients_changed:
            self._clients.discard(client)
            self._clients_changed.notify_all()
        client.close()
        if self._auth is not None:
            self._auth.disconnected(client)
        self._control.web_client_disconnected()

    def _make_handler(self) -> type:
        web = self

        class Handler(BaseHTTPRequestHandler):
            server_version = f"{APP_NAME}/{__version__}"

            def log_message(self, format: str, *args) -> None:
                log.debug("web %s: " + format, self.address_string(), *args)

            def _cookie_name(self) -> str:
                return AUTH_COOKIE_NAME if isinstance(self.connection, ssl.SSLSocket) else HTTP_AUTH_COOKIE_NAME

            def _set_session_cookie(self, token: str) -> None:
                secure = "; Secure" if isinstance(self.connection, ssl.SSLSocket) else ""
                self.send_header(
                    "Set-Cookie", f"{self._cookie_name()}={token}; Path=/{secure}; HttpOnly; SameSite=Strict",
                )

            def _send(self, code: int, content_type: str, body: bytes, token: str | None = None) -> None:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                if token:
                    self._set_session_cookie(token)
                self.end_headers()
                self.wfile.write(body)

            def _send_json(self, code: int, value: dict) -> None:
                self._send(code, "application/json; charset=utf-8", json.dumps(value).encode("utf-8"))

            def _identity(self) -> tuple[tuple[str, str | None, bool], str | None]:
                assert web._auth is not None
                cookie = SimpleCookie()
                try:
                    cookie.load(self.headers.get("Cookie", ""))
                except CookieError:
                    cookie = SimpleCookie()
                cookie_name = self._cookie_name()
                token = cookie[cookie_name].value if cookie_name in cookie else None
                identity = web._auth.identity(self.client_address[0])
                if not web._auth.has_session(identity[0], token):
                    token = None
                return identity, token

            def _same_origin(self) -> bool:
                origin = self.headers.get("Origin")
                if origin:
                    parsed = urllib.parse.urlsplit(origin)
                    scheme = "https" if isinstance(self.connection, ssl.SSLSocket) else "http"
                    return parsed.scheme == scheme and parsed.netloc.lower() == self.headers.get("Host", "").lower()
                return self.headers.get("Sec-Fetch-Site", "").lower() not in ("cross-site", "same-site")

            def do_GET(self) -> None:
                identity = None
                token = None
                if web._auth is not None:
                    identity, token = self._identity()
                    try:
                        permitted = web._auth.permitted(identity, token)
                    except (OSError, ValueError) as error:
                        log.error("Cannot read authentication settings: %s", error)
                        self._send_json(503, {"error": "cannot read authentication settings"})
                        return
                    if not permitted:
                        if self.path in ("/", "/index.html"):
                            self._send(401, "text/html; charset=utf-8", LOGIN_PAGE.format(message="").encode())
                        else:
                            self._send_json(401, {"error": "password required"})
                        return
                if self.path in ("/", "/index.html"):
                    if (web._auth is not None and identity is not None
                            and not web._auth.has_session(identity[0], token)):
                        token = web._auth.new_session(identity[0])
                    self._send(200, "text/html; charset=utf-8", WEB_PAGE.encode("utf-8"), token)
                elif self.path == "/api/status":
                    self._send_json(200, web._status_dict(web._control.status()))
                elif self.path == "/api/events":
                    self._serve_events(identity, token)
                elif urllib.parse.urlsplit(self.path).path == "/api/browse":
                    query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query, keep_blank_values=True)
                    if set(query) - {"path"} or len(query.get("path", [])) > 1:
                        self._send_json(400, {"error": "invalid browse request"})
                        return
                    location = query["path"][0] if "path" in query else None
                    try:
                        entries = web._browser.list(location)
                    except (OSError, ValueError) as error:
                        self._send_json(400, {"error": f"cannot browse directory: {error}"})
                        return
                    self._send_json(200, {"location": location, "entries": [entry.to_dict() for entry in entries]})
                elif urllib.parse.urlsplit(self.path).path == "/api/browse_search":
                    query = urllib.parse.parse_qs(
                        urllib.parse.urlsplit(self.path).query, keep_blank_values=True,
                    )
                    if (set(query) - {"path", "terms", "recursive", "selected"}
                            or any(len(query.get(name, [])) > 1
                                   for name in ("path", "terms", "recursive", "selected"))):
                        self._send_json(400, {"error": "invalid browse search request"})
                        return
                    location = query["path"][0] if "path" in query else None
                    selected = query["selected"][0] if "selected" in query else None
                    terms = query.get("terms", [""])[0]
                    recursive_text = query.get("recursive", ["false"])[0]
                    if recursive_text not in ("true", "false"):
                        self._send_json(400, {"error": "recursive must be true or false"})
                        return
                    recursive = recursive_text == "true"
                    try:
                        roots = web._browser.search_roots(location, selected) if recursive else []
                        results = web._browser.search(location, terms, recursive, selected)
                    except (OSError, ValueError) as error:
                        self._send_json(400, {"error": f"cannot search: {error}"})
                        return
                    self._send_json(200, {"roots": roots, "results": results})
                elif self.path.startswith("/media/"):
                    self._serve_media()
                elif self.path == f"/{APP_IMAGE_NAME}":
                    self._serve_app_image()
                else:
                    self._send_json(404, {"error": "not found"})

            def do_POST(self) -> None:
                if not self._same_origin():
                    self._send_json(403, {"error": "cross-origin request denied"})
                    return
                identity = None
                token = None
                if web._auth is not None:
                    identity, token = self._identity()
                    if self.path != "/api/login":
                        try:
                            permitted = web._auth.permitted(identity, token)
                        except (OSError, ValueError) as error:
                            log.error("Cannot read authentication settings: %s", error)
                            self._send_json(503, {"error": "cannot read authentication settings"})
                            return
                        if not permitted:
                            self._send_json(401, {"error": "password required"})
                            return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    self._send_json(400, {"error": "invalid content length"})
                    return
                if length < 0 or length > 65536:
                    self._send_json(400, {"error": "invalid content length"})
                    return
                body = self.rfile.read(length) if length else b""
                if self.path == "/api/login" and web._auth is not None and identity is not None:
                    try:
                        value = urllib.parse.parse_qs(body.decode("utf-8"), keep_blank_values=True, strict_parsing=True)
                        if set(value) != {"password"} or len(value["password"]) != 1:
                            raise ValueError("invalid login")
                    except (UnicodeError, ValueError):
                        self._send_json(400, {"error": "invalid login"})
                        return
                    try:
                        password_valid = web._auth.check_password(value["password"][0])
                    except (OSError, ValueError) as error:
                        log.error("Cannot read authentication settings: %s", error)
                        self._send_json(503, {"error": "cannot read authentication settings"})
                        return
                    if not password_valid:
                        self._send(401, "text/html; charset=utf-8",
                                   LOGIN_PAGE.format(message="Incorrect password.").encode())
                        return
                    token = web._auth.new_session(identity[0])
                    self.send_response(303)
                    self.send_header("Location", "/")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", "0")
                    self._set_session_cookie(token)
                    self.end_headers()
                    return
                if self.path == "/api/auth" and web._auth is not None:
                    try:
                        value = json.loads(body)
                        if not isinstance(value, dict) or len(value) != 1:
                            raise ValueError("expected one authentication setting")
                        name, setting = next(iter(value.items()))
                        if name == "password" and isinstance(setting, str):
                            web._auth.update(password=setting)
                        elif name == "enforcing" and type(setting) is bool:
                            web._auth.update(enforcing=setting)
                        elif name in ("add", "remove") and isinstance(setting, str):
                            web._auth.update(**{name: setting})
                        else:
                            raise ValueError("invalid authentication setting")
                    except (ValueError, UnicodeDecodeError) as error:
                        self._send_json(400, {"error": str(error)})
                        return
                    except OSError as error:
                        log.error("Cannot save authentication settings: %s", error)
                        self._send_json(500, {"error": "cannot save authentication settings"})
                        return
                    self._send_json(200, {"accepted": name})
                    return
                if self.path == "/api/media_finished":
                    try:
                        value = json.loads(body)
                        if (not isinstance(value, dict) or type(value.get("media_id")) is not int
                                or value["media_id"] <= 0):
                            raise ValueError("expected a positive media ID")
                    except (ValueError, UnicodeDecodeError) as error:
                        self._send_json(400, {"error": str(error)})
                        return
                    web._control.media_finished(value["media_id"])
                    self._send_json(202, {"accepted": "media_finished"})
                    return
                if self.path == "/api/create_playlist":
                    try:
                        value = json.loads(body)
                        if (not isinstance(value, dict)
                                or not (value.get("location") is None or isinstance(value.get("location"), str))
                                or not (value.get("selected") is None or isinstance(value.get("selected"), str))):
                            raise ValueError("expected a browse location and selected path")
                        path = web._browser.playlist_source(value.get("location"), value.get("selected"))
                    except (OSError, ValueError, UnicodeDecodeError) as error:
                        self._send_json(400, {"error": str(error)})
                        return
                    completed = threading.Event()
                    errors: list[str] = []

                    def created(error: str) -> None:
                        errors.append(error)
                        completed.set()

                    web._control.create_playlist(path, created)
                    if not completed.wait(CREATE_PLAYLIST_TIMEOUT_SECONDS):
                        self._send_json(504, {"error": "playlist creation timed out; it may still complete"})
                        return
                    if errors[0]:
                        self._send_json(500, {"error": errors[0]})
                        return
                    self._send_json(202, {"accepted": "create_playlist"})
                    return
                if self.path == "/api/add_from_browse":
                    try:
                        value = json.loads(body)
                        if (not isinstance(value, dict) or value.get("target") not in ("current", "a", "b")
                                or type(value.get("recursive")) is not bool
                                or not (value.get("location") is None or isinstance(value.get("location"), str))
                                or not (value.get("selected") is None or isinstance(value.get("selected"), str))):
                            raise ValueError("expected a playlist target and browse selection")
                        files = web._browser.playlist_files(
                            value.get("location"), value.get("selected"), value["recursive"],
                        )
                    except (OSError, ValueError, UnicodeDecodeError) as error:
                        self._send_json(400, {"error": str(error)})
                        return
                    web._control.add_browse_to_playlist(value["target"], files)
                    self._send_json(202, {"accepted": "add_from_browse"})
                    return
                if self.path == "/api/delete_from_browse":
                    try:
                        value = json.loads(body)
                        if (not isinstance(value, dict)
                                or not isinstance(value.get("location"), str)
                                or not isinstance(value.get("path"), str)
                                or value.get("kind") not in ("media", "playlist")):
                            raise ValueError("expected a browse location, selected file, and file kind")
                        path = web._browser.selected_file(
                            value["location"], value["path"], value["kind"],
                        )
                    except (OSError, ValueError, UnicodeDecodeError) as error:
                        self._send_json(400, {"error": str(error)})
                        return
                    completed = threading.Event()
                    errors: list[str] = []

                    def deleted(error: str) -> None:
                        errors.append(error)
                        completed.set()

                    web._control.delete_browse_file(path, value["kind"], deleted)
                    if not completed.wait(CREATE_PLAYLIST_TIMEOUT_SECONDS):
                        self._send_json(504, {"error": "delete timed out; it may still complete"})
                        return
                    if errors[0]:
                        self._send_json(500, {"error": errors[0]})
                        return
                    self._send_json(202, {"accepted": "delete_from_browse"})
                    return
                if self.path in ("/api/open_media", "/api/open_playlist"):
                    try:
                        value = json.loads(body)
                        if not isinstance(value, dict) or not isinstance(value.get("path"), str):
                            raise ValueError("expected a file path")
                        kind = "media" if self.path == "/api/open_media" else "playlist"
                        path = web._browser.require_file(value["path"], kind)
                    except (OSError, ValueError, UnicodeDecodeError) as error:
                        self._send_json(400, {"error": str(error)})
                        return
                    if kind == "media":
                        web._control.open_and_play(path)
                    else:
                        web._control.open_playlist(path)
                    self._send_json(202, {"accepted": kind})
                    return
                if self.path == "/api/set_playlist_slot":
                    try:
                        value = json.loads(body)
                        if (not isinstance(value, dict) or value.get("slot") not in ("current", "a", "b")
                                or not isinstance(value.get("path"), str) or not value["path"]):
                            raise ValueError("expected a playlist slot and path")
                    except (ValueError, UnicodeDecodeError) as error:
                        self._send_json(400, {"error": str(error)})
                        return
                    web._control.set_playlist_slot(value["slot"], value["path"])
                    self._send_json(202, {"accepted": "set_playlist_slot"})
                    return
                if self.path in ("/api/seek_media", "/api/seek_playlist"):
                    try:
                        value = json.loads(body)
                        if not isinstance(value, dict):
                            raise ValueError("expected a seek request")
                        seconds = value.get("position_seconds")
                        media_id = value.get("media_id")
                        request_id = value.get("playback_request_id")
                        if (type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0
                                or type(media_id) is not int or media_id < 0
                                or (self.path == "/api/seek_playlist" and
                                    (type(request_id) is not int or request_id < 0))):
                            raise ValueError("expected a finite position and current media identifiers")
                    except (ValueError, UnicodeDecodeError, OverflowError) as error:
                        self._send_json(400, {"error": str(error)})
                        return
                    if self.path == "/api/seek_media":
                        web._control.seek_media(seconds, media_id)
                    else:
                        web._control.seek_playlist(seconds, media_id, request_id)
                    self._send_json(202, {"accepted": self.path.removeprefix("/api/")})
                    return
                if self.path == "/api/rename_playlist":
                    try:
                        value = json.loads(body)
                        if (not isinstance(value, dict) or not isinstance(value.get("path"), str)
                                or not isinstance(value.get("name"), str)):
                            raise ValueError("expected a playlist path and name")
                        if not value["path"] or not value["name"].strip():
                            raise ValueError("playlist path and name cannot be empty")
                    except (ValueError, UnicodeDecodeError) as error:
                        self._send_json(400, {"error": str(error)})
                        return
                    web._control.rename_playlist(Path(value["path"]), value["name"])
                    self._send_json(202, {"accepted": "rename_playlist"})
                    return
                if self.path in ("/api/play_playlist", "/api/remove_playlist"):
                    try:
                        value = json.loads(body)
                        if not isinstance(value, dict) or not isinstance(value.get("path"), str) or not value["path"]:
                            raise ValueError("expected a playlist path")
                    except (ValueError, UnicodeDecodeError) as error:
                        self._send_json(400, {"error": str(error)})
                        return
                    if self.path == "/api/play_playlist":
                        web._control.play_playlist(value["path"])
                    else:
                        web._control.remove_playlist(value["path"])
                    self._send_json(202, {"accepted": self.path.removeprefix("/api/")})
                    return
                playlist_actions = {
                    "/api/play_playlist_entry": "play_entry",
                    "/api/remove_playlist_entry": "remove_entry",
                    "/api/randomize_playlist": "randomize_order",
                    "/api/randomize_playlist_new": "randomize_new",
                }
                if self.path in playlist_actions:
                    try:
                        value = json.loads(body)
                        if (not isinstance(value, dict) or not isinstance(value.get("path"), str)
                                or not isinstance(value.get("revision"), str)):
                            raise ValueError("expected a playlist path and revision")
                        index = value.get("index")
                        if playlist_actions[self.path] in ("play_entry", "remove_entry"):
                            if type(index) is not int or index < 0:
                                raise ValueError("expected a non-negative entry index")
                        else:
                            index = -1
                    except (ValueError, UnicodeDecodeError) as error:
                        self._send_json(400, {"error": str(error)})
                        return
                    action = playlist_actions[self.path]
                    if action == "play_entry":
                        web._control.play_playlist_entry(value["path"], value["revision"], index)
                    elif action == "remove_entry":
                        web._control.remove_playlist_entry(value["path"], value["revision"], index)
                    else:
                        web._control.randomize_playlist(value["path"], value["revision"], action == "randomize_new")
                    self._send_json(202, {"accepted": action})
                    return
                action = self.path.removeprefix("/api/")
                if self.path == "/api/add_to_playlist":
                    web._control.add_to_playlist()
                    self._send_json(202, {"accepted": action})
                    return
                if self.path == "/api/refresh_playlists":
                    web._control.refresh_playlists()
                    self._send_json(202, {"accepted": action})
                    return
                if self.path == "/api/quit_all":
                    self._send_json(202, {"accepted": action})
                    web._control.quit_all("web")
                    return
                if self.path == "/api/detect_xplayers":
                    web._control.detect_xplayers()
                    self._send_json(202, {"accepted": "detect_xplayers"})
                    return
                if self.path == "/api/scan_xplayers":
                    web._control.scan_xplayers()
                    self._send_json(202, {"accepted": "scan_xplayers"})
                    return
                if self.path == "/api/clear_xplayer_recording":
                    web._control.clear_xplayer_recording()
                    self._send_json(202, {"accepted": "clear_xplayer_recording"})
                    return
                if self.path == "/api/xplayer_search":
                    try:
                        value = json.loads(body)
                        if not isinstance(value, dict) or not isinstance(value.get("text"), str):
                            raise ValueError("expected search text")
                    except (ValueError, UnicodeDecodeError) as error:
                        self._send_json(400, {"error": str(error)})
                        return
                    web._control.search_xplayer(value["text"])
                    self._send_json(202, {"accepted": "xplayer_search"})
                    return
                if not self.path.startswith("/api/") or action not in (
                    *CONTROL_ACTIONS, *TOGGLE_ACTIONS, *NAVIGATION_ACTIONS, *PLAYLIST_SLOT_ADD_ACTIONS,
                    *PLAYLIST_SLOT_APPEND_ACTIONS, *PLAYLIST_SLOT_CLEAR_ACTIONS, *PLAYLIST_SLOT_SWAP_ACTIONS,
                    *RECORD_SOURCE_ACTIONS,
                    *RECORD_ACTIONS, *RECORD_COMPLETION_ACTIONS,
                    *XPLAYER_ACTIONS, *XPLAYER_CONTROL_ACTIONS,
                    *XPLAYER_TRIM_ACTIONS,
                ):
                    self._send_json(404, {"error": f"unknown action: {action}"})
                    return
                web._control.perform(action)
                self._send_json(202, {"accepted": action})

            def _serve_app_image(self) -> None:
                path = find_app_image()
                try:
                    body = path.read_bytes() if path is not None else None
                except OSError:
                    body = None
                if body is None:
                    self._send_json(404, {"error": "no application image"})
                    return
                self._send(200, mimetypes.guess_type(path.name)[0] or "application/octet-stream", body)

            def _serve_media(self) -> None:
                """Send the currently open media file, honoring a single byte range."""
                status = web._control.status()
                parts = self.path.split("/")
                if len(parts) != 4 or not status.media_path or parts[2] != str(status.media_id):
                    self._send_json(404, {"error": "not the current media"})
                    return
                try:
                    media_file = open(status.media_path, "rb")
                except OSError as error:
                    self._send_json(404, {"error": f"can not open media: {error.strerror}"})
                    return
                with media_file:
                    size_bytes = os.fstat(media_file.fileno()).st_size
                    first, last, code = 0, size_bytes - 1, 200
                    range_header = self.headers.get("Range")
                    if range_header:
                        try:
                            byte_range = parse_byte_range(range_header, size_bytes)
                        except ValueError:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{size_bytes}")
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        if byte_range is not None:
                            (first, last), code = byte_range, 206
                    content_type = mimetypes.guess_type(status.media_path)[0] or "application/octet-stream"
                    self.send_response(code)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", str(last - first + 1))
                    if code == 206:
                        self.send_header("Content-Range", f"bytes {first}-{last}/{size_bytes}")
                    self.end_headers()
                    media_file.seek(first)
                    remaining_bytes = last - first + 1
                    try:
                        while remaining_bytes > 0:
                            chunk = media_file.read(min(MEDIA_CHUNK_BYTES, remaining_bytes))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            remaining_bytes -= len(chunk)
                    except (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError):
                        pass  # browsers drop media requests whenever they seek

            def _serve_events(
                self, identity: tuple[str, str | None, bool] | None, token: str | None,
            ) -> None:
                client = web._register_client(identity, token)
                if client is None:
                    self._send_json(503, {"error": "shutting down"})
                    return
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self._send_event(json.dumps(web._status_dict(web._control.status())))
                    while True:
                        # Wake for a status message or the browser going away; the
                        # timeout only paces keepalives that expose dead connections.
                        readable, _, _ = select.select([client, self.connection], [], [], SSE_KEEPALIVE_SECONDS)
                        if self.connection in readable:
                            # TLS control records can be readable without application data.
                            self.connection.setblocking(False)
                            try:
                                if not self.connection.recv(4096):
                                    break
                            except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
                                pass
                            finally:
                                self.connection.setblocking(True)
                        if client in readable:
                            items = client.take()
                            if None in items:
                                # Tell the browser not to reconnect: the application is exiting.
                                self.wfile.write(b"event: close\ndata: {}\n\n")
                                self.wfile.flush()
                                break
                            for item in items:
                                self._send_event(item)
                        elif not readable:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    web._unregister_client(client)

            def _send_event(self, payload: str) -> None:
                self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                self.wfile.flush()

        return Handler
