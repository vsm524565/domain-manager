"""No external connections: SSRF, framing and total-budget regressions."""

import unittest
import socket
import ssl
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

from domain_manager import netpolicy


class BytesSocket:
    def __init__(self, data, chunk=4096):
        self.data, self.chunk, self.closed = data, chunk, False
        self.timeouts, self.sent = [], []

    def settimeout(self, timeout):
        self.timeouts.append(timeout)

    def recv(self, size):
        n = min(size, self.chunk, len(self.data))
        answer, self.data = self.data[:n], self.data[n:]
        return answer

    def sendall(self, data):
        self.sent.append(data)

    def close(self):
        self.closed = True


class NetworkPolicyTests(unittest.TestCase):
    def parse(self, data, cap=65536, chunk=13):
        return netpolicy.read_response(BytesSocket(data, chunk), netpolicy.Deadline(10), cap)

    def test_special_networks_and_embedded_private_addresses_are_refused(self):
        blocked = ["0.0.0.0", "10.0.0.1", "127.0.0.1", "169.254.169.254", "100.64.0.1",
                   "172.16.1.1", "192.168.1.1", "192.0.2.1", "198.18.0.1", "224.0.0.1", "255.255.255.255",
                   "::", "::1", "fe80::1", "fec0::1", "fc00::1", "ff02::1", "2001:db8::1",
                   "::ffff:127.0.0.1", "64:ff9b::a9fe:a9fe", "64:ff9b:1::808:808", "2002:7f00:1::1"]
        for address in blocked:
            with self.subTest(address=address):
                self.assertFalse(netpolicy.is_public(address))
        for address in ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"]:
            self.assertTrue(netpolicy.is_public(address), address)

    def test_mixed_dns_answer_never_connects(self):
        class Resolver:
            def resolve(self, host, deadline):
                return ["8.8.8.8", "127.0.0.1"]
        calls = []
        policy = netpolicy.Policy(Resolver(), lambda *args: calls.append(args))
        with self.assertRaises(netpolicy.NetFailure) as error:
            policy.connect("example.com", 443, True, netpolicy.Deadline(1))
        self.assertEqual(error.exception.code, "non_public_address")
        self.assertEqual(calls, [])

    def test_connector_receives_pinned_ip_not_hostname(self):
        class Resolver:
            def resolve(self, host, deadline):
                return ["8.8.8.8"]
        calls, sock = [], BytesSocket(b"")
        def connect(*args):
            calls.append(args)
            return sock
        self.assertIs(netpolicy.Policy(Resolver(), connect).connect("example.com", 80, False,
                                                                 netpolicy.Deadline(1)), sock)
        self.assertEqual(calls[0][:2], ("8.8.8.8", 80))

    def test_address_family_fallback_is_not_hidden_behind_two_ipv4_addresses(self):
        class Resolver:
            def resolve(self, host, deadline):
                return ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"]
        calls, sock = [], BytesSocket(b"")
        def connector(address, port, timeout):
            calls.append(address)
            if ":" not in address:
                raise OSError("unreachable")
            return sock
        self.assertIs(netpolicy.Policy(Resolver(), connector).connect("example.com", 80, False,
                                                                     netpolicy.Deadline(1)), sock)
        self.assertEqual(calls, ["8.8.8.8", "2606:4700:4700::1111"])

    def test_plain_interim_and_chunked_responses(self):
        wire = (b"HTTP/1.1 103 Early Hints\r\nLink: ignored\r\n\r\n"
                b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                b"4\r\ntrue\r\n0\r\nX-Trace: ignored\r\n\r\n")
        self.assertEqual(self.parse(wire)[::2], (200, b"true"))
        self.assertEqual(self.parse(b"HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\n{}")[-1], b"{}")

    def test_invalid_status_and_ambiguous_framing_are_controlled_failures(self):
        wires = [b"HTTP/1.1 \xb2\xb2\xb2 Bad\r\n\r\n", b"HTTP/1.1 999 Bad\r\n\r\n",
                 b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\n{}",
                 b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nTransfer-Encoding: chunked\r\n\r\n{}",
                 b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\n{}",
                 b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nz\r\n"]
        for wire in wires:
            with self.subTest(wire=wire[:30]):
                with self.assertRaises(netpolicy.NetFailure) as error:
                    self.parse(wire)
                self.assertEqual(error.exception.code, "bad_response")

    def test_header_and_body_caps_are_enforced(self):
        with self.assertRaises(netpolicy.NetFailure) as error:
            self.parse(b"HTTP/1.1 200 OK\r\nX: " + b"a" * 70000 + b"\r\n\r\n")
        self.assertEqual(error.exception.code, "headers_too_large")
        for wire in [b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\nabc",
                     b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n0\r\n\r\n",
                     b"HTTP/1.1 200 OK\r\n\r\nabc"]:
            with self.assertRaises(netpolicy.NetFailure) as error:
                self.parse(wire, cap=2)
            self.assertEqual(error.exception.code, "body_too_large")

    def test_slow_drip_uses_one_absolute_deadline(self):
        clock = [0.0]
        class Slow(BytesSocket):
            def recv(self, size):
                clock[0] += 0.4
                return super().recv(size)
        sock = Slow(b"HTTP/1.1 200 OK\r\n\r\n", 1)
        with self.assertRaises(netpolicy.NetFailure) as error:
            netpolicy.read_response(sock, netpolicy.Deadline(1, lambda: clock[0]), 2)
        self.assertEqual(error.exception.code, "timeout")
        self.assertLess(clock[0], 2)


@unittest.skipUnless(shutil.which("openssl"), "openssl command not installed")
class PinnedTlsTests(unittest.TestCase):
    def test_real_tls_uses_original_hostname_and_rejects_wrong_certificate_name(self):
        tmp = tempfile.TemporaryDirectory(prefix="dm-probe-tls-")
        self.addCleanup(tmp.cleanup)
        cert, key = Path(tmp.name) / "cert.pem", Path(tmp.name) / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                        "-nodes", "-days", "1", "-subj", "/CN=example.com", "-addext",
                        "subjectAltName=DNS:example.com", "-keyout", str(key), "-out", str(cert)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_context.load_cert_chain(cert, key)
        names = []
        server_context.set_servername_callback(lambda sock, name, context: names.append(name))
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(2)
        listener.settimeout(3)
        self.addCleanup(listener.close)
        port = listener.getsockname()[1]
        def target():
            for _ in range(2):
                try:
                    raw, _ = listener.accept()
                    with raw:
                        try:
                            with server_context.wrap_socket(raw, server_side=True):
                                pass
                        except ssl.SSLError:
                            pass
                except OSError:
                    break
        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        calls = []
        class Resolver:
            def resolve(self, host, deadline):
                return ["8.8.8.8"]
        def connector(address, remote_port, timeout):
            calls.append((address, remote_port))
            return socket.create_connection(("127.0.0.1", port), timeout=timeout)
        policy = netpolicy.Policy(Resolver(), connector, ssl.create_default_context(cafile=cert))
        try:
            with policy.connect("example.com", 443, True, netpolicy.Deadline(3)) as connected:
                self.assertIn("notAfter", connected.getpeercert())
            with self.assertRaises(netpolicy.NetFailure) as error:
                policy.connect("wrong.example.com", 443, True, netpolicy.Deadline(3))
            self.assertEqual(error.exception.code, "tls_invalid")
        finally:
            listener.close()
            thread.join(4)
        self.assertFalse(thread.is_alive())
        self.assertEqual(names, ["example.com", "wrong.example.com"])
        self.assertEqual(calls, [("8.8.8.8", 443), ("8.8.8.8", 443)])
