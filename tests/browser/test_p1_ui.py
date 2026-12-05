"""Offline P1 browser and static contract tests for Domain Manager frontend.

Part 1 (FrontendStaticContractTests) always runs with Python stdlib only.
Part 2 (BrowserP1FlowTests) runs against an offline loopback mock implementing
docs/api-contract.md v1 using existing headless Chrome/Chromium, and explicitly
skips if no headless browser binary is installed.
"""

from __future__ import annotations

import json
import pathlib
import re
import threading
import unittest

from tests.browser.cdp_client import HeadlessBrowser, find_browser
from tests.browser.mock_contract_server import start_mock_server

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
FRONTEND_DIR = REPO_ROOT / "frontend"
BROWSER_BIN = find_browser()


class FrontendStaticContractTests(unittest.TestCase):
    def test_frontend_modules_under_line_cap(self) -> None:
        files = list((FRONTEND_DIR / "js").glob("*.js")) + list((FRONTEND_DIR / "css").glob("*.css"))
        self.assertGreaterEqual(len(files), 8)
        for path in files:
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertLess(len(lines), 600, f"{path.name} exceeds 600 lines ({len(lines)})")

    def test_no_hardcoded_origins_or_foreign_dependencies(self) -> None:
        forbidden = ("://localhost", "127.0.0.1", "infraguard", "dssa", "localStorage", "sessionStorage")
        for path in FRONTEND_DIR.rglob("*"):
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8").lower()
            for needle in forbidden:
                self.assertNotIn(needle.lower(), text, f"Unexpected {needle!r} in {path}")

    def test_api_paths_match_p1_contract(self) -> None:
        client_src = (FRONTEND_DIR / "js" / "api-client.js").read_text(encoding="utf-8")
        for expected in (
            "/api/v1",
            "/auth/me",
            "/auth/login",
            "/auth/logout",
            "/sites",
            "/schedules/preview",
            "/settings/access",
            "Idempotent-Replay",
            "X-CSRF-Token",
        ):
            self.assertIn(expected, client_src)


@unittest.skipUnless(BROWSER_BIN, "headless Chrome/Chromium not installed")
class BrowserP1FlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server, self.state, self.origin = start_mock_server(FRONTEND_DIR)
        self.browser = HeadlessBrowser(BROWSER_BIN)
        self.browser.__enter__()

    def tearDown(self) -> None:
        try:
            self.browser.__exit__(None, None, None)
        finally:
            self.server.shutdown()
            self.server.server_close()

    def _set_input(self, selector: str, value: str) -> None:
        self.browser.evaluate(
            f"""(() => {{
                const el = document.querySelector({json.dumps(selector)});
                if (!el) throw new Error('missing ' + {json.dumps(selector)});
                el.value = {json.dumps(value)};
                el.dispatchEvent(new Event('input', {{ bubbles: true }}));
            }})()"""
        )

    def _click(self, selector: str) -> None:
        self.browser.evaluate(
            f"""(() => {{
                const el = document.querySelector({json.dumps(selector)});
                if (!el) throw new Error('missing ' + {json.dumps(selector)});
                el.click();
            }})()"""
        )

    def test_full_p1_inventory_edit_conflict_uncertain_retry_stop_restore_access(self) -> None:
        b = self.browser
        b.navigate(f"{self.origin}/")

        # 1. Unauthenticated -> Sign-in screen; bad password rejected
        b.wait_for("Boolean(document.querySelector('#login-form'))")
        self._set_input("#login-username", "admin")
        self._set_input("#login-password", "wrong-pass")
        self._click("#login-form button[type='submit']")
        b.wait_for("document.body.innerText.includes('Invalid username or password')")
        self.assertEqual(b.evaluate("document.querySelector('#login-password').value"), "")

        # 2. Valid login -> Dashboard with server actor and truthful not-yet-active capabilities
        self._set_input("#login-username", "admin")
        self._set_input("#login-password", "correct-test-pass")
        self._click("#login-form button[type='submit']")
        b.wait_for("document.querySelector('#current-actor')?.textContent === 'admin'")
        b.wait_for("document.querySelector('#page-title')?.textContent === 'Dashboard'")

        dash_text = b.evaluate("document.body.innerText")
        self.assertIn("Monitoring runner: not yet active", dash_text)
        self.assertIn("Alert delivery: not yet active", dash_text)
        self.assertIn("Hostname activation: not yet active", dash_text)
        self.assertEqual(b.evaluate("document.querySelectorAll('.chip.ok').length"), 0)

        # 3. Add site with schedule preview -> lands on immutable UUID site route
        b.evaluate("window.location.hash = '#/sites/add'")
        b.wait_for("Boolean(document.querySelector('#add-hostname'))")
        self._set_input("#add-hostname", "example.com")
        self._set_input("#add-timezone", "Europe/London")
        self._click("form button[type='submit']")
        b.wait_for("window.location.hash.startsWith('#/sites/') && window.location.hash !== '#/sites/add'")

        site_hash = b.evaluate("window.location.hash")
        m = re.match(r"^#/sites/([0-9a-f-]{36})$", site_hash)
        self.assertIsNotNone(m, f"Expected UUID route, got {site_hash}")
        site_id = m.group(1)
        b.wait_for("document.querySelector('#page-title')?.textContent === 'example.com'")
        self.assertIn(site_id, b.evaluate("document.body.innerText"))

        # 4. Edit schedules: 409 stale_revision -> reload -> dropped-response uncertain retry + diverged Restore
        b.evaluate(f"window.location.hash = '#/sites/{site_id}/edit'")
        b.wait_for("Boolean(document.querySelector('#edit-sched-tls'))")

        # Trigger external revision bump -> 409 stale_revision
        self.state.bump_site_revision_externally(site_id)
        self._set_input("#edit-sched-tls", "5 * * * *")
        self._click("form button[type='submit']")
        b.wait_for("document.body.innerText.includes('Revision conflict')")
        self.assertIn("current revision 2", b.evaluate("document.body.innerText"))

        # Click Reload latest revision
        b.evaluate(
            """(() => {
                const btn = Array.from(document.querySelectorAll('button')).find(x => x.textContent.includes('Reload latest revision'));
                btn.click();
            })()"""
        )
        b.wait_for("document.body.innerText.includes('Base revision 2')")

        # Inject dropped committed response after server commits rev 3
        self.state.recorded_schedule_bodies.clear()
        self.state.drop_next_schedule_response = True
        self._set_input("#edit-sched-tls", "10 * * * *")
        self._click("form button[type='submit']")
        b.wait_for("document.body.innerText.includes('Unconfirmed schedule update')")
        self.assertIn("may already have committed", b.evaluate("document.body.innerText"))

        # Diverge draft -> must show diverged banner with Restore & Abandon and disable Submit
        self._set_input("#edit-sched-tls", "20 * * * *")
        b.wait_for("document.body.innerText.includes('Draft changed while an earlier request is unconfirmed')")
        self.assertTrue(b.evaluate("document.querySelector('form button[type=\"submit\"]').disabled"))

        # Restore original draft -> Retry exact request -> exact byte replay -> 200 duplicate
        b.evaluate(
            """(() => {
                const btn = Array.from(document.querySelectorAll('button')).find(x => x.textContent.includes('Restore original draft'));
                btn.click();
            })()"""
        )
        b.wait_for("document.querySelector('#edit-sched-tls').value === '10 * * * *'")
        self._click("form button[type='submit']")
        b.wait_for(f"window.location.hash === '#/sites/{site_id}'")
        b.wait_for("document.body.innerText.includes('Schedule update already saved')")

        # Prove byte-for-byte identical retry payload reached the server
        self.assertEqual(len(self.state.recorded_schedule_bodies), 2)
        self.assertEqual(self.state.recorded_schedule_bodies[0], self.state.recorded_schedule_bodies[1])

        # 5. Stop site with typed hostname confirmation -> History shows Stopped + immutable audit
        b.evaluate(f"window.location.hash = '#/sites/{site_id}/stop'")
        b.wait_for("Boolean(document.querySelector('#stop-confirm-hostname'))")
        self._set_input("#stop-confirm-hostname", "wrong.com")
        self.assertTrue(b.evaluate("document.querySelector('#stop-submit-btn').disabled"))
        self._set_input("#stop-reason", "Maintenance window")
        self._set_input("#stop-confirm-hostname", "example.com")
        self.assertFalse(b.evaluate("document.querySelector('#stop-submit-btn').disabled"))
        self._click("#stop-submit-btn")
        b.wait_for(f"window.location.hash === '#/history?site={site_id}'")
        b.wait_for("document.body.innerText.includes('Stopped sites (1)')")
        hist_text = b.evaluate("document.body.innerText")
        self.assertIn("example.com", hist_text)
        self.assertIn("stop", hist_text)
        self.assertIn("admin", hist_text)

        # 6. Restore site -> back to Active inventory with same immutable UUID
        b.evaluate(f"window.location.hash = '#/sites/{site_id}/restore'")
        b.wait_for("document.querySelector('#page-title')?.textContent.includes('Restore monitoring')")
        self._click("form button[type='submit']")
        b.wait_for(f"window.location.hash === '#/sites/{site_id}'")
        b.wait_for("document.body.innerText.includes('Restored example.com')")
        self.assertIn("Active (inventory)", b.evaluate("document.body.innerText"))

        # 7. Settings -> Access separates panel hostname from monitored sites & makes no activation claim
        b.evaluate("window.location.hash = '#/settings/access'")
        b.wait_for("document.querySelector('#page-title')?.textContent === 'Settings · Panel access'")
        acc_text = b.evaluate("document.body.innerText")
        self.assertIn(self.origin, acc_text)
        self.assertIn("not_configured", acc_text)
        self.assertIn("Hostname activation: not yet active", acc_text)
        self.assertNotIn("Activate hostname", acc_text)

        # 8. Sign out -> returns to Sign-in screen
        self._click("#logout-btn")
        b.wait_for("Boolean(document.querySelector('#login-form'))")

        # 9. Zero JS exceptions and zero console errors throughout entire P1 flow
        self.assertEqual(b.exceptions, [], f"Uncaught JS exceptions: {b.exceptions}")
        self.assertEqual(b.console_errors, [], f"Console errors: {b.console_errors}")

    def test_preview_no_changes_and_401_retry_preserves_uncertainty(self) -> None:
        b = self.browser
        b.navigate(f"{self.origin}/")
        b.wait_for("Boolean(document.querySelector('#login-form'))")
        self._set_input("#login-username", "admin")
        self._set_input("#login-password", "correct-test-pass")
        self._click("#login-form button[type='submit']")
        b.wait_for("document.querySelector('#page-title')?.textContent === 'Dashboard'")

        # Create site first
        b.evaluate("window.location.hash = '#/sites/add'")
        b.wait_for("Boolean(document.querySelector('#add-hostname'))")
        self._set_input("#add-hostname", "retry-edge.com")
        self._click("form button[type='submit']")
        b.wait_for("window.location.hash.startsWith('#/sites/') && window.location.hash !== '#/sites/add'")
        site_id = re.match(r"^#/sites/([0-9a-f-]{36})$", b.evaluate("window.location.hash")).group(1)

        # Open edit: test 422 no_changes + valid/invalid preview
        b.evaluate(f"window.location.hash = '#/sites/{site_id}/edit'")
        b.wait_for("Boolean(document.querySelector('#edit-sched-tls'))")
        self._click("form button[type='submit']")
        b.wait_for("document.body.innerText.includes('No changes to save')")

        # Invalid 3-field schedule preview
        self._set_input("#edit-sched-tls", "* * *")
        b.evaluate(
            """(() => {
                const row = document.querySelector('#edit-sched-tls').closest('.check-row');
                row.querySelector('button').click();
            })()"""
        )
        b.wait_for("document.body.innerText.includes('Invalid cron schedule')")

        # Valid preview
        self._set_input("#edit-sched-tls", "15 * * * *")
        b.evaluate(
            """(() => {
                const row = document.querySelector('#edit-sched-tls').closest('.check-row');
                row.querySelector('button').click();
            })()"""
        )
        b.wait_for("document.body.innerText.includes('2026-12-05T12:05:00+00:00')")

        # Drop committed save -> expire session on server -> retry hits 401 -> MUST keep uncertain notice!
        self.state.drop_next_schedule_response = True
        self._click("form button[type='submit']")
        b.wait_for("document.body.innerText.includes('Unconfirmed schedule update')")
        with self.state.lock:
            self.state.sessions.clear()
        self._click("form button[type='submit']")
        b.wait_for("document.body.innerText.includes('Sign in required')")
        body_text = b.evaluate("document.body.innerText")
        self.assertIn("Unconfirmed schedule update", body_text)
        self.assertIn("may already have committed", body_text)
        self.assertNotIn("Nothing was saved", body_text)
        self.assertEqual(b.exceptions, [])
        self.assertEqual(b.console_errors, [])

    def _login_and_create(self, username: str, hostname: str) -> str:
        b = self.browser
        b.navigate(f"{self.origin}/")
        b.wait_for("Boolean(document.querySelector('#login-form'))")
        self._set_input("#login-username", username)
        self._set_input("#login-password", "correct-test-pass")
        self._click("#login-form button[type='submit']")
        b.wait_for(f"document.querySelector('#current-actor')?.textContent === {json.dumps(username)}")
        b.evaluate("window.location.hash = '#/sites/add'")
        b.wait_for("Boolean(document.querySelector('#add-hostname'))")
        self._set_input("#add-hostname", hostname)
        self._click("form button[type='submit']")
        b.wait_for("window.location.hash.startsWith('#/sites/') && window.location.hash !== '#/sites/add'")
        m = re.match(r"^#/sites/([0-9a-f-]{36})$", b.evaluate("window.location.hash"))
        self.assertIsNotNone(m)
        return m.group(1)

    def test_logout_uncertain_5xx_preserves_csrf_and_recovers(self) -> None:
        b = self.browser
        self._login_and_create("admin", "logout-check.com")

        # 503 on logout must NOT sign out UI or clear CSRF
        self.state.fail_next_logout_status = 503
        self._click("#logout-btn")
        b.wait_for("document.body.innerText.includes('Sign-out could not be confirmed')")
        self.assertIn("session on the server may still be active", b.evaluate("document.body.innerText"))
        self.assertIsNone(b.evaluate("document.querySelector('#login-form')"))

        # Check session confirms still active and keeps user informed
        self._click("#check-session-btn")
        b.wait_for("document.body.innerText.includes('server session is still active')")

        # Retry sign out succeeds using preserved CSRF token
        self._click("#retry-logout-btn")
        b.wait_for("Boolean(document.querySelector('#login-form'))")
        self.assertIn("You have signed out.", b.evaluate("document.body.innerText"))
        self.assertEqual(b.exceptions, [])
        self.assertEqual(b.console_errors, [])

    def test_pre_store_refusals_and_malformed_2xx_preserve_uncertainty(self) -> None:
        b = self.browser
        site_id = self._login_and_create("admin", "prestore.com")
        b.evaluate(f"window.location.hash = '#/sites/{site_id}/edit'")
        b.wait_for("Boolean(document.querySelector('#edit-sched-tls'))")

        # First: malformed 200 payload (invalid site_id + rev 0) stays uncertain, never claimed saved
        self.state.next_schedule_2xx_override = {"site": {"site_id": "not-a-uuid", "revision": 0}}
        self._set_input("#edit-sched-tls", "7 * * * *")
        self._click("form button[type='submit']")
        b.wait_for("document.body.innerText.includes('Unconfirmed schedule update')")
        self.assertIn("malformed or mismatched site payload", b.evaluate("document.body.innerText"))
        self.assertEqual(b.evaluate("window.location.hash"), f"#/sites/{site_id}/edit")

        # Second: dropped committed response followed by 400/404/413/415 pre-store refusals
        # MUST keep uncertainty and exact retry bytes on every refusal
        self.state.recorded_schedule_bodies.clear()
        self.state.drop_next_schedule_response = True
        self._click("form button[type='submit']")
        b.wait_for("document.body.innerText.includes('unreadable response')")

        self.state.next_schedule_refusal_queue = [
            (400, "bad_host"),
            (404, "not_found"),
            (413, "body_too_large"),
            (415, "unsupported_media_type"),
        ]
        for code in (400, 404, 413, 415):
            self._click("form button[type='submit']")
            b.wait_for(f"document.body.innerText.includes('Simulated pre-store refusal ({code})')")
            txt = b.evaluate("document.body.innerText")
            self.assertIn("Unconfirmed schedule update", txt)
            self.assertIn("Retry exact save request", txt)

        # Final retry reaches replay table with exact identical bytes -> 200 duplicate
        self._click("form button[type='submit']")
        b.wait_for(f"window.location.hash === '#/sites/{site_id}'")
        b.wait_for("document.body.innerText.includes('Schedule update already saved')")
        self.assertEqual(len(self.state.recorded_schedule_bodies), 6)
        self.assertEqual(len(set(self.state.recorded_schedule_bodies)), 1)
        self.assertEqual(b.exceptions, [])
        self.assertEqual(b.console_errors, [])

    def test_actor_isolation_same_actor_recovery_and_late_response_guard(self) -> None:
        b = self.browser
        site_id = self._login_and_create("admin", "actors.com")
        b.evaluate(f"window.location.hash = '#/sites/{site_id}/edit'")
        b.wait_for("Boolean(document.querySelector('#edit-sched-tls'))")

        # admin creates an unresolved attempt
        self.state.recorded_schedule_bodies.clear()
        self.state.drop_next_schedule_response = True
        self._set_input("#edit-sched-tls", "12 * * * *")
        self._click("form button[type='submit']")
        b.wait_for("document.body.innerText.includes('Unconfirmed schedule update')")
        admin_body = self.state.recorded_schedule_bodies[-1]

        # Logout admin -> login secondadmin -> open same site edit: must NOT see admin's attempt
        self._click("#logout-btn")
        b.wait_for("Boolean(document.querySelector('#login-form'))")
        self._set_input("#login-username", "secondadmin")
        self._set_input("#login-password", "correct-test-pass")
        self._click("#login-form button[type='submit']")
        b.wait_for("document.querySelector('#current-actor')?.textContent === 'secondadmin'")
        b.evaluate(f"window.location.hash = '#/sites/{site_id}/edit'")
        b.wait_for("Boolean(document.querySelector('#edit-sched-tls'))")
        sec_text = b.evaluate("document.body.innerText")
        self.assertNotIn("Unconfirmed schedule update", sec_text)
        self.assertNotIn("Retry exact save request", sec_text)
        self.assertEqual(b.evaluate("document.querySelector('#edit-sched-tls').value"), "12 * * * *")

        # Logout secondadmin -> login admin again -> same-actor unresolved attempt preserved & retries cleanly
        self._click("#logout-btn")
        b.wait_for("Boolean(document.querySelector('#login-form'))")
        self._set_input("#login-username", "admin")
        self._set_input("#login-password", "correct-test-pass")
        self._click("#login-form button[type='submit']")
        b.wait_for("document.querySelector('#current-actor')?.textContent === 'admin'")
        b.evaluate(f"window.location.hash = '#/sites/{site_id}/edit'")
        b.wait_for("document.body.innerText.includes('Unconfirmed schedule update')")
        self._click("form button[type='submit']")
        b.wait_for(f"window.location.hash === '#/sites/{site_id}'")
        b.wait_for("document.body.innerText.includes('Schedule update already saved')")
        self.assertEqual(self.state.recorded_schedule_bodies[-1], admin_body)

        # Late-response guard: hold admin's in-flight save, switch to secondadmin, release old response
        b.evaluate(f"window.location.hash = '#/sites/{site_id}/edit'")
        b.wait_for("Boolean(document.querySelector('#edit-sched-tls'))")
        hold = threading.Event()
        in_flight = threading.Event()
        self.state.hold_next_schedule_event = hold
        self.state.schedule_in_flight_event = in_flight
        self._set_input("#edit-sched-tls", "25 * * * *")
        self._click("form button[type='submit']")
        self.assertTrue(in_flight.wait(timeout=5.0), "Expected schedule save in flight")

        # Logout admin and sign in as secondadmin while admin's PUT is still pending
        self._click("#logout-btn")
        b.wait_for("Boolean(document.querySelector('#login-form'))")
        self._set_input("#login-username", "secondadmin")
        self._set_input("#login-password", "correct-test-pass")
        self._click("#login-form button[type='submit']")
        b.wait_for("document.querySelector('#current-actor')?.textContent === 'secondadmin'")
        b.evaluate("window.location.hash = '#/dashboard'")
        b.wait_for("document.querySelector('#page-title')?.textContent === 'Dashboard'")

        # Release admin's old response: secondadmin's Dashboard must NOT be hijacked or flashed
        hold.set()
        b.evaluate("new Promise(r => setTimeout(r, 300))")
        self.assertEqual(b.evaluate("window.location.hash"), "#/dashboard")
        self.assertEqual(b.evaluate("document.querySelector('#page-title')?.textContent"), "Dashboard")
        self.assertNotIn("Saved schedules", b.evaluate("document.body.innerText"))
        self.assertEqual(b.exceptions, [])
        self.assertEqual(b.console_errors, [])

    def test_malformed_2xx_auth_nonbool_caps_and_idna_create_vs_mismatch(self) -> None:
        b = self.browser
        b.navigate(f"{self.origin}/")
        b.wait_for("Boolean(document.querySelector('#login-form'))")

        # 1. Malformed 2xx /auth/login missing csrf_token must NOT advance
        self.state.next_login_2xx_override = {"user": {"username": "admin"}}
        self._set_input("#login-username", "admin")
        self._set_input("#login-password", "correct-test-pass")
        self._click("#login-form button[type='submit']")
        b.wait_for("document.body.innerText.includes('malformed sign-in response')")
        self.assertIsNotNone(b.evaluate("document.querySelector('#login-form')"))

        # 2. Malformed 2xx /auth/me missing user.username must stay on sign-in with error, zero exceptions
        self.state.next_auth_me_2xx_override = {"user": {}, "csrf_token": "tok123"}
        self._set_input("#login-username", "admin")
        self._set_input("#login-password", "correct-test-pass")
        self._click("#login-form button[type='submit']")
        b.wait_for("document.body.innerText.includes('malformed session response')")
        self.assertIsNotNone(b.evaluate("document.querySelector('#login-form')"))

        # 3. Non-boolean capability flag renders explicitly as unknown (never coerced to true/false)
        self.state.capabilities_override = {
            "monitoring_active": "false",
            "delivery": False,
            "hostname_activation": None,
            "purge": False,
        }
        self._set_input("#login-username", "admin")
        self._set_input("#login-password", "correct-test-pass")
        self._click("#login-form button[type='submit']")
        b.wait_for("document.querySelector('#page-title')?.textContent === 'Dashboard'")
        dash = b.evaluate("document.body.innerText")
        self.assertIn("Monitoring runner: unknown", dash)
        self.assertIn("Hostname activation: unknown", dash)
        self.assertIn("Alert delivery: not yet active", dash)

        # 4. Unicode create normalized server-side via IDNA2003 is accepted cleanly
        b.evaluate("window.location.hash = '#/sites/add'")
        b.wait_for("Boolean(document.querySelector('#add-hostname'))")
        self._set_input("#add-hostname", "bücher.example")
        self._click("form button[type='submit']")
        b.wait_for("window.location.hash.startsWith('#/sites/') && window.location.hash !== '#/sites/add'")
        site_id = re.match(r"^#/sites/([0-9a-f-]{36})$", b.evaluate("window.location.hash")).group(1)
        b.wait_for("document.querySelector('#page-title')?.textContent === 'xn--bcher-kva.example'")

        # 5. Existing-site mutation returning mismatched hostname stays uncertain, never claimed saved
        b.evaluate(f"window.location.hash = '#/sites/{site_id}/edit'")
        b.wait_for("Boolean(document.querySelector('#edit-sched-tls'))")
        mismatched = json.loads(json.dumps(self.state.sites[site_id]))
        mismatched["hostname"] = "other-host.example"
        self.state.next_schedule_2xx_override = {"site": mismatched}
        self._set_input("#edit-sched-tls", "9 * * * *")
        self._click("form button[type='submit']")
        b.wait_for("document.body.innerText.includes('Unconfirmed schedule update')")
        self.assertIn("malformed or mismatched site payload", b.evaluate("document.body.innerText"))
        self.assertEqual(b.exceptions, [])
        self.assertEqual(b.console_errors, [])
