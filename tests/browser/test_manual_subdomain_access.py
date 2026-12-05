"""Isolated TLS front reverse-proxy -> loopback HTTP backend UI tests.

Verifies manual reverse-proxy access mode (v2 contract) and bootstrap IP mode:
- Real ephemeral TLS front proxy on 127.0.0.1 with synthetic test hostname
  (`panel.example.test`) mapped strictly inside headless Chrome via
  `--host-resolver-rules` and a scoped SPKI pin (no /etc/hosts or DNS edits).
- Forwarding plain HTTP to a loopback backend with strict canonical Host,
  Origin, CSRF, `__Host-dm_session` Secure cookie login, and zero broad CORS.
- Truthful UI rendering in topbar, Dashboard, and Settings · Panel access:
  proxy-managed TLS reports certificate SANs/validity/fingerprint as unknown /
  not validated by Domain Manager, never claims front cert validation, and
  preserves bootstrap IP mode copy unchanged.
"""

from __future__ import annotations

import base64
import http.client
import http.server
import json
import os
import pathlib
import secrets
import shutil
import socket
import socketserver
import ssl
import subprocess
import tempfile
import threading
import unittest
import urllib.parse

from tests.browser.cdp_client import HeadlessBrowser, find_browser
from tests.browser.mock_p2_server import start_p2_mock_server

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
FRONTEND_DIR = REPO_ROOT / "frontend"
BROWSER_BIN = find_browser()
OPENSSL_BIN = shutil.which("openssl")
TEST_PROXY_HOST = "panel.example.test"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _make_ephemeral_tls_cert(tmp_dir: pathlib.Path, hostname: str) -> tuple[pathlib.Path, pathlib.Path, str]:
    cert_path = tmp_dir / "front-proxy.crt"
    key_path = tmp_dir / "front-proxy.key"
    assert OPENSSL_BIN is not None
    subprocess.run(
        [
            OPENSSL_BIN, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key_path), "-out", str(cert_path),
            "-days", "1", "-subj", f"/CN={hostname}",
            "-addext", f"subjectAltName=DNS:{hostname}",
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    pub = subprocess.run(
        [OPENSSL_BIN, "x509", "-in", str(cert_path), "-pubkey", "-noout"],
        check=True, capture_output=True,
    ).stdout
    der = subprocess.run(
        [OPENSSL_BIN, "pkey", "-pubin", "-outform", "der"],
        input=pub, check=True, capture_output=True,
    ).stdout
    digest = subprocess.run(
        [OPENSSL_BIN, "dgst", "-sha256", "-binary"],
        input=der, check=True, capture_output=True,
    ).stdout
    return cert_path, key_path, base64.b64encode(digest).decode("ascii")


class _ThreadedHttp(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _start_strict_reverse_proxy_backend(
    frontend_dir: pathlib.Path,
    canonical_origin: str,
) -> tuple[_ThreadedHttp, int]:
    """Loopback-only HTTP backend enforcing reverse_proxy v2 Host/Origin/CSRF/Secure-cookie contract."""
    parsed_origin = urllib.parse.urlparse(canonical_origin)
    expected_host = parsed_origin.netloc
    backend_port = _free_port()
    lock = threading.Lock()
    sessions: dict[str, dict[str, str]] = {}
    sites: list[dict] = []

    class BackendHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            return

        def _send(self, status: int, body: bytes, ctype: str, extra: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            if extra:
                for k, v in extra.items():
                    self.send_header(k, v)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _json(self, status: int, payload: dict, extra: dict[str, str] | None = None) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self._send(status, raw, "application/json", extra)

        def _check_host(self) -> bool:
            # Strict canonical Host only; never consult X-Forwarded-Host / X-Forwarded-Proto
            host = (self.headers.get("Host") or "").strip().lower()
            if host != expected_host.lower():
                self._json(400, {"error": {"code": "invalid_host", "message": "Host header mismatch."}})
                return False
            return True

        def _check_origin(self) -> bool:
            origin = (self.headers.get("Origin") or "").strip()
            if origin != canonical_origin:
                self._json(403, {"error": {"code": "invalid_origin", "message": "Origin header mismatch."}})
                return False
            return True

        def _session(self) -> dict[str, str] | None:
            cookie = self.headers.get("Cookie", "")
            for part in cookie.split(";"):
                k, _, v = part.strip().partition("=")
                if k == "__Host-dm_session":
                    with lock:
                        return sessions.get(v)
            return None

        def _caps(self) -> dict[str, bool]:
            return {
                "monitoring_active": False,
                "delivery": False,
                "hostname_activation": True,
                "purge": False,
            }

        def do_GET(self) -> None:
            if not self._check_host():
                return
            path = urllib.parse.urlparse(self.path).path
            if not path.startswith("/api/"):
                rel = "index.html" if path in ("/", "") else path.lstrip("/")
                full = (frontend_dir / rel).resolve()
                if not str(full).startswith(str(frontend_dir.resolve())) or not full.is_file():
                    self._send(404, b"Not found", "text/plain")
                    return
                ctype = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8"}.get(full.suffix, "application/octet-stream")
                self._send(200, full.read_bytes(), ctype)
                return

            sess = self._session()
            if not sess:
                self._json(401, {"error": {"code": "unauthenticated", "message": "Sign in required."}})
                return
            if path == "/api/v1/auth/me":
                self._json(200, {"user": {"username": sess["username"]}, "csrf_token": sess["csrf"], "capabilities": self._caps()})
                return
            if path == "/api/v1/settings/access":
                self._json(200, {
                    "origin": canonical_origin,
                    "listen": {"address": "127.0.0.1", "port": backend_port, "scheme": "http"},
                    "tls": {"mode": "proxy_managed", "subject_alt_names": [], "not_after": None, "sha256_fingerprint": None},
                    "trusted_proxies": [],
                    "hostname": {"status": "configured", "mode": "manual_reverse_proxy"},
                    "capabilities": self._caps(),
                })
                return
            if path == "/api/v1/runtime":
                self._json(200, {
                    "monitoring_enabled": False,
                    "components": {
                        "scheduler": {"state": "unavailable", "last_beat": None, "age_seconds": None},
                        "checker": {"state": "unavailable", "last_beat": None, "age_seconds": None},
                        "delivery": {"state": "unavailable", "last_beat": None, "age_seconds": None},
                    },
                    "checks": {"dns": "implemented", "https": "implemented", "tls": "implemented", "http": "implemented", "mail_dns": "unsupported", "registration": "unsupported"},
                    "channels": {"configured": 0, "enabled": 0, "needs_attention": 0},
                    "capabilities": self._caps(),
                })
                return
            if path == "/api/v1/sites":
                self._json(200, {"sites": list(sites), "next_cursor": None})
                return
            if path == "/api/v1/incidents":
                self._json(200, {"incidents": [], "next_cursor": None})
                return
            if path == "/api/v1/notifications":
                self._json(200, {"notifications": [], "next_cursor": None})
                return
            self._json(404, {"error": {"code": "not_found", "message": "Unknown endpoint."}})

        def do_POST(self) -> None:
            if not self._check_host() or not self._check_origin():
                return
            path = urllib.parse.urlparse(self.path).path
            length = int(self.headers.get("Content-Length", "0") or "0")
            data = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
            if path == "/api/v1/auth/login":
                if data.get("username") != "admin" or data.get("password") != "proxy-test-pass":
                    self._json(401, {"error": {"code": "invalid_credentials", "message": "Invalid credentials."}})
                    return
                sid = secrets.token_urlsafe(24)
                csrf = secrets.token_urlsafe(24)
                with lock:
                    sessions[sid] = {"username": "admin", "csrf": csrf}
                self._json(
                    200,
                    {"user": {"username": "admin"}, "csrf_token": csrf},
                    {"Set-Cookie": f"__Host-dm_session={sid}; Path=/; HttpOnly; Secure; SameSite=Strict"},
                )
                return
            sess = self._session()
            if not sess:
                self._json(401, {"error": {"code": "unauthenticated", "message": "Sign in required."}})
                return
            if self.headers.get("X-CSRF-Token") != sess["csrf"]:
                self._json(403, {"error": {"code": "invalid_csrf", "message": "CSRF token mismatch."}})
                return
            if path == "/api/v1/auth/logout":
                self._send(204, b"", "text/plain", {"Set-Cookie": "__Host-dm_session=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Strict"})
                return
            self._json(404, {"error": {"code": "not_found", "message": "Unknown endpoint."}})

    srv = _ThreadedHttp(("127.0.0.1", backend_port), BackendHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, backend_port


@unittest.skipUnless(BROWSER_BIN, "headless Chrome/Chromium not installed")
@unittest.skipUnless(OPENSSL_BIN, "openssl CLI not installed")
class ManualSubdomainReverseProxyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="dm-proxy-ui-"))
        self.addCleanup(shutil.rmtree, self.tmp_dir, True)

    def _set_input(self, b: HeadlessBrowser, selector: str, value: str) -> None:
        b.evaluate(
            f"""(() => {{
                const el = document.querySelector({json.dumps(selector)});
                if (!el) throw new Error('missing ' + {json.dumps(selector)});
                el.value = {json.dumps(value)};
                el.dispatchEvent(new Event('input', {{ bubbles: true }}));
            }})()"""
        )

    def _click(self, b: HeadlessBrowser, selector: str) -> None:
        b.evaluate(
            f"""(() => {{
                const el = document.querySelector({json.dumps(selector)});
                if (!el) throw new Error('missing ' + {json.dumps(selector)});
                el.click();
            }})()"""
        )

    def test_tls_front_proxy_to_loopback_http_login_truthful_access_ui_and_strict_guards(self) -> None:
        cert_path, key_path, spki_pin = _make_ephemeral_tls_cert(self.tmp_dir, TEST_PROXY_HOST)
        # Reserve front proxy port first so canonical_origin matches the actual TLS front port
        # by creating backend after choosing proxy_port via _start_tls_front_proxy wrapper.
        backend_holder: list[int] = [0]
        proxy_port = _free_port()
        canonical_origin = f"https://{TEST_PROXY_HOST}:{proxy_port}"
        backend_srv, backend_port = _start_strict_reverse_proxy_backend(FRONTEND_DIR, canonical_origin)
        backend_holder[0] = backend_port
        self.addCleanup(backend_srv.server_close)
        self.addCleanup(backend_srv.shutdown)

        # Start TLS front proxy on exact reserved proxy_port
        class BoundProxyHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                return

            def _forward(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                body = self.rfile.read(length) if length > 0 else None
                fwd = {k: v for k, v in self.headers.items() if k.lower() not in ("connection", "keep-alive", "transfer-encoding")}
                conn = http.client.HTTPConnection("127.0.0.1", backend_port, timeout=10)
                try:
                    conn.request(self.command, self.path, body=body, headers=fwd)
                    resp = conn.getresponse()
                    raw = resp.read()
                    self.send_response(resp.status, resp.reason)
                    for k, v in resp.getheaders():
                        if k.lower() not in ("connection", "transfer-encoding"):
                            self.send_header(k, v)
                    self.end_headers()
                    if raw:
                        self.wfile.write(raw)
                finally:
                    conn.close()

            do_GET = _forward
            do_POST = _forward
            do_PUT = _forward

        proxy_srv = _ThreadedHttp(("127.0.0.1", proxy_port), BoundProxyHandler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
        proxy_srv.socket = ctx.wrap_socket(proxy_srv.socket, server_side=True)
        threading.Thread(target=proxy_srv.serve_forever, daemon=True).start()
        self.addCleanup(proxy_srv.server_close)
        self.addCleanup(proxy_srv.shutdown)

        # 1. Verify strict loopback backend guards directly (Host, spoofed X-Forwarded-Host, Origin, no broad CORS)
        conn = http.client.HTTPConnection("127.0.0.1", backend_port, timeout=5)
        conn.request("GET", "/api/v1/auth/me", headers={"Host": f"127.0.0.1:{backend_port}", "X-Forwarded-Host": f"{TEST_PROXY_HOST}:{proxy_port}"})
        r_bad_host = conn.getresponse()
        r_bad_host.read()
        self.assertEqual(r_bad_host.status, 400)
        self.assertIsNone(r_bad_host.getheader("Access-Control-Allow-Origin"))
        conn.close()

        conn = http.client.HTTPConnection("127.0.0.1", backend_port, timeout=5)
        conn.request(
            "POST", "/api/v1/auth/login",
            body=b'{"username":"admin","password":"proxy-test-pass"}',
            headers={"Host": f"{TEST_PROXY_HOST}:{proxy_port}", "Origin": "https://evil.example.test", "Content-Type": "application/json"},
        )
        r_bad_orig = conn.getresponse()
        r_bad_orig.read()
        self.assertEqual(r_bad_orig.status, 403)
        conn.close()

        # 2. Browser flow through real TLS front proxy using Chrome --host-resolver-rules + SPKI pin
        with HeadlessBrowser(
            BROWSER_BIN,
            spki_pin=spki_pin,
            host_resolver_rules=f"MAP {TEST_PROXY_HOST} 127.0.0.1",
        ) as b:
            b.navigate(f"{canonical_origin}/")
            b.wait_for("Boolean(document.querySelector('#login-form'))")
            self._set_input(b, "#login-username", "admin")
            self._set_input(b, "#login-password", "proxy-test-pass")
            self._click(b, "#login-form button[type='submit']")
            b.wait_for("document.querySelector('#current-actor')?.textContent === 'admin'")
            b.wait_for("document.querySelector('#page-title')?.textContent === 'Dashboard'")

            # Topbar & Dashboard truthful proxy-managed copy (zero green .chip.ok)
            dash = b.evaluate("document.body.innerText")
            self.assertIn("Manual reverse-proxy access", dash)
            self.assertIn(canonical_origin, dash)
            self.assertIn("Hostname activation: active", dash)
            self.assertIn("proxy_managed (front proxy; cert not validated by app)", dash)
            self.assertIn("configured (manual_reverse_proxy)", dash)
            self.assertEqual(b.evaluate("document.querySelectorAll('.chip.ok').length"), 0)

            # Settings · Panel access truthful unknown-cert proxy-managed rendering
            b.evaluate("window.location.hash = '#/settings/access'")
            b.wait_for("document.querySelector('#page-title')?.textContent === 'Settings · Panel access'")
            acc = b.evaluate("document.body.innerText")
            self.assertIn("Manual reverse-proxy access mode (proxy-managed TLS)", acc)
            self.assertIn(canonical_origin, acc)
            self.assertIn(f"http://127.0.0.1:{backend_port}", acc)
            self.assertIn("proxy_managed", acc)
            self.assertIn("Unknown (proxy-managed; not validated by Domain Manager)", acc)
            self.assertIn("Unknown (proxy-managed; not inspected by Domain Manager)", acc)
            self.assertIn("manual_reverse_proxy", acc)
            self.assertIn("Configured (manual reverse proxy; UI wizard planned)", acc)
            self.assertNotIn("Activate hostname", acc)
            self.assertNotIn("Certificate verified", acc)
            self.assertEqual(b.evaluate("document.querySelectorAll('.chip.ok').length"), 0)
            self.assertFalse(b.evaluate("document.documentElement.scrollWidth > window.innerWidth"))

            out_dir = os.environ.get("DM_CAPTURE_SCREENSHOTS_DIR")
            if out_dir:
                dest = pathlib.Path(out_dir)
                dest.mkdir(parents=True, exist_ok=True)
                b.evaluate("document.activeElement && document.activeElement.blur()")
                b.capture_screenshot(str(dest / "dm-settings-access-proxy.png"))

            # Logout via strict CSRF + Origin + Secure cookie
            self._click(b, "#logout-btn")
            b.wait_for("Boolean(document.querySelector('#login-form'))")
            self.assertEqual(b.exceptions, [])
            self.assertEqual(b.console_errors, [])

    def test_bootstrap_ip_mode_copy_remains_preserved(self) -> None:
        srv, _state, origin = start_p2_mock_server(FRONTEND_DIR)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        with HeadlessBrowser(BROWSER_BIN) as b:
            b.navigate(f"{origin}/")
            b.wait_for("Boolean(document.querySelector('#login-form'))")
            self._set_input(b, "#login-username", "admin")
            self._set_input(b, "#login-password", "correct-test-pass")
            self._click(b, "#login-form button[type='submit']")
            b.wait_for("document.querySelector('#page-title')?.textContent === 'Dashboard'")
            self.assertIn("Bootstrap IP access", b.evaluate("document.body.innerText"))
            b.evaluate("window.location.hash = '#/settings/access'")
            b.wait_for("document.querySelector('#page-title')?.textContent === 'Settings · Panel access'")
            acc = b.evaluate("document.body.innerText")
            self.assertIn("Bootstrap IP access mode", acc)
            self.assertIn("self_signed", acc)
            self.assertIn("not_configured", acc)
            self.assertIn("Hostname activation: not yet active", acc)
            self.assertNotIn("proxy_managed", acc)
            self.assertEqual(b.exceptions, [])
            self.assertEqual(b.console_errors, [])


if __name__ == "__main__":
    unittest.main()
