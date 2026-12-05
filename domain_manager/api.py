"""JSON API /api/v1 (docs/api-contract.md). Transport-independent: the
server builds a Request and sends back (status, body, headers)."""

import re
import sqlite3
from dataclasses import dataclass, field
from urllib.parse import parse_qs

from . import api_channels, api_monitor, auth, config as config_mod, jsonbody, proxy_access, runtime, schedules, sites, views
from .errors import ApiError, encode

COOKIE = "__Host-dm_session"
LOGIN_PATH = "/api/v1/auth/login"
SITE = r"(?P<site_id>[^/]+)"
ROUTES = [  # (pattern, {method: handler name})
    (r"/auth/login", {"POST": "login"}),
    (r"/auth/logout", {"POST": "logout"}),
    (r"/auth/me", {"GET": "me"}),
    (r"/sites", {"GET": "list_sites", "POST": "create_site"}),
    (rf"/sites/{SITE}", {"GET": "get_site"}),
    (rf"/sites/{SITE}/schedules", {"GET": "get_schedules", "PUT": "put_schedules"}),
    (rf"/sites/{SITE}/stop", {"POST": "stop_site"}),
    (rf"/sites/{SITE}/restore", {"POST": "restore_site"}),
    (rf"/sites/{SITE}/audit", {"GET": "site_audit"}),
    (r"/schedules/preview", {"POST": "preview"}),
    (r"/settings/access", {"GET": "access"}),
]
ROUTES += api_monitor.ROUTES
ROUTES += api_channels.ROUTES
COMPILED = [(re.compile(f"/api/v1{p}"), methods) for p, methods in ROUTES]


@dataclass
class Request:
    method: str
    path: str
    query: str
    headers: dict            # lower-case name -> list of values
    client: str
    body: bytes = b""
    session: dict = None
    params: dict = field(default_factory=dict)

    def header(self, name):
        values = self.headers.get(name.lower(), [])
        return values[0] if len(values) == 1 else None

    def headers_named(self, name):
        return self.headers.get(name.lower(), [])

    def cookie(self, name):
        found = []
        for header in self.headers_named("cookie"):
            for item in header.split(";"):
                key, _, value = item.strip().partition("=")
                if key == name:
                    found.append(value)
        return found[0] if len(found) == 1 else None

    def arg(self, name):
        values = parse_qs(self.query, keep_blank_values=True).get(name)
        if values is None:
            return None
        if len(values) != 1:
            raise ApiError(400, "invalid_request", f"{name} given more than once.")
        return values[0]


def _json(status, payload, headers=()):
    return status, encode(payload), list(headers)


class App(api_monitor.MonitorMixin, api_channels.ChannelCredentialsMixin):
    def __init__(self, db, config, throttle=None):
        self.db, self.config = db, config
        self.origin = config["origin"]
        self.throttle = throttle or auth.Throttle()

    # -- entry points ---------------------------------------------------
    # The server calls preflight() with headers only, then reads the body and
    # calls execute(). Order (api-contract.md §1): session (every path except
    # POST /auth/login) -> route -> Origin/Sec-Fetch-Site -> CSRF; no body is
    # read for a request that fails any of these.
    def preflight(self, request):
        """Handler name, or an ApiError to send without reading the body."""
        if request.path != LOGIN_PATH:
            token = request.cookie(COOKIE)
            request.session = auth.get_session(self.db, token) if token else None
            if request.session is None:
                raise ApiError(401, "unauthenticated", "Sign in first.")
        name, request.params = self._route(request)
        if request.method in ("POST", "PUT"):
            self._check_origin(request)
            if name != "login" and not auth.csrf_matches(request.session, request.header("x-csrf-token")):
                raise ApiError(403, "csrf_failed", "The CSRF token is missing or wrong.")
        return name

    def execute(self, request, name):
        return getattr(self, name)(request)

    def handle(self, request):
        """preflight + execute with errors as responses (in-process callers)."""
        return self.respond(lambda: self.execute(request, self.preflight(request)))

    @staticmethod
    def respond(call):
        try:
            return call()
        except ApiError as error:
            return error.status, error.body(), list(error.headers)
        except jsonbody.BodyError as error:
            return error.status, ApiError(error.status, error.code, error.message).body(), []
        except sqlite3.OperationalError as error:
            if "locked" in str(error) or "busy" in str(error):
                busy = ApiError(503, "busy", "The service is busy; retry shortly.",
                                headers=[("Retry-After", "1")])
                return busy.status, busy.body(), list(busy.headers)
            raise

    def _route(self, request):
        for pattern, methods in COMPILED:
            match = pattern.fullmatch(request.path)
            if match:
                if request.method not in methods:
                    raise ApiError(405, "method_not_allowed", "Method not allowed.",
                                   headers=[("Allow", ", ".join(sorted(methods)))])
                return methods[request.method], match.groupdict()
        raise ApiError(404, "not_found", "No such endpoint.")

    def _check_origin(self, request):
        site = request.headers_named("sec-fetch-site")
        if request.headers_named("origin") != [self.origin] or site not in ([], ["same-origin"]):
            raise ApiError(403, "origin_refused", "The request did not come from this application.")

    def _ok(self, payload):
        return _json(200, payload)

    def _capabilities(self):
        caps = runtime.capabilities(self.db.read())
        caps["hostname_activation"] = proxy_access.enabled(self.config)
        return caps

    def _body(self, request, required, optional=()):
        data = jsonbody.parse(request.body, request.header("content-type"))
        jsonbody.only_keys(data, required, optional)
        return data

    def _site_id(self, request):
        site_id = sites.valid_site_id(request.params["site_id"])
        if site_id is None:
            raise ApiError(404, "site_not_found", "No such site.")
        return site_id

    # -- auth -----------------------------------------------------------
    def login(self, request):
        data = self._body(request, ("username", "password"))
        username, password = data["username"], data["password"]
        user_key = f"user:{username if isinstance(username, str) else ''}"[:64]
        # A loopback proxy shares one peer address across all visitors. Keep
        # account throttling; per-client limits belong at the HTTPS frontend.
        keys = (user_key,) if proxy_access.enabled(self.config) else (f"ip:{request.client}", user_key)
        wait = self.throttle.retry_after(*keys)
        if wait:
            raise ApiError(429, "too_many_attempts", "Too many failed sign-ins; wait and try again.",
                           headers=[("Retry-After", str(wait))])
        user = auth.authenticate(self.db, username, password)
        if user is None:
            self.throttle.failure(*keys)
            raise ApiError(401, "invalid_credentials", "The username or password is wrong.")
        self.throttle.success(*keys)
        token, csrf = auth.create_session(self.db, user)
        cookie = f"{COOKIE}={token}; Path=/; Secure; HttpOnly; SameSite=Strict"
        return _json(200, {"user": {"username": user}, "csrf_token": csrf}, [("Set-Cookie", cookie)])

    def logout(self, request):
        if request.body:
            self._body(request, ())
        auth.revoke_session(self.db, request.cookie(COOKIE))
        clear = f"{COOKIE}=; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=0"
        return 204, b"", [("Set-Cookie", clear)]

    def me(self, request):
        return _json(200, {"user": {"username": request.session["username"]},
                           "csrf_token": request.session["csrf_token"],
                           "capabilities": self._capabilities()})

    # -- sites ----------------------------------------------------------
    def list_sites(self, request):
        state = request.arg("state") or "all"
        return _json(200, views.list_sites(self.db.read(), state, views.parse_limit(request.arg("limit")),
                                           request.arg("cursor")))

    def get_site(self, request):
        site = views.site_payload(self.db.read(), self._site_id(request))
        if site is None:
            raise ApiError(404, "site_not_found", "No such site.")
        return _json(200, {"site": site})

    def _mutation(self, result):
        status, body, replayed = result
        return status, body, [("Idempotent-Replay", "true")] if replayed else []

    def create_site(self, request):
        data = self._body(request, ("request_id", "hostname"), ("timezone", "checks"))
        jsonbody.request_id(data)
        return self._mutation(sites.create(self.db, request.session["username"], data, request.body))

    def put_schedules(self, request):
        site_id = self._site_id(request)
        data = self._body(request, ("request_id", "expected_revision", "timezone", "checks"))
        jsonbody.request_id(data)
        jsonbody.revision(data)
        return self._mutation(sites.update_schedules(self.db, request.session["username"], site_id,
                                                     data, request.body))

    def _state(self, request, target, optional):
        site_id = self._site_id(request)
        data = self._body(request, ("request_id", "expected_revision"), optional)
        jsonbody.request_id(data)
        jsonbody.revision(data)
        return self._mutation(sites.set_state(self.db, request.session["username"], site_id, data,
                                              request.body, target))

    def stop_site(self, request):
        return self._state(request, "stopped", ("reason",))

    def restore_site(self, request):
        return self._state(request, "active", ())

    def site_audit(self, request):
        site_id = self._site_id(request)
        if views.site_payload(self.db.read(), site_id) is None:
            raise ApiError(404, "site_not_found", "No such site.")
        return _json(200, views.audit_events(self.db.read(), site_id,
                                             views.parse_limit(request.arg("limit")), request.arg("cursor")))

    # -- schedules ------------------------------------------------------
    def get_schedules(self, request):
        count = views.parse_limit(request.arg("count"), default=3, maximum=10)
        return _json(200, views.schedules_view(self.db.read(), self._site_id(request), count))

    def preview(self, request):
        data = self._body(request, ("timezone", "schedule"), ("count",))
        count = data.get("count", 3)
        if type(count) is not int or not 1 <= count <= 10:
            raise ApiError(400, "invalid_request", "count must be an integer 1-10.")
        for field_name, check in (("timezone", lambda: schedules.timezone(data["timezone"])),
                                  ("schedule", lambda: schedules.compile_cron(data["schedule"]))):
            try:
                check()
            except schedules.ScheduleError as error:
                raise ApiError(422, "invalid_fields", "Some fields are not valid.",
                               fields={field_name: [str(error)]}) from None
        normalized, runs = schedules.preview(data["schedule"], data["timezone"], count)
        return _json(200, {"timezone": data["timezone"], "schedule": normalized, "next_runs": runs,
                           "no_run_within_window": not runs})

    # -- settings -------------------------------------------------------
    def access(self, request):
        tls = self.config["tls"]
        proxy = proxy_access.enabled(self.config)
        return _json(200, {
            "origin": self.origin,
            "listen": {"address": self.config["address"], "port": self.config["port"],
                       **({"scheme": "http"} if proxy else {})},
            "tls": {"mode": tls["mode"], "subject_alt_names": tls["subject_alt_names"],
                    "not_after": tls["not_after"], "sha256_fingerprint": None if proxy else config_mod.fingerprint(tls["cert"])},
            "trusted_proxies": [],
            "hostname": {"status": "configured", "mode": "manual_reverse_proxy"} if proxy else {"status": "not_configured"},
            "capabilities": self._capabilities()})
