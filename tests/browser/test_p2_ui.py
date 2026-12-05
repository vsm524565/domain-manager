"""Offline P2a static and headless Chrome browser regression tests.

Tests the Domain Manager P2a frontend strictly against docs/api-contract.md §6
using an offline loopback fake-contract server (zero outbound network, zero
real Telegram sends, zero preview state writes).
"""

from __future__ import annotations

import json
import os
import pathlib
import unittest

from tests.browser.cdp_client import HeadlessBrowser, find_browser
from tests.browser.mock_p2_server import (
    SECRET_CHAT_CANARY,
    SECRET_TOKEN_CANARY,
    start_p2_mock_server,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
FRONTEND_DIR = REPO_ROOT / "frontend"
BROWSER_BIN = find_browser()


class P2FrontendStaticTests(unittest.TestCase):
    def test_p2_api_paths_and_enums_match_canonical_contract(self) -> None:
        api_src = (FRONTEND_DIR / "js" / "api-client.js").read_text(encoding="utf-8")
        val_src = (FRONTEND_DIR / "js" / "validators.js").read_text(encoding="utf-8")
        notif_src = (FRONTEND_DIR / "js" / "views-notifications.js").read_text(encoding="utf-8")

        for expected in ("/runtime", "/status", "/results", "/incidents", "/channels", "/notifications"):
            self.assertIn(expected, api_src)
        self.assertNotIn("Idempotency-Key", api_src)
        self.assertNotIn("Idempotency-Key", notif_src)
        self.assertIn("send_test", notif_src)
        for enum_val in ("pending", "sending", "sent", "retrying", "unknown", "dead", "suppressed"):
            self.assertIn(f"'{enum_val}'", val_src)
        for comp_state in ("alive", "stale", "unavailable", "clock_skew"):
            self.assertIn(f"'{comp_state}'", val_src)
        for fresh_val in ("fresh", "pending", "stale", "future", "unavailable", "disabled", "stopped", "unsupported"):
            self.assertIn(f"'{fresh_val}'", val_src)


@unittest.skipUnless(BROWSER_BIN, "headless Chrome/Chromium not installed")
class BrowserP2FlowTests(unittest.TestCase):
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

    def _login(self, username: str = "admin", password: str = "correct-test-pass") -> None:
        b = self.browser
        b.navigate(f"{self.origin}/")
        b.wait_for("Boolean(document.querySelector('#login-form'))")
        self._set_input("#login-username", username)
        self._set_input("#login-password", password)
        self._click("#login-form button[type='submit']")
        b.wait_for(f"document.querySelector('#current-actor')?.textContent === {json.dumps(username)}")

    def _maybe_shot(self, filename: str) -> None:
        shot_dir = os.environ.get("DM_SAVE_P2_SHOTS")
        if not shot_dir:
            return
        out = pathlib.Path(shot_dir)
        out.mkdir(parents=True, exist_ok=True)
        self.browser.capture_screenshot(str(out / filename))

    def test_failure_incident_queued_confirmed_unknown_and_recovery(self) -> None:
        b = self.browser
        site = self.state.create_site("example.com", "Europe/London")
        sid = site["site_id"]

        self._login()
        b.wait_for("document.querySelector('#page-title')?.textContent === 'Dashboard'")

        # Zero observations yet -> MUST NOT fabricate green OK for site
        dash0 = b.evaluate("document.body.innerText")
        self.assertIn("Pending (awaiting fresh run)", dash0)
        self.assertIn("Mail DNS: unsupported", dash0)
        self.assertIn("Domain registration: unsupported", dash0)

        # 1st HTTPS failure -> no incident yet; 2nd HTTPS failure -> opens incident + queues notification
        self.state.record_check_result(sid, "dns", "ok", "ok", {"a": 1, "aaaa": 0}, latency_ms=25)
        self.state.record_check_result(sid, "http", "ok", "ok", {"status": 301}, latency_ms=42)
        self.state.record_check_result(sid, "tls", "ok", "expires_soon", {"days_left": 9, "warning": True}, latency_ms=88)
        self.state.record_check_result(sid, "https", "fail", "http_status", {"status": 503, "redirects": 0}, latency_ms=210)
        self.assertEqual(len(self.state.incidents), 0)
        self.state.record_check_result(sid, "https", "fail", "http_status", {"status": 503, "redirects": 0}, latency_ms=195)
        self.assertEqual(len(self.state.incidents), 1)
        self.assertEqual(len(self.state.notifications), 1)
        open_notif_id = self.state.notifications[0]["notification_id"]

        # Reload Dashboard -> shows open incident + queued (pending) notification
        b.evaluate("document.querySelector('#reload-view-btn').click()")
        b.wait_for("document.body.innerText.includes('1 open incident')")
        dash1 = b.evaluate("document.body.innerText")
        self.assertIn("Queued (pending)", dash1)
        self.assertIn("http_status", dash1)
        self._maybe_shot("dm-p2-dashboard.png")

        # Site checks view -> explicit unsupported P2b checks, TLS warning, HTTPS fail + open incident
        b.evaluate(f"window.location.hash = '#/sites/{sid}/checks'")
        b.wait_for("document.querySelector('#page-title')?.textContent.includes('Checks & results')")
        chk_text = b.evaluate("document.body.innerText")
        self.assertIn("Unsupported (P2b)", chk_text)
        self.assertIn("OK · TLS warning", chk_text)
        self.assertIn("Fail (http_status)", chk_text)
        self.assertIn("Open incident (http_status)", chk_text)
        self.assertIn("9d remaining", chk_text)
        self._maybe_shot("dm-p2-site-checks.png")

        # Advance open notification to confirmed sent, and add an unknown possible_duplicate record
        self.state.set_notification_state(open_notif_id, "sent", "ok", attempts=1)
        unk = self.state.queue_notification("incident", "opened", self.state.primary_channel_id, self.state.incidents[0]["incident_id"], sid)
        self.state.set_notification_state(unk["notification_id"], "unknown", "timeout", attempts=2, possible_duplicate=True)

        b.evaluate("window.location.hash = '#/notifications'")
        b.wait_for("document.querySelector('#page-title')?.textContent === 'Notifications & Channels'")
        nt_text = b.evaluate("document.body.innerText")
        self.assertIn("Confirmed sent", nt_text)
        self.assertIn("Unknown (may have been transmitted)", nt_text)
        self.assertIn("Possible duplicate", nt_text)
        self.assertIn("***7890", nt_text)
        self._maybe_shot("dm-p2-notifications.png")

        # Open unknown notification detail -> never says "not sent"
        b.evaluate(f"window.location.hash = '#/notifications/{unk['notification_id']}'")
        b.wait_for("document.body.innerText.includes('Current state: unknown')")
        det_text = b.evaluate("document.body.innerText")
        self.assertIn("Never treated as \"not sent\"", det_text)
        self.assertIn("Yes (retried after unknown outcome)", det_text)

        # Recovery: 1 OK resolves incident as recovered
        self.state.record_check_result(sid, "https", "ok", "ok", {"status": 200, "redirects": 0}, latency_ms=110)
        b.evaluate("window.location.hash = '#/incidents?state=resolved'")
        b.wait_for("document.body.innerText.includes('Resolved · recovered')")
        self._maybe_shot("dm-p2-incidents.png")

        self.assertFalse(b.evaluate("document.documentElement.scrollWidth > window.innerWidth"))
        self.assertEqual(b.exceptions, [])
        self.assertEqual(b.console_errors, [])

    def test_explicit_test_send_202_queued_poll_exact_retry_and_actor_isolation(self) -> None:
        b = self.browser
        cid = self.state.primary_channel_id
        self._login("admin", "correct-test-pass")
        b.evaluate("window.location.hash = '#/notifications'")
        b.wait_for(f"Boolean(document.querySelector('[data-channel-id=\"{cid}\"]'))")

        # Open explicit test panel -> button disabled until checkbox confirmed
        self._click(f"[data-channel-id='{cid}'] [data-action='open-test-panel']")
        b.wait_for(f"Boolean(document.querySelector('#submit-test-{cid}'))")
        self.assertTrue(b.evaluate(f"document.querySelector('#submit-test-{cid}').disabled"))
        self._click(f"#confirm-test-{cid}")
        b.wait_for(f"!document.querySelector('#submit-test-{cid}').disabled")

        # Inject dropped committed 202 response on test send -> stays uncertain
        self.state.recorded_test_bodies.clear()
        self.state.drop_next_test_response = True
        self._click(f"#submit-test-{cid}")
        b.wait_for("document.body.innerText.includes('Unconfirmed test notification request')")
        self.assertIn("Retry exact test request", b.evaluate("document.body.innerText"))

        # Pre-store 403 refusal during retry must preserve uncertainty
        self.state.next_test_refusal_queue.append((403, "csrf_failed"))
        self._click(f"#submit-test-{cid}")
        b.wait_for("document.body.innerText.includes('Simulated test refusal (403)')")
        self.assertIn("Retry exact test request", b.evaluate("document.body.innerText"))
        self.assertEqual(len(self.state.recorded_test_bodies), 2)
        self.assertEqual(self.state.recorded_test_bodies[0], self.state.recorded_test_bodies[1])

        # Switch actor admin -> operator: operator MUST NOT see or resend admin's unconfirmed test
        self._click("#logout-btn")
        b.wait_for("Boolean(document.querySelector('#login-form'))")
        self._set_input("#login-username", "operator")
        self._set_input("#login-password", "operator-test-pass")
        self._click("#login-form button[type='submit']")
        b.wait_for("document.querySelector('#current-actor')?.textContent === 'operator'")
        b.evaluate("window.location.hash = '#/notifications'")
        b.wait_for(f"Boolean(document.querySelector('[data-channel-id=\"{cid}\"]'))")
        self.assertNotIn("Retry exact test request", b.evaluate("document.body.innerText"))

        # Switch back to admin -> admin recovers exact retry -> 202 Idempotent-Replay (QUEUED, not sent!)
        self._click("#logout-btn")
        b.wait_for("Boolean(document.querySelector('#login-form'))")
        self._set_input("#login-username", "admin")
        self._set_input("#login-password", "correct-test-pass")
        self._click("#login-form button[type='submit']")
        b.wait_for("document.querySelector('#current-actor')?.textContent === 'admin'")
        b.evaluate("window.location.hash = '#/notifications'")
        b.wait_for(f"Boolean(document.querySelector('#submit-test-{cid}'))")
        self.assertIn("Retry exact test request", b.evaluate("document.body.innerText"))
        self._click(f"#submit-test-{cid}")
        b.wait_for("Boolean(document.querySelector('#test-poll-box'))")

        poll_text = b.evaluate("document.querySelector('#test-poll-box').innerText")
        self.assertIn("Queued (pending)", poll_text)
        self.assertNotIn("Confirmed sent", poll_text)
        self.assertEqual(len(self.state.recorded_test_bodies), 3)
        self.assertEqual(self.state.recorded_test_bodies[0], self.state.recorded_test_bodies[2])
        # Verify exact payload body uses request_id + expected_revision + confirm: "send_test"
        sent_obj = json.loads(self.state.recorded_test_bodies[0].decode("utf-8"))
        self.assertEqual(sent_obj["confirm"], "send_test")
        self.assertEqual(sent_obj["expected_revision"], 1)
        self.assertIn("request_id", sent_obj)

        # Advance test notification to confirmed sent -> Refresh updates live status box
        test_notif_id = self.state.notifications[0]["notification_id"]
        self.state.set_notification_state(test_notif_id, "sent", "ok", attempts=1)
        self._click("#refresh-test-status-btn")
        b.wait_for("document.querySelector('#test-poll-box').innerText.includes('Confirmed sent')")

        # Channel disable via exact-byte retry + verify test send disabled while channel disabled
        self.state.recorded_channel_bodies.clear()
        self.state.drop_next_channel_response = True
        self._click(f"[data-channel-id='{cid}'] [data-action='toggle-channel']")
        b.wait_for("document.body.innerText.includes('Retry exact disable')")
        self._click(f"[data-channel-id='{cid}'] [data-action='toggle-channel']")
        b.wait_for("document.body.innerText.includes('was already saved (rev 2)')")
        self.assertEqual(len(self.state.recorded_channel_bodies), 2)
        self.assertEqual(self.state.recorded_channel_bodies[0], self.state.recorded_channel_bodies[1])
        self.assertTrue(b.evaluate(f"document.querySelector('[data-channel-id=\"{cid}\"] [data-action=\"open-test-panel\"]').disabled"))

        self.assertEqual(b.exceptions, [])
        self.assertEqual(b.console_errors, [])

    def test_stop_suppression_unknown_cancel_inflight_and_restore_fresh_generation(self) -> None:
        b = self.browser
        site = self.state.create_site("stop-demo.com", "UTC")
        sid = site["site_id"]
        cid = self.state.primary_channel_id

        # Open an incident (creates pending notification #1)
        self.state.record_check_result(sid, "https", "fail", "connect_failed", {})
        self.state.record_check_result(sid, "https", "fail", "connect_failed", {})
        inc_id = self.state.incidents[0]["incident_id"]
        pending_id = self.state.notifications[0]["notification_id"]
        # Add an unknown notification (#2) and an in-flight sending notification (#3)
        unk = self.state.queue_notification("incident", "opened", cid, inc_id, sid)
        self.state.set_notification_state(unk["notification_id"], "unknown", "timeout", attempts=1)
        inflight = self.state.queue_notification("incident", "opened", cid, inc_id, sid)
        self.state.set_notification_state(inflight["notification_id"], "sending", "ok", attempts=1)

        self._login()
        b.evaluate(f"window.location.hash = '#/sites/{sid}/stop'")
        b.wait_for("Boolean(document.querySelector('#stop-confirm-hostname'))")

        stop_copy = b.evaluate("document.body.innerText")
        self.assertIn("site_stopped", stop_copy)
        self.assertIn("unknown notification is cancelled while retaining uncertainty", stop_copy)
        self.assertIn("cannot be recalled", stop_copy)

        self._set_input("#stop-confirm-hostname", "stop-demo.com")
        self._click("#stop-submit-btn")
        b.wait_for(f"window.location.hash === '#/history?site={sid}'")

        # Check notifications outbox after stop
        b.evaluate("window.location.hash = '#/notifications'")
        b.wait_for("document.body.innerText.includes('Suppressed (never handed off)')")
        nt_text = b.evaluate("document.body.innerText")
        self.assertIn("Suppressed (never handed off)", nt_text)
        self.assertIn("Retry cancelled", nt_text)
        self.assertIn("Sending (in-flight)", nt_text)
        self.assertEqual(next(n for n in self.state.notifications if n["notification_id"] == pending_id)["state"], "suppressed")
        self.assertEqual(next(n for n in self.state.notifications if n["notification_id"] == unk["notification_id"])["state"], "unknown")
        self.assertTrue(next(n for n in self.state.notifications if n["notification_id"] == unk["notification_id"])["retry_cancelled"])
        self.assertEqual(next(n for n in self.state.notifications if n["notification_id"] == inflight["notification_id"])["state"], "sending")

        # Check incident resolved as site_stopped
        b.evaluate(f"window.location.hash = '#/incidents?state=resolved&site={sid}'")
        b.wait_for("document.body.innerText.includes('Resolved · site stopped')")

        # Restore -> generation 2 has NO current observation (pending) until fresh run,
        # while /results still holds gen-1 historical observations and suppressed notifications stay suppressed
        b.evaluate(f"window.location.hash = '#/sites/{sid}/restore'")
        b.wait_for("document.body.innerText.includes('new generation')")
        self._click("form button[type='submit']")
        b.wait_for(f"window.location.hash === '#/sites/{sid}'")
        b.evaluate(f"window.location.hash = '#/sites/{sid}/checks'")
        b.wait_for("document.body.innerText.includes('Site generation 2')")
        gen2_text = b.evaluate("document.body.innerText")
        self.assertIn("Pending (awaiting fresh run)", gen2_text)
        self.assertIn("None recorded for current generation", gen2_text)
        self.assertIn("connect_failed", gen2_text)  # gen-1 history retained in /results
        self.assertEqual(b.evaluate("document.querySelectorAll('.chip.ok').length"), 0)
        self.assertEqual(next(n for n in self.state.notifications if n["notification_id"] == pending_id)["state"], "suppressed")

        self.assertEqual(b.exceptions, [])
        self.assertEqual(b.console_errors, [])

    def test_heartbeat_freshness_provider_isolation_malformed_and_no_secrets(self) -> None:
        b = self.browser
        site = self.state.create_site("healthy-target.com", "UTC")
        sid = site["site_id"]
        cid = self.state.primary_channel_id
        for chk, det in (("dns", {"a": 1, "aaaa": 0}), ("https", {"status": 200, "redirects": 0}), ("tls", {"days_left": 60, "warning": False}), ("http", {"status": 301})):
            self.state.record_check_result(sid, chk, "ok", "ok", det)

        # Provider failure isolation: channel needs_attention + dead delivery, while site checks are all OK
        dead_n = self.state.queue_notification("test", "test", cid)
        self.state.set_notification_state(dead_n["notification_id"], "dead", "unauthorized", attempts=1, mark_channel_attention=True)

        self._login()
        b.wait_for("document.body.innerText.includes('4 fresh checks OK')")
        dash_ok = b.evaluate("document.body.innerText")
        self.assertIn("4 fresh checks OK", dash_ok)
        self.assertIn("1 channel needs attention", dash_ok)
        self.assertIn("Refused / exhausted (dead)", dash_ok)

        # Boundary freshness: age -5s and 58s are still alive (with conservative 1s expiry margin)
        self.state.components["scheduler"]["age_seconds"] = -5
        self.state.components["checker"]["age_seconds"] = 58
        b.evaluate("document.querySelector('#reload-view-btn').click()")
        b.wait_for("document.body.innerText.includes('Alive (-5s)')")
        self.assertIn("Alive (58s)", b.evaluate("document.body.innerText"))

        # Stale heartbeat (65s) even if server claims "alive" -> UI downgrades to stale and withdraws live health claims
        self.state.components["checker"]["state"] = "alive"
        self.state.components["checker"]["age_seconds"] = 65
        b.evaluate("document.querySelector('#reload-view-btn').click()")
        b.wait_for("document.body.innerText.includes('Monitoring engine heartbeat not fresh')")
        stale_text = b.evaluate("document.body.innerText")
        self.assertIn("Health unknown (engine not fresh)", stale_text)
        self.assertIn("Stale (65s)", stale_text)

        # Future clock skew (-10s) -> also withdraws live health claims
        self.state.components["checker"]["state"] = "clock_skew"
        self.state.components["checker"]["age_seconds"] = -10
        b.evaluate("document.querySelector('#reload-view-btn').click()")
        b.wait_for("document.body.innerText.includes('Clock skew (-10s)')")

        # Malformed 2xx /runtime -> explicit unreadable warning, never pretends healthy
        self.state.runtime_override = {"monitoring_enabled": "yes", "components": {}}
        b.evaluate("document.querySelector('#reload-view-btn').click()")
        b.wait_for("document.body.innerText.includes('Runtime status unreadable')")
        self.state.runtime_override = None

        # Malformed 2xx /sites/{id}/status -> explicit warning on site checks view
        self.state.components["checker"] = {"state": "alive", "last_beat": "2026-12-05T20:00:00Z", "age_seconds": 3}
        self.state.next_status_override = {"site_id": sid, "state": "active", "generation": 0, "checks": {}}
        b.evaluate(f"window.location.hash = '#/sites/{sid}/checks'")
        b.wait_for("document.body.innerText.includes('Site check status unreadable or unavailable')")

        # Verify ZERO secret tokens or full chat IDs appear anywhere in DOM across views
        for route in ("#/dashboard", "#/notifications", f"#/notifications/{dead_n['notification_id']}", f"#/sites/{sid}/checks"):
            b.evaluate(f"window.location.hash = {json.dumps(route)}")
            b.wait_for("Boolean(document.querySelector('#page-title'))")
            html_dump = b.evaluate("document.documentElement.outerHTML")
            self.assertNotIn(SECRET_TOKEN_CANARY, html_dump)
            self.assertNotIn(SECRET_CHAT_CANARY, html_dump)

        self.assertEqual(b.exceptions, [])
        self.assertEqual(b.console_errors, [])

    def test_per_check_freshness_enums_historical_retention_and_worker_failure(self) -> None:
        b = self.browser
        site = self.state.create_site("freshness-demo.com", "UTC")
        sid = site["site_id"]
        for chk, det in (
            ("dns", {"a": 1, "aaaa": 0}),
            ("https", {"status": 200, "redirects": 0}),
            ("tls", {"days_left": 60, "warning": False}),
            ("http", {"status": 301}),
        ):
            self.state.record_check_result(sid, chk, "ok", "ok", det)

        self._login()
        b.wait_for("document.body.innerText.includes('4 fresh checks OK')")

        # 1. Newer queued job (pending) & missed slot (stale) & clock skew (future)
        # even with prior successful last_result MUST NOT display green for those checks
        self.state.check_freshness_overrides[(sid, "https")] = "pending"
        self.state.check_freshness_overrides[(sid, "dns")] = "stale"
        self.state.check_freshness_overrides[(sid, "tls")] = "future"
        b.evaluate("document.querySelector('#reload-view-btn').click()")
        b.wait_for("document.body.innerText.includes('2 check stale/unavailable')")

        b.evaluate(f"window.location.hash = '#/sites/{sid}/checks'")
        b.wait_for("document.body.innerText.includes('Stale (overdue)')")
        chk_text = b.evaluate("document.body.innerText")
        self.assertIn("Pending (awaiting fresh run)", chk_text)
        self.assertIn("Stale (overdue)", chk_text)
        self.assertIn("Future (clock skew)", chk_text)
        self.assertIn("Historical last result (not current)", chk_text)
        # Only http remains fresh -> exactly 1 green .chip.ok on the checks page
        self.assertEqual(b.evaluate("document.querySelectorAll('.check-card .chip.ok').length"), 1)
        self.assertEqual(b.evaluate("document.querySelectorAll('[data-check=\"https\"] .chip.ok').length"), 0)
        self.assertEqual(b.evaluate("document.querySelectorAll('[data-check=\"dns\"] .chip.ok').length"), 0)
        self.assertEqual(b.evaluate("document.querySelectorAll('[data-check=\"tls\"] .chip.ok').length"), 0)

        # 2. Failed worker step marks checker unavailable -> withdraws freshness & next_run=null
        # ZERO green .chip.ok anywhere on checks page despite historical ok rows in /results
        self.state.check_freshness_overrides.clear()
        self.state.components["checker"] = {"state": "unavailable", "last_beat": None, "age_seconds": None}
        b.evaluate("document.querySelector('#reload-view-btn').click()")
        b.wait_for("document.body.innerText.includes('Unavailable (engine/worker down)')")
        unavail_text = b.evaluate("document.body.innerText")
        self.assertIn("Unavailable (paused / worker down)", unavail_text)
        self.assertIn("Historical last result (not current)", unavail_text)
        self.assertIn("ok (recorded)", unavail_text)
        self.assertEqual(b.evaluate("document.querySelectorAll('.chip.ok').length"), 0)

        # 3. Malformed status claiming freshness='fresh' with last_result=null is rejected
        self.state.components["checker"] = {"state": "alive", "last_beat": "2026-12-05T20:00:00Z", "age_seconds": 3}
        bad = self.state.site_status_payload(sid)
        bad["checks"]["https"]["freshness"] = "fresh"
        bad["checks"]["https"]["last_result"] = None
        self.state.next_status_override = bad
        b.evaluate("document.querySelector('#reload-view-btn').click()")
        b.wait_for("document.body.innerText.includes('Site check status unreadable or unavailable')")

        self.assertEqual(b.exceptions, [])
        self.assertEqual(b.console_errors, [])


if __name__ == "__main__":
    unittest.main()
