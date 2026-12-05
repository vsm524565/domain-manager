"""Offline loopback mock implementing Domain Manager API contract v1 (P1 + P2a).

Strictly for offline browser UI testing with injected fake check observations,
fake provider/sender outcomes, configurable component heartbeats (-5..60s),
stop/restore generation semantics, and malformed-response / dropped-response
fault injection. Zero outbound network calls.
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
import time
import urllib.parse
import uuid
from datetime import datetime, timezone

CHECK_ORDER = ("dns", "https", "tls", "http", "mail_dns", "registration")
IMPLEMENTED_CHECKS = {"dns", "https", "tls", "http"}
DEFAULT_CHECKS = {
    "dns": {"enabled": True, "schedule": "* * * * *"},
    "https": {"enabled": True, "schedule": "* * * * *"},
    "tls": {"enabled": True, "schedule": "0 * * * *"},
    "http": {"enabled": True, "schedule": "15 * * * *"},
    "mail_dns": {"enabled": True, "schedule": "30 * * * *"},
    "registration": {"enabled": True, "schedule": "0 9 * * *"},
}

SECRET_TOKEN_CANARY = "999999999:AAFakeBotTokenCanaryNeverInDom"
SECRET_CHAT_CANARY = "-1009998887890"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class P2ContractState:
    def __init__(self, origin: str, port: int) -> None:
        self.lock = threading.Lock()
        self.origin = origin
        self.port = port
        self.users = {"admin": "correct-test-pass", "operator": "operator-test-pass"}
        self.sessions: dict[str, dict[str, str]] = {}
        self.sites: dict[str, dict] = {}
        self.site_generation: dict[str, int] = {}
        self.audit: dict[str, list[dict]] = {}
        self.idempotency: dict[str, dict] = {}

        # P2a runtime & heartbeats
        self.monitoring_enabled = True
        now = _now_iso()
        self.components: dict[str, dict] = {
            "scheduler": {"state": "alive", "last_beat": now, "age_seconds": 3},
            "checker": {"state": "alive", "last_beat": now, "age_seconds": 4},
            "delivery": {"state": "alive", "last_beat": now, "age_seconds": 2},
        }

        # P2a checks, results, incidents
        self._next_result_id = 1
        self.results: dict[str, list[dict]] = {}  # site_id -> newest first
        self.result_generation: dict[int, int] = {}
        self.check_freshness_overrides: dict[tuple[str, str], str] = {}
        self.consecutive_fails: dict[tuple[str, str], int] = {}
        self.incidents: list[dict] = []  # newest first

        # P2a channels & notifications (secrets kept server-side only, never returned)
        ch_id = str(uuid.uuid4())
        self.channels: dict[str, dict] = {
            ch_id: {
                "channel_id": ch_id,
                "kind": "telegram",
                "label": "Ops Telegram",
                "destination_masked": "***7890",
                "enabled": True,
                "revision": 1,
                "needs_attention": False,
                "backoff_until": None,
                "created_at": now,
                "updated_at": now,
            }
        }
        self._channel_secrets = {ch_id: {"token": SECRET_TOKEN_CANARY, "chat_id": SECRET_CHAT_CANARY}}
        self.primary_channel_id = ch_id
        self.notifications: list[dict] = []  # newest first

        # Fault injection & recording hooks
        self.recorded_channel_bodies: list[bytes] = []
        self.recorded_create_channel_bodies: list[bytes] = []
        self.recorded_rotate_bodies: list[bytes] = []
        self.recorded_test_bodies: list[bytes] = []
        self.drop_next_channel_response = False
        self.drop_next_create_channel_response = False
        self.drop_next_rotate_response = False
        self.drop_next_test_response = False
        self.next_channel_refusal_queue: list[tuple[int, str]] = []
        self.next_create_channel_refusal_queue: list[tuple[int, str]] = []
        self.next_rotate_refusal_queue: list[tuple[int, str]] = []
        self.next_test_refusal_queue: list[tuple[int, str]] = []
        self.hold_next_create_channel_event: threading.Event | None = None
        self.create_channel_in_flight_event: threading.Event | None = None
        self.hold_next_runtime_event: threading.Event | None = None
        self.runtime_in_flight_event: threading.Event | None = None
        self.runtime_get_count = 0
        self.mutation_count = 0
        self.runtime_override: dict | None = None
        self.runtime_error_status: int | None = None
        self.site_status_error_status: int | None = None
        self.sites_list_error_status: int | None = None
        self.site_detail_error_status: int | None = None
        self.hold_next_sites_list_event: threading.Event | None = None
        self.sites_list_in_flight_event: threading.Event | None = None
        self.next_status_override: dict | None = None
        self.next_channel_2xx_override: dict | None = None
        self.next_test_2xx_override: dict | None = None

    def _capabilities(self) -> dict[str, bool]:
        def fresh(name: str) -> bool:
            c = self.components[name]
            return (
                c["state"] == "alive"
                and isinstance(c["age_seconds"], int)
                and -5 <= c["age_seconds"] <= 60
                and bool(c["last_beat"])
            )

        enabled_ch = sum(1 for c in self.channels.values() if c["enabled"])
        return {
            "monitoring_active": bool(self.monitoring_enabled and fresh("scheduler") and fresh("checker")),
            "delivery": bool(fresh("delivery") and enabled_ch > 0),
            "hostname_activation": False,
            "purge": False,
        }

    def runtime_payload(self) -> dict:
        ch_list = list(self.channels.values())
        return {
            "monitoring_enabled": self.monitoring_enabled,
            "components": {k: dict(v) for k, v in self.components.items()},
            "checks": {name: ("implemented" if name in IMPLEMENTED_CHECKS else "unsupported") for name in CHECK_ORDER},
            "channels": {
                "configured": len(ch_list),
                "enabled": sum(1 for c in ch_list if c["enabled"]),
                "needs_attention": sum(1 for c in ch_list if c["needs_attention"]),
            },
            "capabilities": self._capabilities(),
        }

    def create_site(self, hostname: str, tz: str = "UTC") -> dict:
        site_id = str(uuid.uuid4())
        now = _now_iso()
        site = {
            "site_id": site_id,
            "hostname": hostname.strip().lower(),
            "state": "active",
            "revision": 1,
            "timezone": tz,
            "checks": json.loads(json.dumps(DEFAULT_CHECKS)),
            "created_at": now,
            "updated_at": now,
            "stopped_at": None,
        }
        self.sites[site_id] = site
        self.site_generation[site_id] = 1
        self.results[site_id] = []
        self.audit[site_id] = [
            {
                "event_id": 1,
                "at": now,
                "actor": "admin",
                "op": "create",
                "request_id": "seed_request_000001",
                "from_revision": None,
                "to_revision": 1,
                "summary": {"hostname": site["hostname"]},
            }
        ]
        return site

    def queue_notification(self, kind: str, event: str, channel_id: str, incident_id: str | None = None, site_id: str | None = None) -> dict:
        ch = self.channels[channel_id]
        n = {
            "notification_id": str(uuid.uuid4()),
            "kind": kind,
            "event": event,
            "incident_id": incident_id,
            "site_id": site_id,
            "channel_id": channel_id,
            "destination_masked": ch["destination_masked"],
            "state": "pending",
            "attempts": 0,
            "possible_duplicate": False,
            "retry_cancelled": False,
            "created_at": _now_iso(),
            "handed_off_at": None,
            "finished_at": None,
            "last_code": None,
        }
        self.notifications.insert(0, n)
        return n

    def record_check_result(self, site_id: str, check: str, outcome: str, code: str, detail: dict | None = None, latency_ms: int = 120) -> dict:
        with self.lock:
            site = self.sites[site_id]
            now = _now_iso()
            rid = self._next_result_id
            self._next_result_id += 1
            res = {
                "result_id": rid,
                "site_id": site_id,
                "check": check,
                "scheduled_at": now,
                "started_at": now,
                "finished_at": now,
                "latency_ms": latency_ms,
                "outcome": outcome,
                "code": code,
                "detail": detail if detail is not None else {},
            }
            self.results.setdefault(site_id, []).insert(0, res)
            self.result_generation[rid] = self.site_generation.get(site_id, 1)

            if outcome == "unsupported":
                return res

            open_inc = next(
                (i for i in self.incidents if i["site_id"] == site_id and i["check"] == check and i["state"] == "open"),
                None,
            )
            key = (site_id, check)
            if outcome in ("fail", "error"):
                self.consecutive_fails[key] = self.consecutive_fails.get(key, 0) + 1
                if open_inc is not None:
                    open_inc["last_code"] = code
                elif self.consecutive_fails[key] >= 2:
                    inc = {
                        "incident_id": str(uuid.uuid4()),
                        "site_id": site_id,
                        "hostname": site["hostname"],
                        "check": check,
                        "state": "open",
                        "opened_at": now,
                        "resolved_at": None,
                        "resolution": None,
                        "last_code": code,
                    }
                    self.incidents.insert(0, inc)
                    for ch in self.channels.values():
                        if ch["enabled"]:
                            self.queue_notification("incident", "opened", ch["channel_id"], inc["incident_id"], site_id)
            elif outcome == "ok":
                self.consecutive_fails[key] = 0
                if open_inc is not None:
                    open_inc["state"] = "resolved"
                    open_inc["resolved_at"] = now
                    open_inc["resolution"] = "recovered"
                    for ch in self.channels.values():
                        if ch["enabled"]:
                            self.queue_notification("incident", "recovered", ch["channel_id"], open_inc["incident_id"], site_id)
            return res

    def set_notification_state(
        self,
        notification_id: str,
        state: str,
        last_code: str,
        *,
        attempts: int = 1,
        possible_duplicate: bool = False,
        retry_cancelled: bool = False,
        mark_channel_attention: bool = False,
    ) -> dict:
        with self.lock:
            n = next(x for x in self.notifications if x["notification_id"] == notification_id)
            now = _now_iso()
            n["state"] = state
            n["last_code"] = last_code
            n["attempts"] = attempts
            n["possible_duplicate"] = possible_duplicate
            n["retry_cancelled"] = retry_cancelled
            if state in ("sending", "sent", "unknown", "dead", "retrying") and not n["handed_off_at"]:
                n["handed_off_at"] = now
            if state in ("sent", "dead", "suppressed"):
                n["finished_at"] = now
            if mark_channel_attention:
                ch = self.channels.get(n["channel_id"])
                if ch:
                    ch["needs_attention"] = True
                    ch["updated_at"] = now
            return n

    def apply_stop_effects(self, site_id: str) -> None:
        now = _now_iso()
        for inc in self.incidents:
            if inc["site_id"] == site_id and inc["state"] == "open":
                inc["state"] = "resolved"
                inc["resolved_at"] = now
                inc["resolution"] = "site_stopped"
        for n in self.notifications:
            if n["site_id"] != site_id:
                continue
            if n["state"] in ("pending", "retrying"):
                n["state"] = "suppressed"
                n["last_code"] = "site_stopped"
                n["finished_at"] = now
            elif n["state"] == "unknown":
                n["retry_cancelled"] = True
            # Note: state == "sending" is intentionally left untouched (in-flight cutoff)

    def site_status_payload(self, site_id: str) -> dict:
        site = self.sites[site_id]
        site_results = self.results.get(site_id, [])
        gen = self.site_generation.get(site_id, 1)
        caps = self._capabilities()
        engine_alive = caps["monitoring_active"]
        checks_out: dict[str, dict] = {}
        for name in CHECK_ORDER:
            sup = "implemented" if name in IMPLEMENTED_CHECKS else "unsupported"
            enabled = site["checks"][name]["enabled"]
            inc = next((i for i in self.incidents if i["site_id"] == site_id and i["check"] == name and i["state"] == "open"), None)
            # Only results from the current generation belong to current check status;
            # earlier generations remain in /results history only.
            last_gen = next(
                (r for r in site_results if r["check"] == name and self.result_generation.get(r["result_id"]) == gen),
                None,
            )
            if sup == "unsupported":
                freshness = "unsupported"
                last = None
                next_run = None
            elif site["state"] == "stopped":
                freshness = "stopped"
                last = last_gen
                next_run = None
            elif not enabled:
                freshness = "disabled"
                last = None
                next_run = None
            elif not engine_alive:
                freshness = "unavailable"
                last = last_gen
                next_run = None
            else:
                override = self.check_freshness_overrides.get((site_id, name))
                last = last_gen
                if override:
                    freshness = override
                elif last is None:
                    freshness = "pending"
                else:
                    freshness = "fresh"
                next_run = "2026-12-05T21:00:00Z" if freshness != "unavailable" else None
            checks_out[name] = {
                "support": sup,
                "enabled": enabled,
                "freshness": freshness,
                "last_result": last,
                "open_incident": inc,
                "next_run": next_run,
            }
        return {
            "site_id": site_id,
            "state": site["state"],
            "generation": gen,
            "checks": checks_out,
        }
