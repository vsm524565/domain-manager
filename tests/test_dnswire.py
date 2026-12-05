"""DNS packet validation and timeout behavior without a resolver network."""

import ipaddress
import struct
import socket
import unittest
from unittest import mock

from domain_manager import dnswire, netpolicy
from tests.test_netpolicy import BytesSocket


def answer(packet, ip=None, flags=0x8180, qid=None):
    original_id = struct.unpack("!H", packet[:2])[0]
    header = struct.pack("!HHHHHH", original_id if qid is None else qid, flags, 1, int(ip is not None), 0, 0)
    data = header + packet[12:]
    if ip is not None:
        address = ipaddress.ip_address(ip)
        kind = dnswire.TYPE_A if address.version == 4 else dnswire.TYPE_AAAA
        data += b"\xc0\x0c" + struct.pack("!HHIH", kind, 1, 30, len(address.packed)) + address.packed
    return data


class DnsTests(unittest.TestCase):
    def test_lost_udp_query_is_retried_with_new_id_and_bounded_timeout(self):
        calls = []
        def udp(server, packet, timeout):
            calls.append((server, struct.unpack('!H', packet[:2])[0], timeout))
            if len(calls) == 1:
                raise socket.timeout()
            return answer(packet, "8.8.8.8")
        with mock.patch.object(dnswire, "_query_udp", side_effect=udp), \
                mock.patch.object(dnswire.secrets, "randbits", side_effect=[11, 12]):
            found = dnswire.SystemResolver(["127.0.0.53"]).lookup("example.com", 1, netpolicy.Deadline(20))
        self.assertEqual(found, ["8.8.8.8"])
        self.assertEqual([c[1] for c in calls], [11, 12])
        self.assertTrue(all(c[0] == "127.0.0.53" and c[2] <= 5 for c in calls))

    def test_timeout_retry_never_resets_the_original_deadline(self):
        clock = [0.0]
        def udp(server, packet, timeout):
            clock[0] += timeout
            raise socket.timeout()
        with mock.patch.object(dnswire, "_query_udp", side_effect=udp) as query:
            with self.assertRaises(netpolicy.NetFailure) as error:
                dnswire.SystemResolver(["127.0.0.53", "127.0.0.54"]).lookup("example.com", 1,
                    netpolicy.Deadline(6, lambda: clock[0]))
        self.assertEqual(error.exception.code, "timeout")
        self.assertEqual(query.call_count, 2)
        self.assertEqual(clock[0], 6)

    def test_nxdomain_and_malformed_answers_are_not_timeout_retried(self):
        for flags in [0x8183, 0x8980]:
            def udp(server, packet, timeout):
                return answer(packet, flags=flags)
            with mock.patch.object(dnswire, "_query_udp", side_effect=udp) as query:
                with self.assertRaises(dnswire.DnsError):
                    dnswire.SystemResolver(["127.0.0.53"]).lookup("example.com", 1, netpolicy.Deadline(15))
            self.assertEqual(query.call_count, 1)

    def test_compressed_matching_response_and_question_validation(self):
        packet = dnswire.build_query("example.com", dnswire.TYPE_A, 123)
        raw = answer(packet, "8.8.8.8")
        self.assertEqual(dnswire.parse_response(raw, "example.com", dnswire.TYPE_A, 123), (["8.8.8.8"], False))
        for name, kind, qid in [("other.com", 1, 123), ("example.com", 28, 123), ("example.com", 1, 124)]:
            with self.assertRaises(dnswire.DnsError):
                dnswire.parse_response(raw, name, kind, qid)

    def test_nxdomain_invalid_opcode_and_compression_loop_fail_closed(self):
        packet = dnswire.build_query("example.com", 1, 123)
        with self.assertRaises(dnswire.DnsError) as error:
            dnswire.parse_response(answer(packet, flags=0x8183), "example.com", 1, 123)
        self.assertEqual(error.exception.code, "nxdomain")
        with self.assertRaises(dnswire.DnsError):
            dnswire.parse_response(answer(packet, flags=0x8980), "example.com", 1, 123)
        for malformed in [b"\xc0\x00", b"\x40bad", b"\x04ab", b"\x01\xff\x00"]:
            with self.assertRaises(dnswire.DnsError):
                dnswire._read_name(malformed, 0)

    def test_truncated_udp_response_uses_tcp_even_if_record_is_incomplete(self):
        def udp(server, packet, timeout):
            return answer(packet, "8.8.8.8", flags=0x8380)[:-2]
        def tcp(server, packet, timeout, deadline):
            return answer(packet, "8.8.8.8")
        with mock.patch.object(dnswire, "_query_udp", side_effect=udp), \
                mock.patch.object(dnswire, "_query_tcp", side_effect=tcp) as fallback:
            found = dnswire.SystemResolver(["127.0.0.53"]).lookup("example.com", 1, netpolicy.Deadline(5))
        self.assertEqual(found, ["8.8.8.8"])
        self.assertEqual(fallback.call_count, 1)

    def test_both_address_families_must_be_validated(self):
        def udp(server, packet, timeout):
            kind = struct.unpack("!H", packet[-4:-2])[0]
            return answer(packet, "8.8.8.8" if kind == 1 else "::1")
        with mock.patch.object(dnswire, "_query_udp", side_effect=udp):
            policy = netpolicy.Policy(dnswire.SystemResolver(["127.0.0.53"]))
            with self.assertRaises(netpolicy.NetFailure) as error:
                policy.addresses("example.com", netpolicy.Deadline(5))
        self.assertEqual(error.exception.code, "non_public_address")

    def test_tcp_reads_keep_the_original_deadline(self):
        clock = [0.0]
        class Slow(BytesSocket):
            def recv(self, size):
                clock[0] += 0.3
                return super().recv(size)
        sock = Slow(b"abcdef", chunk=1)
        with self.assertRaises(netpolicy.NetFailure) as error:
            dnswire._recv_exact(sock, 6, netpolicy.Deadline(0.5, lambda: clock[0]))
        self.assertEqual(error.exception.code, "timeout")
        self.assertLess(clock[0], 1)
