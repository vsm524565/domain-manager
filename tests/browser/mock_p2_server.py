"""Offline loopback HTTP server implementing Domain Manager API contract v1 (P1 + P2a).

Composes P2ContractState from tests.browser.mock_p2_state. Zero outbound network.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import mimetypes
import pathlib
import secrets
import socketserver
import threading
import urllib.parse

from tests.browser.mock_p2_state import (
    P2ContractState,
    SECRET_CHAT_CANARY,
    SECRET_TOKEN_CANARY,
    _now_iso,
)


class _ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start_p2_mock_server(frontend_dir: pathlib.Path) -> tuple[_ThreadedServer, P2ContractState, str]:
    state_holder: list[P2ContractState] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:
            return

        @property
        def st(self) -> P2ContractState:
            return state_holder[0]

        def _send_bytes(self, status: int, body: bytes, ctype: str, extra: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "same-origin")
            if extra:
                for k, v in extra.items():
                    self.send_header(k, v)
            try:
                self.end_headers()
                if body:
                    self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _send_json(self, status: int, obj: dict, extra: dict[str, str] | None = None) -> None:
            raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
            hdrs = {"Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'"}
            if extra:
                hdrs.update(extra)
            self._send_bytes(status, raw, "application/json", hdrs)

        def _err(self, status: int, code: str, message: str, **extra: object) -> None:
            payload: dict[str, object] = {"code": code, "message": message}
            payload.update(extra)
            self._send_json(status, {"error": payload})

        def _session(self) -> dict[str, str] | None:
            cookie = self.headers.get("Cookie", "")
            for part in cookie.split(";"):
                k, _, v = part.strip().partition("=")
                if k == "dm_session":
                    return self.st.sessions.get(v)
            return None

        def _check_csrf(self, sess: dict[str, str]) -> bool:
            if self.headers.get("Origin") != self.st.origin:
                self._err(403, "origin_refused", "Origin mismatch.")
                return False
            if self.headers.get("X-CSRF-Token") != sess["csrf"]:
                self._err(403, "csrf_failed", "CSRF token mismatch.")
                return False
            return True

        def _read_json(self) -> tuple[bytes, dict] | None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                data = json.loads(raw.decode("utf-8"))
            except Exception:
                self._err(400, "invalid_request", "Malformed JSON.")
                return None
            if not isinstance(data, dict):
                self._err(400, "invalid_request", "JSON object required.")
                return None
            return raw, data

        def _check_replay(self, req_id: str, actor: str, op: str, target_id: str | None, raw: bytes, exp_rev: int | None) -> bool:
            rec = self.st.idempotency.get(req_id)
            if not rec:
                return False
            digest = hashlib.sha256(raw).hexdigest()
            if (
                rec["actor"] == actor
                and rec["op"] == op
                and rec["target_id"] == target_id
                and rec["digest"] == digest
                and rec["exp_rev"] == exp_rev
            ):
                self._send_bytes(
                    rec["status"],
                    rec["body"],
                    "application/json",
                    {"Idempotent-Replay": "true", "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'"},
                )
                return True
            self._err(409, "request_reused", "request_id already used with different request.")
            return True

        def _store_and_send(
            self, req_id: str, actor: str, op: str, target_id: str | None, raw: bytes, exp_rev: int | None,
            status: int, payload: dict, drop_connection: bool = False,
        ) -> None:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.st.idempotency[req_id] = {
                "actor": actor,
                "op": op,
                "target_id": target_id,
                "digest": hashlib.sha256(raw).hexdigest(),
                "exp_rev": exp_rev,
                "status": status,
                "body": body,
            }
            if drop_connection:
                self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 512\r\n\r\n{\"partial\":")
                self.wfile.flush()
                self.close_connection = True
                return
            self._send_bytes(status, body, "application/json", {"Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'"})

        def _serve_static(self, path: str) -> None:
            rel = "index.html" if path in ("/", "") else path.lstrip("/")
            full = (frontend_dir / rel).resolve()
            if not str(full).startswith(str(frontend_dir.resolve())) or not full.is_file():
                self._send_bytes(404, b"Not found", "text/plain; charset=utf-8")
                return
            ctype, _ = mimetypes.guess_type(str(full))
            if full.suffix == ".js":
                ctype = "text/javascript; charset=utf-8"
            elif full.suffix == ".css":
                ctype = "text/css; charset=utf-8"
            elif full.suffix == ".html":
                ctype = "text/html; charset=utf-8"
            self._send_bytes(
                200,
                full.read_bytes(),
                ctype or "application/octet-stream",
                {"Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"},
            )

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            if not path.startswith("/api/"):
                self._serve_static(path)
                return
            sess = self._session()
            if not sess:
                self._err(401, "unauthenticated", "Sign in required.")
                return

            if path == "/api/v1/runtime":
                with self.st.lock:
                    self.st.runtime_get_count += 1
                    hold_ev = self.st.hold_next_runtime_event
                    in_flight_ev = self.st.runtime_in_flight_event
                if hold_ev is not None:
                    if in_flight_ev is not None:
                        in_flight_ev.set()
                    hold_ev.wait(timeout=8.0)
                with self.st.lock:
                    if self.st.runtime_error_status is not None:
                        self._err(self.st.runtime_error_status, "busy", "Simulated runtime refresh failure.")
                        return
                    if self.st.runtime_override is not None:
                        self._send_json(200, self.st.runtime_override)
                        return
                    self._send_json(200, self.st.runtime_payload())
                    return

            if path == "/api/v1/sites":
                with self.st.lock:
                    hold_ev = self.st.hold_next_sites_list_event
                    in_flight_ev = self.st.sites_list_in_flight_event
                if hold_ev is not None:
                    if in_flight_ev is not None:
                        in_flight_ev.set()
                    hold_ev.wait(timeout=8.0)
                with self.st.lock:
                    if self.st.sites_list_error_status is not None:
                        self._err(self.st.sites_list_error_status, "busy", "Simulated sites list failure.")
                        return
                    sf = qs.get("state", ["all"])[0]
                    items = [s for s in self.st.sites.values() if sf == "all" or s["state"] == sf]
                    items.sort(key=lambda s: (s["hostname"], s["site_id"]))
                    self._send_json(200, {"sites": items, "next_cursor": None})
                    return

            with self.st.lock:
                if path == "/api/v1/auth/me":
                    self._send_json(200, {"user": {"username": sess["username"]}, "csrf_token": sess["csrf"], "capabilities": self.st._capabilities()})
                    return
                if path == "/api/v1/settings/access":
                    self._send_json(200, {
                        "origin": self.st.origin,
                        "listen": {"address": "127.0.0.1", "port": self.st.port},
                        "tls": {"mode": "self_signed", "subject_alt_names": ["IP:127.0.0.1"], "not_after": "2028-01-01T00:00:00Z", "sha256_fingerprint": "AA:BB:CC"},
                        "trusted_proxies": [],
                        "hostname": {"status": "not_configured"},
                        "capabilities": self.st._capabilities(),
                    })
                    return
                if path == "/api/v1/incidents":
                    sf = qs.get("state", ["all"])[0]
                    site_f = qs.get("site_id", [""])[0]
                    items = [i for i in self.st.incidents if (sf == "all" or i["state"] == sf) and (not site_f or i["site_id"] == site_f)]
                    self._send_json(200, {"incidents": items, "next_cursor": None})
                    return
                if path == "/api/v1/channels":
                    self._send_json(200, {"channels": list(self.st.channels.values())})
                    return
                if path == "/api/v1/notifications":
                    sf = qs.get("state", [""])[0]
                    kf = qs.get("kind", [""])[0]
                    cf = qs.get("channel_id", [""])[0]
                    items = [
                        n for n in self.st.notifications
                        if (not sf or n["state"] == sf) and (not kf or n["kind"] == kf) and (not cf or n["channel_id"] == cf)
                    ]
                    self._send_json(200, {"notifications": items, "next_cursor": None})
                    return

                parts = path.strip("/").split("/")
                if len(parts) == 4 and parts[:3] == ["api", "v1", "notifications"]:
                    nid = parts[3]
                    found = next((n for n in self.st.notifications if n["notification_id"] == nid), None)
                    if not found:
                        self._err(404, "notification_not_found", "Notification not found.")
                        return
                    self._send_json(200, {"notification": found})
                    return

                if len(parts) >= 4 and parts[:3] == ["api", "v1", "sites"]:
                    sid = parts[3]
                    site = self.st.sites.get(sid)
                    if not site:
                        self._err(404, "site_not_found", "Site not found.")
                        return
                    if len(parts) == 4:
                        if self.st.site_detail_error_status is not None:
                            self._err(self.st.site_detail_error_status, "busy", "Simulated site detail failure.")
                            return
                        self._send_json(200, {"site": site})
                        return
                    sub = parts[4]
                    if sub == "status":
                        if self.st.site_status_error_status is not None:
                            self._err(self.st.site_status_error_status, "busy", "Simulated site status failure.")
                            return
                        if self.st.next_status_override is not None:
                            ov = self.st.next_status_override
                            self.st.next_status_override = None
                            self._send_json(200, ov)
                            return
                        self._send_json(200, self.st.site_status_payload(sid))
                        return
                    if sub == "results":
                        chk = qs.get("check", [""])[0]
                        items = [r for r in self.st.results.get(sid, []) if not chk or r["check"] == chk]
                        self._send_json(200, {"results": items, "next_cursor": None})
                        return
                    if sub == "schedules":
                        checks_out = {
                            k: {
                                "enabled": v["enabled"],
                                "schedule": v["schedule"],
                                "next_runs": [] if (site["state"] == "stopped" or not v["enabled"]) else ["2026-12-05T21:00:00+00:00"],
                                "no_run_within_window": False,
                            }
                            for k, v in site["checks"].items()
                        }
                        self._send_json(200, {"site_id": sid, "state": site["state"], "revision": site["revision"], "timezone": site["timezone"], "checks": checks_out})
                        return
                    if sub == "audit":
                        self._send_json(200, {"events": self.st.audit.get(sid, []), "next_cursor": None})
                        return
            self._err(404, "not_found", "Unknown endpoint.")

        def do_POST(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            if path == "/api/v1/auth/login":
                got = self._read_json()
                if not got:
                    return
                _, data = got
                user = str(data.get("username", ""))
                pw = str(data.get("password", ""))
                with self.st.lock:
                    if self.st.users.get(user) != pw:
                        self._err(401, "invalid_credentials", "Invalid username or password.")
                        return
                    sid = secrets.token_urlsafe(24)
                    csrf = secrets.token_urlsafe(24)
                    self.st.sessions[sid] = {"username": user, "csrf": csrf}
                self._send_json(200, {"user": {"username": user}, "csrf_token": csrf}, {"Set-Cookie": f"dm_session={sid}; Path=/; HttpOnly; SameSite=Strict"})
                return

            sess = self._session()
            if not sess:
                self._err(401, "unauthenticated", "Sign in required.")
                return
            if not self._check_csrf(sess):
                return
            if path == "/api/v1/auth/logout":
                self._read_json()
                cookie = self.headers.get("Cookie", "")
                for part in cookie.split(";"):
                    k, _, v = part.strip().partition("=")
                    if k == "dm_session":
                        self.st.sessions.pop(v, None)
                self._send_bytes(204, b"", "application/json", {"Set-Cookie": "dm_session=; Path=/; Max-Age=0"})
                return

            got = self._read_json()
            if not got:
                return
            with self.st.lock:
                self.st.mutation_count += 1
            raw, data = got
            parts = path.strip("/").split("/")

            hold_create = None
            if path == "/api/v1/channels":
                with self.st.lock:
                    if self.st.hold_next_create_channel_event is not None:
                        hold_create = self.st.hold_next_create_channel_event
                        self.st.hold_next_create_channel_event = None
                        if self.st.create_channel_in_flight_event is not None:
                            self.st.create_channel_in_flight_event.set()
            if hold_create is not None:
                hold_create.wait(timeout=8.0)

            with self.st.lock:
                if path == "/api/v1/channels":
                    self.st.recorded_create_channel_bodies.append(raw)
                    if self.st.next_create_channel_refusal_queue:
                        sc, ec = self.st.next_create_channel_refusal_queue.pop(0)
                        self._err(sc, ec, f"Simulated create channel failure ({sc}).")
                        return
                    req_id = str(data.get("request_id", ""))
                    if self._check_replay(req_id, sess["username"], "create_channel", None, raw, None):
                        return
                    label = str(data.get("label", "")).strip()
                    token = str(data.get("token", "")).strip()
                    chat_id = str(data.get("chat_id", "")).strip()
                    fields: dict[str, list[str]] = {}
                    if not label or len(label) > 40:
                        fields["label"] = ["label must be 1-40 characters"]
                    if ":" not in token or len(token) < 35:
                        fields["token"] = ["invalid Telegram bot token format"]
                    if not chat_id.lstrip("-").isdigit() or chat_id == "0":
                        fields["chat_id"] = ["invalid Telegram chat ID"]
                    if fields:
                        self._err(422, "invalid_fields", "Some fields are not valid.", fields=fields)
                        return
                    digits = chat_id.lstrip("-")
                    masked = "***" + (digits[-4:] if len(digits) > 4 else "")
                    now = _now_iso()
                    cid = str(secrets.token_hex(4)) + "-" + str(secrets.token_hex(2)) + "-4" + str(secrets.token_hex(2))[1:] + "-8" + str(secrets.token_hex(2))[1:] + "-" + str(secrets.token_hex(6))
                    ch = {
                        "channel_id": cid,
                        "kind": "telegram",
                        "label": label,
                        "destination_masked": masked,
                        "enabled": False,
                        "revision": 1,
                        "needs_attention": False,
                        "backoff_until": None,
                        "created_at": now,
                        "updated_at": now,
                    }
                    self.st.channels[cid] = ch
                    self.st._channel_secrets[cid] = {"token": token, "chat_id": chat_id}
                    drop = self.st.drop_next_create_channel_response
                    self.st.drop_next_create_channel_response = False
                    self._store_and_send(req_id, sess["username"], "create_channel", None, raw, None, 201, {"channel": ch}, drop_connection=drop)
                    return

                if len(parts) == 5 and parts[:3] == ["api", "v1", "channels"] and parts[4] == "credentials":
                    cid = parts[3]
                    self.st.recorded_rotate_bodies.append(raw)
                    if self.st.next_rotate_refusal_queue:
                        sc, ec = self.st.next_rotate_refusal_queue.pop(0)
                        self._err(sc, ec, f"Simulated rotate failure ({sc}).")
                        return
                    req_id = str(data.get("request_id", ""))
                    exp_rev = data.get("expected_revision")
                    if self._check_replay(req_id, sess["username"], "rotate_credentials", cid, raw, exp_rev):
                        return
                    ch = self.st.channels.get(cid)
                    if not ch:
                        self._err(404, "channel_not_found", "Channel not found.")
                        return
                    if exp_rev != ch["revision"]:
                        self._err(409, "stale_revision", "Stale channel revision.", current_revision=ch["revision"])
                        return
                    token = str(data.get("token", "")).strip()
                    chat_id = str(data.get("chat_id", "")).strip()
                    fields = {}
                    if ":" not in token or len(token) < 35:
                        fields["token"] = ["invalid Telegram bot token format"]
                    if not chat_id.lstrip("-").isdigit() or chat_id == "0":
                        fields["chat_id"] = ["invalid Telegram chat ID"]
                    if fields:
                        self._err(422, "invalid_fields", "Some fields are not valid.", fields=fields)
                        return
                    digits = chat_id.lstrip("-")
                    ch["destination_masked"] = "***" + (digits[-4:] if len(digits) > 4 else "")
                    ch["revision"] += 1
                    ch["needs_attention"] = False
                    ch["backoff_until"] = None
                    ch["updated_at"] = _now_iso()
                    self.st._channel_secrets[cid] = {"token": token, "chat_id": chat_id}
                    drop = self.st.drop_next_rotate_response
                    self.st.drop_next_rotate_response = False
                    self._store_and_send(req_id, sess["username"], "rotate_credentials", cid, raw, exp_rev, 200, {"channel": ch}, drop_connection=drop)
                    return

                if len(parts) == 5 and parts[:3] == ["api", "v1", "channels"] and parts[4] == "test":
                    cid = parts[3]
                    self.st.recorded_test_bodies.append(raw)
                    if self.st.next_test_refusal_queue:
                        sc, ec = self.st.next_test_refusal_queue.pop(0)
                        self._err(sc, ec, f"Simulated test refusal ({sc}).")
                        return
                    if self.st.next_test_2xx_override is not None:
                        ov = self.st.next_test_2xx_override
                        self.st.next_test_2xx_override = None
                        self._send_json(202, ov)
                        return
                    req_id = str(data.get("request_id", ""))
                    exp_rev = data.get("expected_revision")
                    if self._check_replay(req_id, sess["username"], "test_channel", cid, raw, exp_rev):
                        return
                    ch = self.st.channels.get(cid)
                    if not ch:
                        self._err(404, "channel_not_found", "Channel not found.")
                        return
                    if exp_rev != ch["revision"]:
                        self._err(409, "stale_revision", "Stale channel revision.", current_revision=ch["revision"])
                        return
                    if not ch["enabled"]:
                        self._err(409, "channel_disabled", "Channel is disabled.")
                        return
                    if data.get("confirm") != "send_test":
                        self._err(422, "invalid_fields", "Confirmation required.", fields={"confirm": ["must be send_test"]})
                        return
                    notif = self.st.queue_notification("test", "test", cid)
                    drop = self.st.drop_next_test_response
                    self.st.drop_next_test_response = False
                    self._store_and_send(req_id, sess["username"], "test_channel", cid, raw, exp_rev, 202, {"notification": notif}, drop_connection=drop)
                    return

                if len(parts) == 5 and parts[:3] == ["api", "v1", "sites"] and parts[4] in ("stop", "restore"):
                    sid = parts[3]
                    op = parts[4]
                    req_id = str(data.get("request_id", ""))
                    exp_rev = data.get("expected_revision")
                    if self._check_replay(req_id, sess["username"], op, sid, raw, exp_rev):
                        return
                    site = self.st.sites.get(sid)
                    if not site:
                        self._err(404, "site_not_found", "Site not found.")
                        return
                    if exp_rev != site["revision"]:
                        self._err(409, "stale_revision", "Stale revision.", current_revision=site["revision"])
                        return
                    now = _now_iso()
                    prev = site["revision"]
                    if op == "stop":
                        if site["state"] == "stopped":
                            self._err(409, "already_stopped", "Already stopped.")
                            return
                        site["state"] = "stopped"
                        site["revision"] += 1
                        site["stopped_at"] = now
                        site["updated_at"] = now
                        self.st.apply_stop_effects(sid)
                    else:
                        if site["state"] != "stopped":
                            self._err(409, "not_stopped", "Not stopped.")
                            return
                        site["state"] = "active"
                        site["revision"] += 1
                        site["stopped_at"] = None
                        site["updated_at"] = now
                        self.st.site_generation[sid] = self.st.site_generation.get(sid, 1) + 1
                    self.st.audit.setdefault(sid, []).insert(0, {
                        "event_id": len(self.st.audit.get(sid, [])) + 1,
                        "at": now,
                        "actor": sess["username"],
                        "op": op,
                        "request_id": req_id,
                        "from_revision": prev,
                        "to_revision": site["revision"],
                        "summary": {},
                    })
                    self._store_and_send(req_id, sess["username"], op, sid, raw, exp_rev, 200, {"site": site})
                    return
            self._err(404, "not_found", "Unknown endpoint.")

        def do_PUT(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            sess = self._session()
            if not sess:
                self._err(401, "unauthenticated", "Sign in required.")
                return
            if not self._check_csrf(sess):
                return
            got = self._read_json()
            if not got:
                return
            with self.st.lock:
                self.st.mutation_count += 1
            raw, data = got
            parts = path.strip("/").split("/")
            if not (len(parts) == 4 and parts[:3] == ["api", "v1", "channels"]):
                self._err(404, "not_found", "Unknown endpoint.")
                return
            cid = parts[3]
            req_id = str(data.get("request_id", ""))
            exp_rev = data.get("expected_revision")
            with self.st.lock:
                self.st.mutation_count += 1
                self.st.recorded_channel_bodies.append(raw)
                if self.st.next_channel_refusal_queue:
                    sc, ec = self.st.next_channel_refusal_queue.pop(0)
                    self._err(sc, ec, f"Simulated channel refusal ({sc}).")
                    return
                if self.st.next_channel_2xx_override is not None:
                    ov = self.st.next_channel_2xx_override
                    self.st.next_channel_2xx_override = None
                    self._send_json(200, ov)
                    return
                if self._check_replay(req_id, sess["username"], "update_channel", cid, raw, exp_rev):
                    return
                ch = self.st.channels.get(cid)
                if not ch:
                    self._err(404, "channel_not_found", "Channel not found.")
                    return
                if exp_rev != ch["revision"]:
                    self._err(409, "stale_revision", "Stale channel revision.", current_revision=ch["revision"])
                    return
                enabled = data.get("enabled")
                if not isinstance(enabled, bool):
                    self._err(400, "invalid_request", "enabled must be boolean.")
                    return
                if enabled == ch["enabled"]:
                    self._err(422, "no_changes", "Channel already in requested state.")
                    return
                ch["enabled"] = enabled
                ch["revision"] += 1
                ch["updated_at"] = _now_iso()
                drop = self.st.drop_next_channel_response
                self.st.drop_next_channel_response = False
                self._store_and_send(req_id, sess["username"], "update_channel", cid, raw, exp_rev, 200, {"channel": ch}, drop_connection=drop)

    server = _ThreadedServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    origin = f"http://127.0.0.1:{port}"
    state = P2ContractState(origin, port)
    state_holder.append(state)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, state, origin
