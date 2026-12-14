#!/usr/bin/env python3
"""Tests for the isolated slopstream DNS responder."""

import ipaddress
import socket
import struct
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import slopstream_dns  # noqa: E402


def query(name, query_type=1):
    labels = b"".join(bytes([len(label)]) + label for label in name.encode("ascii").split(b"."))
    return struct.pack("!6H", 1234, 0x0100, 1, 0, 0, 0) + labels + b"\0" + struct.pack("!HH", query_type, 1)


def read_exact(sock, count):
    result = b""
    while len(result) < count:
        part = sock.recv(count - len(result))
        if not part:
            raise EOFError("DNS connection closed")
        result += part
    return result


class DNSServiceTest(unittest.TestCase):
    def setUp(self):
        interfaces = {
            "first": [
                types.SimpleNamespace(family=socket.AF_INET, address="192.0.2.10"),
                types.SimpleNamespace(family=socket.AF_INET, address="192.0.2.11"),
                types.SimpleNamespace(family=socket.AF_INET, address="169.254.10.20"),
                types.SimpleNamespace(family=socket.AF_INET6, address="2001:db8::10"),
                types.SimpleNamespace(family=socket.AF_INET6, address="fe80::1%first"),
                types.SimpleNamespace(family=socket.AF_INET, address="127.0.0.1"),
            ],
        }
        patcher = mock.patch.object(slopstream_dns.psutil, "net_if_addrs", return_value=interfaces)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_names_addresses_and_unrelated_requests(self):
        for name in ("slopstream", "SlopStream.COM", "slopstream.org", "slopstream.example"):
            with self.subTest(name=name):
                response = slopstream_dns.dns_response(query(name), "192.0.2.5", True)
                self.assertEqual(struct.unpack_from("!6H", response)[:4], (1234, 0x8500, 1, 3))
                self.assertIn(ipaddress.ip_address("169.254.10.20").packed, response)
                self.assertTrue(response.endswith(ipaddress.ip_address("192.0.2.11").packed))
        for name in ("example.com", "slopstream.com.example", "notslopstream.com"):
            with self.subTest(name=name):
                response = slopstream_dns.dns_response(query(name), "192.0.2.5", True)
                self.assertEqual(struct.unpack_from("!H", response, 2)[0] & 15, 5)
                self.assertEqual(struct.unpack_from("!H", response, 6)[0], 0)
        response = slopstream_dns.dns_response(query("slopstream.org", 28), "192.0.2.5", True)
        self.assertEqual(struct.unpack_from("!H", response, 6)[0], 1)
        self.assertTrue(response.endswith(ipaddress.ip_address("2001:db8::10").packed))
        response = slopstream_dns.dns_response(query("slopstream.org", 28), "192.0.2.5", False)
        self.assertEqual(struct.unpack_from("!H", response, 6)[0], 0)

    def test_malformed_and_unsupported_queries(self):
        self.assertIsNone(slopstream_dns.dns_response(b"bad", "127.0.0.1", True))
        malformed = struct.pack("!6H", 1, 0x0100, 1, 0, 0, 0) + b"\xc0\x0c"
        response = slopstream_dns.dns_response(malformed, "127.0.0.1", True)
        self.assertEqual(struct.unpack_from("!H", response, 2)[0] & 15, 1)
        response = slopstream_dns.dns_response(query("slopstream", 15), "127.0.0.1", True)
        self.assertEqual(struct.unpack_from("!H", response, 6)[0], 0)

    def test_udp_truncation_and_tcp_full_response(self):
        addresses = [types.SimpleNamespace(family=socket.AF_INET6, address=f"2001:db8::{index:x}")
                     for index in range(1, 30)]
        with mock.patch.object(slopstream_dns.psutil, "net_if_addrs", return_value={"eth": addresses}):
            packet = query("slopstream.com", 28)
            udp = slopstream_dns.dns_response(packet, "192.0.2.5", True)
            tcp = slopstream_dns.dns_response(packet, "192.0.2.5", True, tcp=True)
        self.assertLessEqual(len(udp), 512)
        self.assertTrue(struct.unpack_from("!H", udp, 2)[0] & 0x0200)
        self.assertEqual(struct.unpack_from("!H", tcp, 6)[0], 29)
        self.assertFalse(struct.unpack_from("!H", tcp, 2)[0] & 0x0200)

    def test_real_udp_and_tcp_listeners_and_shutdown(self):
        service = slopstream_dns.DNSService(port=0)
        service.start()
        self.addCleanup(service.shutdown)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.settimeout(5)
            udp.sendto(query("slopstream.com"), ("127.0.0.1", service.port))
            response, _ = udp.recvfrom(1024)
        self.assertEqual(struct.unpack_from("!H", response, 6)[0], 4)
        with socket.create_connection(("127.0.0.1", service.port), timeout=5) as tcp:
            first = query("slopstream.org")
            second = query("not-slopstream.org")
            framed = (struct.pack("!H", len(first)) + first + struct.pack("!H", len(second)) + second)
            tcp.sendall(framed[:1])
            tcp.sendall(framed[1:])
            length = struct.unpack("!H", read_exact(tcp, 2))[0]
            response = read_exact(tcp, length)
            self.assertEqual(struct.unpack_from("!H", response, 6)[0], 4)
            length = struct.unpack("!H", read_exact(tcp, 2))[0]
            response = read_exact(tcp, length)
            self.assertEqual(struct.unpack_from("!H", response, 2)[0] & 15, 5)

    def test_existing_dns_listener_is_not_replaced(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as existing:
            existing.bind(("127.0.0.1", 0))
            with mock.patch.object(slopstream_dns.socket, "has_dualstack_ipv6", return_value=False):
                with self.assertRaises(OSError):
                    slopstream_dns.DNSService(port=existing.getsockname()[1])

    def test_tcp_bind_failure_releases_udp_socket(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as existing:
            existing.bind(("127.0.0.1", 0))
            port = existing.getsockname()[1]
            with mock.patch.object(slopstream_dns.socket, "has_dualstack_ipv6", return_value=False):
                with self.assertRaises(OSError):
                    slopstream_dns.DNSService(port=port)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
                udp.bind(("127.0.0.1", port))

    def test_shutdown_closes_idle_tcp_clients(self):
        service = slopstream_dns.DNSService(port=0)
        service.start()
        with socket.create_connection(("127.0.0.1", service.port), timeout=5) as tcp:
            service.shutdown()
            self.assertEqual(tcp.recv(1), b"")
        self.assertFalse(service._thread.is_alive())


if __name__ == "__main__":
    unittest.main()
