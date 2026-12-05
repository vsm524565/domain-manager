# Domain Manager

A standalone website and domain monitoring manager: a Python standard-library
service with a JSON API and a vanilla-JS browser UI. It does not need
InfraGuard, Node.js or a hosting control panel.

## Status: P2a (development, not released)

**Implemented in this phase**
- Local administration CLI: `init` (private state directory, self-signed
  bootstrap certificate for the server's IP, database), `create-admin` and
  `set-password` (interactive; no default password), `check`, `serve`.
- HTTPS API on `https://<IP>:9443` (port configurable): sign-in with
  server-side sessions, CSRF and strict Origin/Host checks; site inventory
  with immutable IDs and normalized hostnames; per-site check schedules with
  previews; audited stop and restore that keep history; idempotent,
  revision-checked mutations.

- Manual domain access: HTTPS nginx/Apache frontend with an HTTP backend
  restricted to 127.0.0.1, strict public Host/Origin checks, audited configuration
  cutover and private rollback backups. No DNS or proxy configuration is automated.
  Production requires a dedicated service account owning the state (a shared
  web-server account such as `www` is unsuitable); see the setup guide.
- Monitoring runtime: DNS, HTTPS, TLS and HTTP checks, durable scheduled jobs,
  results, incidents after two consecutive failures, recovery after one success,
  and stop/restore generation isolation. Public targets only.
- Status auto-refresh: Off / 5 / 10 / 20 seconds (default 10), plus Refresh
  now. Updates visible results in place, preserving forms and retries; it does
  not run checks or change schedules. Polling pauses in hidden tabs.
- Telegram channels: authenticated write-only credential setup, masked display,
  explicit enablement and a separately confirmed test send. Credentials are
  private server-side state; saving them sends nothing. The durable outbox
  distinguishes queued, sent, retrying and unknown outcomes. An uncertain send
  can be retried once and may duplicate; exactly-once delivery is not claimed.

**Not implemented yet (reported honestly by the API)**
- `mail_dns` and `registration` are unsupported; no jobs run for them.
- No automatic hostname/TLS activation wizard; manual HTTPS reverse-proxy
  access is supported (see the subdomain setup in `docs/api-contract.md`).
- No purge of stopped sites (`purge: false`).

## Requirements

Python 3.11+ with IANA time zone data, and the `openssl` command for
creating the bootstrap certificate (or import a pair with `--tls-cert` and
`--tls-key`).

## Try it locally (lab only)

```sh
python3 -m domain_manager init --state-dir ./state --address 127.0.0.1 --port 9443
python3 -m domain_manager create-admin admin --state-dir ./state     # asks for the password
python3 -m domain_manager serve --state-dir ./state
```

Monitoring starts disabled. To run checks, stop the service, run
`python3 -m domain_manager monitoring enable --state-dir ./state`, then start
`serve` again. Existing P1 state requires `migrate` while the service is stopped;
it creates and verifies a backup before changing the database.

Open `https://127.0.0.1:9443/` and accept the self-signed certificate (its
SHA-256 fingerprint is printed by `init`). `./state` holds private data and is
ignored by git. Nothing outside the state directory is changed by these commands.
Use Notifications to add Telegram credentials, enable the channel and explicitly
queue a test. Confirm the notification record becomes `sent`; HTTP 202 only means
queued. Never paste tokens into shell arguments, URLs, logs or chat.

## Documentation

- [Source export and setup](docs/release-export.md): accepted preview distribution and next checkpoints.
- [Architecture](docs/architecture.md): implemented vs planned behavior.
- [API contract](docs/api-contract.md): the exact v1 API.
- [Known gaps and roadmap](docs/GAPS.md): accepted limits and planned phases.
- [Agent rules](AGENTS.md): ownership and approval rules for AI tools.

## Tests

```sh
python3 -m unittest discover -s tests -t .
```

Backend tests use temporary state, controlled loopback servers and fake
external targets/senders; they make no real Telegram calls. `tests/browser/` contains the browser UI tests, owned with `frontend/`.
