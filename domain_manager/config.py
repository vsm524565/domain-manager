"""Instance configuration (config.json) and bootstrap TLS.

The bootstrap certificate is created with the installed `openssl` command
(the Python standard library cannot issue certificates); its subject
alternative name is the bootstrap IP address. An existing pair can be
imported instead. The runtime reads certificate details recorded here and
needs no openssl.
"""

import hashlib
import ipaddress
import json
import os
import shutil
import ssl
import subprocess
from pathlib import Path

from . import hostnames

CONFIG_NAME = "config.json"
DEFAULT_PORT = 9443
CERT_DAYS = 397


class ConfigError(Exception):
    pass


def _write_private(path, data):
    path = Path(path)
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def check_address(address):
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        raise ConfigError(f"--address must be an IP address, not {address!r}") from None
    if ip.is_unspecified or ip.is_multicast:
        raise ConfigError("--address must be the specific address browsers use, not 0.0.0.0, :: or multicast")
    return ip.compressed


def check_port(port):
    if type(port) is not int or not 1 <= port <= 65535:
        raise ConfigError("--port must be 1-65535")
    return port


def _openssl():
    tool = shutil.which("openssl")
    if tool is None:
        raise ConfigError("the openssl command is required to create the bootstrap certificate "
                          "(or import a pair with --tls-cert/--tls-key)")
    return tool


def generate_self_signed(address, cert_path, key_path):
    """EC P-256 self-signed certificate with SAN IP:<address>."""
    tool = _openssl()
    old = os.umask(0o077)
    try:
        run = subprocess.run(
            [tool, "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
             "-days", str(CERT_DAYS), "-subj", f"/CN={address}",
             "-addext", f"subjectAltName=IP:{address}", "-addext", "basicConstraints=critical,CA:FALSE",
             "-addext", "extendedKeyUsage=serverAuth",
             "-keyout", str(key_path), "-out", str(cert_path)],
            capture_output=True, text=True, timeout=60)
    finally:
        os.umask(old)
    if run.returncode != 0:
        raise ConfigError(f"openssl could not create the certificate: {run.stderr.strip()[:300]}")
    os.chmod(key_path, 0o600)
    os.chmod(cert_path, 0o644)


def describe_certificate(cert_path):
    """{"subject_alt_names": [...], "not_after": str} via openssl (init time only)."""
    tool = _openssl()
    run = subprocess.run([tool, "x509", "-noout", "-enddate", "-ext", "subjectAltName", "-in", str(cert_path)],
                         capture_output=True, text=True, timeout=30)
    if run.returncode != 0:
        raise ConfigError("the certificate cannot be read by openssl")
    not_after, sans = "", []
    for line in run.stdout.splitlines():
        line = line.strip()
        if line.startswith("notAfter="):
            not_after = line.split("=", 1)[1]
        elif line.startswith(("IP Address:", "DNS:")):
            for item in line.split(","):
                kind, _, value = item.strip().partition(":")
                sans.append(f"{'IP' if kind.startswith('IP') else 'DNS'}:{value.strip()}")
    return {"subject_alt_names": sans, "not_after": not_after}


def fingerprint(cert_path):
    pem = Path(cert_path).read_text(encoding="ascii")
    der = ssl.PEM_cert_to_DER_cert(pem)
    digest = hashlib.sha256(der).hexdigest().upper()
    return ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))


def check_pair(cert_path, key_path):
    """The key belongs to the certificate (ssl refuses a mismatch)."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        context.load_cert_chain(str(cert_path), str(key_path))
    except (ssl.SSLError, OSError) as error:
        raise ConfigError(f"TLS pair not usable: {error}") from None


def build(state_dir, address, port, tls_mode, cert_path, key_path):
    origin, host = hostnames.origin_host(address, port)
    cert = {"mode": tls_mode, "cert": str(cert_path), "key": str(key_path),
            **describe_certificate(cert_path)}
    if f"IP:{address}" not in cert["subject_alt_names"]:
        raise ConfigError(f"the certificate has no subject alternative name IP:{address}")
    return {"version": 1, "state_dir": str(state_dir), "address": address, "port": port,
            "origin": origin, "host": host, "tls": cert, "trusted_proxies": []}


def save(state_dir, config):
    _write_private(Path(state_dir) / CONFIG_NAME, json.dumps(config, indent=2, sort_keys=True) + "\n")


def load(state_dir):
    path = Path(state_dir) / CONFIG_NAME
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"{path} not found (run: domain-manager init)") from None
    except ValueError:
        raise ConfigError(f"{path} is not valid JSON") from None
    return validate(config)


def validate(config):
    if not isinstance(config, dict) or type(config.get("version")) is not int:
        raise ConfigError("config: unsupported version")
    if config["version"] == 2:
        from . import proxy_access
        return proxy_access.validate(config)
    if config["version"] != 1:
        raise ConfigError("config: unsupported version")
    check_address(config.get("address", ""))
    check_port(config.get("port"))
    origin, host = hostnames.origin_host(config["address"], config["port"])
    if (config.get("origin"), config.get("host")) != (origin, host):
        raise ConfigError("config: origin/host do not match address and port")
    check_pair(config["tls"]["cert"], config["tls"]["key"])
    return config
