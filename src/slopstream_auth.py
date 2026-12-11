"""Authentication settings and web-client sessions."""

from __future__ import annotations

import hmac
import ipaddress
import re
import secrets
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

import psutil

from slopstream_common import log
from slopstream_config import AppConfig, read_existing_config, save_auth_config
from utils_os import neighbor_mac

PENDING_SESSION_SECONDS = 120.0
MAX_PENDING_SESSIONS = 1024
_MAC_PATTERN = re.compile(r"[0-9a-f]{2}(?::[0-9a-f]{2}){5}")


def _ip_address(address: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    return ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped else ip


def local_interfaces() -> tuple[set[str], set[str]]:
    addresses = {"127.0.0.1", "::1"}
    macs = set()
    for entries in psutil.net_if_addrs().values():
        has_ip = False
        interface_macs = set()
        for entry in entries:
            if entry.family in (socket.AF_INET, socket.AF_INET6):
                ip = _ip_address(entry.address)
                if not ip.is_unspecified and not ip.is_multicast:
                    addresses.add(str(ip))
                    has_ip = True
            elif entry.family == psutil.AF_LINK:
                mac = entry.address.lower().replace("-", ":")
                if _MAC_PATTERN.fullmatch(mac) and mac != "00:00:00:00:00:00":
                    interface_macs.add(mac)
        if has_ip:
            macs.update(interface_macs)
    return addresses, macs


class AuthManager:
    def __init__(self, data_dir: Path, config: AppConfig) -> None:
        self._data_dir = data_dir
        self._password = config.auth_password
        self._enforcing = config.auth_enforcing
        self._allowed = set(config.auth_allowed_macs)
        self._lock = threading.RLock()
        self._listeners: list[Callable[[], None]] = []
        self._sessions: dict[str, tuple[str, float]] = {}
        self._active: dict[object, tuple[str, str | None, bool, str | None]] = {}

    def add_listener(self, listener: Callable[[], None]) -> None:
        with self._lock:
            self._listeners.append(listener)

    def remove_listener(self, listener: Callable[[], None]) -> None:
        with self._lock:
            self._listeners.remove(listener)

    def _notify(self) -> None:
        with self._lock:
            listeners = tuple(self._listeners)
        for listener in listeners:
            try:
                listener()
            except Exception:
                log.exception("authentication listener failed")

    def identity(self, address: str) -> tuple[str, str | None, bool]:
        ip = str(_ip_address(address))
        local_addresses, local_macs = local_interfaces()
        if ip in local_addresses or _ip_address(ip).is_loopback:
            return ip, None, True
        try:
            mac = neighbor_mac(ip)
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            log.warning("Cannot resolve MAC for %s: %s", ip, error)
            mac = None
        if mac and (not _MAC_PATTERN.fullmatch(mac) or mac == "00:00:00:00:00:00"
                    or int(mac[:2], 16) & 1):
            log.warning("Invalid neighbor MAC for %s", ip)
            mac = None
        return ip, mac, mac in local_macs if mac else False

    def _refresh(self) -> None:
        with self._lock:
            config = read_existing_config(self._data_dir)
            settings = (config.auth_password, config.auth_enforcing, set(config.auth_allowed_macs))
            changed = settings != (self._password, self._enforcing, self._allowed)
            self._password, self._enforcing, self._allowed = settings
        if changed:
            self._notify()

    def permitted(self, identity: tuple[str, str | None, bool], token: str | None) -> bool:
        ip, mac, local = identity
        self._refresh()
        with self._lock:
            return bool(self._has_session(ip, token)
                        or local or not self._enforcing or not self._password or mac in self._allowed)

    def _has_session(self, address: str, token: str | None) -> bool:
        if token is None:
            return False
        session = self._sessions.get(token)
        if not session or session[0] != address:
            return False
        if (time.monotonic() - session[1] >= PENDING_SESSION_SECONDS
                and all(item[3] != token for item in self._active.values())):
            del self._sessions[token]
            return False
        return True

    def has_session(self, address: str, token: str | None) -> bool:
        with self._lock:
            return self._has_session(address, token)

    def check_password(self, password: str) -> bool:
        self._refresh()
        with self._lock:
            return hmac.compare_digest(self._password.encode("utf-8"), password.encode("utf-8"))

    def new_session(self, address: str) -> str:
        now = time.monotonic()
        with self._lock:
            active_tokens = {item[3] for item in self._active.values()}
            self._sessions = {
                token: session for token, session in self._sessions.items()
                if token in active_tokens or now - session[1] < PENDING_SESSION_SECONDS
            }
            pending = [(token, session[1]) for token, session in self._sessions.items() if token not in active_tokens]
            if len(pending) >= MAX_PENDING_SESSIONS:
                del self._sessions[min(pending, key=lambda item: item[1])[0]]
            token = secrets.token_urlsafe(32)
            self._sessions[token] = (address, now)
            return token

    def connected(self, client: object, identity: tuple[str, str | None, bool], token: str | None) -> None:
        ip, mac, local = identity
        with self._lock:
            self._active[client] = (ip, mac, local, token)
        self._notify()

    def disconnected(self, client: object) -> None:
        with self._lock:
            removed = self._active.pop(client, None)
            if removed and removed[3] and all(item[3] != removed[3] for item in self._active.values()):
                self._sessions.pop(removed[3], None)
        self._notify()

    def snapshot(self) -> dict:
        _, local_macs = local_interfaces()
        with self._lock:
            active_macs = sorted({mac for _, mac, local, _ in self._active.values()
                                  if not local and mac and mac not in local_macs and mac not in self._allowed})
            unknown = sorted({ip for ip, mac, local, _ in self._active.values()
                              if not local and mac is None})
            return {"password": self._password, "enforcing": self._enforcing,
                    "local_macs": sorted(local_macs), "allowed_macs": sorted(self._allowed),
                    "active_macs": active_macs, "unknown_ips": unknown}

    def update(self, *, password: str | None = None, enforcing: bool | None = None,
               add: str | None = None, remove: str | None = None) -> None:
        with self._lock:
            if add is not None:
                active = {mac for _, mac, local, _ in self._active.values() if not local}
                if add not in active or not _MAC_PATTERN.fullmatch(add):
                    raise ValueError("MAC address is not active")
            config = save_auth_config(self._data_dir, password=password, enforcing=enforcing, add=add, remove=remove)
            self._password = config.auth_password
            self._enforcing = config.auth_enforcing
            self._allowed = set(config.auth_allowed_macs)
        self._notify()
