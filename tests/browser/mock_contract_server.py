"""Offline loopback HTTP stand-in implementing docs/api-contract.md v1 for browser UI tests.

Used strictly for offline browser verification of frontend/**. Enforces CSRF,
session cookies, exact-byte SHA-256 replay with Idempotent-Replay: true,
409 stale_revision / request_reused, 422 no_changes / invalid_fields, immutable
UUID site_ids, audit events, and P1 false capability flags.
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
import uuid
from datetime import datetime, timezone

CHECK_NAMES = ("dns", "https", "tls", "http", "mail_dns", "registration")
DEFAULT_CHECKS = {
    "dns": {"enabled": True, "schedule": "* * * * *"},
    "https": {"enabled": True, "schedule": "* * * * *"},
    "tls": {"enabled": True, "schedule": "0 * * * *"},
    "http": {"enabled": True, "schedule": "15 * * * *"},
    "mail_dns": {"enabled": True, "schedule": "30 * * * *"},
    "registration": {"enabled": True, "schedule": "0 9 * * *"},
}
P1_CAPABILITIES = {
    "monitoring_active": False,
    "delivery": False,
    "hostname_activation": False,
    "purge": False,
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ContractState:
    def __init__(self, origin: str, port: int) -> None:
        self.origin = origin
        self.port = port
        self.lock = threading.Lock()
        self.sessions: dict[str, dict] = {}  # token -> {"username", "csrf"}
        self.sites: dict[str, dict] = {}
        self.audit: dict[str, list[dict]] = {}
        self.event_seq = 0
        self.replays: dict[str, dict] = {}  # request_id -> binding + raw status/body
        self.recorded_schedule_bodies: list[bytes] = []
        self.drop_next_schedule_response = False
        self.fail_next_logout_status: int | None = None
        self.next_schedule_refusal_queue: list[tuple[int, str]] = []
        self.next_schedule_2xx_override: dict | None = None
        self.hold_next_schedule_event: threading.Event | None = None
        self.schedule_in_flight_event: threading.Event | None = None
        self.next_login_2xx_override: dict | None = None
        self.next_auth_me_2xx_override: dict | None = None
        self.capabilities_override: dict | None = None

    def new_session(self, username: str) -> tuple[str, str]:
        tok = secrets.token_urlsafe(24)
        csrf = secrets.token_urlsafe(24)
        self.sessions[tok] = {"username": username, "csrf": csrf}
        return tok, csrf

    def bump_site_revision_externally(self, site_id: str) -> int:
        with self.lock:
            site = self.sites[site_id]
            site["revision"] += 1
            site["updated_at"] = _now_iso()
            return site["revision"]

    def add_audit(self, site_id: str, actor: str, op: str, req_id: str, from_rev: int | None, to_rev: int, summary: dict) -> None:
        self.event_seq += 1
        self.audit.setdefault(site_id, []).insert(0, {
            "event_id": self.event_seq,
            "at": _now_iso(),
            "actor": actor,
            "op": op,
            "request_id": req_id,
            "from_revision": from_rev,
            "to_revision": to_rev,
            "summary": summary,
        })


class _ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start_mock_server(frontend_dir: pathlib.Path) -> tuple[_ThreadedServer, ContractState, str]:
    state_holder: list[ContractState] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, _fmt: str, *_args: object) -> None:
            return

        @property
        def st(self) -> ContractState:
            return state_holder[0]

        def _send_json(self, status: int, payload: dict | None, extra_headers: dict[str, str] | None = None) -> None:
            raw = b"" if payload is None else json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self._send_raw(status, raw, "application/json; charset=utf-8", extra_headers)

        def _send_raw(self, status: int, raw: bytes, content_type: str, extra_headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "same-origin")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            if raw:
                self.wfile.write(raw)

        def _err(self, status: int, code: str, message: str, **extra: object) -> None:
            obj: dict[str, object] = {"code": code, "message": message}
            obj.update(extra)
            self._send_json(status, {"error": obj})

        def _session(self) -> dict | None:
            cookie = self.headers.get("Cookie", "")
            for part in cookie.split(";"):
                k, _, v = part.strip().partition("=")
                if k == "dm_session" and v in self.st.sessions:
                    return self.st.sessions[v]
            return None

        def _check_csrf(self, sess: dict) -> bool:
            if self.headers.get("Origin") != self.st.origin:
                self._err(403, "origin_refused", "Origin mismatch.")
                return False
            if self.headers.get("X-CSRF-Token") != sess["csrf"]:
                self._err(403, "csrf_failed", "CSRF token invalid.")
                return False
            return True

        def _read_json(self) -> tuple[bytes, dict] | None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length else b""
            try:
                parsed = json.loads(raw.decode("utf-8"))
                if not isinstance(parsed, dict):
                    raise ValueError("not object")
                return raw, parsed
            except Exception:
                self._err(400, "invalid_request", "Invalid JSON object.")
                return None

        def _check_replay(self, req_id: str, actor: str, op: str, site_id: str | None, raw: bytes, exp_rev: int | None) -> bool:
            digest = hashlib.sha256(raw).hexdigest()
            existing = self.st.replays.get(req_id)
            if not existing:
                return False
            if (
                existing["actor"] == actor
                and existing["op"] == op
                and existing["site_id"] == site_id
                and existing["digest"] == digest
                and existing["expected_revision"] == exp_rev
            ):
                self._send_raw(
                    existing["status"],
                    existing["raw_response"],
                    "application/json; charset=utf-8",
                    {"Idempotent-Replay": "true"},
                )
                return True
            self._err(409, "request_reused", "Request ID was already used with different parameters.")
            return True

        def _store_and_send(
            self,
            req_id: str,
            actor: str,
            op: str,
            site_id: str | None,
            raw_req: bytes,
            exp_rev: int | None,
            status: int,
            payload: dict,
            drop_connection: bool = False,
        ) -> None:
            raw_resp = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.st.replays[req_id] = {
                "actor": actor,
                "op": op,
                "site_id": site_id,
                "digest": hashlib.sha256(raw_req).hexdigest(),
                "expected_revision": exp_rev,
                "status": status,
                "raw_response": raw_resp,
            }
            if drop_connection:
                # Send truncated HTTP response after commit so HTTP/1.1 client
                # cannot silently auto-retry PUT and must surface an uncertain error.
                self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 512\r\n\r\n{\"site\":")
                self.wfile.flush()
                self.close_connection = True
                return
            self._send_raw(status, raw_resp, "application/json; charset=utf-8")

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if path.startswith("/api/v1/"):
                self._handle_api_get(path, urllib.parse.parse_qs(parsed.query))
                return
            rel = "index.html" if path == "/" else path.lstrip("/")
            target = (frontend_dir / rel).resolve()
            if not str(target).startswith(str(frontend_dir.resolve())) or not target.is_file():
                self._err(404, "not_found", "Not found.")
                return
            ctype, _ = mimetypes.guess_type(str(target))
            self._send_raw(200, target.read_bytes(), ctype or "application/octet-stream")

        def _handle_api_get(self, path: str, query: dict[str, list[str]]) -> None:
            sess = self._session()
            if not sess:
                self._err(401, "unauthenticated", "Sign in required.")
                return
            with self.st.lock:
                if path == "/api/v1/auth/me":
                    if self.st.next_auth_me_2xx_override is not None:
                        override = self.st.next_auth_me_2xx_override
                        self.st.next_auth_me_2xx_override = None
                        self._send_json(200, override)
                        return
                    self._send_json(200, {
                        "user": {"username": sess["username"]},
                        "csrf_token": sess["csrf"],
                        "capabilities": self.st.capabilities_override if self.st.capabilities_override is not None else P1_CAPABILITIES,
                    })
                    return
                if path == "/api/v1/settings/access":
                    self._send_json(200, {
                        "origin": self.st.origin,
                        "listen": {"address": "127.0.0.1", "port": self.st.port},
                        "tls": {
                            "mode": "self_signed",
                            "subject_alt_names": ["IP:127.0.0.1"],
                            "not_after": "2027-12-05T00:00:00Z",
                            "sha256_fingerprint": "AA:BB:CC:DD:TEST:FINGERPRINT",
                        },
                        "trusted_proxies": [],
                        "hostname": {"status": "not_configured"},
                        "capabilities": self.st.capabilities_override if self.st.capabilities_override is not None else P1_CAPABILITIES,
                    })
                    return
                if path == "/api/v1/sites":
                    want = (query.get("state") or ["all"])[0]
                    rows = sorted(self.st.sites.values(), key=lambda s: (s["hostname"], s["site_id"]))
                    if want in ("active", "stopped"):
                        rows = [s for s in rows if s["state"] == want]
                    self._send_json(200, {"sites": rows, "next_cursor": None})
                    return
                parts = path.strip("/").split("/")
                if len(parts) >= 4 and parts[:3] == ["api", "v1", "sites"]:
                    site_id = parts[3]
                    site = self.st.sites.get(site_id)
                    if not site:
                        self._err(404, "site_not_found", "Site not found.")
                        return
                    if len(parts) == 4:
                        self._send_json(200, {"site": site})
                        return
                    if len(parts) == 5 and parts[4] == "schedules":
                        checks_out = {}
                        for name in CHECK_NAMES:
                            c = site["checks"][name]
                            runs = []
                            if site["state"] == "active" and c["enabled"]:
                                runs = ["2026-12-05T12:00:00+00:00", "2026-12-05T13:00:00+00:00"]
                            checks_out[name] = {"enabled": c["enabled"], "schedule": c["schedule"], "next_runs": runs, "no_run_within_window": False}
                        self._send_json(200, {
                            "site_id": site["site_id"],
                            "state": site["state"],
                            "revision": site["revision"],
                            "timezone": site["timezone"],
                            "checks": checks_out,
                        })
                        return
                    if len(parts) == 5 and parts[4] == "audit":
                        self._send_json(200, {"events": self.st.audit.get(site_id, []), "next_cursor": None})
                        return
            self._err(404, "not_found", "Unknown endpoint.")

        def do_POST(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            if path == "/api/v1/auth/login":
                got = self._read_json()
                if not got:
                    return
                _, data = got
                if self.st.next_login_2xx_override is not None:
                    override = self.st.next_login_2xx_override
                    self.st.next_login_2xx_override = None
                    self._send_json(200, override)
                    return
                if data.get("username") in ("admin", "secondadmin") and data.get("password") == "correct-test-pass":
                    user = data["username"]
                    tok, csrf = self.st.new_session(user)
                    self._send_json(
                        200,
                        {"user": {"username": user}, "csrf_token": csrf},
                        {"Set-Cookie": f"dm_session={tok}; Path=/; HttpOnly; SameSite=Strict"},
                    )
                    return
                self._err(401, "invalid_credentials", "Invalid credentials.")
                return

            sess = self._session()
            if not sess:
                self._err(401, "unauthenticated", "Sign in required.")
                return
            if not self._check_csrf(sess):
                return
            got = self._read_json()
            if not got:
                return
            raw, data = got

            with self.st.lock:
                if path == "/api/v1/auth/logout":
                    if self.st.fail_next_logout_status is not None:
                        st_code = self.st.fail_next_logout_status
                        self.st.fail_next_logout_status = None
                        self._err(st_code, "busy", "Temporary logout failure.")
                        return
                    cookie = self.headers.get("Cookie", "")
                    for part in cookie.split(";"):
                        k, _, v = part.strip().partition("=")
                        if k == "dm_session":
                            self.st.sessions.pop(v, None)
                    self._send_json(204, None, {"Set-Cookie": "dm_session=; Path=/; Max-Age=0"})
                    return

                if path == "/api/v1/schedules/preview":
                    sched = str(data.get("schedule", ""))
                    if len(sched.split()) != 5:
                        self._err(422, "invalid_fields", "Invalid cron schedule.", fields={"schedule": ["must have 5 fields"]})
                        return
                    self._send_json(200, {
                        "timezone": data.get("timezone", "UTC"),
                        "schedule": sched,
                        "next_runs": ["2026-12-05T12:05:00+00:00", "2026-12-05T13:05:00+00:00"],
                        "no_run_within_window": False,
                    })
                    return

                if path == "/api/v1/sites":
                    req_id = str(data.get("request_id", ""))
                    if self._check_replay(req_id, sess["username"], "create", None, raw, None):
                        return
                    host = str(data.get("hostname", "")).strip().lower()
                    if not host or "." not in host:
                        self._err(422, "invalid_fields", "Invalid hostname.", fields={"hostname": ["must be a valid FQDN"]})
                        return
                    try:
                        host = host.encode("idna").decode("ascii").lower()
                    except UnicodeError:
                        self._err(422, "invalid_fields", "Invalid IDNA hostname.", fields={"hostname": ["invalid IDNA"]})
                        return
                    if any(s["hostname"] == host for s in self.st.sites.values()):
                        self._err(409, "hostname_exists", "Hostname already exists.")
                        return
                    site_id = str(uuid.uuid4())
                    now = _now_iso()
                    site = {
                        "site_id": site_id,
                        "hostname": host,
                        "state": "active",
                        "revision": 1,
                        "timezone": str(data.get("timezone") or "UTC"),
                        "checks": data.get("checks") or json.loads(json.dumps(DEFAULT_CHECKS)),
                        "created_at": now,
                        "updated_at": now,
                        "stopped_at": None,
                    }
                    self.st.sites[site_id] = site
                    self.st.add_audit(site_id, sess["username"], "create", req_id, None, 1, {"hostname": host})
                    self._store_and_send(req_id, sess["username"], "create", None, raw, None, 201, {"site": site})
                    return

                parts = path.strip("/").split("/")
                if len(parts) == 5 and parts[:3] == ["api", "v1", "sites"] and parts[4] in ("stop", "restore"):
                    site_id, op = parts[3], parts[4]
                    req_id = str(data.get("request_id", ""))
                    exp_rev = data.get("expected_revision")
                    if self._check_replay(req_id, sess["username"], op, site_id, raw, exp_rev):
                        return
                    site = self.st.sites.get(site_id)
                    if not site:
                        self._err(404, "site_not_found", "Site not found.")
                        return
                    if exp_rev != site["revision"]:
                        self._err(409, "stale_revision", "Stale revision.", current_revision=site["revision"])
                        return
                    if op == "stop":
                        if site["state"] == "stopped":
                            self._err(409, "already_stopped", "Already stopped.")
                            return
                        prev = site["revision"]
                        site["state"] = "stopped"
                        site["revision"] += 1
                        site["stopped_at"] = _now_iso()
                        site["updated_at"] = site["stopped_at"]
                        summary = {"reason": data["reason"]} if "reason" in data else {}
                        self.st.add_audit(site_id, sess["username"], "stop", req_id, prev, site["revision"], summary)
                        self._store_and_send(req_id, sess["username"], "stop", site_id, raw, exp_rev, 200, {"site": site})
                        return
                    if op == "restore":
                        if site["state"] != "stopped":
                            self._err(409, "not_stopped", "Site is not stopped.")
                            return
                        prev = site["revision"]
                        site["state"] = "active"
                        site["revision"] += 1
                        site["stopped_at"] = None
                        site["updated_at"] = _now_iso()
                        self.st.add_audit(site_id, sess["username"], "restore", req_id, prev, site["revision"], {})
                        self._store_and_send(req_id, sess["username"], "restore", site_id, raw, exp_rev, 200, {"site": site})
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
            raw, data = got
            parts = path.strip("/").split("/")
            if not (len(parts) == 5 and parts[:3] == ["api", "v1", "sites"] and parts[4] == "schedules"):
                self._err(404, "not_found", "Unknown endpoint.")
                return
            site_id = parts[3]
            req_id = str(data.get("request_id", ""))
            exp_rev = data.get("expected_revision")
            hold_ev = None
            with self.st.lock:
                self.st.recorded_schedule_bodies.append(raw)
                if self.st.next_schedule_refusal_queue:
                    st_code, err_code = self.st.next_schedule_refusal_queue.pop(0)
                    self._err(st_code, err_code, f"Simulated pre-store refusal ({st_code}).")
                    return
                if self.st.next_schedule_2xx_override is not None:
                    override = self.st.next_schedule_2xx_override
                    self.st.next_schedule_2xx_override = None
                    self._send_json(200, override)
                    return
                if self.st.hold_next_schedule_event is not None:
                    hold_ev = self.st.hold_next_schedule_event
                    self.st.hold_next_schedule_event = None
                    if self.st.schedule_in_flight_event is not None:
                        self.st.schedule_in_flight_event.set()
            if hold_ev is not None:
                hold_ev.wait(timeout=8.0)
            with self.st.lock:
                if self._check_replay(req_id, sess["username"], "update_schedules", site_id, raw, exp_rev):
                    return
                site = self.st.sites.get(site_id)
                if not site:
                    self._err(404, "site_not_found", "Site not found.")
                    return
                if exp_rev != site["revision"]:
                    self._err(409, "stale_revision", "Stale revision.", current_revision=site["revision"])
                    return
                tz = data.get("timezone")
                checks = data.get("checks")
                if tz == site["timezone"] and checks == site["checks"]:
                    self._err(422, "no_changes", "No schedule changes.")
                    return
                prev = site["revision"]
                site["timezone"] = tz
                site["checks"] = checks
                site["revision"] += 1
                site["updated_at"] = _now_iso()
                self.st.add_audit(site_id, sess["username"], "update_schedules", req_id, prev, site["revision"], {"timezone": tz})
                drop = self.st.drop_next_schedule_response
                self.st.drop_next_schedule_response = False
                self._store_and_send(
                    req_id, sess["username"], "update_schedules", site_id, raw, exp_rev,
                    200, {"site": site}, drop_connection=drop
                )

    server = _ThreadedServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    origin = f"http://127.0.0.1:{port}"
    state = ContractState(origin, port)
    state_holder.append(state)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, state, origin
