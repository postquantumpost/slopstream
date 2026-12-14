"""A small, non-recursive DNS responder for slopstream names."""

from __future__ import annotations

import ipaddress
import selectors
import socket
import struct
import threading
import time

import psutil

from slopstream_common import log

DNS_PORT = 53
DNS_TTL_SECONDS = 30
TCP_TIMEOUT_SECONDS = 5.0
MAX_TCP_CLIENTS = 64


def _read_name(packet: bytes, offset: int) -> tuple[list[bytes], int]:
    labels: list[bytes] = []
    end = None
    visited = set()
    length = 1
    while True:
        if offset >= len(packet) or offset in visited:
            raise ValueError("invalid DNS name")
        visited.add(offset)
        size = packet[offset]
        if size & 0xC0 == 0xC0:
            if offset + 1 >= len(packet):
                raise ValueError("incomplete DNS pointer")
            if end is None:
                end = offset + 2
            offset = ((size & 0x3F) << 8) | packet[offset + 1]
        elif size & 0xC0:
            raise ValueError("invalid DNS label")
        elif size == 0:
            return labels, end if end is not None else offset + 1
        else:
            offset += 1
            length += size + 1
            if length > 255 or offset + size > len(packet):
                raise ValueError("invalid DNS name length")
            labels.append(packet[offset:offset + size])
            offset += size


def _addresses(client: str, query_type: int, ipv6_enabled: bool) -> list[bytes]:
    client_ip = ipaddress.ip_address(client.split("%", 1)[0])
    if isinstance(client_ip, ipaddress.IPv6Address) and client_ip.ipv4_mapped:
        client_ip = client_ip.ipv4_mapped
    family = socket.AF_INET if query_type == 1 else socket.AF_INET6
    if family == socket.AF_INET6 and not ipv6_enabled:
        return []
    addresses = set()
    for entries in psutil.net_if_addrs().values():
        for entry in entries:
            if entry.family != family:
                continue
            address = ipaddress.ip_address(entry.address.split("%", 1)[0])
            if (address.is_unspecified or address.is_multicast
                    or (address.version == 6 and address.is_link_local)
                    or (address.is_loopback and not client_ip.is_loopback)):
                continue
            addresses.add(address.packed)
    return sorted(addresses)


def dns_response(packet: bytes, client: str, ipv6_enabled: bool, *, tcp: bool = False) -> bytes | None:
    """Answer one DNS question; malformed messages without a header are ignored."""
    if len(packet) < 12:
        return None
    ident, flags, questions, _, _, _ = struct.unpack_from("!6H", packet)
    if flags & 0x8000:
        return None
    response_flags = 0x8000 | (flags & 0x7900)  # response, opcode, recursion desired
    question = b""
    records: list[bytes] = []
    rcode = 0
    if flags & 0x7800:
        rcode = 4  # NOTIMP
    elif questions != 1:
        rcode = 1  # FORMERR
    else:
        try:
            labels, offset = _read_name(packet, 12)
            if offset + 4 > len(packet):
                raise ValueError("incomplete DNS question")
            query_type, query_class = struct.unpack_from("!HH", packet, offset)
            question = b"".join(bytes([len(label)]) + label for label in labels) + b"\0"
            question += struct.pack("!HH", query_type, query_class)
        except ValueError:
            rcode = 1
        else:
            known = (len(labels) in (1, 2) and labels[0].lower() == b"slopstream")
            if not known or query_class != 1:
                rcode = 5  # REFUSED
            else:
                response_flags |= 0x0400  # authoritative answer
                if query_type in (1, 28):
                    for address in _addresses(client, query_type, ipv6_enabled):
                        records.append(
                            b"\xc0\x0c" + struct.pack("!HHIH", query_type, 1, DNS_TTL_SECONDS, len(address))
                            + address
                        )
    limit = 65535 if tcp else 512
    selected = []
    size = 12 + len(question)
    for record in records:
        if size + len(record) > limit:
            response_flags |= 0x0200  # truncated; retry over TCP
            break
        selected.append(record)
        size += len(record)
    header = struct.pack("!6H", ident, response_flags | rcode, bool(question), len(selected), 0, 0)
    return header + question + b"".join(selected)


class _Client:
    def __init__(self, sock: socket.socket, address: str) -> None:
        self.socket = sock
        self.address = address
        self.input = bytearray()
        self.output = bytearray()
        self.deadline_seconds = time.monotonic() + TCP_TIMEOUT_SECONDS


class DNSService:
    """UDP and TCP DNS listeners handled by one background thread."""

    def __init__(self, port: int = DNS_PORT) -> None:
        self._ipv6_enabled = socket.has_dualstack_ipv6()
        family = socket.AF_INET6 if self._ipv6_enabled else socket.AF_INET
        host = "::" if self._ipv6_enabled else "0.0.0.0"
        self._udp = socket.socket(family, socket.SOCK_DGRAM)
        try:
            self._tcp = socket.socket(family, socket.SOCK_STREAM)
            try:
                for sock in (self._udp, self._tcp):
                    if family == socket.AF_INET6:
                        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                self._udp.bind((host, port))
                self.port = self._udp.getsockname()[1]
                self._tcp.bind((host, self.port))
                self._tcp.listen()
                self._udp.setblocking(False)
                self._tcp.setblocking(False)
                self._wake_read, self._wake_write = socket.socketpair()
            except OSError:
                self._tcp.close()
                raise
        except OSError:
            self._udp.close()
            raise
        try:
            self._selector = selectors.DefaultSelector()
            try:
                self._selector.register(self._udp, selectors.EVENT_READ, "udp")
                self._selector.register(self._tcp, selectors.EVENT_READ, "tcp")
                self._selector.register(self._wake_read, selectors.EVENT_READ, "stop")
            except (OSError, ValueError):
                self._selector.close()
                raise
        except (OSError, ValueError):
            for sock in (self._udp, self._tcp, self._wake_read, self._wake_write):
                sock.close()
            raise
        self._thread = threading.Thread(target=self._run, name="DNSService")

    def start(self) -> None:
        try:
            self._thread.start()
        except RuntimeError:
            self._selector.close()
            for sock in (self._udp, self._tcp, self._wake_read, self._wake_write):
                sock.close()
            raise

    def shutdown(self) -> None:
        try:
            self._wake_write.send(b"!")
        except OSError as error:
            log.warning("DNS service was already stopped: %s", error)
        self._thread.join()

    def _run(self) -> None:
        clients: dict[socket.socket, _Client] = {}
        try:
            with self._selector as selector:
                while True:
                    now_seconds = time.monotonic()
                    timeout = max(0.0, min(client.deadline_seconds for client in clients.values()) - now_seconds) \
                        if clients else None
                    for key, mask in selector.select(timeout):
                        if key.data == "stop":
                            return
                        if key.data == "udp":
                            packet, address = self._udp.recvfrom(65535)
                            response = dns_response(packet, address[0], self._ipv6_enabled)
                            if response is not None:
                                try:
                                    self._udp.sendto(response, address)
                                except OSError as error:
                                    log.warning("Cannot send DNS response to %s: %s", address, error)
                        elif key.data == "tcp":
                            sock, address = self._tcp.accept()
                            if len(clients) >= MAX_TCP_CLIENTS:
                                sock.close()
                            else:
                                sock.setblocking(False)
                                client = _Client(sock, address[0])
                                clients[sock] = client
                                selector.register(sock, selectors.EVENT_READ, client)
                        else:
                            client = key.data
                            try:
                                self._serve_client(selector, client, mask)
                            except BlockingIOError:
                                continue
                            except (OSError, EOFError) as error:
                                log.debug("DNS TCP client disconnected: %s", error)
                                selector.unregister(client.socket)
                                clients.pop(client.socket)
                                client.socket.close()
                    now_seconds = time.monotonic()
                    for client in tuple(clients.values()):
                        if client.deadline_seconds <= now_seconds:
                            selector.unregister(client.socket)
                            clients.pop(client.socket)
                            client.socket.close()
        except OSError as error:
            log.error("DNS service stopped: %s", error)
        finally:
            for client in clients.values():
                client.socket.close()
            self._udp.close()
            self._tcp.close()
            self._wake_read.close()
            self._wake_write.close()

    def _serve_client(self, selector: selectors.BaseSelector, client: _Client, mask: int) -> None:
        if mask & selectors.EVENT_READ:
            data = client.socket.recv(65536)
            if not data:
                raise EOFError("connection closed")
            client.input.extend(data)
        if mask & selectors.EVENT_WRITE:
            sent = client.socket.send(client.output)
            if not sent:
                raise EOFError("connection closed")
            del client.output[:sent]
        client.deadline_seconds = time.monotonic() + TCP_TIMEOUT_SECONDS
        while not client.output and len(client.input) >= 2:
            length = struct.unpack_from("!H", client.input)[0]
            if len(client.input) < length + 2:
                break
            packet = bytes(client.input[2:length + 2])
            del client.input[:length + 2]
            response = dns_response(packet, client.address, self._ipv6_enabled, tcp=True)
            if response is not None:
                client.output.extend(struct.pack("!H", len(response)) + response)
        selector.modify(client.socket, selectors.EVENT_WRITE if client.output else selectors.EVENT_READ, client)
