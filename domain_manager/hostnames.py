"""Monitored hostnames: normalization and P1 syntactic policy.

The public-target network policy (no private, loopback, link-local or
metadata addresses; DNS-rebinding re-checks) belongs to the worker phase and
is not implemented here (docs/architecture.md, Security model).
"""

import ipaddress
import re

LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
RESERVED_EXACT = {"localhost"}
RESERVED_SUFFIXES = ("localhost", "local", "internal", "invalid", "test", "onion", "home.arpa")


def normalize(value):
    """(hostname, None) or (None, reason). Lowercase, IDNA ASCII, no trailing dot."""
    if not isinstance(value, str):
        return None, "must be text"
    name = value.strip()
    if not name or len(name) > 300 or any(c.isspace() for c in name):
        return None, "must be a host name such as example.com"
    if name.endswith("."):
        name = name[:-1]
    try:
        ipaddress.ip_address(name.strip("[]"))
        return None, "IP addresses are not monitored hosts; use a host name"
    except ValueError:
        pass
    try:
        name = name.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None, "is not a valid internationalized host name"
    if len(name) > 253:
        return None, "is longer than 253 characters"
    labels = name.split(".")
    if len(labels) < 2:
        return None, "must have at least two labels, such as example.com"
    if any(not LABEL_RE.fullmatch(label) for label in labels):
        return None, "labels must be 1-63 letters, digits or hyphens, not starting or ending with a hyphen"
    if labels[-1].isdigit():
        return None, "the last label cannot be all digits"
    if name in RESERVED_EXACT or any(name == s or name.endswith("." + s) for s in RESERVED_SUFFIXES):
        return None, "is a reserved or local-only name"
    return name, None


def origin_host(address, port):
    """The canonical origin and Host header value for a bootstrap address."""
    ip = ipaddress.ip_address(address)
    host = f"[{ip.compressed}]" if ip.version == 6 else ip.compressed
    netloc = host if port == 443 else f"{host}:{port}"
    return f"https://{netloc}", netloc
