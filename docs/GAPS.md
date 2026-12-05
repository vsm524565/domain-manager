# Known gaps (development P2a)

Accepted limits of the current phase. The following limits remain tracked before release.

| Severity | Gap | Detail and plan |
|---|---|---|
| LOW | Sign-in throttle resets on restart | Failure counts live in process memory (hard-bounded; fails closed when full of blocked keys). A restart clears them. Plan: persist counts in the database if restarts become an attack vector. |
| LOW | Idempotency responses are never pruned | Every successful mutation's response stays in `requests` so retries replay exactly. Growth is one row per mutation. Plan: a retention window (at least 30 days) with documented replay bounds. |
| LOW | SQLite fixture ResourceWarnings | Some test-thread SQLite handles still emit ResourceWarnings under Python 3.14. Production request-thread cleanup is covered. The TLS handshake socket is now explicitly closed. |
| LOW | DNS answer attribution and scoped resolvers | RR owner/CNAME-chain filtering, explicit TCP TC-bit rejection and IPv6 resolver zone-id support need focused follow-up. Public-address policy still validates every returned address. |
| LOW | Internal request-header validation | Only static trusted headers are currently supplied. Validate header names/values before introducing configurable headers. |
| LOW | Migration backup cleanup | Failed backup verification can retain a private unusable backup. Improve cleanup and legacy locked-database error presentation. |
| LOW | Unused credential versions after crash | Secret file sync precedes DB commit. A crash can retain an unreferenced private version; no DB row can deliver through it. A bounded garbage collection policy is deferred. |

| LOW | Short numeric labels can be refused | Credential setup rejects a label containing the supplied chat ID, even a short one, to avoid credential/destination echo. Choose a descriptive label instead. |
| LOW | Credential temporary-file hardening | The private state directory and lock serialize trusted writes; add O_NOFOLLOW on the atomic-write temporary path as defense in depth against a same-user filesystem writer. |


| LOW | Multiple dead DNS resolvers can exhaust the shared budget | The one retry per resolver is bounded by the global check deadline. With multiple blackholed resolvers, sequential retry ordering can consume the budget before a later healthy resolver is tried for both families. Round-robin attempts or reusing the working resolver can improve availability without relaxing address checks. Single-stub .109 is unaffected by that ordering issue. |
| LOW | Secondary-resolver negative-answer coverage | NXDOMAIN already stops immediately; add an explicit two-resolver regression proving no secondary lookup after NXDOMAIN and one failover after a malformed response. |

## Remaining product scope

The repository is public. `docs/test-vm-setup.md` keeps the historical test
VM IP and operator name; these are not credentials and are left as historical
lab references (no history rewrite). The manual proxy setup example now uses
the template hostname `monitor.example.com`. Never add credentials, instance
state or real monitoring data.

- `mail_dns` and `registration` checks are explicitly unsupported (P2b).
- Expected DNS-record drift checking is not implemented. DNS success means
  public resolution succeeded, not that an A/MX/TXT record equals an intended
  operator-provided value.
- The validated distribution is a complete source archive. Pip/wheel frontend
  asset installation and a dedicated production installer remain future work.
- Automatic hostname activation and nginx/Apache setup wizard remain planned.
  Manual proxy mode is implemented; real-server nginx/aaPanel cutover remains
  owner-gated. Apache instructions require separate deployment verification.
- Proxy-mode per-client login limiting must be supplied by the HTTPS frontend;
  the app retains account throttling and ignores all forwarded headers. Its
  bounded throttle fails closed at saturation; frontend limits remain mandatory.
- A dedicated service account owning the private state is mandatory for
  production. The existing laboratory instance running as aaPanel's shared
  `www` account is not production-accepted until a reviewed, owner-authorized
  ownership migration (after a verified private state backup) is done; no
  automated account or permission changes are provided.
- Loopback HTTP is same-host trust: local processes can reach `127.0.0.1` and
  bypass the frontend's per-client limit. Port exclusivity (per-user firewall
  rules or network namespaces) is separate deployment hardening, not provided.
- The setup guide assumes public HTTPS on port 443 with `Host $host`; a custom
  public port needs an explicit, reviewed `host:port` Host value (wrong values
  fail closed with `400 bad_host`).
- `configure-access` interrupted between its `prepare` and `applied` audit
  records leaves an unmatched `prepare`; a later run does not flag it. Recovery
  is by inspecting the validated current configuration (documented).
- A version-2 access configuration's `state_dir` is checked to be absolute but
  not bound to the instance directory at load time; restore does verify the
  instance. Informational, no security effect.
- Permanent purge is deferred. Stop/restore preserves identity and history.
- Test-VM acceptance and a real owner-configured Telegram test are separate
  evidence from offline suites. No test result alone proves live delivery.

## Verification status

Development checkpoint 0.1.0.dev1, not a production release and not tagged.

- Local full discovery `python3 -m unittest discover -s tests -t .`:
  **222 tests OK, 0 skipped, exit 0** (91.308 s).
- Ubuntu test VM (Python 3.12.3, kernel 6.8.0-151), same command: **222 ran,
  193 executed, 29 browser tests skipped** (no browser on the VM), 0 failures,
  0 errors, exit 0 (42.475 s). The local run covers all browser tests.
- Isolated real-nginx VM acceptance (Ubuntu, Python 3.12.3, nginx 1.24.0;
  synthetic copy): **21/21 checks passed, exit 0**, including backup,
  preservation, Host/Origin/CSRF/cookies, restart and audited rollback.
  Browser through nginx on that VM: **10/10 checks passed**, 0 JavaScript
  errors. Not a real-domain, production or dedicated-account deployment.
- Real Telegram confirmation, the dedicated-account migration and any
  real-server cutover remain owner-gated; offline tests never establish live
  delivery.

Historical (0.1.0.dev0, 2026-12-05): 199 tests OK, 0 skipped; Ubuntu
backend-only 165 OK; browser/static 29 OK; live VM auto-refresh 14 checks.
Details in [verification.md](verification.md).
