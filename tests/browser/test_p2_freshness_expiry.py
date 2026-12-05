"""Browser regressions for bounded runtime snapshot expiry & refresh failure.

Verifies performance.now() receipt + conservative 1s margin expiry at the 60s
heartbeat bound across topbar, Dashboard, Site Detail, Site Checks, and
Notifications — ensuring in-place status withdrawal preserves open credential
drafts, focus, and exact retry bytes, and that a failed refresh withdraws old
healthy claims instead of reusing them.
"""

from __future__ import annotations

import json
import pathlib
import unittest

from tests.browser.cdp_client import HeadlessBrowser, find_browser
from tests.browser.mock_p2_server import start_p2_mock_server

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
FRONTEND_DIR = REPO_ROOT / "frontend"
BROWSER_BIN = find_browser()

EXPIRY_TOKEN = "444444444:" + "Z" * 35
EXPIRY_CHAT = "-1007778885555"


@unittest.skipUnless(BROWSER_BIN, "headless Chrome/Chromium not installed")
class BrowserFreshnessExpiryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server, self.state, self.origin = start_p2_mock_server(FRONTEND_DIR)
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

    def _login(self) -> None:
        b = self.browser
        b.navigate(f"{self.origin}/")
        b.wait_for("Boolean(document.querySelector('#login-form'))")
        self._set_input("#login-username", "admin")
        self._set_input("#login-password", "correct-test-pass")
        self._click("#login-form button[type='submit']")
        b.wait_for("document.querySelector('#current-actor')?.textContent === 'admin'")

    def test_snapshot_expiry_withdraws_claims_in_place_across_dashboard_site_and_checks(self) -> None:
        b = self.browser
        site = self.state.create_site("expiry-demo.com", "UTC")
        sid = site["site_id"]
        for chk, det in (
            ("dns", {"a": 1, "aaaa": 0}),
            ("https", {"status": 200, "redirects": 0}),
            ("tls", {"days_left": 60, "warning": False}),
            ("http", {"status": 301}),
        ):
            self.state.record_check_result(sid, chk, "ok", "ok", det)

        # 58s age -> 1.0s left before 60s bound minus conservative 1s margin
        for comp in ("scheduler", "checker", "delivery"):
            self.state.components[comp]["age_seconds"] = 58

        self._login()
        b.wait_for("document.body.innerText.includes('4 fresh checks OK')")
        self.assertIn("Monitoring runner: active", b.evaluate("document.querySelector('#capability-bar').innerText"))

        # Without clicking reload, bounded timer expires in place after ~1s
        b.wait_for("document.body.innerText.includes('Runtime snapshot expired — live health unknown')", timeout=4.0)
        cap_text = b.evaluate("document.querySelector('#capability-bar').innerText")
        self.assertIn("Monitoring runner: unknown", cap_text)
        self.assertIn("Alert delivery: unknown", cap_text)
        self.assertIn("Runtime snapshot expired — reload", cap_text)
        self.assertNotIn("Monitoring runner: active", cap_text)
        self.assertIn("Health unknown (engine not fresh)", b.evaluate("document.body.innerText"))
        self.assertEqual(b.evaluate("document.querySelectorAll('.chip.ok').length"), 0)

        # Site Checks view: starts fresh at 58s, expires in place to zero .chip.ok + historical label
        b.evaluate(f"window.location.hash = '#/sites/{sid}/checks'")
        b.wait_for("document.querySelectorAll('.check-card .chip.ok').length === 4")
        b.wait_for("document.body.innerText.includes('Runtime snapshot expired — current health unknown')", timeout=4.0)
        self.assertEqual(b.evaluate("document.querySelectorAll('.chip.ok').length"), 0)
        self.assertIn("Historical last result (not current)", b.evaluate("document.body.innerText"))

        # Site Detail view: starts fresh at 58s, expires in place to zero .chip.ok
        b.evaluate(f"window.location.hash = '#/sites/{sid}'")
        b.wait_for("document.querySelectorAll('#site-detail-status-slot .chip.ok').length === 4")
        b.wait_for("document.querySelectorAll('#site-detail-status-slot .chip.ok').length === 0", timeout=4.0)
        self.assertIn("Runtime snapshot expired", b.evaluate("document.querySelector('#site-detail-status-slot').innerText"))

        # At checker age_seconds=60, conservative 1s margin withdraws engine/site health immediately on receipt
        # while scheduler/delivery at 58s still expire ~1s later
        self.state.components["checker"]["age_seconds"] = 60
        b.evaluate("window.location.hash = '#/dashboard'")
        b.wait_for("document.body.innerText.includes('Runtime snapshot expired — live health unknown')")
        self.assertEqual(b.evaluate("document.querySelectorAll('table .chip.ok').length"), 0)
        self.assertEqual(b.evaluate("document.querySelectorAll('[data-component=\"checker\"] .chip.ok').length"), 0)
        b.wait_for("document.querySelectorAll('.chip.ok').length === 0", timeout=4.0)

        self.assertEqual(b.exceptions, [])
        self.assertEqual(b.console_errors, [])

    def test_expiry_preserves_credential_draft_focus_exact_retry_and_refresh_failure_withdraws(self) -> None:
        b = self.browser
        site = self.state.create_site("refresh-fail.com", "UTC")
        sid = site["site_id"]
        for chk, det in (
            ("dns", {"a": 1, "aaaa": 0}),
            ("https", {"status": 200, "redirects": 0}),
            ("tls", {"days_left": 60, "warning": False}),
            ("http", {"status": 301}),
        ):
            self.state.record_check_result(sid, chk, "ok", "ok", det)

        # Delivery expires in ~1.2s (58s age) while operator has an open credential form + uncertain retry
        self.state.components["delivery"]["age_seconds"] = 58
        self._login()
        b.evaluate("window.location.hash = '#/notifications'")
        b.wait_for("Boolean(document.querySelector('#open-add-channel-btn'))")

        self._click("#open-add-channel-btn")
        b.wait_for("Boolean(document.querySelector('#add-channel-form'))")
        self._set_input("#add-channel-label", "Keep My Draft")
        self._set_input("#add-channel-token", EXPIRY_TOKEN)
        self._set_input("#add-channel-chat-id", EXPIRY_CHAT)

        # Drop committed 201 -> armed exact-byte retry; keep focus on #add-channel-label
        self.state.recorded_create_channel_bodies.clear()
        self.state.drop_next_create_channel_response = True
        self._click("#add-channel-submit-btn")
        b.wait_for("document.body.innerText.includes('Retry exact create request')")
        b.evaluate("document.querySelector('#add-channel-label').focus()")
        self.assertEqual(b.evaluate("document.activeElement?.id"), "add-channel-label")

        # Wait for delivery snapshot to expire IN PLACE while form is open and focused
        b.wait_for(
            "document.querySelector('#notif-delivery-banner-slot')?.innerText.includes('Delivery worker heartbeat snapshot expired')",
            timeout=4.0,
        )
        # Draft, password inputs, focus, and exact retry bytes MUST ALL survive intact!
        self.assertEqual(b.evaluate("document.querySelector('#add-channel-label').value"), "Keep My Draft")
        self.assertEqual(b.evaluate("document.querySelector('#add-channel-token').value"), EXPIRY_TOKEN)
        self.assertEqual(b.evaluate("document.querySelector('#add-channel-chat-id').value"), EXPIRY_CHAT)
        self.assertEqual(b.evaluate("document.activeElement?.id"), "add-channel-label")

        # Retry exact request sends exact original bytes -> 201 Idempotent-Replay: true
        self._click("#add-channel-submit-btn")
        b.wait_for("document.body.innerText.includes('was already created (disabled, rev 1)')")
        self.assertEqual(len(self.state.recorded_create_channel_bodies), 2)
        self.assertEqual(self.state.recorded_create_channel_bodies[0], self.state.recorded_create_channel_bodies[1])

        # Refresh failures (503, 404, 403, 401) withdraw operational claims (never reuse old healthy snapshot)
        for fail_status in (503, 404, 403, 401):
            self.state.runtime_error_status = None
            for comp in ("scheduler", "checker", "delivery"):
                self.state.components[comp]["age_seconds"] = 2
            b.evaluate("window.location.hash = '#/dashboard'")
            self._click("#reload-view-btn")
            b.wait_for("document.body.innerText.includes('4 fresh checks OK')")
            self.assertIn("Monitoring runner: active", b.evaluate("document.querySelector('#capability-bar').innerText"))
            self.assertIn("Alert delivery: active", b.evaluate("document.querySelector('#capability-bar').innerText"))

            self.state.runtime_error_status = fail_status
            self._click("#reload-view-btn")
            b.wait_for("document.querySelector('#capability-bar').innerText.includes('Monitoring runner: unknown')")
            b.wait_for("document.querySelectorAll('.chip.ok').length === 0")
            cap_fail = b.evaluate("document.querySelector('#capability-bar').innerText")
            self.assertIn("Alert delivery: unknown", cap_fail)
            self.assertIn("Hostname activation: not yet active", cap_fail)
            self.assertIn("Runtime status: unknown", cap_fail)
            self.assertNotIn("Monitoring runner: active", cap_fail)
            self.assertNotIn("Alert delivery: active", cap_fail)

        # Logout cancels timers cleanly without throwing
        self.state.runtime_error_status = None
        self._click("#logout-btn")
        b.wait_for("Boolean(document.querySelector('#login-form'))")
        b.evaluate("new Promise(r => setTimeout(r, 250))")
        self.assertEqual(b.exceptions, [])
        self.assertEqual(b.console_errors, [])


if __name__ == "__main__":
    unittest.main()
