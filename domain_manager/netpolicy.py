"""Public-network policy: the only path for outbound connections.

Every hostname is resolved by the application's own resolver; every answer
must be a public address or the operation fails closed. Connections go to a
validated address with the hostname as SNI and Host. One Deadline bounds the
whole operation. Responses are read with header/body caps enforced while
reading. Proxy environment variables are never consulted. There is no switch
to allow internal targets; tests inject a fake resolver/connector instead.
"""

import ipaddress
import re
import socket
import ssl
import time

from . import __version__, dnswire

HEADER_LIMIT = 64 * 1024
BODY_LIMIT = 256 * 1024
CONNECT_TIMEOUT, READ_TIMEOUT = 5.0, 10.0

V4_REFUSED = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
    "192.0.0.0/24", "192.0.2.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24",
    "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4")]
V6_REFUSED = [ipaddress.ip_network(n) for n in (
    "::/128", "::1/128", "fc00::/7", "fec0::/10", "fe80::/10", "ff00::/8", "2001:db8::/32",
    "2001::/32", "64:ff9b:1::/48", "fd00:ec2::254/128")]
NAT64 = ipaddress.ip_network("64:ff9b::/96")
SIX_TO_FOUR = ipaddress.ip_network("2002::/16")


class NetFailure(Exception):
    """outcome ('fail' | 'error'), stable code, and whether request bytes may
    have been transmitted (delivery uses this to tell not-sent from unknown)."""

    def __init__(self, outcome, code, transmitted=False):
        super().__init__(code)
        self.outcome, self.code, self.transmitted = outcome, code, transmitted


class Deadline:
    def __init__(self, seconds, clock=time.monotonic):
        self.clock, self.end = clock, clock() + seconds

    def remaining(self):
        left = self.end - self.clock()
        if left <= 0:
            raise NetFailure("error", "timeout")
        return left

    def op(self, limit):
        return min(limit, self.remaining())


def _v4_refused(ip):
    return any(ip in net for net in V4_REFUSED) or not ip.is_global


def is_public(address):
    """True only for globally routable addresses (embedded IPv4 checked)."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip.version == 4:
        return not _v4_refused(ip)
    if ip.ipv4_mapped is not None:
        return not _v4_refused(ip.ipv4_mapped)
    if ip in NAT64:
        return not _v4_refused(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    if ip in SIX_TO_FOUR:
        return not _v4_refused(ipaddress.IPv4Address((int(ip) >> 80) & 0xFFFFFFFF))
    return not any(ip in net for net in V6_REFUSED) and ip.is_global


class Policy:
    """resolver.resolve(name, deadline) -> [address];
    connector(address, port, timeout) -> connected socket."""

    def __init__(self, resolver=None, connector=None, tls_context=None):
        self.resolver = resolver or dnswire.SystemResolver()
        self.connector = connector or (lambda address, port, timeout:
                                       socket.create_connection((address, port), timeout=timeout))
        self.tls_context = tls_context or ssl.create_default_context()

    def addresses(self, host, deadline):
        try:
            found = self.resolver.resolve(host, deadline)
        except dnswire.DnsError as error:
            raise NetFailure("error" if error.code == "timeout" else "fail",
                             {"nxdomain": "nxdomain", "timeout": "timeout"}.get(error.code, "dns_error")) from None
        if not found:
            raise NetFailure("fail", "no_address")
        if not all(is_public(a) for a in found):
            raise NetFailure("fail", "non_public_address")
        return found

    def connect(self, host, port, tls, deadline):
        """A connected (and, for tls, verified) socket to a validated address."""
        last = NetFailure("fail", "connect_failed")
        addresses = self.addresses(host, deadline)
        candidates = addresses[:2]
        if addresses:
            alternate = next((a for a in addresses if (":" in a) != (":" in addresses[0])), None)
            if alternate is not None:
                candidates = [addresses[0], alternate]
        for address in candidates:
            try:
                sock = self.connector(address, port, deadline.op(CONNECT_TIMEOUT))
            except (socket.timeout, TimeoutError):
                last = NetFailure("error", "timeout")
                continue
            except OSError:
                continue
            if not tls:
                return sock
            try:
                sock.settimeout(deadline.op(READ_TIMEOUT))
                return self.tls_context.wrap_socket(sock, server_hostname=host)
            except ssl.SSLCertVerificationError:
                sock.close()
                raise NetFailure("fail", "tls_invalid") from None
            except (socket.timeout, TimeoutError):
                sock.close()
                raise NetFailure("error", "timeout") from None
            except (ssl.SSLError, OSError):
                sock.close()
                raise NetFailure("fail", "tls_invalid") from None
        raise last

    def request(self, method, host, port, tls, path, deadline, body=b"", headers=(), max_body=0):
        """(status, headers{lower: [values]}, body). Request bytes count as
        possibly transmitted from the first send on."""
        if (method not in ("GET", "HEAD", "POST") or not path.startswith("/")
                or any(ord(c) < 33 or ord(c) > 126 for c in path)
                or any(c in host for c in "\r\n\x00") or port not in (80, 443)):
            raise NetFailure("fail", "bad_response")
        sock = self.connect(host, port, tls, deadline)
        transmitted = False
        try:
            netloc = host if port in (80, 443) else f"{host}:{port}"
            lines = [f"{method} {path} HTTP/1.1", f"Host: {netloc}", f"User-Agent: domain-manager/{__version__}",
                     "Accept: */*", "Connection: close"]
            lines += [f"{k}: {v}" for k, v in headers]
            if body:
                lines.append(f"Content-Length: {len(body)}")
            raw = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body
            sock.settimeout(deadline.op(READ_TIMEOUT))
            transmitted = True
            sock.sendall(raw)
            return read_response(sock, deadline, max_body)
        except NetFailure as failure:
            failure.transmitted = failure.transmitted or transmitted
            raise
        except (socket.timeout, TimeoutError):
            raise NetFailure("error", "timeout", transmitted) from None
        except (ssl.SSLError, OSError):
            raise NetFailure("error", "network", transmitted) from None
        finally:
            sock.close()


def _recv(sock, deadline, size=16384):
    sock.settimeout(deadline.op(READ_TIMEOUT))
    return sock.recv(size)


class _ResponseReader:
    """Small buffered reader with one aggregate header/trailer budget."""

    def __init__(self, sock, deadline):
        self.sock, self.deadline, self.buffer, self.header_bytes = sock, deadline, b"", 0

    def head(self):
        while b"\r\n\r\n" not in self.buffer:
            remaining = HEADER_LIMIT - self.header_bytes + 4 - len(self.buffer)
            if remaining <= 0:
                raise NetFailure("fail", "headers_too_large", True)
            chunk = _recv(self.sock, self.deadline, min(16384, remaining))
            if not chunk:
                raise NetFailure("fail", "bad_response", True)
            self.buffer += chunk
        head, self.buffer = self.buffer.split(b"\r\n\r\n", 1)
        self.header_bytes += len(head) + 4
        if self.header_bytes > HEADER_LIMIT:
            raise NetFailure("fail", "headers_too_large", True)
        return head

    def take(self, size):
        while len(self.buffer) < size:
            chunk = _recv(self.sock, self.deadline, min(16384, size - len(self.buffer)))
            if not chunk:
                raise NetFailure("fail", "bad_response", True)
            self.buffer += chunk
        data, self.buffer = self.buffer[:size], self.buffer[size:]
        return data

    def line(self, limit):
        while b"\r\n" not in self.buffer:
            if len(self.buffer) > limit:
                raise NetFailure("fail", "bad_response", True)
            chunk = _recv(self.sock, self.deadline, min(16384, limit + 2 - len(self.buffer)))
            if not chunk:
                raise NetFailure("fail", "bad_response", True)
            self.buffer += chunk
        line, self.buffer = self.buffer.split(b"\r\n", 1)
        if len(line) > limit:
            raise NetFailure("fail", "bad_response", True)
        return line


def _parse_head(head):
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ", 2)
    if (len(parts) < 2 or parts[0] not in ("HTTP/1.0", "HTTP/1.1")
            or not (parts[1].isascii() and parts[1].isdigit() and len(parts[1]) == 3)):
        raise NetFailure("fail", "bad_response", True)
    status, headers = int(parts[1]), {}
    if not 100 <= status <= 599:
        raise NetFailure("fail", "bad_response", True)
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if not sep or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
            raise NetFailure("fail", "bad_response", True)
        headers.setdefault(name.lower(), []).append(value.strip())
    return status, headers


def _chunked(reader, limit):
    body = bytearray()
    while True:
        line = reader.line(256).split(b";", 1)[0]
        if not re.fullmatch(rb"[0-9a-fA-F]{1,8}", line):
            raise NetFailure("fail", "bad_response", True)
        size = int(line, 16)
        if size > limit - len(body):
            raise NetFailure("fail", "body_too_large", True)
        if size == 0:
            while True:
                trailer = reader.line(min(8192, HEADER_LIMIT))
                reader.header_bytes += len(trailer) + 2
                if reader.header_bytes > HEADER_LIMIT:
                    raise NetFailure("fail", "headers_too_large", True)
                if not trailer:
                    return bytes(body)
                if b":" not in trailer:
                    raise NetFailure("fail", "bad_response", True)
        body.extend(reader.take(size))
        if reader.take(2) != b"\r\n":
            raise NetFailure("fail", "bad_response", True)


def read_response(sock, deadline, max_body):
    """Read a bounded HTTP response, including interim answers and chunked JSON.
    Ambiguous framing fails closed; no remote text enters an exception."""
    reader = _ResponseReader(sock, deadline)
    for _ in range(6):
        status, headers = _parse_head(reader.head())
        if status >= 200:
            break
        if status == 101:
            raise NetFailure("fail", "bad_response", True)
    else:
        raise NetFailure("fail", "bad_response", True)
    if max_body <= 0:
        return status, headers, b""
    limit = min(max_body, BODY_LIMIT)
    transfer, lengths = headers.get("transfer-encoding", []), headers.get("content-length", [])
    if transfer:
        if lengths or [v.lower() for v in transfer] != ["chunked"]:
            raise NetFailure("fail", "bad_response", True)
        return status, headers, _chunked(reader, limit)
    if lengths:
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit() or len(lengths[0]) > 9:
            raise NetFailure("fail", "bad_response", True)
        wanted = int(lengths[0])
        if wanted > limit:
            raise NetFailure("fail", "body_too_large", True)
        return status, headers, reader.take(wanted)
    body = reader.buffer
    while len(body) <= limit:
        chunk = _recv(sock, deadline, min(16384, limit + 1 - len(body)))
        if not chunk:
            return status, headers, body
        body += chunk
    raise NetFailure("fail", "body_too_large", True)
