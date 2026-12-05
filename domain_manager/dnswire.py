"""Minimal DNS client (stdlib): A and AAAA queries to the system resolver.

Used instead of getaddrinfo so that every lookup obeys the caller's absolute
deadline (no background resolver threads). UDP first, TCP when the answer is
truncated. Responses must match the query ID, flags and question exactly.
"""

import ipaddress
import secrets
import socket
import struct

TYPE_A, TYPE_AAAA, TYPE_CNAME, CLASS_IN = 1, 28, 5, 1
PER_QUERY = 5.0
MAX_UDP = 4096


class DnsError(Exception):
    """code: nxdomain, dns_error or timeout."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def nameservers(path="/etc/resolv.conf"):
    found = []
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                parts = line.split()
                if len(parts) >= 2 and parts[0] == "nameserver":
                    try:
                        found.append(str(ipaddress.ip_address(parts[1].split("%")[0])))
                    except ValueError:
                        continue
    except OSError:
        pass
    return found[:3] or ["127.0.0.1"]


def encode_name(name):
    out = b""
    for label in name.rstrip(".").split("."):
        raw = label.encode("ascii")
        if not 1 <= len(raw) <= 63:
            raise DnsError("dns_error")
        out += bytes([len(raw)]) + raw
    return out + b"\x00"


def build_query(name, qtype, query_id):
    header = struct.pack("!HHHHHH", query_id, 0x0100, 1, 0, 0, 0)   # RD
    return header + encode_name(name) + struct.pack("!HH", qtype, CLASS_IN)


def _read_name(data, offset, depth=0):
    labels, jumped, end = [], False, offset
    for _ in range(128):
        if offset >= len(data):
            raise DnsError("dns_error")
        length = data[offset]
        if length & 0xC0 == 0xC0:
            if offset + 1 >= len(data) or depth > 10:
                raise DnsError("dns_error")
            pointer = ((length & 0x3F) << 8) | data[offset + 1]
            if not jumped:
                end = offset + 2
            labels_tail, _ = _read_name(data, pointer, depth + 1)
            return ".".join(labels + ([labels_tail] if labels_tail else [])), end
        if length == 0:
            return ".".join(labels), (offset + 1 if not jumped else end)
        if length > 63 or offset + 1 + length > len(data):
            raise DnsError("dns_error")
        offset += 1
        try:
            labels.append(data[offset:offset + length].decode("ascii").lower())
        except UnicodeDecodeError:
            raise DnsError("dns_error") from None
        offset += length
    raise DnsError("dns_error")


def parse_response(data, name, qtype, query_id):
    """List of address strings for qtype; DnsError on mismatch or failure."""
    if len(data) < 12:
        raise DnsError("dns_error")
    rid, flags, qd, an, _ns, _ar = struct.unpack("!HHHHHH", data[:12])
    if rid != query_id or not flags & 0x8000 or (flags >> 11) & 0xF or qd != 1:
        raise DnsError("dns_error")
    rcode = flags & 0x000F
    qname, offset = _read_name(data, 12)
    if offset + 4 > len(data):
        raise DnsError("dns_error")
    rtype, rclass = struct.unpack("!HH", data[offset:offset + 4])
    if qname != name.rstrip(".").lower() or rtype != qtype or rclass != CLASS_IN:
        raise DnsError("dns_error")
    if rcode == 3:
        raise DnsError("nxdomain")
    if rcode != 0:
        raise DnsError("dns_error")
    if flags & 0x0200:
        return [], True             # the incomplete answer needs TCP, not full parsing
    offset += 4
    addresses = []
    for _ in range(an):
        _owner, offset = _read_name(data, offset)
        if offset + 10 > len(data):
            raise DnsError("dns_error")
        atype, aclass, _ttl, length = struct.unpack("!HHIH", data[offset:offset + 10])
        offset += 10
        rdata = data[offset:offset + length]
        offset += length
        if len(rdata) != length or aclass != CLASS_IN:
            raise DnsError("dns_error")
        if atype == qtype == TYPE_A and length == 4:
            addresses.append(str(ipaddress.IPv4Address(rdata)))
        elif atype == qtype == TYPE_AAAA and length == 16:
            addresses.append(str(ipaddress.IPv6Address(rdata)))
    return addresses, bool(flags & 0x0200)


def _family(server):
    return socket.AF_INET6 if ":" in server else socket.AF_INET


def _recv_exact(sock, size, deadline=None):
    data = b""
    while len(data) < size:
        if deadline is not None:
            sock.settimeout(min(PER_QUERY, deadline.remaining()))
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise DnsError("dns_error")
        data += chunk
    return data


def _query_udp(server, packet, timeout):
    with socket.socket(_family(server), socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.connect((server, 53))
        sock.send(packet)
        return sock.recv(MAX_UDP)


def _query_tcp(server, packet, timeout, deadline=None):
    with socket.create_connection((server, 53), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(struct.pack("!H", len(packet)) + packet)
        size = struct.unpack("!H", _recv_exact(sock, 2, deadline))[0]
        return _recv_exact(sock, size, deadline)


class SystemResolver:
    """resolve(name, deadline) -> list of addresses (A then AAAA)."""

    def __init__(self, servers=None):
        self.servers = servers or nameservers()

    def lookup(self, name, qtype, deadline):
        last = DnsError("dns_error")
        # One transport-timeout retry per configured resolver. Both families
        # still must complete, and every operation shares the caller deadline.
        for server in self.servers:
            for _attempt in range(2):
                query_id = secrets.randbits(16)
                packet = build_query(name, qtype, query_id)
                try:
                    timeout = min(PER_QUERY, deadline.remaining())
                    answers, truncated = parse_response(_query_udp(server, packet, timeout), name, qtype, query_id)
                    if truncated:
                        timeout = min(PER_QUERY, deadline.remaining())
                        answers, _ = parse_response(_query_tcp(server, packet, timeout, deadline), name, qtype, query_id)
                    return answers
                except DnsError as error:
                    if error.code == "nxdomain":
                        raise
                    last = error
                    break               # malformed/refused responses are not timeout retries
                except (socket.timeout, TimeoutError):
                    last = DnsError("timeout")
                except OSError:
                    last = DnsError("dns_error")
                    break
        raise last

    def resolve(self, name, deadline):
        """Both families must answer (possibly empty); any failure of either
        fails the whole resolution: an answer that could not be seen cannot
        be validated (fail closed)."""
        addresses = []
        for qtype in (TYPE_A, TYPE_AAAA):
            addresses += self.lookup(name, qtype, deadline)
        return addresses
