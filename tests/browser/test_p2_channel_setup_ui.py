"""Offline browser regression tests for UI Telegram channel setup & rotation.

Covers POST /api/v1/channels (201 disabled) and POST /api/v1/channels/<uuid>/credentials
(200 retaining enabled, clearing needs_attention/backoff), write-only password inputs
with autocomplete=off, dropped committed response exact-byte retry, draft divergence
save blocking + Restore + confirm-gated Abandon, zero auto-send, and secret wiping
on success, route leave, and logout.
"""

from __future__ import annotations

import json
import os
import pathlib
import threading
import unittest

from tests.browser.cdp_client import HeadlessBrowser, find_browser
from tests.browser.mock_p2_server import start_p2_mock_server

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
FRONTEND_DIR = REPO_ROOT / "frontend"
BROWSER_BIN = find_browser()

UI_ADD_TOKEN = "555555555:" + "X" * 35
UI_ADD_CHAT = "-1009876544321"
UI_ROT_TOKEN = "777777777:" + "Y" * 35
UI_ROT_CHAT = "-1001122338888"


@unittest.skipUnless(BROWSER_BIN, "headless Chrome/Chromium not installed")
class BrowserTelegramChannelSetupTests(unittest.TestCase):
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

    def _assert_no_secrets_in_dom(self) -> None:
        html = self.browser.evaluate("document.documentElement.outerHTML")
        text = self.browser.evaluate("document.body.innerText")
        url = self.browser.evaluate("window.location.href")
        for secret in (UI_ADD_TOKEN, UI_ADD_CHAT, UI_ROT_TOKEN, UI_ROT_CHAT):
            self.assertNotIn(secret, html)
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, url)

    def _maybe_shot(self, name: str) -> None:
        out_dir = os.environ.get("DM_SAVE_CH_SETUP_SHOTS")
        if not out_dir:
            return
        dest = pathlib.Path(out_dir)
        dest.mkdir(parents=True, exist_ok=True)
        self.browser.capture_screenshot(str(dest / name))

    def test_add_channel_dropped_retry_divergence_disabled_no_autosend_and_rotate(self) -> None:
        b = self.browser
        self._login()
        b.evaluate("window.location.hash = '#/notifications'")
        b.wait_for("Boolean(document.querySelector('#open-add-channel-btn'))")

        # No CLI-only wording
        self.assertNotIn("provisioned only via the host CLI", b.evaluate("document.body.innerText"))

        # Open Add Telegram channel form and verify accessible password inputs + autocomplete=off
        self._click("#open-add-channel-btn")
        b.wait_for("Boolean(document.querySelector('#add-channel-form'))")
        self.assertEqual(b.evaluate("document.querySelector('#add-channel-token').type"), "password")
        self.assertEqual(b.evaluate("document.querySelector('#add-channel-chat-id').type"), "password")
        self.assertEqual(b.evaluate("document.querySelector('#add-channel-token').getAttribute('autocomplete')"), "off")
        self.assertEqual(b.evaluate("document.querySelector('#add-channel-chat-id').getAttribute('autocomplete')"), "off")
        self._maybe_shot("dm-telegram-add-form.png")

        # 1. Validation error (422 invalid_fields) -> generic field error, zero secret echo
        self._set_input("#add-channel-label", "Secondary Ops")
        self._set_input("#add-channel-token", "short-bad-token")
        self._set_input("#add-channel-chat-id", "not-a-number")
        self._click("#add-channel-submit-btn")
        b.wait_for("document.body.innerText.includes('invalid Telegram bot token format')")
        self.assertNotIn("short-bad-token", b.evaluate("document.body.innerText"))

        # 2. 503 credentials_unavailable -> surfaces clear retryable uncertainty
        self._set_input("#add-channel-token", UI_ADD_TOKEN)
        self._set_input("#add-channel-chat-id", UI_ADD_CHAT)
        self.state.next_create_channel_refusal_queue.append((503, "credentials_unavailable"))
        self._click("#add-channel-submit-btn")
        b.wait_for("document.body.innerText.includes('private credential store is unavailable (503)')")
        self.assertIn("Retry exact create request", b.evaluate("document.body.innerText"))
        self._assert_no_secrets_in_dom()

        # Abandon via confirm-gated checkbox (button disabled until checked)
        self.assertTrue(b.evaluate("document.querySelector('#add-channel-abandon-btn').disabled"))
        self._click("#add-channel-abandon-confirm")
        b.wait_for("!document.querySelector('#add-channel-abandon-btn').disabled")
        self._click("#add-channel-abandon-btn")
        b.wait_for("!document.querySelector('#add-channel-form')")

        # 3. Drop committed 201 -> diverge draft blocks save -> Restore -> exact-byte retry -> disabled channel
        self.state.recorded_create_channel_bodies.clear()
        self._click("#open-add-channel-btn")
        b.wait_for("Boolean(document.querySelector('#add-channel-form'))")
        self._set_input("#add-channel-label", "Secondary Ops")
        self._set_input("#add-channel-token", UI_ADD_TOKEN)
        self._set_input("#add-channel-chat-id", UI_ADD_CHAT)
        self.state.drop_next_create_channel_response = True
        self._click("#add-channel-submit-btn")
        b.wait_for("document.body.innerText.includes('Unconfirmed credential save')")
        self._assert_no_secrets_in_dom()

        # Edit label -> draft diverges -> submit button MUST be disabled!
        self._set_input("#add-channel-label", "Secondary Ops Edited")
        b.wait_for("document.body.innerText.includes('Draft changed while an earlier save is unconfirmed')")
        self.assertTrue(b.evaluate("document.querySelector('#add-channel-submit-btn').disabled"))
        self.assertTrue(b.evaluate("document.querySelector('#add-channel-abandon-btn').disabled"))

        # Restore original draft -> submit re-enabled -> exact byte replay 201 -> created DISABLED, zero sends
        self._click("#add-channel-restore-btn")
        b.wait_for("!document.querySelector('#add-channel-submit-btn').disabled")
        self._click("#add-channel-submit-btn")
        b.wait_for("document.body.innerText.includes('was already created (disabled, rev 1)')")
        self.assertEqual(len(self.state.recorded_create_channel_bodies), 2)
        self.assertEqual(self.state.recorded_create_channel_bodies[0], self.state.recorded_create_channel_bodies[1])
        self.assertEqual(len(self.state.notifications), 0)  # zero auto-send!
        self._assert_no_secrets_in_dom()

        created_id = next(c["channel_id"] for c in self.state.channels.values() if c["label"] == "Secondary Ops")
        self.assertFalse(self.state.channels[created_id]["enabled"])
        self.assertTrue(b.evaluate(f"document.querySelector('[data-channel-id=\"{created_id}\"] [data-action=\"open-test-panel\"]').disabled"))

        # 4. Separate explicit enable -> explicit test queue (202 queued != sent)
        self._click(f"[data-channel-id='{created_id}'] [data-action='toggle-channel']")
        b.wait_for("document.body.innerText.includes('Secondary Ops enabled (rev 2)')")
        self._click(f"[data-channel-id='{created_id}'] [data-action='open-test-panel']")
        b.wait_for(f"Boolean(document.querySelector('#confirm-test-{created_id}'))")
        self._click(f"#confirm-test-{created_id}")
        self._click(f"#submit-test-{created_id}")
        b.wait_for("document.querySelector('#test-poll-box')?.innerText.includes('Queued (pending)')")
        self.assertNotIn("Confirmed sent", b.evaluate("document.querySelector('#test-poll-box').innerText"))

        # 5. Rotate credentials on needs_attention + backoff channel with dropped 200 & pre-store 403 -> exact retry
        self.state.channels[created_id]["needs_attention"] = True
        self.state.channels[created_id]["backoff_until"] = "2026-12-05T22:30:00Z"
        b.evaluate("document.querySelector('#reload-view-btn').click()")
        b.wait_for("document.body.innerText.includes('Needs attention (replace credentials)')")

        self._click(f"[data-channel-id='{created_id}'] [data-action='open-rotate-panel']")
        b.wait_for(f"Boolean(document.querySelector('#rotate-{created_id}-token'))")
        self.assertEqual(b.evaluate(f"document.querySelector('#rotate-{created_id}-token').type"), "password")
        self.assertEqual(b.evaluate(f"document.querySelector('#rotate-{created_id}-chat-id').type"), "password")
        self.assertEqual(b.evaluate(f"document.querySelector('#rotate-{created_id}-token').getAttribute('autocomplete')"), "off")

        self.state.recorded_rotate_bodies.clear()
        self.state.drop_next_rotate_response = True
        self._set_input(f"#rotate-{created_id}-token", UI_ROT_TOKEN)
        self._set_input(f"#rotate-{created_id}-chat-id", UI_ROT_CHAT)
        self._click(f"#rotate-{created_id}-submit-btn")
        b.wait_for("document.body.innerText.includes('Retry exact credential update')")

        # Pre-store 403 refusal preserves uncertainty
        self.state.next_rotate_refusal_queue.append((403, "csrf_failed"))
        self._click(f"#rotate-{created_id}-submit-btn")
        b.wait_for("document.body.innerText.includes('Simulated rotate failure (403)')")
        self.assertIn("Retry exact credential update", b.evaluate("document.body.innerText"))

        # Exact-byte retry -> 200 replay clears needs_attention & backoff, keeps enabled=true, destination ***8888
        notifs_before = len(self.state.notifications)
        self._click(f"#rotate-{created_id}-submit-btn")
        b.wait_for("document.body.innerText.includes('Credentials already rotated for Secondary Ops (rev 3)')")
        self.assertEqual(len(self.state.recorded_rotate_bodies), 3)
        self.assertEqual(self.state.recorded_rotate_bodies[0], self.state.recorded_rotate_bodies[2])
        self.assertEqual(len(self.state.notifications), notifs_before)  # zero auto-send on rotation!
        self.assertTrue(self.state.channels[created_id]["enabled"])
        self.assertFalse(self.state.channels[created_id]["needs_attention"])
        self.assertIsNone(self.state.channels[created_id]["backoff_until"])
        self.assertIn("***8888", b.evaluate("document.body.innerText"))
        self._assert_no_secrets_in_dom()
        self._maybe_shot("dm-telegram-after-rotate.png")

        self.assertEqual(b.exceptions, [])
        self.assertEqual(b.console_errors, [])

    def test_secrets_cleared_on_route_leave_and_logout(self) -> None:
        b = self.browser
        self._login()
        b.evaluate("window.location.hash = '#/notifications'")
        b.wait_for("Boolean(document.querySelector('#open-add-channel-btn'))")
        self._click("#open-add-channel-btn")
        b.wait_for("Boolean(document.querySelector('#add-channel-form'))")
        self._set_input("#add-channel-label", "Temp Channel")
        self._set_input("#add-channel-token", UI_ADD_TOKEN)
        self._set_input("#add-channel-chat-id", UI_ADD_CHAT)
        self.state.next_create_channel_refusal_queue.append((503, "credentials_unavailable"))
        self._click("#add-channel-submit-btn")
        b.wait_for("document.body.innerText.includes('Retry exact create request')")

        # Leaving #/notifications clears entered secrets and unconfirmed retry attempt
        b.evaluate("window.location.hash = '#/dashboard'")
        b.wait_for("document.querySelector('#page-title')?.textContent === 'Dashboard'")
        b.evaluate("window.location.hash = '#/notifications'")
        b.wait_for("Boolean(document.querySelector('#open-add-channel-btn'))")
        self.assertIsNone(b.evaluate("document.querySelector('#add-channel-form')"))
        self._click("#open-add-channel-btn")
        b.wait_for("Boolean(document.querySelector('#add-channel-form'))")
        self.assertEqual(b.evaluate("document.querySelector('#add-channel-token').value"), "")
        self.assertEqual(b.evaluate("document.querySelector('#add-channel-chat-id').value"), "")

        # Logout also clears secrets completely
        self._set_input("#add-channel-token", UI_ADD_TOKEN)
        self._click("#logout-btn")
        b.wait_for("Boolean(document.querySelector('#login-form'))")
        self._set_input("#login-username", "admin")
        self._set_input("#login-password", "correct-test-pass")
        self._click("#login-form button[type='submit']")
        b.wait_for("document.querySelector('#current-actor')?.textContent === 'admin'")
        b.evaluate("window.location.hash = '#/notifications'")
        b.wait_for("Boolean(document.querySelector('#open-add-channel-btn'))")
        self.assertIsNone(b.evaluate("document.querySelector('#add-channel-form')"))
        self._assert_no_secrets_in_dom()
        self.assertEqual(b.exceptions, [])
        self.assertEqual(b.console_errors, [])

    def test_rotate_dropped_commit_reload_higher_revision_restore_and_exact_replay(self) -> None:
        b = self.browser
        cid = self.state.primary_channel_id
        self.assertEqual(self.state.channels[cid]["revision"], 1)
        self._login()
        b.evaluate("window.location.hash = '#/notifications'")
        b.wait_for(f"Boolean(document.querySelector('[data-channel-id=\"{cid}\"]'))")

        # Drop committed rotation at rev 1 -> server commits rev 2, browser sees uncertain
        self._click(f"[data-channel-id='{cid}'] [data-action='open-rotate-panel']")
        b.wait_for(f"Boolean(document.querySelector('#rotate-{cid}-token'))")
        self.state.recorded_rotate_bodies.clear()
        self.state.drop_next_rotate_response = True
        self._set_input(f"#rotate-{cid}-token", UI_ROT_TOKEN)
        self._set_input(f"#rotate-{cid}-chat-id", UI_ROT_CHAT)
        self._click(f"#rotate-{cid}-submit-btn")
        b.wait_for("document.body.innerText.includes('Retry exact credential update')")
        self.assertEqual(self.state.channels[cid]["revision"], 2)

        # Click Reload channels -> UI now observes rev 2 from server!
        b.evaluate("""(() => {
            const btn = Array.from(document.querySelectorAll('button')).find(x => x.textContent.trim() === 'Reload channels');
            btn.click();
        })()""")
        b.wait_for("document.body.innerText.includes('retrying rev 1; channel now rev 2')")
        # Must NOT have diverged or silently switched to rev 2
        self.assertFalse(b.evaluate(f"document.querySelector('#rotate-{cid}-submit-btn').disabled"))
        self.assertIn("Retry exact credential update", b.evaluate("document.body.innerText"))

        # Edit token while channel is at rev 2 -> diverges and blocks submit
        self._set_input(f"#rotate-{cid}-token", UI_ADD_TOKEN)
        b.wait_for("document.body.innerText.includes('Draft changed while an earlier save is unconfirmed')")
        self.assertTrue(b.evaluate(f"document.querySelector('#rotate-{cid}-submit-btn').disabled"))

        # Restore original draft -> explicitly restores rev 1 + original secrets -> exact rev-1 replay!
        self._click(f"#rotate-{cid}-restore-btn")
        b.wait_for(f"!document.querySelector('#rotate-{cid}-submit-btn').disabled")
        self._click(f"#rotate-{cid}-submit-btn")
        b.wait_for("document.body.innerText.includes('Credentials already rotated for Ops Telegram (rev 2)')")

        # Prove exact original rev-1 bytes were resent and NO new rev-3 mutation occurred
        self.assertEqual(len(self.state.recorded_rotate_bodies), 2)
        self.assertEqual(self.state.recorded_rotate_bodies[0], self.state.recorded_rotate_bodies[1])
        self.assertEqual(json.loads(self.state.recorded_rotate_bodies[1].decode("utf-8"))["expected_revision"], 1)
        self.assertEqual(self.state.channels[cid]["revision"], 2)
        self._assert_no_secrets_in_dom()
        self.assertEqual(b.exceptions, [])
        self.assertEqual(b.console_errors, [])

    def test_leave_and_return_while_old_create_in_flight_does_not_wipe_new_form(self) -> None:
        b = self.browser
        self._login()
        b.evaluate("window.location.hash = '#/notifications'")
        b.wait_for("Boolean(document.querySelector('#open-add-channel-btn'))")

        hold = threading.Event()
        in_flight = threading.Event()
        self.state.hold_next_create_channel_event = hold
        self.state.create_channel_in_flight_event = in_flight

        self._click("#open-add-channel-btn")
        b.wait_for("Boolean(document.querySelector('#add-channel-form'))")
        self._set_input("#add-channel-label", "Old Inflight Channel")
        self._set_input("#add-channel-token", UI_ADD_TOKEN)
        self._set_input("#add-channel-chat-id", UI_ADD_CHAT)
        self._click("#add-channel-submit-btn")
        self.assertTrue(in_flight.wait(timeout=5.0), "Expected old create POST in flight")

        # Leave #/notifications (wipes secrets) and return immediately (same actor & sessionEpoch!)
        b.evaluate("window.location.hash = '#/dashboard'")
        b.wait_for("document.querySelector('#page-title')?.textContent === 'Dashboard'")
        b.evaluate("window.location.hash = '#/notifications'")
        b.wait_for("Boolean(document.querySelector('#open-add-channel-btn'))")

        # Open a brand-new Add form and enter new draft
        self._click("#open-add-channel-btn")
        b.wait_for("Boolean(document.querySelector('#add-channel-form'))")
        self._set_input("#add-channel-label", "Fresh Return Channel")
        self._set_input("#add-channel-token", UI_ROT_TOKEN)
        self._set_input("#add-channel-chat-id", UI_ROT_CHAT)

        # Release the old in-flight POST -> late 201 must NOT wipe new form or hijack view!
        hold.set()
        b.evaluate("new Promise(r => setTimeout(r, 350))")
        self.assertEqual(b.evaluate("document.querySelector('#add-channel-label')?.value"), "Fresh Return Channel")
        self.assertEqual(b.evaluate("document.querySelector('#add-channel-token')?.value"), UI_ROT_TOKEN)
        self.assertNotIn("Added disabled channel Old Inflight Channel", b.evaluate("document.body.innerText"))
        self.assertEqual(b.exceptions, [])
        self.assertEqual(b.console_errors, [])


if __name__ == "__main__":
    unittest.main()
