"""Real ephemeral HTTPS P2a browser integration test against domain_manager.

Runs the real HTTPS Server, real SQLite store, real CLI provisioning
(init, create-admin, monitoring enable, channel-add disabled-by-default),
real checker/incidents/outbox/delivery/runtime code, and existing headless
Chrome with a scoped SPKI pin in a private temp state directory.

Controlled in-process fake probes and fake Telegram sender only: ZERO outbound
network, ZERO real Telegram sends, ZERO preview state touches.
"""

from __future__ import annotations

import base64
import datetime as dt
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
import threading
import time
import unittest

from domain_manager import api, checker, config, delivery, runtime, scheduler, server, store
from domain_manager.telegram import Outcome
from tests.browser.cdp_client import HeadlessBrowser, find_browser

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
FRONTEND_DIR = REPO_ROOT / "frontend"
BROWSER_BIN = find_browser()
OPENSSL_BIN = shutil.which("openssl")

SYNTH_TOKEN = "123456789:" + "B" * 35
SYNTH_CHAT = "-1001234567890"
UTC = dt.timezone.utc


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
    return base64.b64encode(digest).decode("ascii")


class _FakeTlsSock:
    def __init__(self, not_after: str) -> None:
        self._not_after = not_after

    def getpeercert(self) -> dict[str, str]:
        return {"notAfter": self._not_after}

    def close(self) -> None:
        return


class _ControlledPolicy:
    """In-process fake netpolicy.Policy; never touches real sockets or DNS."""

    def __init__(self) -> None:
        self.https_status = 503
        exp = dt.datetime.now(UTC) + dt.timedelta(days=9, hours=6)
        self.tls_not_after = exp.strftime("%b %d %H:%M:%S %Y GMT")

    def addresses(self, host: str, deadline: object) -> list[str]:
        return ["93.184.216.34"]

    def connect(self, host: str, port: int, tls: bool, deadline: object) -> _FakeTlsSock:
        return _FakeTlsSock(self.tls_not_after)

    def request(
        self, method: str, host: str, port: int, tls: bool, path: str, deadline: object,
        body: bytes = b"", headers: tuple = (), max_body: int = 0,
    ) -> tuple[int, dict[str, list[str]], bytes]:
        if not tls and port == 80:
            return 301, {"location": [f"https://{host}/"]}, b""
        return self.https_status, {}, b""


class _ControlledSender:
    """In-process fake Telegram sender; records calls and returns programmed Outcome."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []
        self.next_outcome = Outcome("sent", "ok")

    def send(self, token: str, chat_id: str, text: str) -> Outcome:
        self.calls.append((token, chat_id, text))
        return self.next_outcome


@unittest.skipUnless(BROWSER_BIN, "headless Chrome/Chromium not installed")
@unittest.skipUnless(OPENSSL_BIN, "openssl CLI not installed")
class LiveHttpsP2aIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state_dir = pathlib.Path(tempfile.mkdtemp(prefix="dm-p2-live-e2e-"))
        self.addCleanup(shutil.rmtree, self.state_dir, True)
        self.port = _free_port()
        self.origin = f"https://127.0.0.1:{self.port}"
        self._password = secrets.token_urlsafe(18)
        self.httpd: server.Server | None = None
        self.db: store.DB | None = None
        self.browser: HeadlessBrowser | None = None

        # 1. Real CLI setup: init, create-admin, monitoring enable, channel-add (disabled by default!)
        subprocess.run(
            [sys.executable, "-m", "domain_manager", "init",
             "--state-dir", str(self.state_dir), "--address", "127.0.0.1", "--port", str(self.port)],
            cwd=str(REPO_ROOT), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        subprocess.run(
            [sys.executable, "-m", "domain_manager", "create-admin", "testadmin",
             "--state-dir", str(self.state_dir), "--password-stdin"],
            cwd=str(REPO_ROOT), input=f"{self._password}\n".encode("utf-8"),
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        subprocess.run(
            [sys.executable, "-m", "domain_manager", "monitoring", "enable",
             "--state-dir", str(self.state_dir)],
            cwd=str(REPO_ROOT), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        ch_add = subprocess.run(
            [sys.executable, "-m", "domain_manager", "channel-add", "telegram",
             "--label", "Ops Alert", "--state-dir", str(self.state_dir), "--secret-stdin"],
            cwd=str(REPO_ROOT), input=f"{SYNTH_TOKEN}\n{SYNTH_CHAT}\n",
            check=True, capture_output=True, text=True,
        )
        self.assertIn("Added disabled channel", ch_add.stdout)
        self.assertNotIn(SYNTH_TOKEN, ch_add.stdout + ch_add.stderr)
        self.assertNotIn(SYNTH_CHAT, ch_add.stdout + ch_add.stderr)
        m = re.search(r"([0-9a-f-]{36})", ch_add.stdout)
        self.assertIsNotNone(m, f"Expected channel UUID in CLI output: {ch_add.stdout!r}")
        self.channel_id = m.group(1)

        # 2. Start real HTTPS Server backed by real store.DB + api.App
        conf = config.load(self.state_dir)
        self.db = store.open_existing(self.state_dir / store.DB_NAME)
        self._beat_all_fresh()

        cert_path = self.state_dir / "tls" / "cert.pem"
        spki_pin = _cert_spki_pin(cert_path)
        self.httpd = server.Server(
            (conf["address"], conf["port"]),
            api.App(self.db, conf),
            server.tls_context(conf["tls"]["cert"], conf["tls"]["key"]),
            FRONTEND_DIR,
        )
        self._server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._server_thread.start()

        ctx = ssl.create_default_context(cafile=str(cert_path))
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.5) as raw:
                    with ctx.wrap_socket(raw, server_hostname="127.0.0.1"):
                        break
            except OSError:
                time.sleep(0.05)

        self.policy = _ControlledPolicy()
        self.sender = _ControlledSender()
        self.browser = HeadlessBrowser(BROWSER_BIN, spki_pin=spki_pin)
        self.browser.__enter__()

    def tearDown(self) -> None:
        if self.browser is not None:
            self.browser.__exit__(None, None, None)
            self.browser = None
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None
        if self.db is not None:
            self.db.close()
            self.db = None
        shutil.rmtree(self.state_dir, ignore_errors=True)

    def _beat_all_fresh(self) -> None:
        assert self.db is not None
        now = time.time()
        for comp in ("scheduler", "checker", "delivery"):
            runtime.beat(self.db, comp, now=now, started=now, error=False)

    def _enqueue_and_run_probe(self, site_id: str, check_name: str, offset_sec: int = 0) -> None:
        assert self.db is not None
        when = dt.datetime.now(UTC).replace(microsecond=0) + dt.timedelta(seconds=offset_sec)
        gen = self.db.read().execute("SELECT generation FROM sites WHERE site_id = ?", (site_id,)).fetchone()[0]
        with self.db.write() as tx:
            tx.execute(
                "INSERT INTO jobs (site_id,check_name,scheduled_at,generation,state,created_at)"
                " VALUES (?, ?, ?, ?, 'queued', ?)",
                (site_id, check_name, scheduler.iso(when), gen, scheduler.iso(when)),
            )
        job = checker.run_one(self.db, self.policy)
        self.assertIsNotNone(job)
        self.assertEqual(job.check, check_name)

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
        self.assertFalse(
            self.browser.evaluate("document.documentElement.scrollWidth > window.innerWidth"),
            f"Horizontal overflow on {name}",
        )
        out_dir = os.environ.get("DM_CAPTURE_P2_LIVE_SHOTS")
        if not out_dir:
            return
        dest = pathlib.Path(out_dir)
        dest.mkdir(parents=True, exist_ok=True)
        self.browser.evaluate("document.activeElement && document.activeElement.blur()")
        self.browser.capture_screenshot(str(dest / name))

    def test_real_https_p2a_monitoring_freshness_alerts_stop_restore(self) -> None:
        b = self.browser
        assert b is not None and self.db is not None

        # 1. Login over real HTTPS -> Monitoring active, Delivery inactive (CLI channel disabled)
        b.navigate(f"{self.origin}/")
        b.wait_for("Boolean(document.querySelector('#login-form'))")
        self._set_input("#login-username", "testadmin")
        self._set_input("#login-password", self._password)
        self._click("#login-form button[type='submit']")
        b.wait_for("document.querySelector('#current-actor')?.textContent === 'testadmin'")
        b.wait_for("document.querySelector('#page-title')?.textContent === 'Dashboard'")

        dash0 = b.evaluate("document.body.innerText")
        self.assertIn("Monitoring runner: active", dash0)
        self.assertIn("Alert delivery: not yet active", dash0)
        self.assertIn("Channels: 0/1 enabled", dash0)
        self.assertIn("Mail DNS: unsupported", dash0)
        self.assertIn("Domain registration: unsupported", dash0)

        # 2. Notifications: CLI channel starts disabled, masked destination only, test send disabled
        b.evaluate("window.location.hash = '#/notifications'")
        b.wait_for(f"Boolean(document.querySelector('[data-channel-id=\"{self.channel_id}\"]'))")
        self.assertTrue(b.evaluate(f"document.querySelector('[data-channel-id=\"{self.channel_id}\"] [data-action=\"open-test-panel\"]').disabled"))
        html_ch = b.evaluate("document.documentElement.outerHTML")
        self.assertIn("***7890", html_ch)
        self.assertNotIn(SYNTH_TOKEN, html_ch)
        self.assertNotIn(SYNTH_CHAT, html_ch)

        # 3. Explicitly enable channel via UI -> queue test notification (202 queued != delivered!)
        self._click(f"[data-channel-id='{self.channel_id}'] [data-action='toggle-channel']")
        b.wait_for("document.body.innerText.includes('Ops Alert enabled (rev 2)')")
        self._click(f"[data-channel-id='{self.channel_id}'] [data-action='open-test-panel']")
        b.wait_for(f"Boolean(document.querySelector('#submit-test-{self.channel_id}'))")
        self.assertTrue(b.evaluate(f"document.querySelector('#submit-test-{self.channel_id}').disabled"))
        self._click(f"#confirm-test-{self.channel_id}")
        b.wait_for(f"!document.querySelector('#submit-test-{self.channel_id}').disabled")
        self._click(f"#submit-test-{self.channel_id}")
        b.wait_for("Boolean(document.querySelector('#test-poll-box'))")

        poll_queued = b.evaluate("document.querySelector('#test-poll-box').innerText")
        self.assertIn("Queued (pending)", poll_queued)
        self.assertNotIn("Confirmed sent", poll_queued)
        self.assertEqual(len(self.sender.calls), 0)  # queued only, not sent yet!

        # Advance real delivery worker with fake sender -> confirmed sent -> Refresh status updates UI
        self.sender.next_outcome = Outcome("sent", "ok")
        self.assertEqual(delivery.deliver_one(self.db, self.state_dir, self.sender), "sent")
        self.assertEqual(len(self.sender.calls), 1)
        self.assertEqual(self.sender.calls[0][0], SYNTH_TOKEN)
        self.assertEqual(self.sender.calls[0][1], SYNTH_CHAT)
        self._click("#refresh-test-status-btn")
        b.wait_for("document.querySelector('#test-poll-box').innerText.includes('Confirmed sent')")

        # 4. Create example.com -> initially pending (no green site health)
        b.evaluate("window.location.hash = '#/sites/add'")
        b.wait_for("Boolean(document.querySelector('#add-hostname'))")
        self._set_input("#add-hostname", "example.com")
        self._set_input("#add-timezone", "Europe/London")
        self._click("form button[type='submit']")
        b.wait_for("window.location.hash.startsWith('#/sites/') && window.location.hash !== '#/sites/add'")
        site_id = re.match(r"^#/sites/([0-9a-f-]{36})$", b.evaluate("window.location.hash")).group(1)

        b.evaluate("window.location.hash = '#/dashboard'")
        b.wait_for("document.querySelector('#page-title')?.textContent === 'Dashboard'")
        b.wait_for("document.body.innerText.includes('Pending (awaiting fresh run)')")

        # 5. Run controlled real probes: dns/http ok, tls warning, 2x https fail -> opens real incident + queues alert
        self._enqueue_and_run_probe(site_id, "dns", offset_sec=-10)
        self._enqueue_and_run_probe(site_id, "http", offset_sec=-8)
        self._enqueue_and_run_probe(site_id, "tls", offset_sec=-6)
        self._enqueue_and_run_probe(site_id, "https", offset_sec=-4)
        self._enqueue_and_run_probe(site_id, "https", offset_sec=-2)

        b.evaluate("document.querySelector('#reload-view-btn').click()")
        b.wait_for("document.body.innerText.includes('1 open incident')")
        dash1 = b.evaluate("document.body.innerText")
        self.assertIn("Queued (pending)", dash1)
        self.assertIn("http_status", dash1)
        self._maybe_shot("dm-p2-live-dashboard.png")

        # Inspect Site Checks view -> fresh observations + explicit unsupported P2b
        b.evaluate(f"window.location.hash = '#/sites/{site_id}/checks'")
        b.wait_for("document.body.innerText.includes('Open incident (http_status)')")
        chk_text = b.evaluate("document.body.innerText")
        self.assertIn("OK · TLS warning", chk_text)
        self.assertIn("Fail (http_status)", chk_text)
        self.assertIn("Unsupported (P2b)", chk_text)
        self._maybe_shot("dm-p2-live-checks.png")

        # 6. Deliver incident alert with fake sender returning unknown/timeout -> UI never claims "not sent"
        self.sender.next_outcome = Outcome("unknown", "timeout")
        self.assertEqual(delivery.deliver_one(self.db, self.state_dir, self.sender), "unknown")
        b.evaluate("window.location.hash = '#/notifications'")
        b.wait_for("document.body.innerText.includes('Unknown (may have been transmitted)')")
        self._maybe_shot("dm-p2-live-notifications.png")

        # 7. Worker failure marks checker unavailable -> withdraws freshness & next_run=null, ZERO green .chip.ok
        runtime.beat(self.db, "checker", now=time.time(), error=True)
        b.evaluate(f"window.location.hash = '#/sites/{site_id}/checks'")
        b.wait_for("document.body.innerText.includes('Unavailable (engine/worker down)')")
        unavail_text = b.evaluate("document.body.innerText")
        self.assertIn("Unavailable (paused / worker down)", unavail_text)
        self.assertIn("Historical last result (not current)", unavail_text)
        self.assertEqual(b.evaluate("document.querySelectorAll('.chip.ok').length"), 0)

        # Restore fresh checker heartbeat before stop/restore
        self._beat_all_fresh()

        # 8. Typed-hostname Stop -> resolves incident as site_stopped, cancels unknown retry while retaining uncertainty
        b.evaluate(f"window.location.hash = '#/sites/{site_id}/stop'")
        b.wait_for("Boolean(document.querySelector('#stop-confirm-hostname'))")
        self._set_input("#stop-confirm-hostname", "example.com")
        self._click("#stop-submit-btn")
        b.wait_for(f"window.location.hash === '#/history?site={site_id}'")

        b.evaluate(f"window.location.hash = '#/incidents?state=resolved&site={site_id}'")
        b.wait_for("document.body.innerText.includes('Resolved · site stopped')")
        b.evaluate("window.location.hash = '#/notifications'")
        b.wait_for("document.body.innerText.includes('Retry cancelled')")
        self.assertIn("Unknown (may have been transmitted)", b.evaluate("document.body.innerText"))

        # 9. Restore -> Generation 3 (create=1, stop=2, restore=3) has NO current observation (pending, zero .chip.ok),
        # while /results keeps gen-1 history
        b.evaluate(f"window.location.hash = '#/sites/{site_id}/restore'")
        b.wait_for("document.body.innerText.includes('new generation')")
        self._click("form button[type='submit']")
        b.wait_for(f"window.location.hash === '#/sites/{site_id}'")
        b.evaluate(f"window.location.hash = '#/sites/{site_id}/checks'")
        b.wait_for("document.body.innerText.includes('Site generation 3')")
        gen2 = b.evaluate("document.body.innerText")
        self.assertIn("Pending (awaiting fresh run)", gen2)
        self.assertIn("None recorded for current generation", gen2)
        self.assertIn("http_status", gen2)  # gen-1 history retained in /results
        self.assertEqual(b.evaluate("document.querySelectorAll('.chip.ok').length"), 0)

        # 10. Real HTTPS UI Telegram channel create (201 disabled, zero sends) + UI rotate (200, clears needs_attention)
        ui_tok_1 = "666666666:" + "C" * 35
        ui_chat_1 = "-1005556664321"
        ui_tok_2 = "888888888:" + "D" * 35
        ui_chat_2 = "-1007778889999"
        sender_calls_before = len(self.sender.calls)

        b.evaluate("window.location.hash = '#/notifications'")
        b.wait_for("Boolean(document.querySelector('#open-add-channel-btn'))")
        self._click("#open-add-channel-btn")
        b.wait_for("Boolean(document.querySelector('#add-channel-form'))")
        self._set_input("#add-channel-label", "UI Provisioned")
        self._set_input("#add-channel-token", ui_tok_1)
        self._set_input("#add-channel-chat-id", ui_chat_1)
        self._click("#add-channel-submit-btn")
        b.wait_for("document.body.innerText.includes('Added disabled channel UI Provisioned (rev 1)')")
        self.assertIn("***4321", b.evaluate("document.body.innerText"))
        self.assertEqual(len(self.sender.calls), sender_calls_before)  # zero auto-send!

        ui_cid = self.db.read().execute(
            "SELECT channel_id FROM channels WHERE label = ?", ("UI Provisioned",)
        ).fetchone()[0]
        # Enable UI-created channel, simulate provider refusal -> needs_attention + backoff, then rotate via UI
        self._click(f"[data-channel-id='{ui_cid}'] [data-action='toggle-channel']")
        b.wait_for("document.body.innerText.includes('UI Provisioned enabled (rev 2)')")
        with self.db.write() as tx:
            tx.execute(
                "UPDATE channels SET needs_attention = 1, backoff_until = ? WHERE channel_id = ?",
                (time.time() + 300, ui_cid),
            )
        b.evaluate("document.querySelector('#reload-view-btn').click()")
        b.wait_for("document.body.innerText.includes('Needs attention (replace credentials)')")

        self._click(f"[data-channel-id='{ui_cid}'] [data-action='open-rotate-panel']")
        b.wait_for(f"Boolean(document.querySelector('#rotate-{ui_cid}-token'))")
        self._set_input(f"#rotate-{ui_cid}-token", ui_tok_2)
        self._set_input(f"#rotate-{ui_cid}-chat-id", ui_chat_2)
        self._click(f"#rotate-{ui_cid}-submit-btn")
        b.wait_for("document.body.innerText.includes('Replaced credentials for UI Provisioned (rev 3)')")
        self.assertIn("***9999", b.evaluate("document.body.innerText"))
        self.assertNotIn("Needs attention (replace credentials)", b.evaluate("document.body.innerText"))
        self.assertEqual(len(self.sender.calls), sender_calls_before)  # zero auto-send on rotation!
        self._maybe_shot("dm-p2-live-ui-channel-setup.png")

        # Verify audit log contains zero tokens or full chat IDs
        audit_dump = json.dumps([
            dict(r) for r in self.db.read().execute("SELECT op, summary FROM audit").fetchall()
        ])
        for secret in (SYNTH_TOKEN, SYNTH_CHAT, ui_tok_1, ui_chat_1, ui_tok_2, ui_chat_2):
            self.assertNotIn(secret, audit_dump)

        # 11. Secret hygiene & clean logout & zero console/JS errors
        html_final = b.evaluate("document.documentElement.outerHTML")
        for secret in (SYNTH_TOKEN, SYNTH_CHAT, ui_tok_1, ui_chat_1, ui_tok_2, ui_chat_2):
            self.assertNotIn(secret, html_final)
        self._click("#logout-btn")
        b.wait_for("Boolean(document.querySelector('#login-form'))")
        self.assertEqual(b.exceptions, [], f"Browser JS exceptions: {b.exceptions}")
        self.assertEqual(b.console_errors, [], f"Browser console errors: {b.console_errors}")


if __name__ == "__main__":
    unittest.main()
