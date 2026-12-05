# Domain Manager API contract (v1)

Canonical for the backend and the browser UI. Base path: `/api/v1`.
Status of this version: **P2a** (P1 inventory, schedules, stop/restore and
access settings, plus monitoring checks, incidents and notifications, §6).
Automatic hostname activation and purge are not implemented; `capabilities` reports
what is actually running, and clients must not imply otherwise.

## 1. Transport rules (every request)

- Public HTTPS only, on the canonical origin (bootstrap: `https://<address>:<port>`;
  IPv6 as `https://[2001:db8::1]:9443`).
- `Host` must equal the origin's `host[:port]` exactly, else
  `400 {"error":{"code":"bad_host"}}`.
- Request bodies: `Content-Type: application/json` (charset utf-8 allowed),
  at most 65 536 bytes, one JSON object, no duplicate keys, no unknown keys,
  no non-finite numbers (`NaN`, `Infinity`, or a number that overflows such as
  `1e400`, at any depth). Violations: `400 invalid_request` (or `413
  body_too_large`, `415 unsupported_media_type`).
- Framing: one `Content-Length` of 1–9 ASCII digits (no sign, no other
  characters), no `Transfer-Encoding`. Violations: `400 invalid_request`;
  a declared length above 65 536: `413 body_too_large`.
- Time limits: each socket read waits at most 15 s, and the whole request
  (TLS handshake, request line, headers and body) must arrive within 20 s of
  the connection; otherwise the connection is closed without an answer.
- **Order of checks** for every `/api/` request, all from headers, before
  any body byte is read: (1) Host; (2) session: every path except
  `/api/v1/auth/login` requires a valid session, else `401 unauthenticated`
  (also for unknown paths and wrong methods, so unauthenticated callers learn
  nothing); (3) route: `404 not_found`, `405 method_not_allowed`; (4) for
  POST/PUT: Origin/Sec-Fetch-Site, then CSRF (`403`); (5) framing and body.
  A request refused in steps 1–4 is answered without reading its body.
- **Authenticated requests** carry the cookie `__Host-dm_session`.
- **State-changing requests** (every POST/PUT, including preview and logout)
  additionally require `Origin` equal to the canonical origin,
  `Sec-Fetch-Site: same-origin` when the header is present, and
  `X-CSRF-Token` equal to the session's token. Failures: `403 origin_refused`
  or `403 csrf_failed`. Login requires the Origin rule but no CSRF token.
- Every response: `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`,
  `X-Frame-Options: DENY`, `Referrer-Policy: same-origin`, a restrictive CSP.
- Unknown path `404 not_found`; wrong method `405 method_not_allowed` with
  `Allow`.

## 2. Errors

```json
{"error": {"code": "stale_revision", "message": "Human readable text.",
           "fields": {"timezone": ["must be an IANA zone such as Europe/London"]},
           "current_revision": 4}}
```

`fields` appears only on `422`; `current_revision` only on revision conflicts.
Codes are stable; messages are not.

| Status | Codes |
|---|---|
| 400 | `bad_host`, `invalid_request`, `invalid_cursor` |
| 401 | `unauthenticated`, `invalid_credentials` |
| 403 | `origin_refused`, `csrf_failed` |
| 404 | `not_found`, `site_not_found` |
| 405 | `method_not_allowed` |
| 409 | `stale_revision`, `request_reused`, `hostname_exists`, `already_stopped`, `not_stopped` |
| 413 / 415 | `body_too_large` / `unsupported_media_type` |
| 422 | `invalid_fields`, `no_changes` |
| 429 | `too_many_attempts` (with `Retry-After` seconds) |
| 500 / 503 | `internal_error` / `busy` (database busy; `Retry-After: 1`) |

## 3. Mutations: request IDs and revisions

Every POST/PUT that changes state (create, schedules, stop, restore) has:

- `request_id`: `^[A-Za-z0-9_-]{16,64}$`, chosen by the client, new per intent.
- `expected_revision` on every mutation of an existing site: a JSON integer
  ≥ 1. Booleans, floats (including `1.0`) and strings are `400 invalid_request`.

Order of evaluation inside one transaction:
1. **Replay.** If `request_id` was used before: when actor, operation, target
   `site_id` (none for create), body digest (SHA-256 of the **exact raw
   request body bytes**) and original `expected_revision` all match, the
   stored status and body are returned **byte for byte** with
   `Idempotent-Replay: true`. Any difference: `409 request_reused`.
2. **Existence:** `404 site_not_found`.
3. **Revision:** `409 stale_revision` with `current_revision`.
4. **State and validation:** `409 already_stopped` / `not_stopped` /
   `hostname_exists`, `422 invalid_fields` / `no_changes`. A no-op (`422
   no_changes`) changes neither the revision nor the audit log.
5. Apply, increment `revision`, write one audit event, store the response.

Errors in steps 2–4 are not stored: an identical retry is evaluated again,
and a changed body needs a new `request_id` (a changed body with the old ID is
only accepted when the first attempt failed, since nothing was stored). Any
byte difference in the body (key order, whitespace) is a different digest.
P1 keeps stored responses indefinitely.

## 4. Objects

**Site**
```json
{"site_id": "5b0e…-uuid4", "hostname": "example.com", "state": "active",
 "revision": 3, "timezone": "Europe/London",
 "checks": {"dns": {"enabled": true, "schedule": "* * * * *"},
            "https": {"enabled": true, "schedule": "* * * * *"},
            "tls": {"enabled": true, "schedule": "0 * * * *"},
            "http": {"enabled": true, "schedule": "15 * * * *"},
            "mail_dns": {"enabled": true, "schedule": "30 * * * *"},
            "registration": {"enabled": true, "schedule": "0 9 * * *"}},
 "created_at": "2026-12-05T10:00:00Z", "updated_at": "2026-12-05T10:05:00Z",
 "stopped_at": null}
```
- `site_id` is immutable. `hostname` is normalized: lowercase, IDNA ASCII,
  no trailing dot, 2+ labels, ≤ 253 characters; labels 1–63 of `a-z0-9-`
  without leading/trailing `-`; the last label is not all digits. IP literals
  and reserved names (`localhost`, `*.localhost`, `*.local`, `*.internal`,
  `*.invalid`, `*.test`, `*.onion`, `*.home.arpa`) are refused.
- `state`: `active` or `stopped`. `stopped_at` is set while stopped.
- Checks: exactly the six names above; `https.enabled` must be `true`.
  A schedule is one line of five cron fields (numbers, `*`, `N`, `N-M`,
  commas, `/STEP`), at most 100 characters. A schedule that can never match
  on any calendar (for example `0 0 30 2 *`, `0 0 31 4 *`) is `422
  invalid_fields`, decided from the fields alone. A valid but rare schedule
  (for example `0 0 29 2 *`) is accepted even when its next run is years away. `timezone` is an IANA name available on the server.
- Timestamps are UTC ISO 8601 with `Z`.

## 5. Endpoints

### Auth
- `POST /auth/login` `{"username": str, "password": str}` → `200
  {"user": {"username": str}, "csrf_token": str}` and `Set-Cookie:
  __Host-dm_session=…; Path=/; Secure; HttpOnly; SameSite=Strict`.
  Errors `401 invalid_credentials` (same for unknown user), `429` per client
  address and per username: 5 failures in 15 minutes. If the throttle's
  bounded memory is full of blocked keys, new unknown keys also get `429`
  until the earliest block expires (fail closed).
- `POST /auth/logout` `{}` → `204`, cookie cleared. Session revoked.
- `GET /auth/me` → `200 {"user": {"username"}, "csrf_token": str,
  "capabilities": Capabilities}` or `401 unauthenticated`.

Sessions expire after 30 minutes idle or 12 hours absolute.

### Sites
- `GET /sites?state=active|stopped|all&limit=1..200&cursor=…` (defaults
  `all`, `50`) → `200 {"sites": [Site], "next_cursor": str|null}`, ordered by
  hostname then `site_id`. The cursor is opaque.
- `POST /sites` `{"request_id", "hostname", "timezone"?, "checks"?}` → `201
  {"site": Site}`. Without `checks` the defaults above apply; with `checks`
  all six must be given. Default timezone `UTC`.
- `GET /sites/{site_id}` → `200 {"site": Site}`.
- `PUT /sites/{site_id}/schedules` `{"request_id", "expected_revision",
  "timezone", "checks"}` (complete: all six) → `200 {"site": Site}`.
  Identical to the saved values: `422 no_changes`. Allowed while stopped.
- `POST /sites/{site_id}/stop` `{"request_id", "expected_revision",
  "reason"?}` (reason ≤ 200 printable characters) → `200 {"site": Site}`.
- `POST /sites/{site_id}/restore` `{"request_id", "expected_revision"}` →
  `200 {"site": Site}`.
- `GET /sites/{site_id}/audit?limit=1..200&cursor=…` → `200 {"events":
  [{"event_id": int, "at", "actor", "op", "request_id", "from_revision",
  "to_revision", "summary": object}], "next_cursor"}`, newest first.

### Schedules
- `GET /sites/{site_id}/schedules?count=1..10` (default 3) → `200
  {"site_id", "state", "revision", "timezone", "checks": {name: {"enabled",
  "schedule", "next_runs": [str]}}}`. `next_runs` (ISO 8601 with the zone's
  offset) is empty for a disabled check and for every check of a stopped site.
  Each check also has `"no_run_within_window": bool`: true when an enabled
  check of an active site has no run in the search window (8 Gregorian years,
  searched in day steps).
- `POST /schedules/preview` `{"timezone", "schedule", "count"?}` → `200
  {"timezone", "schedule", "next_runs": [str], "no_run_within_window": bool}`
  (`schedule` normalized to single spaces); impossible or malformed input
  `422 invalid_fields`. Wall-clock semantics: a time skipped by a DST change
  never runs; a repeated time runs twice; Vixie OR when both day fields are
  restricted.

### Access settings
- `GET /settings/access` → `200 {"origin": str, "listen": {"address",
  "port"}, "tls": {"mode": "self_signed"|"provided", "subject_alt_names":
  [str], "not_after": str, "sha256_fingerprint": str}, "trusted_proxies": [],
  "hostname": {"status": "not_configured"}, "capabilities": Capabilities}`.

**Capabilities** (same object in `/auth/me`, `/settings/access` and
`/runtime`; computed per request, never constants):
```json
{"monitoring_active": false, "delivery": false, "hostname_activation": false,
 "purge": false}
```
`monitoring_active` is true only while monitoring is enabled, the scheduler
and checker heartbeats are fresh (§6.4) and at least one check is
implemented. `delivery` is true only while the delivery heartbeat is fresh
and at least one channel is enabled; it never means a message was
confirmed. `hostname_activation` is true only for configured manual reverse-proxy
access; the automated wizard is deferred. `purge` remains false.

## 6. Monitoring and alerts (P2a)

P2a adds real checks, incidents and a notification outbox. All rules of §1–§3
apply unchanged (body `request_id`/`expected_revision`, check order, exact
replay). Monitoring is **off** after installation or migration until an
administrator runs `domain-manager monitoring enable` and restarts `serve`.

### 6.1 Check support (P2a)

| Check | Support | What it verifies |
|---|---|---|
| `dns` | `implemented` | A/AAAA answers exist and are all public addresses |
| `https` | `implemented` | `GET https://<host>/` with certificate verification, up to 5 public HTTPS redirects; final status < 400 |
| `tls` | `implemented` | certificate chain and hostname valid on port 443; `days_left`; `warning` below 14 days; fails below 3 |
| `http` | `implemented` | `GET http://<host>/` answers a redirect to `https://<same host>` |
| `mail_dns` | `unsupported` | not implemented (P2b); its results are `unsupported/not_implemented` |
| `registration` | `unsupported` | not implemented (P2b); its results are `unsupported/not_implemented` |

**Result object**
```json
{"result_id": 41, "site_id": "uuid", "check": "https",
 "scheduled_at": "2026-12-05T10:15:00Z", "started_at": "2026-12-05T10:15:02Z",
 "finished_at": "2026-12-05T10:15:03Z", "latency_ms": 812,
 "outcome": "ok", "code": "ok", "detail": {"status": 200, "redirects": 1}}
```
`outcome`: `ok` | `fail` (the target answered wrongly) | `error` (the check
could not complete: timeout, network) | `unsupported`. `code` is a stable
identifier, never provider or exception text. Codes: `ok`, `no_address`,
`nxdomain`, `dns_error`, `non_public_address`, `connect_failed`,
`tls_invalid`, `expires_soon`, `http_status`, `no_https_redirect`,
`too_many_redirects`, `insecure_redirect`, `headers_too_large`,
`body_too_large`, `bad_response`, `network`, `timeout`, `lease_expired`,
`not_implemented`.
`detail` keys by check: `dns` `{"a": int, "aaaa": int}`; `https`
`{"status": int, "redirects": int}`; `tls` `{"days_left": int, "warning":
bool}`; `http` `{"status": int}`. Results are kept 30 days.

**Network policy** (every check and every provider call; no configuration
or environment variable relaxes it): each hostname is resolved once per hop;
every answer must be a public address, or the check fails closed with
`non_public_address`. The connection goes to a validated address with the
hostname as TLS SNI and `Host`. Every redirect hop is resolved and validated
again; `https` → `http` is `insecure_redirect`. Refused: IPv4 0/8, 10/8,
100.64/10, 127/8, 169.254/16, 172.16/12, 192.0.0/24, 192.0.2/24,
192.168/16, 198.18/15, 198.51.100/24, 203.0.113/24, 224/4, 240/4; IPv6 ::/128,
::1, fc00::/7, fec0::/10, fe80::/10, ff00::/8, 2001:db8::/32, 2001::/32
(Teredo), 64:ff9b:1::/48, fd00:ec2::254 and anything not globally routable.
For ::ffff:0:0/96, 64:ff9b::/96 and 2002::/16 the embedded IPv4 address must
pass the IPv4 rule. Proxy environment variables are never used. One check
has 30 s in total (DNS, connections, redirects, TLS, headers). Each DNS
operation waits at most 5 s (or the remaining overall budget), with one
transport-timeout retry per configured resolver using a new query ID.
NXDOMAIN and malformed replies do not trigger that retry. Both A and AAAA
must still complete and every address must pass the public-target policy;
there is no unsafe address-family fallback. Response
headers are limited to 64 KiB and bodies to 256 KiB, enforced while reading.

### 6.2 Incidents

```json
{"incident_id": "uuid", "site_id": "uuid", "hostname": "example.com",
 "check": "https", "state": "open", "opened_at": "...Z",
 "resolved_at": null, "resolution": null, "last_code": "http_status"}
```
Two consecutive failing results (`fail` or `error`) of one check open an
incident; one `ok` resolves it (`resolution: "recovered"`). `unsupported`
results never change incidents. Results are applied in `scheduled_at` order;
an older result arriving late is stored but changes nothing. At most one
open incident per site and check. Stopping a site resolves its open
incidents with `resolution: "site_stopped"`; disabling a check resolves its
incident with `"check_disabled"`; neither sends a message. Resolved
incidents are kept 90 days.

### 6.3 Channels and notifications

**Channel** (credentials are write-only through authenticated UI/API or CLI;
the API never returns a token or a full destination):
```json
{"channel_id": "uuid", "kind": "telegram", "label": "Ops",
 "destination_masked": "***7890", "enabled": true, "revision": 2,
 "needs_attention": false, "backoff_until": null,
 "created_at": "...Z", "updated_at": "...Z"}
```
`needs_attention` is set when the provider refused the credentials or the
destination; it clears when the UI/API or CLI replaces the credentials.

**Notification**
```json
{"notification_id": "uuid", "kind": "incident", "event": "opened",
 "incident_id": "uuid", "site_id": "uuid", "channel_id": "uuid",
 "destination_masked": "***7890", "state": "sent", "attempts": 1,
 "possible_duplicate": false, "retry_cancelled": false,
 "created_at": "...Z", "handed_off_at": "...Z", "finished_at": "...Z",
 "last_code": "ok"}
```
- `kind`: `incident` (`event` `opened`|`recovered`) or `test` (`event`
  `test`, `incident_id`/`site_id` null).
- A notification is bound when it is queued to its channel, destination and
  credential version. Changing a channel later never retargets it; there is
  no fallback or global rerouting.
- States: `pending` (queued) → `sending` (claimed: the attempt may already
  be transmitted) → `sent` | `retrying` | `unknown` | `dead`; `suppressed`
  (never handed off, cancelled by a stop).
- `sent`: only when the provider confirmed with a valid answer (Telegram:
  `ok: true`, an integer `result.message_id`, `result.chat.id` equal to the
  bound destination).
- `retrying`: the attempt provably did not reach the provider (address,
  connection or TLS setup failed) or the provider refused it with a
  rate limit; retried with per-channel backoff (30 s doubling to 1 h, with
  jitter), at most 6 attempts within 24 h, then `dead`.
- `unknown`: the request may have been transmitted but no valid
  confirmation arrived (timeout after sending, reset, invalid response,
  any 5xx). Retried **once**; that retry has `possible_duplicate: true`.
  An `unknown` outcome is never reported as "not sent". At-least-once
  delivery may duplicate a message; exactly-once is not claimed.
- `dead`: the provider refused definitively (`unauthorized`, `forbidden`,
  `chat_not_found`, `bad_request`) or retries are exhausted. Unauthorized or
  unknown destination also sets the channel's `needs_attention`.
- **Stop** suppresses all future attempts for the site's notifications:
  `pending`/`retrying` become `suppressed`; an `unknown` notification keeps
  its state and evidence and gets `retry_cancelled: true`. A notification
  already `sending` when the stop commits may still complete (the
  `pending → sending` commit is the in-flight cutoff); it is never retried.
  Restore never revives earlier notifications or jobs (generation binding).
- A notification still `sending` 120 s after it was claimed (the process
  stopped mid-attempt) becomes `unknown` with code `interrupted`, with the
  same single possible-duplicate retry.
- `last_code`: `ok`, `network`, `timeout`, `rate_limited`, `unauthorized`,
  `forbidden`, `chat_not_found`, `bad_request`, `provider_error`,
  `invalid_response`, `credential_missing`, `site_stopped`, `exhausted`,
  `interrupted`.
  Provider description text is never stored or returned.

### 6.4 Endpoints

- `GET /runtime` → `200 {"monitoring_enabled": bool, "components":
  {"scheduler"|"checker"|"delivery": {"state": "alive"|"stale"|"unavailable"|"clock_skew",
  "last_beat": str|null, "age_seconds": int|null}}, "checks": {name:
  "implemented"|"unsupported"}, "channels": {"configured": int, "enabled":
  int, "needs_attention": int}, "capabilities": Capabilities}`. A
  component is `alive` only when its heartbeat age is between −5 and 60
  seconds inclusive; `clock_skew` when newer than that, `stale` when older,
  `unavailable` when it never beat or a worker step failed. Browser snapshots
  expire using monotonic elapsed time plus a conservative 1-second rounding
  margin; they may only lower evidence. Expiry or a failed refresh withdraws
  operational and current-health claims in place, preserving forms, focus and
  exact retry bytes. Timers are cancelled on navigation/logout. The UI offers
  Off / 5 / 10 / 20-second status auto-refresh (default 10 seconds) and Refresh
  now. These are read-only status requests, never a change to check schedules
  or an instruction to send a notification. Polling avoids overlapping work,
  pauses when hidden, resumes on return, and preserves forms and bindings.
- `GET /sites/{site_id}/status` → `200 {"site_id", "state", "generation",
  "checks": {name: {"support", "enabled", "freshness", "last_result": Result|null,
  "open_incident": Incident|null, "next_run": str|null}}}`.
  Per-check `freshness` is `fresh`, `pending`, `stale`, `future`,
  `unavailable`, `disabled`, `stopped` or `unsupported`. Only `fresh` may be
  used for current target-health claims. Results from earlier generations
  or from before re-enabling a check are historical only. A newer queued
  run is `pending`; a missed scheduled slot (30 s grace) is `stale`. Worker
  failure/paused monitoring withdraws freshness even if the last result was
  successful. Unsupported checks have no scheduled run. The separate
  `/results` endpoint retains historical observations.
- `GET /sites/{site_id}/results?check=&limit=1..200&cursor=` → `200
  {"results": [Result], "next_cursor"}`, newest first.
- `GET /incidents?state=open|resolved|all&site_id=&limit=&cursor=` → `200
  {"incidents": [Incident], "next_cursor"}`, newest first.
- `GET /channels` → `200 {"channels": [Channel]}`.
- `POST /channels` exact `{"request_id", "label", "token", "chat_id"}` →
  `201 {"channel": Channel}`. The new channel is disabled. All fields are
  strings; the token must match Telegram token syntax, chat_id is canonical
  nonzero signed-64-bit decimal, label is 1–40 allowed characters without the
  supplied token or destination. `422 invalid_fields` returns generic field
  errors without echoing secrets. `503 credentials_unavailable` holds writes
  when private storage cannot be trusted. No network call occurs on save.
- `POST /channels/{channel_id}/credentials` exact `{"request_id",
  "expected_revision", "token", "chat_id"}` → `200 {"channel": Channel}`.
  Replacement increments both revision and credential version, preserves
  enabled state and clears attention/backoff. Already queued messages retain
  their original credentials. Standard 404/409 errors apply.
  Both credential mutations use the existing actor/operation/body-digest/
  original-revision retry binding; replay precedes store reads and writes.
  Responses and audit contain only masked destinations. Credentials remain
  in the private secrets file, never the database. A crash after file sync
  but before DB commit may leave an unused version; it cannot send a message.
  UI retry bindings live only in memory, are cleared on leave/logout or
  success, and cannot be replaced silently after an uncertain answer.
- `PUT /channels/{channel_id}` `{"request_id", "expected_revision",
  "enabled": bool}` → `200 {"channel": Channel}`; `422 no_changes`.
- `POST /channels/{channel_id}/test` `{"request_id", "expected_revision",
  "confirm": "send_test"}` → `202 {"notification": Notification}` with
  state `pending` (queued, **not** sent). Poll `GET /notifications/{id}` for
  the actual outcome. `409 channel_disabled` when the channel is disabled;
  `422 invalid_fields` without `confirm: "send_test"`.
- `GET /notifications?state=&channel_id=&kind=&limit=&cursor=` → `200
  {"notifications": [Notification], "next_cursor"}`, newest first.
- `GET /notifications/{notification_id}` → `200 {"notification":
  Notification}`; `404 notification_not_found`.
- New error codes: `404 channel_not_found`, `notification_not_found`;
  `409 channel_disabled`.

### 6.5 CLI (state changes take the instance lock)

`migrate` (v1 → v2 with a verified backup; refuses while a new-version
`serve` holds the lock; stop any older `serve` first), `monitoring
enable|disable|status`, `channel-add telegram --label L`, `channel-rotate
ID`, `channel-enable ID`, `channel-disable ID` (credentials read from the
terminal without echo, or with `--secret-stdin`; never arguments; never
printed). `channel-add` creates disabled channels; enablement is explicit.

## 7. Planned, not in P2a

`mail_dns` and `registration` checks (P2b); purge; the automatic hostname
activation wizard (manual reverse-proxy access is implemented); trusted
proxies.

## Manual subdomain setup (development version 0.1.0.dev1)

This requires the updated source; the original 0.1.0.dev0 export has no
`configure-access` command. Existing state must never be initialized again
or deleted.

**Service account (mandatory).** Run Domain Manager under a dedicated
startup account (for example `domain-manager`) that owns the private state
directory and is used by nothing else. A shared web-server account such as
aaPanel's `www` is unsuitable for multi-site production: every site running as
that account could read or replace the state (Telegram credentials, the
database, session hashes, access backups and audit), because file modes do not
separate processes of the same user. The dedicated account only needs read
access to the source tree and ownership of its state directory.

**Existing laboratory instance running as `www`.** That setup is laboratory
only, not a production acceptance. Before production use: stop the project;
keep a verified private backup of the whole state directory; then move the
state directory's ownership to the dedicated account as a reviewed,
owner-authorized administrative change on that host. This guide deliberately
gives no account or permission commands; review them for the specific host.
Never rerun `init` and never delete the existing state.

Then, with the service stopped, run configuration and checks as the actual
state owner, from the source directory (example paths; use the host's real
source and state locations):

```sh
cd /www/wwwroot/domain-manager
sudo -u domain-manager /usr/bin/python3.12 -m domain_manager configure-access \
  --state-dir /var/lib/domain-manager/state \
  --proxy-origin https://monitor.example.com --port 9443
sudo -u domain-manager /usr/bin/python3.12 -m domain_manager check \
  --state-dir /var/lib/domain-manager/state
```

The command prints a verified backup path. Keep that path private. The
service must be started as the same dedicated account (aaPanel project run
user, or a service unit `User=`) with this full startup command, working
directory the source tree:

```sh
/usr/bin/python3.12 -m domain_manager serve --state-dir /var/lib/domain-manager/state
```

**Same-host trust.** The backend listens on plain HTTP at `127.0.0.1` only, so
it is not reachable from other machines. It is reachable from every process on
the same host: other sites, users or services can connect directly and bypass
the frontend (including its per-client login limit). The dedicated account
protects the files, not the port. Host and Origin checks prevent browser
cross-site misuse; they are not authentication of local processes. Sign-in,
sessions and CSRF still apply to every request. Making the port exclusive to
the proxy (for example a firewall rule by user, or network namespaces) is
separate deployment hardening, not provided here.

**Frontend.** Configure the frontend for `monitor.example.com`, with
a valid TLS certificate and Force HTTPS before allowing sign-in. Forward to
`http://127.0.0.1:9443` (plain HTTP only on loopback). This guide assumes the
public origin uses HTTPS on the default port 443, so the canonical Host is the
bare hostname: for nginx use `proxy_set_header Host $host;` (not `$http_host`,
which passes the client's value). For a custom public port the canonical
origin includes the port (`https://host:8443`) and the backend requires
`Host: host:8443`; `$host` drops the port, so set the exact reviewed value
explicitly (for example `proxy_set_header Host monitor.example.com:8443;`).
Never forward a client-supplied authority or rely on `X-Forwarded-*`/`Forwarded`
headers; the application ignores them. Do not rewrite Origin, disable CSRF or
expose backend HTTP publicly.

Require a per-client login limit at the frontend. An nginx example uses this
zone in the `http` context (outside the server block):

```nginx
limit_req_zone $binary_remote_addr zone=domain_manager_login:10m rate=1r/s;
```

Inside the HTTPS server block, merge these locations with the existing aaPanel
configuration; avoid duplicate locations. The port-80 server redirects to HTTPS.

```nginx
location = /api/v1/auth/login {
    limit_req zone=domain_manager_login burst=5 nodelay;
    limit_req_status 429;
    proxy_set_header Host $host;
    proxy_pass http://127.0.0.1:9443;
}
location / {
    proxy_set_header Host $host;
    proxy_pass http://127.0.0.1:9443;
}
```

Validate the frontend configuration before an owner-approved reload. The
application ignores all forwarding headers. Account throttling is retained;
the shared loopback address is not used as a global login lockout. Apache
requires equivalent authority preservation, HTTPS redirection and per-client
login limiting; an Apache deployment has not been verified here.

Access settings report `listen.scheme: http`, the public HTTPS `origin`,
`tls.mode: proxy_managed`, null certificate fingerprint and expiry, empty SANs,
`trusted_proxies: []`, and `hostname: {status: configured,
mode: manual_reverse_proxy}`. `hostname_activation` is true in manual proxy
mode, false in bootstrap mode; this does not claim an automated wizard.

To restore, stop the app and, as the dedicated state owner, run the same
command with `--restore-from` and
the printed private backup instead of `--proxy-origin`/`--port`. Restore
uses the backup's port and original IP/TLS configuration. Restore the frontend
settings separately under owner approval. No accounts, sites, history,
schedules or Telegram settings are changed by access configuration.
