"""The checks (docs/api-contract.md §6.1). P2a implements dns, https, tls and
http; mail_dns and registration answer 'unsupported/not_implemented'.

run(check, hostname, policy, clock) -> (outcome, code, detail). Every check
runs inside one absolute Deadline and uses only netpolicy for the network.
"""

import datetime as dt
import ssl
import time
from urllib.parse import urljoin, urlsplit

from . import hostnames, netpolicy

CHECK_BUDGET = 30.0
MAX_REDIRECTS = 5
TLS_WARN_DAYS, TLS_FAIL_DAYS = 14, 3
SUPPORT = {"dns": "implemented", "https": "implemented", "tls": "implemented", "http": "implemented",
           "mail_dns": "unsupported", "registration": "unsupported"}
REDIRECTS = (301, 302, 303, 307, 308)


def _location(headers):
    values = headers.get("location", [])
    return values[0] if len(values) == 1 else None


def check_dns(host, policy, deadline):
    found = policy.addresses(host, deadline)
    return "ok", "ok", {"a": sum(":" not in a for a in found), "aaaa": sum(":" in a for a in found)}


def check_https(host, policy, deadline):
    current, path, hops = host, "/", 0
    while True:
        status, headers, _ = policy.request("GET", current, 443, True, path, deadline)
        if status not in REDIRECTS:
            if status >= 400:
                return "fail", "http_status", {"status": status, "redirects": hops}
            return "ok", "ok", {"status": status, "redirects": hops}
        hops += 1
        if hops > MAX_REDIRECTS:
            return "fail", "too_many_redirects", {"status": status, "redirects": hops - 1}
        location = _location(headers)
        if not location:
            return "fail", "bad_response", {"status": status, "redirects": hops}
        try:
            target = urlsplit(urljoin(f"https://{current}{path}", location))
            target_port = target.port
        except ValueError:
            return "fail", "bad_response", {"status": status, "redirects": hops}
        if target.scheme == "http":
            return "fail", "insecure_redirect", {"status": status, "redirects": hops}
        if target.scheme != "https" or not target.hostname or target.username or target.password:
            return "fail", "bad_response", {"status": status, "redirects": hops}
        if target.scheme == "https":
            name, problem = hostnames.normalize(target.hostname)
            if problem or (target_port not in (None, 443)):
                return "fail", "bad_response", {"status": status, "redirects": hops}
            current = name
        path = (target.path or "/") + (f"?{target.query}" if target.query else "")
        if not path.startswith("/"):
            return "fail", "bad_response", {"status": status, "redirects": hops}


def check_http(host, policy, deadline):
    status, headers, _ = policy.request("GET", host, 80, False, "/", deadline)
    try:
        target = urlsplit(_location(headers) or "") if status in REDIRECTS else None
        target_port = target.port if target else None
    except ValueError:
        return "fail", "bad_response", {"status": status}
    if target is not None and target.scheme == "https" and target.hostname \
            and not target.username and not target.password \
            and hostnames.normalize(target.hostname)[0] == host and target_port in (None, 443):
        return "ok", "ok", {"status": status}
    return "fail", "no_https_redirect", {"status": status}


def check_tls(host, policy, deadline, now=None):
    sock = policy.connect(host, 443, True, deadline)
    try:
        cert = sock.getpeercert()
    finally:
        sock.close()
    if not cert or "notAfter" not in cert:
        return "fail", "tls_invalid", {}
    try:
        expires = dt.datetime.fromtimestamp(ssl.cert_time_to_seconds(cert["notAfter"]), dt.timezone.utc)
    except (ValueError, TypeError, OverflowError, OSError):
        return "fail", "tls_invalid", {}
    now = now or dt.datetime.now(dt.timezone.utc)
    days = int((expires - now).total_seconds() // 86400)
    if days < TLS_FAIL_DAYS:
        return "fail", "expires_soon", {"days_left": days, "warning": True}
    return "ok", "ok", {"days_left": days, "warning": days < TLS_WARN_DAYS}


CHECKS = {"dns": check_dns, "https": check_https, "http": check_http, "tls": check_tls}


def run(check, hostname, policy, clock=time.monotonic, budget=CHECK_BUDGET):
    if SUPPORT.get(check) != "implemented":
        return "unsupported", "not_implemented", {}
    deadline = netpolicy.Deadline(budget, clock)
    try:
        return CHECKS[check](hostname, policy, deadline)
    except netpolicy.NetFailure as failure:
        return failure.outcome, failure.code, {}
