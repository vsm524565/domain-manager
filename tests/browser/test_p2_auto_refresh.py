"""Offline browser regression tests for bounded status auto-refresh (P2a).

Verifies shared Off/5s/10s/20s (default 10s) + Refresh now controls:
- Status reads only (zero check-run/send mutations, schedules untouched)
- In-place DOM updates without full-page/route reload across views
- Preservation of open credential forms (DOM identity), focus, scroll, filters,
  and uncertain exact-byte retries across repeated refreshes
- Outage/503 withdrawal of live claims, visible error status, retained history,
  and automatic recovery on the next refresh cycle
- Single-flight non-overlapping polls, route-leave abort/fencing, Off stopping
  polling, and document.hidden pause + immediate refresh on return.
"""

from __future__ import annotations

import json
import os
import pathlib
import threading
import time
import unittest

from tests.browser.cdp_client import HeadlessBrowser, find_browser
from tests.browser.mock_p2_server import start_p2_mock_server
from tests.browser.mock_p2_state import SECRET_CHAT_CANARY, SECRET_TOKEN_CANARY

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
FRONTEND_DIR = REPO_ROOT / "frontend"
BROWSER_BIN = find_browser()


@unittest.skipUnless(BROWSER_BIN, "headless Chrome/Chromium not installed")
class BrowserAutoRefreshTests(unittest.TestCase):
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

    def _set_select(self, selector: str, value: str) -> None:
        self.browser.evaluate(
            f"""(() => {{
                const el = document.querySelector({json.dumps(selector)});
                if (!el) throw new Error('missing ' + {json.dumps(selector)});
                el.value = {json.dumps(value)};
                el.dispatchEvent(new Event('change', {{ bubbles: true }}));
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
        b.wait_for("document.querySelector('#page-title')?.textContent === 'Dashboard'")

    def _install_fast_poll_timers(self, scaled_ms: int = 180) -> None:
        """Compress 5s/10s/20s auto-refresh setTimeout delays in test only."""
        self.browser.evaluate(
            f"""(() => {{
                if (window.__origSetTimeout) return;
                window.__origSetTimeout = window.setTimeout.bind(window);
                window.setTimeout = (fn, ms, ...args) => {{
                    const delay = (typeof ms === 'number' && ms >= 4000 && ms <= 25000) ? {int(scaled_ms)} : ms;
                    return window.__origSetTimeout(fn, delay, ...args);
                }};
            }})()"""
        )

    def _maybe_shot(self, name: str) -> None:
        overflow = self.browser.evaluate("document.documentElement.scrollWidth > window.innerWidth")
        self.assertFalse(overflow, f"Horizontal overflow detected on {name}")
        out_dir = os.environ.get("DM_CAPTURE_SCREENSHOTS_DIR")
        if not out_dir:
            return
        dest = pathlib.Path(out_dir)
        dest.mkdir(parents=True, exist_ok=True)
        self.browser.evaluate("document.activeElement && document.activeElement.blur()")
        self.browser.capture_screenshot(str(dest / name))

    def test_controls_default_10s_advancing_results_in_place_and_zero_mutations(self) -> None:
        b = self.browser
        sid = self.state.create_site("example.com")["site_id"]
        nid = self.state.queue_notification("test", "test", self.state.primary_channel_id)["notification_id"]
        self._login()

        # Verify visible controls: Off / 5s / 10s (default) / 20s + Refresh now + status
        opts = b.evaluate("Array.from(document.querySelectorAll('#auto-refresh-select option')).map(o => [o.value, o.textContent])")
        self.assertEqual(opts, [["0", "Off"], ["5", "5s"], ["10", "10s"], ["20", "20s"]])
        self.assertEqual(b.evaluate("document.querySelector('#auto-refresh-select').value"), "10")
        self.assertEqual(b.evaluate("document.querySelector('#reload-view-btn').textContent"), "Refresh now")
        self.assertIn("UI every 10s", b.evaluate("document.querySelector('#auto-refresh-status').textContent"))
        self.assertIn("Pending (awaiting fresh run)", b.evaluate("document.body.innerText"))

        # Mark page lifetime and mutation baseline; auto-refresh must never reload page or mutate
        b.evaluate("window.__pageNonce = 'keep-alive-nonce'")
        mut_before = self.state.mutation_count
        self._install_fast_poll_timers(160)
        self._set_select("#auto-refresh-select", "5")
        self.assertIn("UI every 5s", b.evaluate("document.querySelector('#auto-refresh-status').textContent"))

        # Server observations advance pending -> fresh OK; Dashboard updates automatically in place
        self.state.record_check_result(sid, "dns", "ok", "ok", {"a": 1, "aaaa": 0})
        self.state.record_check_result(sid, "https", "ok", "ok", {"status": 200, "redirects": 0})
        b.wait_for("document.body.innerText.includes('2 fresh OK')", timeout=4.0)
        self.assertEqual(b.evaluate("window.__pageNonce"), "keep-alive-nonce")
        self.assertEqual(self.state.mutation_count, mut_before)
        self._maybe_shot("dm-p2-auto-refresh.png")

        # Site Checks view: filter element & selection preserved across in-place result arrival
        b.evaluate(f"window.location.hash = '#/sites/{sid}/checks'")
        b.wait_for("Boolean(document.querySelector('#results-check-filter'))")
        self._set_select("#results-check-filter", "https")
        b.evaluate("window.__filterRef = document.querySelector('#results-check-filter'); window.__filterRef.focus();")
        self.state.record_check_result(sid, "https", "fail", "http_status", {"status": 503, "redirects": 0})
        b.wait_for("document.body.innerText.includes('http_status')", timeout=4.0)
        self.assertTrue(b.evaluate("window.__filterRef === document.querySelector('#results-check-filter')"))
        self.assertEqual(b.evaluate("document.querySelector('#results-check-filter').value"), "https")
        self.assertTrue(b.evaluate("document.activeElement === window.__filterRef"))

        # Notifications view: pending -> confirmed sent advances in place
        b.evaluate("window.location.hash = '#/notifications'")
        b.wait_for("document.body.innerText.includes('Queued (pending)')")
        self.state.set_notification_state(nid, "sent", "ok")
        b.wait_for("document.body.innerText.includes('Confirmed sent')", timeout=4.0)
        self.assertEqual(self.state.mutation_count, mut_before)
        self.assertEqual(b.exceptions, [])
        self.assertEqual(b.console_errors, [])

    def test_open_credential_form_focus_scroll_and_uncertain_retry_preserved_across_refreshes(self) -> None:
        b = self.browser
        ch_id = self.state.primary_channel_id
        for i in range(16):
            n = self.state.queue_notification("test", "test", ch_id)
            if i > 0:
                self.state.set_notification_state(n["notification_id"], "sent", "ok")
        self._login()
        self._install_fast_poll_timers(180)
        self._set_select("#auto-refresh-select", "5")

        b.evaluate("window.location.hash = '#/notifications'")
        b.wait_for("Boolean(document.querySelector('#open-add-channel-btn'))")

        # Open Add form and trigger a dropped POST so uncertain exact-byte retry is armed
        self._click("#open-add-channel-btn")
        b.wait_for("Boolean(document.querySelector('#add-channel-form'))")
        self._set_input("#add-channel-label", "Backup Ops")
        self._set_input("#add-channel-token", "123456789:" + "A" * 35)
        self._set_input("#add-channel-chat-id", "-100444555666")
        with self.state.lock:
            self.state.drop_next_create_channel_response = True
        self._click("#add-channel-submit-btn")
        b.wait_for("document.querySelector('#add-channel-submit-btn')?.textContent === 'Retry exact create request'")

        # Also open Rotate form on existing channel, type secret draft, focus it, and scroll down
        rot_sel = f"#rotate-{ch_id}-token"
        self._click(f"[data-channel-id='{ch_id}'] [data-action='open-rotate-panel']")
        b.wait_for(f"Boolean(document.querySelector({json.dumps(rot_sel)}))")
        self._set_input(rot_sel, "987654:AARotateDraftPreserved")
        b.evaluate(f"""(() => {{
            window.__addFormRef = document.querySelector('#add-channel-form');
            window.__rotInputRef = document.querySelector({json.dumps(rot_sel)});
            window.scrollTo(0, 140);
            window.__rotInputRef.focus({{ preventScroll: true }});
        }})()""")
        scroll_before = b.evaluate("window.scrollY")

        # Mutate backend channel status & notification state, then wait for multiple in-place refreshes
        with self.state.lock:
            self.state.channels[ch_id]["needs_attention"] = True
            self.state.channels[ch_id]["backoff_until"] = "2026-12-06T00:00:00Z"
            self.state.notifications[0]["state"] = "sent"
            before_gets = self.state.runtime_get_count

        b.wait_for("document.body.innerText.includes('Needs attention (replace credentials)')", timeout=4.0)
        self._click("#reload-view-btn")
        b.wait_for("document.querySelector('#auto-refresh-status')?.textContent.includes('Updated')", timeout=4.0)
        time.sleep(0.35)
        self.assertGreaterEqual(self.state.runtime_get_count, before_gets + 2)

        # Verify Add form DOM identity, Rotate input DOM identity, draft value, focus, scroll
        self.assertTrue(b.evaluate("window.__addFormRef === document.querySelector('#add-channel-form')"))
        self.assertTrue(b.evaluate(f"window.__rotInputRef === document.querySelector({json.dumps(rot_sel)})"))
        self.assertEqual(b.evaluate(f"document.querySelector({json.dumps(rot_sel)}).value"), "987654:AARotateDraftPreserved")
        self.assertTrue(b.evaluate("document.activeElement === window.__rotInputRef"))
        if scroll_before > 0:
            self.assertGreater(b.evaluate("window.scrollY"), 0)

        # Retry armed Add channel -> exact byte-for-byte replay preserved across refreshes!
        self._click("#add-channel-submit-btn")
        b.wait_for("document.body.innerText.includes('Backup Ops')")
        self.assertEqual(len(self.state.recorded_create_channel_bodies), 2)
        self.assertEqual(
            self.state.recorded_create_channel_bodies[0],
            self.state.recorded_create_channel_bodies[1],
        )
        # Canary secrets never leaked into DOM
        dom_text = b.evaluate("document.body.innerText")
        self.assertNotIn(SECRET_TOKEN_CANARY, dom_text)
        self.assertNotIn(SECRET_CHAT_CANARY, dom_text)
        self.assertEqual(b.exceptions, [])
        self.assertEqual(b.console_errors, [])

    def test_outage_withdraws_live_claims_shows_error_retains_history_and_recovers(self) -> None:
        b = self.browser
        sid = self.state.create_site("example.com")["site_id"]
        self.state.record_check_result(sid, "dns", "ok", "ok", {"a": 2, "aaaa": 1})
        self._login()
        self._install_fast_poll_timers(220)
        self._set_select("#auto-refresh-select", "5")

        b.evaluate(f"window.location.hash = '#/sites/{sid}/checks'")
        b.wait_for("document.querySelectorAll('.chip.ok').length >= 1")

        # Inject 503 runtime outage -> auto-refresh withdraws live claims, shows error, retains history
        with self.state.lock:
            self.state.runtime_error_status = 503
        b.wait_for("document.querySelector('#auto-refresh-status')?.textContent.includes('Refresh failed')", timeout=4.0)
        self.assertTrue(b.evaluate("document.querySelector('#auto-refresh-status').classList.contains('refresh-error')"))
        self.assertIn("retrying in 5s", b.evaluate("document.querySelector('#auto-refresh-status').textContent"))
        self.assertEqual(b.evaluate("document.querySelectorAll('.chip.ok').length"), 0)
        body = b.evaluate("document.body.innerText")
        self.assertIn("Monitoring runner: unknown", body)
        self.assertIn("Historical check results", body)
        self.assertIn("ok", body)

        # Clear outage -> automatic retry on next interval recovers live status cleanly
        with self.state.lock:
            self.state.runtime_error_status = None
        b.wait_for("document.querySelectorAll('.chip.ok').length >= 1", timeout=4.0)
        b.wait_for("document.querySelector('#auto-refresh-status')?.textContent.includes('Updated')", timeout=4.0)
        self.assertFalse(b.evaluate("document.querySelector('#auto-refresh-status').classList.contains('refresh-error')"))
        self.assertIn("Monitoring runner: active", b.evaluate("document.body.innerText"))
        self.assertEqual(b.exceptions, [])
        self.assertEqual(b.console_errors, [])

    def test_no_overlap_navigation_abort_off_interval_and_hidden_tab_pause(self) -> None:
        b = self.browser
        self._login()
        self._install_fast_poll_timers(160)
        self._set_select("#auto-refresh-select", "5")

        # Hold /runtime in flight to verify single-flight non-overlapping polls
        hold = threading.Event()
        in_flight = threading.Event()
        with self.state.lock:
            self.state.hold_next_runtime_event = hold
            self.state.runtime_in_flight_event = in_flight

        self._click("#reload-view-btn")
        self.assertTrue(in_flight.wait(timeout=3.0), "expected /runtime poll to enter server")
        b.wait_for("document.querySelector('#auto-refresh-status')?.textContent.includes('Refreshing status')")
        # Allow both topbar + dashboard /runtime calls of this single refresh to arrive, then confirm no new tick overlaps
        time.sleep(0.15)
        with self.state.lock:
            count_during_hold = self.state.runtime_get_count
        time.sleep(0.45)  # >2 accelerated intervals while poll is still in flight
        with self.state.lock:
            self.assertEqual(
                self.state.runtime_get_count,
                count_during_hold,
                "overlapping auto-refresh poll started while previous poll was still in flight",
            )

        # Navigate away while old poll is held, then release -> late aborted response must not corrupt Incidents
        with self.state.lock:
            self.state.hold_next_runtime_event = None
            self.state.runtime_in_flight_event = None
        b.evaluate("window.location.hash = '#/incidents'")
        hold.set()
        b.wait_for("document.querySelector('#page-title')?.textContent === 'Incidents'", timeout=4.0)
        time.sleep(0.1)
        self.assertEqual(b.evaluate("document.querySelector('#page-title')?.textContent"), "Incidents")

        # Switching to Off stops periodic polling completely
        self._set_select("#auto-refresh-select", "0")
        self.assertIn("Auto-refresh off", b.evaluate("document.querySelector('#auto-refresh-status').textContent"))
        time.sleep(0.1)
        with self.state.lock:
            off_count = self.state.runtime_get_count
        time.sleep(0.45)
        with self.state.lock:
            self.assertEqual(self.state.runtime_get_count, off_count, "polling continued after selecting Off")

        # Switching to 5s and hiding tab pauses polling; becoming visible triggers immediate refresh
        self._set_select("#auto-refresh-select", "5")
        b.evaluate("""(() => {
            window.__fakeHidden = true;
            Object.defineProperty(document, 'hidden', { configurable: true, get: () => window.__fakeHidden });
            document.dispatchEvent(new Event('visibilitychange'));
        })()""")
        b.wait_for("document.querySelector('#auto-refresh-status')?.textContent.includes('Paused (tab hidden)')")
        time.sleep(0.1)
        with self.state.lock:
            hidden_count = self.state.runtime_get_count
        time.sleep(0.45)
        with self.state.lock:
            self.assertEqual(self.state.runtime_get_count, hidden_count, "polling continued while document.hidden=true")

        # Return to visible tab -> triggers immediate refresh
        b.evaluate("""(() => {
            window.__fakeHidden = false;
            document.dispatchEvent(new Event('visibilitychange'));
        })()""")
        b.wait_for("document.querySelector('#auto-refresh-status')?.textContent.includes('Updated')", timeout=4.0)
        with self.state.lock:
            self.assertGreater(self.state.runtime_get_count, hidden_count)
        self.assertEqual(b.exceptions, [])
        self.assertEqual(b.console_errors, [])

    def test_site_detail_status_503_while_runtime_200_fresh_withdraws_current_health_and_recovers(self) -> None:
        b = self.browser
        sid = self.state.create_site("example.com")["site_id"]
        self.state.record_check_result(sid, "dns", "ok", "ok", {"a": 2, "aaaa": 1})
        self._login()
        self._install_fast_poll_timers(200)
        self._set_select("#auto-refresh-select", "5")

        b.evaluate(f"window.location.hash = '#/sites/{sid}'")
        b.wait_for("document.querySelector('#page-title')?.textContent === 'example.com'")
        b.wait_for("document.querySelectorAll('.chip.ok').length >= 1")

        # Fail ONLY /sites/<id>/status with 503 while /runtime remains 200 fresh!
        with self.state.lock:
            self.state.site_status_error_status = 503
        b.wait_for("document.querySelector('#auto-refresh-status')?.textContent.includes('Refresh failed')", timeout=4.0)
        self.assertTrue(b.evaluate("document.querySelector('#auto-refresh-status').classList.contains('refresh-error')"))
        self.assertEqual(b.evaluate("document.querySelectorAll('.chip.ok').length"), 0)
        body = b.evaluate("document.body.innerText")
        self.assertIn("Monitoring runner: active", body)
        self.assertIn("Site check status refresh failed — live health claims withdrawn", body)
        self.assertIn("Status unavailable (historical only)", body)
        self.assertIn("ok (ok)", body)  # Historical last recorded observation retained

        # Confirm next failing poll still keeps current health withdrawn
        time.sleep(0.3)
        self.assertEqual(b.evaluate("document.querySelectorAll('.chip.ok').length"), 0)

        # Recover /sites/<id>/status -> 200 restores fresh OK evidence and clears warning
        with self.state.lock:
            self.state.site_status_error_status = None
        b.wait_for("document.querySelectorAll('.chip.ok').length >= 1", timeout=4.0)
        b.wait_for("document.querySelector('#auto-refresh-status')?.textContent.includes('Updated')", timeout=4.0)
        self.assertFalse(b.evaluate("document.querySelector('#auto-refresh-status').classList.contains('refresh-error')"))
        self.assertNotIn("Site check status refresh failed", b.evaluate("document.body.innerText"))
        self.assertEqual(b.exceptions, [])
        self.assertEqual(b.console_errors, [])

    def test_initial_503_recovers_automatically_without_redrawing_live_view_and_fences_navigation(self) -> None:
        b = self.browser
        sid = self.state.create_site("example.com")["site_id"]
        self.state.record_check_result(sid, "dns", "ok", "ok", {"a": 1, "aaaa": 0})
        self._login()
        self._install_fast_poll_timers(180)
        self._set_select("#auto-refresh-select", "5")

        # 1. renderSitesList initial 503 -> error placeholder + Refresh failed -> automatic 200 recovery
        with self.state.lock:
            self.state.sites_list_error_status = 503
        b.evaluate("window.location.hash = '#/sites'")
        b.wait_for("document.body.innerText.includes('Could not load sites')")
        b.wait_for("document.querySelector('#auto-refresh-status')?.textContent.includes('Refresh failed')")
        self.assertTrue(b.evaluate("document.querySelector('#auto-refresh-status').classList.contains('refresh-error')"))

        with self.state.lock:
            self.state.sites_list_error_status = None
        b.wait_for("Boolean(document.querySelector('#site-search'))", timeout=4.0)
        b.wait_for("document.body.innerText.includes('example.com')", timeout=4.0)
        b.wait_for("document.querySelector('#auto-refresh-status')?.textContent.includes('Updated')", timeout=4.0)

        # Once promoted to live view, subsequent refreshes update in place without redrawing #site-search
        b.evaluate("window.__searchRef = document.querySelector('#site-search'); window.__searchRef.focus();")
        self._set_input("#site-search", "example")
        self.state.create_site("beta.example.com")
        b.wait_for("document.body.innerText.includes('beta.example.com')", timeout=4.0)
        self.assertTrue(b.evaluate("window.__searchRef === document.querySelector('#site-search')"))
        self.assertEqual(b.evaluate("document.querySelector('#site-search').value"), "example")
        self.assertTrue(b.evaluate("document.activeElement === window.__searchRef"))

        # 2. renderSiteChecks initial 503 -> automatic 200 recovery
        with self.state.lock:
            self.state.site_detail_error_status = 503
        b.evaluate(f"window.location.hash = '#/sites/{sid}/checks'")
        b.wait_for("document.body.innerText.includes('Site checks unavailable')")
        b.wait_for("document.querySelector('#auto-refresh-status')?.textContent.includes('Refresh failed')")
        with self.state.lock:
            self.state.site_detail_error_status = None
        b.wait_for("document.querySelector('#page-title')?.textContent.includes('Checks & results')", timeout=4.0)
        b.wait_for("document.querySelectorAll('.chip.ok').length >= 1", timeout=4.0)

        # 3. Navigation-away fencing while an initial-failure retry is in flight
        self._set_select("#auto-refresh-select", "0")
        with self.state.lock:
            self.state.sites_list_error_status = 503
        b.evaluate("window.location.hash = '#/sites'")
        b.wait_for("document.body.innerText.includes('Could not load sites')")

        hold = threading.Event()
        in_flight = threading.Event()
        with self.state.lock:
            self.state.sites_list_error_status = None
            self.state.hold_next_sites_list_event = hold
            self.state.sites_list_in_flight_event = in_flight

        self._click("#reload-view-btn")
        self.assertTrue(in_flight.wait(timeout=3.0), "expected Sites retry GET to enter server")
        # Navigate away while retry GET is still held, then release -> late Sites payload must not overwrite Incidents
        with self.state.lock:
            self.state.hold_next_sites_list_event = None
            self.state.sites_list_in_flight_event = None
        b.evaluate("window.location.hash = '#/incidents'")
        hold.set()
        b.wait_for("document.querySelector('#page-title')?.textContent === 'Incidents'", timeout=4.0)
        time.sleep(0.2)
        self.assertEqual(b.evaluate("document.querySelector('#page-title')?.textContent"), "Incidents")
        self.assertIsNone(b.evaluate("document.querySelector('#site-search')"))
        self.assertEqual(b.exceptions, [])
        self.assertEqual(b.console_errors, [])


if __name__ == "__main__":
    unittest.main()
