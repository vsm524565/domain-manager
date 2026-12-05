"""HTTPS server: TLS per connection, Host check, bounded requests, API and
static UI. One process; threads per connection, at most MAX_CONNECTIONS."""

import os
import re
import socket
import ssl
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from . import api, jsonbody

MAX_CONNECTIONS = 64
REQUEST_TIMEOUT = 15          # seconds per socket operation
REQUEST_DEADLINE = 20         # seconds, absolute: TLS handshake + request line + headers + body
CONTENT_LENGTH_RE = re.compile(r"[0-9]{1,9}", re.ASCII)
SECURITY_HEADERS = [
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "same-origin"),
]
API_CSP = "default-src 'none'; frame-ancestors 'none'"
UI_CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
          "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
STATIC_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
                ".ico": "image/x-icon"}
DEFAULT_FRONTEND = Path(__file__).resolve().parents[1] / "frontend"


class Handler(BaseHTTPRequestHandler):
    server_version = "domain-manager"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):   # never logs bodies, cookies or headers
        sys.stderr.write(f"domain-manager: {self.client_address[0]} {fmt % args}\n")

    def _send(self, status, body, content_type, headers, csp):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", csp)
        for name, value in SECURITY_HEADERS:
            self.send_header(name, value)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def _error(self, status, code, message, headers=()):
        body = api.ApiError(status, code, message).body()
        self._send(status, body, "application/json", headers, API_CSP)

    def _body_length(self):
        """Declared body length, or an error tuple. Strict ASCII digits with a
        bounded length are checked before int(), so no header value can raise."""
        if self.headers.get_all("Transfer-Encoding"):
            return None, (400, "invalid_request", "Chunked bodies are not accepted.")
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) > 1 or (lengths and not CONTENT_LENGTH_RE.fullmatch(lengths[0])):
            return None, (400, "invalid_request", "Invalid Content-Length.")
        length = int(lengths[0]) if lengths else 0
        if length > jsonbody.MAX_BODY:
            return None, (413, "body_too_large", "The body is larger than 64 KiB.")
        return length, None

    def dispatch(self):
        self.close_connection = True
        app = self.server.app
        if self.headers.get_all("Host") != [app.config["host"]]:
            return self._error(400, "bad_host", "Unknown host.")
        parts = urlsplit(self.path)
        if not self.path.startswith("/") or parts.netloc:
            return self._error(400, "invalid_request", "Bad request target.")
        if not parts.path.startswith("/api/"):
            self.server.input_complete(self.connection)
            return self._static(parts.path)
        grouped = {}
        for name, value in self.headers.items():
            grouped.setdefault(name.lower(), []).append(value)
        request = api.Request(self.command, parts.path, parts.query, grouped, self.client_address[0])
        try:
            # Session, route, Origin and CSRF are decided from headers alone;
            # a refused request's body is never read.
            outcome = app.respond(lambda: ("allowed", app.preflight(request)))
            if outcome[0] != "allowed":                 # (status, body, headers) error response
                status, payload, headers = outcome
                return self._send(status, payload, "application/json", headers, API_CSP)
            name = outcome[1]
            length, problem = self._body_length()
            if problem:
                return self._error(*problem)
            request.body = self.rfile.read(length) if length else b""
            if len(request.body) != length:
                return self._error(400, "invalid_request", "The body ended early.")
            self.server.input_complete(self.connection)
            status, payload, headers = app.respond(lambda: app.execute(request, name))
        except (TimeoutError, OSError):
            raise
        except Exception:   # noqa: BLE001 - never leak internals
            self.log_message("internal error on %s %s", self.command, parts.path)
            return self._error(500, "internal_error", "Internal error.")
        content_type = "application/json" if payload else "text/plain"
        return self._send(status, payload, content_type, headers, API_CSP)

    def _static(self, path):
        if self.command not in ("GET", "HEAD"):
            return self._send(405, b"Method not allowed.\n", "text/plain; charset=utf-8",
                              [("Allow", "GET, HEAD")], UI_CSP)
        root = self.server.frontend
        name = "index.html" if path in ("/", "") else path.lstrip("/")
        target = (root / name).resolve()
        suffix = target.suffix.lower()
        if (root not in target.parents or any(p.startswith(".") for p in Path(name).parts)
                or suffix not in STATIC_TYPES or not target.is_file()):
            message = b"Not found.\n" if root.is_dir() else b"The browser UI is not installed.\n"
            return self._send(404, message, "text/plain; charset=utf-8", [], UI_CSP)
        return self._send(200, target.read_bytes(), STATIC_TYPES[suffix], [], UI_CSP)

    do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = dispatch


class Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    def __init__(self, address, app, context, frontend=DEFAULT_FRONTEND):
        if context is None and address[0] != "127.0.0.1":
            raise ValueError("Plain HTTP is permitted only on 127.0.0.1 behind a TLS proxy")
        family = socket.AF_INET6 if ":" in address[0] else socket.AF_INET
        self.address_family = family
        self.app, self.context = app, context
        self.frontend = Path(frontend).resolve()
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self.deadline, self.deadlines = REQUEST_DEADLINE, {}
        super().__init__(address, Handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            request.close()
            return
        super().process_request(request, client_address)

    def _expire(self, holder):
        """Deadline reached before the request was fully read: cut the socket
        that currently owns the descriptor (raw during the handshake, TLS after:
        wrap_socket detaches the raw object). socket.socket.shutdown is used on
        the TLS socket so its SSL state is not torn down under the reader;
        blocked reads then fail and the slot is freed."""
        try:
            socket.socket.shutdown(holder["sock"], socket.SHUT_RDWR)
        except OSError:
            pass

    def input_complete(self, connection):
        timer = self.deadlines.pop(id(connection), None)
        if timer is not None:
            timer.cancel()

    def process_request_thread(self, request, client_address):
        holder = {"sock": request}
        timer = threading.Timer(self.deadline, self._expire, args=(holder,))
        timer.daemon = True
        tls = None
        try:
            request.settimeout(REQUEST_TIMEOUT)
            timer.start()
            # wrap_socket detaches the raw socket at once, so the deadline must
            # point at the TLS socket before the (possibly slow) handshake runs.
            tls = (self.context.wrap_socket(request, server_side=True, do_handshake_on_connect=False)
                   if self.context is not None else request)
            holder["sock"] = tls
            self.deadlines[id(tls)] = timer
            if self.context is not None:
                tls.do_handshake()
            try:
                self.finish_request(tls, client_address)
            finally:
                self.shutdown_request(tls)
        except (ssl.SSLError, OSError):
            # The raw socket was detached by wrap_socket: close the TLS socket
            # that owns the descriptor (deterministic, not left to the GC).
            if tls is not None:
                tls.close()
            else:
                self.shutdown_request(request)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            timer.cancel()
            if tls is not None:
                self.deadlines.pop(id(tls), None)
                tls.close()
            try:
                self.app.db.close()      # this thread's SQLite connection
            finally:
                self.slots.release()

    def handle_error(self, request, client_address):   # quiet: no tracebacks with request data
        pass


def tls_context(cert, key):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    return context


def serve(app, frontend=None, workers=None):
    """Run the HTTPS server; `workers` (runtime.Workers) run alongside when given."""
    config = app.config
    from . import proxy_access
    context = None if proxy_access.enabled(config) else tls_context(config["tls"]["cert"], config["tls"]["key"])
    server = Server((config["address"], config["port"]), app,
                    context,
                    frontend or os.environ.get("DOMAIN_MANAGER_FRONTEND") or DEFAULT_FRONTEND)
    state = "monitoring workers running" if workers else "monitoring disabled (domain-manager monitoring enable)"
    sys.stderr.write(f"domain-manager: serving {config['origin']} ({state})\n")
    try:
        if workers:
            workers.start()
        server.serve_forever()
    finally:
        try:
            if workers:
                workers.stop()
        finally:
            server.server_close()
