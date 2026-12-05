"""Real ephemeral HTTPS end-to-end browser integration test against `domain-manager serve`.

Uses a private temporary state directory, a free loopback port, an ephemeral
in-memory test password (never printed or persisted in logs), and a scoped
SPKI pin for that temporary self-signed certificate only. No existing servers,
no real outbound checks, and no host trust store changes.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest

from tests.browser.cdp_client import HeadlessBrowser, find_browser

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
FRONTEND_DIR = REPO_ROOT / "frontend"
BROWSER_BIN = find_browser()
OPENSSL_BIN = shutil.which("openssl")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _cert_spki_pin(cert_path: pathlib.Path) -> str:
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
    import base64
    return base64.b64encode(digest).decode("ascii")


@unittest.skipUnless(BROWSER_BIN, "headless Chrome/Chromium not installed")
@unittest.skipUnless(OPENSSL_BIN, "openssl CLI not installed")
class LiveHttpsIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state_dir = pathlib.Path(tempfile.mkdtemp(prefix="dm-live-e2e-"))
        self.port = _free_port()
        self.origin = f"https://127.0.0.1:{self.port}"
        self._password = secrets.token_urlsafe(18)
        self.server_proc: subprocess.Popen[bytes] | None = None
        self.browser: HeadlessBrowser | None = None

        subprocess.run(
            [
                sys.executable, "-m", "domain_manager", "init",
                "--state-dir", str(self.state_dir),
                "--address", "127.0.0.1",
                "--port", str(self.port),
            ],
            cwd=str(REPO_ROOT),
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        subprocess.run(
            [
                sys.executable, "-m", "domain_manager", "create-admin", "testadmin",
                "--state-dir", str(self.state_dir),
                "--password-stdin",
            ],
            cwd=str(REPO_ROOT),
            input=f"{self._password}\n".encode("utf-8"),
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

        cert_path = self.state_dir / "tls" / "cert.pem"
        spki_pin = _cert_spki_pin(cert_path)

        self.server_proc = subprocess.Popen(
            [
                sys.executable, "-m", "domain_manager", "serve",
                "--state-dir", str(self.state_dir),
                "--frontend", str(FRONTEND_DIR),
            ],
            cwd=str(REPO_ROOT),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        ctx = ssl.create_default_context(cafile=str(cert_path))
        deadline = time.monotonic() + 10.0
        ready = False
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.5) as raw:
                    with ctx.wrap_socket(raw, server_hostname="127.0.0.1"):
                        ready = True
                        break
            except OSError:
                time.sleep(0.1)
        if not ready:
            self.tearDown()
            raise RuntimeError("domain-manager HTTPS server did not become ready")

        self.browser = HeadlessBrowser(BROWSER_BIN, spki_pin=spki_pin)
        self.browser.__enter__()

    def tearDown(self) -> None:
        if self.browser is not None:
            self.browser.__exit__(None, None, None)
            self.browser = None
        if self.server_proc is not None:
            self.server_proc.terminate()
            try:
                self.server_proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.server_proc.kill()
                self.server_proc.wait(timeout=2)
            self.server_proc = None
        shutil.rmtree(self.state_dir, ignore_errors=True)

    def _set_input(self, selector: str, value: str) -> None:
        assert self.browser is not None
        self.browser.evaluate(
            f"""(() => {{
                const el = document.querySelector({json.dumps(selector)});
                if (!el) throw new Error('missing ' + {json.dumps(selector)});
                el.value = {json.dumps(value)};
                el.dispatchEvent(new Event('input', {{ bubbles: true }}));
            }})()"""
        )

    def _click(self, selector: str) -> None:
        assert self.browser is not None
        self.browser.evaluate(
            f"""(() => {{
                const el = document.querySelector({json.dumps(selector)});
                if (!el) throw new Error('missing ' + {json.dumps(selector)});
                el.click();
            }})()"""
        )

    def _maybe_shot(self, name: str) -> None:
        assert self.browser is not None
        overflow = self.browser.evaluate("document.documentElement.scrollWidth > window.innerWidth")
        self.assertFalse(overflow, f"Horizontal overflow detected on {name}")
        out_dir = os.environ.get("DM_CAPTURE_SCREENSHOTS_DIR")
        if not out_dir:
            return
        dest = pathlib.Path(out_dir)
        dest.mkdir(parents=True, exist_ok=True)
        self.browser.evaluate("document.activeElement && document.activeElement.blur()")
        self.browser.capture_screenshot(str(dest / name))

    def test_real_https_e2e_login_create_edit_stop_audit_restore_logout(self) -> None:
        b = self.browser
        assert b is not None
        b.navigate(f"{self.origin}/")

        # 1. Login over real HTTPS with __Host-dm_session + exact Origin
        b.wait_for("Boolean(document.querySelector('#login-form'))")
        self._maybe_shot("dm-login.png")
        self._set_input("#login-username", "testadmin")
        self._set_input("#login-password", self._password)
        self._click("#login-form button[type='submit']")
        b.wait_for("document.querySelector('#current-actor')?.textContent === 'testadmin'")
        b.wait_for("document.querySelector('#page-title')?.textContent === 'Dashboard'")

        dash = b.evaluate("document.body.innerText")
        self.assertIn("Monitoring runner: not yet active", dash)
        self.assertIn("Alert delivery: not yet active", dash)
        self.assertIn("Hostname activation: not yet active", dash)
        self.assertEqual(b.evaluate("document.querySelectorAll('.chip.ok').length"), 0)

        # 2. Create example.com -> immutable UUID route
        b.evaluate("window.location.hash = '#/sites/add'")
        b.wait_for("Boolean(document.querySelector('#add-hostname'))")
        self._set_input("#add-hostname", "example.com")
        self._set_input("#add-timezone", "Europe/London")
        self._click("form button[type='submit']")
        b.wait_for("window.location.hash.startsWith('#/sites/') && window.location.hash !== '#/sites/add'")
        m = re.match(r"^#/sites/([0-9a-f-]{36})$", b.evaluate("window.location.hash"))
        self.assertIsNotNone(m)
        site_id = m.group(1)
        b.wait_for("document.querySelector('#page-title')?.textContent === 'example.com'")

        # 3. Edit schedules (including valid leap-day schedule 0 0 29 2 * on registration)
        b.evaluate(f"window.location.hash = '#/sites/{site_id}/edit'")
        b.wait_for("Boolean(document.querySelector('#edit-sched-tls'))")
        self._set_input("#edit-sched-tls", "5 * * * *")
        self._set_input("#edit-sched-registration", "0 0 29 2 *")
        self._click("form button[type='submit']")
        b.wait_for(f"window.location.hash === '#/sites/{site_id}'")
        b.wait_for("document.body.innerText.includes('Revision 2')")

        # 4. Typed-hostname Stop -> History + real SQLite audit trail
        b.evaluate(f"window.location.hash = '#/sites/{site_id}/stop'")
        b.wait_for("Boolean(document.querySelector('#stop-confirm-hostname'))")
        self._set_input("#stop-reason", "Planned pause")
        self._set_input("#stop-confirm-hostname", "example.com")
        self._click("#stop-submit-btn")
        b.wait_for(f"window.location.hash === '#/history?site={site_id}'")
        b.wait_for("document.body.innerText.includes('Stopped sites (1)')")
        hist = b.evaluate("document.body.innerText")
        self.assertIn("example.com", hist)
        self.assertIn("testadmin", hist)
        self.assertIn("stop", hist)

        # 5. Restore -> Active inventory, same immutable UUID, revision 4
        b.evaluate(f"window.location.hash = '#/sites/{site_id}/restore'")
        b.wait_for("document.querySelector('#page-title')?.textContent.includes('Restore monitoring')")
        self._click("form button[type='submit']")
        b.wait_for(f"window.location.hash === '#/sites/{site_id}'")
        b.wait_for("document.body.innerText.includes('Revision 4')")
        self.assertIn("Active (inventory)", b.evaluate("document.body.innerText"))

        # Capture clean authenticated Dashboard & Sites views with synthetic example.com
        b.evaluate("window.location.hash = '#/dashboard'")
        b.wait_for("document.querySelector('#page-title')?.textContent === 'Dashboard'")
        b.wait_for("document.body.innerText.includes('example.com')")
        self._maybe_shot("dm-dashboard.png")

        b.evaluate("window.location.hash = '#/sites'")
        b.wait_for("document.querySelector('#page-title')?.textContent === 'Sites'")
        b.wait_for("document.body.innerText.includes('example.com')")
        self._maybe_shot("dm-sites.png")

        # 6. Access settings -> real bootstrap origin & capability false messaging
        b.evaluate("window.location.hash = '#/settings/access'")
        b.wait_for("document.querySelector('#page-title')?.textContent === 'Settings · Panel access'")
        acc = b.evaluate("document.body.innerText")
        self.assertIn(self.origin, acc)
        self.assertIn("self_signed", acc)
        self.assertIn("not_configured", acc)
        self.assertIn("Hostname activation: not yet active", acc)
        self._maybe_shot("dm-settings-access.png")

        # 7. Logout -> clears __Host-dm_session, returns to login form
        self._click("#logout-btn")
        b.wait_for("Boolean(document.querySelector('#login-form'))")

        # 8. Zero browser exceptions and zero console/CSP errors
        self.assertEqual(b.exceptions, [], f"Browser JS exceptions: {b.exceptions}")
        self.assertEqual(b.console_errors, [], f"Browser console errors: {b.console_errors}")
