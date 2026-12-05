# Domain Manager architecture

Domain Manager is a standalone website and domain monitoring manager. One
Python standard-library service owns authentication, the site inventory,
schedules, audit, scheduled checks, incidents and notifications.
A vanilla-JS browser UI (`frontend/`) talks only to the JSON API
(`docs/api-contract.md`). It needs no InfraGuard Master, Agent or operator,
no Node.js and no hosting control panel.

## Status of this document

This is the product contract. Sections marked **Implemented** describe
running code (P1, P2a); sections marked **Planned** describe agreed behavior
that is not implemented yet. The API reports what is actually running through
computed capability flags (`monitoring_active`, `delivery`) and reports
`hostname_activation` as true only for configured manual reverse-proxy access;
`purge` remains false.

## Runtime (Implemented, P1)

```
browser ──HTTPS──> domain-manager serve (Python, one process)
                      ├─ /api/v1/*   JSON API (auth, sites, schedules, access)
                      ├─ /           static files from frontend/ (read-only)
                      └─ SQLite      <state>/domain-manager.db (0600)
```

- **Bootstrap access:** the service terminates TLS itself on a configured
  address and port (default port 9443), with a self-signed certificate whose
  subject alternative name is that IP address. The canonical origin is
  `https://<address>:<port>`.
- **Dependency:** the bootstrap certificate is created by the installed
  `openssl` command-line tool (the Python standard library cannot issue
  certificates). `init --tls-cert/--tls-key` imports an existing pair instead.
  The runtime itself needs only Python 3.11+.
- **State directory** (default `/var/lib/domain-manager`, any path for a lab):
  `config.json` (0600), `domain-manager.db` (0600), `tls/` (0700, key 0600).
  Code and state are separate; an upgrade never replaces state.
- **Accounts:** created only with the CLI, interactively. There is no default
  or shared password. Passwords are scrypt-hashed; never logged or echoed.
- **Process model:** threads per connection, bounded concurrency, bounded
  request bodies and read pages. SQLite in WAL mode; every mutation is one
  `BEGIN IMMEDIATE` transaction.

## Identity and state (Implemented, P1)

- A site's identity is an immutable UUID (`site_id`), never its hostname.
  The hostname is stored normalized (lowercase, IDNA ASCII, no trailing dot)
  and is unique among all non-purged sites. It cannot be edited in P1.
- Every site has a `revision`, incremented by each mutation. Clients send
  `expected_revision`; a mismatch is `409 stale_revision`.
- Every mutation carries a client `request_id`. The server binds it to the
  actor, operation, target site, a digest of the request body and the
  original `expected_revision`. A retry with the same binding returns the
  stored response byte for byte (`Idempotent-Replay: true`); any other reuse
  is `409 request_reused`. Replay is checked **before** existence and
  revision, so a retried stop of a site that is now stopped still answers
  the original result.
- Every mutation writes one audit row in the same transaction: actor,
  operation, site, request ID, from/to revision, a non-secret summary.

## Site lifecycle

| State | Meaning |
|---|---|
| `active` | Eligible for scheduled checks and notifications |
| `stopped` | Kept with its schedules, history and audit. Not eligible for new scheduling, new results or unsent notification delivery |
| purged | Planned (later phase, separate approval). Not in P1 |

**Implemented (P1):** stop and restore are audited, idempotent mutations.
Stop retains everything; restore returns the site to `active` with its
schedules unchanged. A stopped site's schedule preview shows no next runs.

**Implemented (P2a), generation binding:** stop and restore each increment
the site's `generation`. Every job records the generation it was created
for. Claiming a job, and writing its result, incident change or
notification, re-check in the same transaction that the site is active, the
generation is unchanged and the check is enabled; otherwise the job is
discarded and nothing is written. A check that was running when the site
stopped therefore never stores a result, even if the site is restored before
it finishes. The stop transaction resolves open incidents
(`site_stopped`, no message) and suppresses every future delivery attempt:
queued and retrying notifications become `suppressed`; an `unknown`
notification keeps its evidence and its retry is cancelled. A notification
already claimed for sending (`pending → sending` committed) may still be
transmitted; it is never retried. Nothing already handed to a provider can be
recalled.

## Schedules (Implemented, P1)

Each site has six checks (`dns`, `https`, `tls`, `http`, `mail_dns`,
`registration`), each with `enabled` and a five-field cron `schedule`, and
one IANA `timezone` per site. `https` cannot be disabled. Cron semantics
follow InfraGuard's `domain-monitor/schedule.sh` (numbers only; `*`, `N`,
`N-M`, lists, `/STEP`; day-of-week 0 and 7 are Sunday; Vixie OR when both day
fields are restricted; a skipped DST time never runs, a repeated one runs
twice). Impossible calendars (Feb 30) are refused from the fields alone;
rare valid schedules (Feb 29) are accepted. Previews search up to 8 Gregorian
years in day steps and report `no_run_within_window` instead of failing.

## Monitoring runtime (Implemented, P2a)

Monitoring is off until `domain-manager monitoring enable` and a `serve`
restart; migrating an existing instance never starts network activity by
itself. With monitoring enabled, `serve` runs three kinds of threads in the
same process, each writing a heartbeat every 10 s:

- **Scheduler** (every 15 s): for each active site and enabled implemented check it keeps
  a watermark. Due slots in (watermark, now] are computed; only the newest
  slot within the last 10 minutes becomes a job, older ones are counted as
  skipped. A new or restored site starts its watermark at commit time (no
  backfill). Jobs are unique per site, check and scheduled UTC minute.
- **Checkers** (4 threads, at most 2 jobs per site at a time): a claim sets
  `running`, increments `attempt` and leases the job for 120 s. An expired
  lease puts the job back while `attempt < 3`, otherwise ends it with an
  `error/lease_expired` result. A result is accepted only for the current
  `(job, attempt)`, so a stalled worker cannot write over a retry. Each check
  has an absolute 30 s budget enforced through socket timeouts; DNS uses the
  application's own resolver client (no background resolver threads).
  A DNS operation gets at most 5 s, with one transport-timeout retry per
  configured resolver and a fresh query ID. All attempts share the original
  check deadline; NXDOMAIN and malformed answers are not timeout retries.
- **Delivery** (1 thread): see the outbox below.

Queued jobs older than ten minutes are discarded instead of replaying an outage
backlog. Each checker maintains its own error state; another checker succeeding
cannot hide its failure. A component first reports alive only after a completed
step, and worker errors withdraw capability and health claims. A failed check
result is a completed worker step, distinct from a worker implementation failure.

**Results and incidents:** results are applied in `scheduled_at` order per
site and check (a late, older result is stored but changes nothing). Two
consecutive `fail`/`error` results open an incident, one `ok` resolves it.
The result, the incident change and the outbox rows are one transaction.

**Network policy** (`netpolicy.py`): the single path for all outbound
connections: own DNS resolution (UDP, TCP on truncation) against the system
resolver from `/etc/resolv.conf`; every answer must be public (see the API
contract §6.1 for the exact ranges, including embedded IPv4 in translated
IPv6 addresses); connections go to the validated address with the hostname as
SNI and `Host`; every redirect is validated again; proxy environment
variables are never read; header and body caps are enforced while reading.
There is no option to allow internal targets; internal monitoring would be a
separately approved policy.

**Outbox and delivery:** notifications are rows in the database, bound at
queue time to a channel, its destination and its credential version. The
delivery thread claims one due notification (`pending → sending`, committed
before any network activity: the in-flight cutoff), sends it with the
bound credentials, and records an attempt row (kept as evidence) and the
outcome. Telegram counts as `sent` only with a valid confirmation for the
bound chat. A failure that may have happened after transmission is
`unknown` and is retried once, flagged as a possible duplicate. Backoff is
per channel. Delivery is at least once and may duplicate; it is never
claimed to be exactly once.

**Credentials:** `state/secrets.json` (0600, atomic replace) holds each
channel's token and destination per credential version. The database holds
only the masked destination and a token fingerprint. Credentials are
entered through authenticated HTTPS write-only UI forms or the CLI (no echo,
never as arguments). They never appear in API responses, logs, audit rows or
stored provider errors. A newly created channel is disabled. Saving credentials
performs no network request; enabling and a confirmed test send are separate
operations. File publication precedes the SQLite reference under a shared
secrets→database lock order. A crash can leave an unused secret version, never a
committed reference to an unsynced file. Queued messages keep their original
version. Rotated versions have independent queue ordering; one in-flight send
per channel remains enforced.

**Migration and instance lock:** schema v2 is additive (new tables, a
`generation` column). `domain-manager migrate` takes the instance lock
exclusively (a new-version `serve` holds it shared; an older P1 `serve` does
not, so the coordinator stops it first), copies the database with SQLite's
backup API to `state/backups/` (0600), verifies the copy (`integrity_check`,
row counts) and then applies the change in one transaction. Unknown or newer
schema versions are refused. Rollback is restoring the backup with the
service stopped. Every mutating CLI command takes the lock shared.

**Retention:** results 30 days, resolved incidents 90 days, finished jobs 2
days, deleted in bounded batches each hour; rows referenced by a kept
incident or notification are kept. Audit rows and stored request responses
are not pruned.

## Security model

- **Implemented (P1):** session cookie `__Host-dm_session` (Secure, HttpOnly,
  SameSite=Strict, Path=/), stored server-side as a SHA-256 of the token with
  idle and absolute expiry; password change invalidates sessions. Every
  request's `Host` must equal the canonical origin's host; every state-changing
  request needs the exact `Origin`, `Sec-Fetch-Site` same-origin when sent,
  and the session's CSRF token; these checks use headers only, and no body is
  read for a refused request. Login is throttled per client address and
  username with hard-bounded memory: blocked keys are never evicted, and a
  throttle full of blocked keys fails closed. Each connection has a 15 s
  per-read timeout and an absolute 20 s deadline for handshake, headers and
  body (slow-drip clients are cut); at most 64 connections at once. Responses
  carry `no-store`, CSP, `nosniff`, `DENY` framing. A busy database answers
  `503 busy`; each connection thread closes its SQLite connection.
- **Implemented (P2a):** check targets must resolve to public addresses
  only (no private, loopback, link-local, multicast or metadata ranges),
  re-checked at connect time against DNS rebinding. Internal monitoring will
  be an explicit, separately approved policy.

## Status refresh (Implemented)

The UI offers Off / 5 / 10 / 20-second auto-refresh, default 10 seconds, and
Refresh now. It refreshes visible status, results and runtime evidence in
place. It does not reload the page, change cron schedules, force a check or
send a notification. Forms, focus, filters, scroll and exact retry bindings
are preserved. Polling has bounded concurrency, is cancelled on navigation
or logout, pauses while hidden and resumes when visible. Errors withdraw
current-health claims and polling retries later; historical observations
stay labelled. Conservative snapshot expiry remains a fallback.

Pending means no observation is available for the current site/check
generation. The next scheduled run resolves it when a result is recorded;
TLS defaults to hourly at :00 and HTTP to hourly at :15. Status polling does
not change those defaults. The schedule editor can make them more frequent.

## Automatic hostname wizard (Planned)

Bootstrap mode serves the IP origin; manual reverse-proxy mode is implemented
below. A later phase adds a hostname wizard:
the admin enters a hostname (candidate origin); the app shows readiness
checks it can run unprivileged (DNS resolves to this server, an HTTP
challenge through the hostname, TLS SAN/validity) and a generated nginx or
Apache vhost snippet for manual installation. The app never claims to create
DNS records. Activation requires confirmation from the new origin; the IP
origin remains as a timed fallback; rollback is a journaled write. Behind a
proxy the service binds loopback HTTP and ignores forwarding headers. Any automation of proxy or certificate changes is
a separate root-run helper, never the web process, and needs approval.

## Provenance

Cron semantics, check names and default schedules are adapted from
InfraGuard (`domain-monitor/schedule.sh`, `master/domain_setup.py`, commit
`8a300853`), with attribution in the code. No InfraGuard module is imported.
Architecture principles follow the DSSA blueprint (`d68ce38`): policy behind
an API, private state outside releases, identity-bound mutations.

## Manual subdomain access (Implemented)

Version-2 access configuration uses `access_mode: reverse_proxy`: the browser
connects by HTTPS to the canonical named origin, and nginx or Apache forwards
to plain HTTP on exactly `127.0.0.1`. Public or wildcard HTTP binds are refused.
The frontend owns TLS; certificate identity and expiry remain unknown to the
application. Forwarded headers are ignored. Host, Origin, Secure cookies and
CSRF checks remain strict. Per-account login throttling remains in the app;
the frontend must impose per-client-address login rate limits.

The service must run under a dedicated account that owns the private state
directory; a shared web-server account (such as aaPanel's `www`) is unsuitable
for multi-site production, because same-user processes can read or replace the
state. Loopback HTTP is same-host trust: the dedicated account protects the
files, not the port. Any local process can connect to `127.0.0.1` and bypass
the frontend, and Host/Origin checks are not authentication of local processes
(sign-in, sessions and CSRF still apply). Making the port exclusive to the proxy
is separate deployment hardening. The setup guide assumes HTTPS on port 443 and
`Host` equal to the bare hostname; a custom public port requires the exact
canonical `host:port` as an explicit, reviewed Host value.

`configure-access` requires the service stopped and the exclusive instance lock.
It validates private files, verifies a 0600 original-config backup, records a
synced prepare audit, atomically replaces config, and records applied. A crash
may leave a prepare record without applied; inspect the validated current
configuration before retrying. Same-target retries write nothing. Restore is
restricted to the instance's verified private backups. Accounts, database,
monitoring schedules, credentials and certificates are preserved. No command
edits DNS, proxy configuration, host services or TLS files.
