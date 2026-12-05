"""Real-backend HTTPS front-proxy -> loopback HTTP browser E2E tests.

Exercises actual `domain_manager` CLI (`init`, `create-admin`, `channel-add`,
`configure-access`, `check`, `serve`) and `domain_manager.server.Server` behind
an ephemeral TLS reverse proxy on 127.0.0.1 using synthetic `panel.example.com`
mapped inside headless Chrome via `--host-resolver-rules` and a scoped SPKI pin.
Zero /etc/hosts or DNS edits, zero real Telegram/outbound traffic, temporary
state only.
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
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from domain_manager import api, config, server, sites, store
from tests.browser.cdp_client import HeadlessBrowser, find_browser

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
FRONTEND_DIR = REPO_ROOT / "frontend"
BROWSER_BIN = find_browser()
OPENSSL_BIN = shutil.which("openssl")
SYNTH_PROXY_HOST = "panel.example.com"
SYNTH_TG_TOKEN = "888888888:" + "Z" * 35
SYNTH_TG_CHAT = "-1009998884321"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _make_front_cert(tmp_dir: pathlib.Path, hostname: str) -> tuple[pathlib.Path, pathlib.Path, str]:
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


def _start_tls_front_proxy(
    proxy_port: int,
    backend_port: int,
    cert_path: pathlib.Path,
    key_path: pathlib.Path,
) -> _ThreadedHttp:
    """Terminates TLS on 127.0.0.1:proxy_port and forwards plain HTTP to 127.0.0.1:backend_port."""

    class ProxyHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            return

        def _forward(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = self.rfile.read(length) if length > 0 else None
            fwd = {
                k: v for k, v in self.headers.items()
                if k.lower() not in ("connection", "keep-alive", "proxy-connection", "transfer-encoding")
            }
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
        do_HEAD = _forward
        do_POST = _forward
        do_PUT = _forward

    srv = _ThreadedHttp(("127.0.0.1", proxy_port), ProxyHandler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _run_cli(*args: str, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "domain_manager", *args],
        cwd=str(REPO_ROOT),
        input=stdin_text,
        capture_output=True,
        text=True,
    )


@unittest.skipUnless(BROWSER_BIN, "headless Chrome/Chromium not installed")
@unittest.skipUnless(OPENSSL_BIN, "openssl CLI not installed")
class LiveManualSubdomainProxyE2eTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="dm-subdomain-e2e-"))
        self.addCleanup(shutil.rmtree, self.tmp_dir, True)
        self._password = secrets.token_urlsafe(18)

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

    def test_real_backend_existing_instance_configure_access_tls_proxy_e2e_and_restore(self) -> None:
        state_dir = self.tmp_dir / "state"
        boot_port = _free_port()
        backend_port = _free_port()
        proxy_port = _free_port()
        canonical_origin = f"https://{SYNTH_PROXY_HOST}:{proxy_port}"

        # 1. Initialize existing bootstrap v1 instance with admin, saved site, and disabled channel
        self.assertEqual(_run_cli("init", "--state-dir", str(state_dir), "--address", "127.0.0.1", "--port", str(boot_port)).returncode, 0)
        self.assertEqual(
            _run_cli("create-admin", "testadmin", "--state-dir", str(state_dir), "--password-stdin", stdin_text=f"{self._password}\n").returncode,
            0,
        )
        self.assertEqual(
            _run_cli(
                "channel-add", "telegram", "--state-dir", str(state_dir), "--label", "Ops Channel", "--secret-stdin",
                stdin_text=f"{SYNTH_TG_TOKEN}\n{SYNTH_TG_CHAT}\n",
            ).returncode,
            0,
        )
        db = store.open_existing(state_dir / store.DB_NAME)
        try:
            payload = {"request_id": "seed_existing_site_0001", "hostname": "example.com", "timezone": "UTC"}
            raw_body = json.dumps(payload).encode("utf-8")
            st_code, _, _ = sites.create(db, "testadmin", payload, raw_body)
            self.assertEqual(st_code, 201)
        finally:
            db.close()

        # 2. Switch stopped instance to reverse_proxy v2 via actual configure-access CLI
        cfg = _run_cli(
            "configure-access", "--state-dir", str(state_dir),
            "--proxy-origin", canonical_origin, "--port", str(backend_port),
        )
        self.assertEqual(cfg.returncode, 0, cfg.stderr)
        backups = sorted((state_dir / "backups").glob("access-*.json"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)
        audit_lines = [json.loads(line) for line in (state_dir / "access-audit.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([a["event"] for a in audit_lines], ["prepare", "applied"])

        # Safe no-op retry produces no duplicate backup
        cfg_noop = _run_cli(
            "configure-access", "--state-dir", str(state_dir),
            "--proxy-origin", canonical_origin, "--port", str(backend_port),
        )
        self.assertEqual(cfg_noop.returncode, 0, cfg_noop.stderr)
        self.assertIn("already matches", cfg_noop.stdout)
        self.assertEqual(len(list((state_dir / "backups").glob("access-*.json"))), 1)

        chk = _run_cli("check", "--state-dir", str(state_dir))
        self.assertEqual(chk.returncode, 0, chk.stderr)
        self.assertIn(canonical_origin, chk.stdout)
        self.assertIn("users 1, sites 1", chk.stdout)

        # 3. Start real `domain-manager serve` (loopback HTTP) behind ephemeral TLS front proxy
        cert_path, key_path, spki_pin = _make_front_cert(self.tmp_dir, SYNTH_PROXY_HOST)
        server_proc = subprocess.Popen(
            [sys.executable, "-m", "domain_manager", "serve", "--state-dir", str(state_dir), "--frontend", str(FRONTEND_DIR)],
            cwd=str(REPO_ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(lambda: (server_proc.terminate(), server_proc.wait(timeout=3)) if server_proc.poll() is None else None)

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", backend_port), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            self.fail("Real loopback HTTP domain-manager serve did not start")

        proxy_srv = _start_tls_front_proxy(proxy_port, backend_port, cert_path, key_path)
        self.addCleanup(proxy_srv.server_close)
        self.addCleanup(proxy_srv.shutdown)

        # 4. Direct HTTP protocol guard checks against real backend (wrong Host, spoofed forwarded headers, wrong Origin, CSRF)
        def raw_http(method: str, path: str, headers: dict[str, str], body: bytes | None = None) -> tuple[int, http.client.HTTPMessage, bytes]:
            conn = http.client.HTTPConnection("127.0.0.1", backend_port, timeout=5)
            try:
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                return resp.status, resp.headers, resp.read()
            finally:
                conn.close()

        st, hdrs, _ = raw_http(
            "GET", "/api/v1/auth/me",
            {"Host": f"127.0.0.1:{backend_port}", "X-Forwarded-Host": f"{SYNTH_PROXY_HOST}:{proxy_port}", "X-Forwarded-Proto": "https"},
        )
        self.assertEqual(st, 400)
        self.assertIsNone(hdrs.get("Access-Control-Allow-Origin"))

        st_evil_host, _, _ = raw_http("GET", "/api/v1/auth/me", {"Host": "evil.example.com"})
        self.assertEqual(st_evil_host, 400)

        login_body = json.dumps({"username": "testadmin", "password": self._password}).encode("utf-8")
        st_bad_origin, hdrs_bo, _ = raw_http(
            "POST", "/api/v1/auth/login",
            {"Host": f"{SYNTH_PROXY_HOST}:{proxy_port}", "Origin": "https://evil.example.com", "Content-Type": "application/json"},
            body=login_body,
        )
        self.assertEqual(st_bad_origin, 403)
        self.assertIsNone(hdrs_bo.get("Access-Control-Allow-Origin"))

        # Valid direct login with canonical Host+Origin issues __Host-dm_session Secure cookie; missing CSRF rejected 403
        st_ok, hdrs_ok, _ = raw_http(
            "POST", "/api/v1/auth/login",
            {"Host": f"{SYNTH_PROXY_HOST}:{proxy_port}", "Origin": canonical_origin, "Content-Type": "application/json"},
            body=login_body,
        )
        self.assertEqual(st_ok, 200)
        set_cookie = hdrs_ok.get("Set-Cookie", "")
        self.assertIn("__Host-dm_session=", set_cookie)
        self.assertIn("Secure", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        cookie_pair = set_cookie.split(";", 1)[0]
        st_no_csrf, _, _ = raw_http(
            "POST", "/api/v1/auth/logout",
            {"Host": f"{SYNTH_PROXY_HOST}:{proxy_port}", "Origin": canonical_origin, "Cookie": cookie_pair},
        )
        self.assertEqual(st_no_csrf, 403)

        # 5. Real headless Chrome browser E2E through TLS front proxy -> real loopback HTTP backend
        with HeadlessBrowser(
            BROWSER_BIN,
            spki_pin=spki_pin,
            host_resolver_rules=f"MAP {SYNTH_PROXY_HOST} 127.0.0.1",
        ) as b:
            b.navigate(f"{canonical_origin}/")
            b.wait_for("Boolean(document.querySelector('#login-form'))")
            self._set_input(b, "#login-username", "testadmin")
            self._set_input(b, "#login-password", self._password)
            self._click(b, "#login-form button[type='submit']")
            b.wait_for("document.querySelector('#current-actor')?.textContent === 'testadmin'")
            b.wait_for("document.querySelector('#page-title')?.textContent === 'Dashboard'")
            b.wait_for("document.body.innerText.includes('example.com')")

            dash = b.evaluate("document.body.innerText")
            self.assertIn("Manual reverse-proxy access", dash)
            self.assertIn(canonical_origin, dash)
            self.assertIn("Hostname activation: active", dash)
            self.assertEqual(b.evaluate("document.querySelectorAll('.chip.ok').length"), 0)

            # Settings · Panel access -> truthful proxy-managed unknown front cert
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
            self.assertNotIn("Activate hostname", acc)
            self.assertEqual(b.evaluate("document.querySelectorAll('.chip.ok').length"), 0)
            self.assertFalse(b.evaluate("document.documentElement.scrollWidth > window.innerWidth"))

            out_dir = os.environ.get("DM_CAPTURE_SCREENSHOTS_DIR")
            if out_dir:
                dest = pathlib.Path(out_dir)
                dest.mkdir(parents=True, exist_ok=True)
                b.evaluate("document.activeElement && document.activeElement.blur()")
                b.capture_screenshot(str(dest / "dm-subdomain-live-access.png"))

            # Existing channel preserved & secret never rendered
            b.evaluate("window.location.hash = '#/notifications'")
            b.wait_for("document.body.innerText.includes('Ops Channel')")
            notif_text = b.evaluate("document.body.innerText")
            self.assertIn("***4321", notif_text)
            self.assertNotIn(SYNTH_TG_TOKEN, notif_text)
            self.assertNotIn(SYNTH_TG_CHAT, notif_text)

            # Authenticated CSRF+Origin mutation through TLS front proxy creates second site
            b.evaluate("window.location.hash = '#/sites/add'")
            b.wait_for("Boolean(document.querySelector('#add-hostname'))")
            self._set_input(b, "#add-hostname", "second.example.com")
            self._click(b, "form button[type='submit']")
            b.wait_for("document.querySelector('#page-title')?.textContent === 'second.example.com'")

            # Full page reload over TLS front proxy proves __Host-dm_session Secure cookie + saved state persist
            b.navigate(f"{canonical_origin}/#/sites")
            b.wait_for("document.querySelector('#current-actor')?.textContent === 'testadmin'")
            b.wait_for("document.body.innerText.includes('second.example.com')")
            self.assertIn("example.com", b.evaluate("document.body.innerText"))

            # Clean logout over TLS front proxy
            self._click(b, "#logout-btn")
            b.wait_for("Boolean(document.querySelector('#login-form'))")
            self.assertEqual(b.exceptions, [])
            self.assertEqual(b.console_errors, [])

        # 6. Stop serve and verify audited rollback via --restore-from preserves all data
        server_proc.terminate()
        server_proc.wait(timeout=3)
        restored = _run_cli("configure-access", "--state-dir", str(state_dir), "--restore-from", str(backups[0]))
        self.assertEqual(restored.returncode, 0, restored.stderr)
        chk_back = _run_cli("check", "--state-dir", str(state_dir))
        self.assertEqual(chk_back.returncode, 0, chk_back.stderr)
        self.assertIn(f"https://127.0.0.1:{boot_port}", chk_back.stdout)
        self.assertIn("users 1, sites 2", chk_back.stdout)

    def test_real_backend_fresh_init_proxy_origin_no_backend_tls_and_failclosed_public_http(self) -> None:
        fresh_state = self.tmp_dir / "fresh-proxy"
        backend_port = _free_port()
        proxy_port = _free_port()
        canonical_origin = f"https://{SYNTH_PROXY_HOST}:{proxy_port}"

        # Fresh init --proxy-origin on 127.0.0.1 succeeds with zero backend TLS files created
        res = _run_cli(
            "init", "--state-dir", str(fresh_state),
            "--address", "127.0.0.1", "--port", str(backend_port),
            "--proxy-origin", canonical_origin,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse((fresh_state / "tls").exists())
        loaded = config.load(fresh_state)
        self.assertEqual(loaded["version"], 2)
        self.assertEqual(loaded["access_mode"], "reverse_proxy")
        self.assertEqual(loaded["tls"]["mode"], "proxy_managed")

        # Public HTTP bind refused both by CLI init and by server.Server constructor
        bad_state = self.tmp_dir / "bad-public-http"
        bad_res = _run_cli(
            "init", "--state-dir", str(bad_state),
            "--address", "192.0.2.10", "--port", str(backend_port),
            "--proxy-origin", canonical_origin,
        )
        self.assertNotEqual(bad_res.returncode, 0)
        self.assertIn("127.0.0.1", bad_res.stderr)
        self.assertFalse(bad_state.exists())

        db = store.open_existing(fresh_state / store.DB_NAME)
        try:
            with self.assertRaisesRegex(ValueError, "127.0.0.1"):
                server.Server(("0.0.0.0", backend_port), api.App(db, loaded), None, FRONTEND_DIR)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
