"""Probe semantics with injected network responses, never real websites."""

import datetime as dt
import ssl
import unittest

from domain_manager import netpolicy, probes


class FakePolicy:
    def __init__(self, responses):
        self.responses, self.calls = iter(responses), []

    def request(self, method, host, port, tls, path, deadline):
        self.calls.append((host, port, tls, path))
        return next(self.responses)


class ProbeTests(unittest.TestCase):
    def test_https_relative_and_network_path_redirects_are_resolved(self):
        p = FakePolicy([(302, {"location": ["/dir/start"]}, b""),
                        (302, {"location": ["next"]}, b""),
                        (302, {"location": ["//other.example.com/end"]}, b""),
                        (200, {}, b"")])
        self.assertEqual(probes.run("https", "example.com", p), ("ok", "ok", {"status": 200, "redirects": 3}))
        self.assertEqual(p.calls[-2][-1], "/dir/next")
        self.assertEqual(p.calls[-1], ("other.example.com", 443, True, "/end"))

    def test_invalid_location_and_downgrade_are_not_followed(self):
        for location, expected in [("http://example.com/", "insecure_redirect"),
                                   ("https://example.com:bad/", "bad_response"),
                                   ("https://name:secret@example.com/", "bad_response"),
                                   ("https://[", "bad_response"), ("", "bad_response")]:
            p = FakePolicy([(301, {"location": [location]}, b"")])
            self.assertEqual(probes.run("https", "example.com", p)[1], expected)
            self.assertEqual(len(p.calls), 1)

    def test_https_requires_a_good_final_status_and_bounded_hops(self):
        self.assertEqual(probes.run("https", "example.com", FakePolicy([(500, {}, b"")]))[0:2],
                         ("fail", "http_status"))
        p = FakePolicy([(302, {"location": ["/"]}, b"")] * 7)
        self.assertEqual(probes.run("https", "example.com", p)[1], "too_many_redirects")
        self.assertEqual(len(p.calls), 6)

    def test_every_redirect_hop_uses_network_policy_again(self):
        class Guarded(FakePolicy):
            def request(self, method, host, port, tls, path, deadline):
                if host == "private.example.com":
                    raise netpolicy.NetFailure("fail", "non_public_address")
                return super().request(method, host, port, tls, path, deadline)
        p = Guarded([(302, {"location": ["https://private.example.com/"]}, b"")])
        self.assertEqual(probes.run("https", "example.com", p)[1], "non_public_address")

    def test_http_checks_redirect_to_same_https_hostname(self):
        for location, outcome in [("https://example.com/", "ok"), ("https://other.example.com/", "fail"),
                                  ("http://example.com/", "fail")]:
            self.assertEqual(probes.run("http", "example.com", FakePolicy([(301, {"location": [location]}, b"")]))[0], outcome)

    def test_tls_expiry_warn_and_fail_thresholds(self):
        now = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
        for days, expected in [(30, ("ok", False)), (10, ("ok", True)), (2, ("fail", True))]:
            class Socket:
                closed = False
                def getpeercert(self):
                    return {"notAfter": (now + dt.timedelta(days=days)).strftime("%b %d %H:%M:%S %Y GMT")}
                def close(self):
                    self.closed = True
            sock = Socket()
            class Policy:
                def connect(self, *args):
                    return sock
            result = probes.check_tls("example.com", Policy(), netpolicy.Deadline(1), now)
            self.assertEqual((result[0], result[2]["warning"]), expected)
            self.assertTrue(sock.closed)

    def test_unimplemented_checks_never_report_success(self):
        for check in ["mail_dns", "registration"]:
            self.assertEqual(probes.run(check, "example.com", None), ("unsupported", "not_implemented", {}))
