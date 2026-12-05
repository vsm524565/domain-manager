"""Shared test fixtures: temporary instances, in-process API requests."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from domain_manager import api, auth, config, store

ORIGIN = "https://127.0.0.1:9443"
PASSWORD = "correct horse battery staple"
HAS_OPENSSL = shutil.which("openssl") is not None


class Instance:
    """A temporary state directory with a database, a user and (if openssl
    exists) a real self-signed certificate."""

    def __init__(self, with_tls=False, port=9443):
        self.dir = Path(tempfile.mkdtemp(prefix="dm-test-"))
        self.db = store.create(self.dir / store.DB_NAME)
        auth.set_password(self.db, "admin", PASSWORD, create=True)
        self.config = {"origin": f"https://127.0.0.1:{port}", "host": f"127.0.0.1:{port}",
                       "address": "127.0.0.1", "port": port}
        if with_tls:
            tls = self.dir / "tls"
            tls.mkdir(mode=0o700)
            config.generate_self_signed("127.0.0.1", tls / "cert.pem", tls / "key.pem")
            self.config = config.build(self.dir, "127.0.0.1", port, "self_signed",
                                       tls / "cert.pem", tls / "key.pem")
        self.app = api.App(self.db, self.config)

    def close(self):
        self.db.close()
        shutil.rmtree(self.dir, ignore_errors=True)


def request(app, method, path, body=None, cookie=None, csrf=None, origin=ORIGIN, headers=None,
            raw=None, content_type="application/json"):
    """(status, decoded JSON or None, headers list) through App.handle."""
    grouped = {}
    if cookie:
        grouped["cookie"] = [f"{api.COOKIE}={cookie}"]
    if csrf:
        grouped["x-csrf-token"] = [csrf]
    if origin and method in ("POST", "PUT"):
        grouped["origin"] = [origin]
    if (body is not None or raw is not None) and content_type:
        grouped["content-type"] = [content_type]
    for name, value in (headers or {}).items():
        grouped[name.lower()] = value if isinstance(value, list) else [value]
    path, _, query = path.partition("?")
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else b"")
    status, payload, out = app.handle(api.Request(method, path, query, grouped, "192.0.2.7", data))
    return status, (json.loads(payload) if payload else None), out, payload


def login(app):
    status, body, headers, _ = request(app, "POST", "/api/v1/auth/login",
                                       {"username": "admin", "password": PASSWORD})
    assert status == 200, body
    cookie = dict(headers)["Set-Cookie"].split(";", 1)[0].split("=", 1)[1]
    return cookie, body["csrf_token"]


class InstanceCase(unittest.TestCase):
    with_tls = False

    def setUp(self):
        if self.with_tls and not HAS_OPENSSL:
            self.skipTest("openssl command not installed")
        self.inst = Instance(with_tls=self.with_tls)
        self.app = self.inst.app

    def tearDown(self):
        self.inst.close()

    def signed_in(self):
        self.cookie, self.csrf = login(self.app)

    def call(self, method, path, body=None, **kwargs):
        kwargs.setdefault("cookie", getattr(self, "cookie", None))
        kwargs.setdefault("csrf", getattr(self, "csrf", None))
        return request(self.app, method, path, body, **kwargs)

    def create(self, hostname="example.com", request_id="create-request-0001", **extra):
        status, body, _, _ = self.call("POST", "/api/v1/sites",
                                       {"request_id": request_id, "hostname": hostname, **extra})
        self.assertEqual(status, 201, body)
        return body["site"]
