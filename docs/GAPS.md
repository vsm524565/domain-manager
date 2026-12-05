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

The internal preview export retains the historical test VM IP and operator
name in `docs/test-vm-setup.md`. These are not credentials. Template those
lab-specific references before a future public-repository publication.

- `mail_dns` and `registration` checks are explicitly unsupported (P2b).
- Expected DNS-record drift checking is not implemented. DNS success means
  public resolution succeeded, not that an A/MX/TXT record equals an intended
  operator-provided value.
- The validated distribution is a complete source archive. Pip/wheel frontend
  asset installation and a dedicated production installer remain future work.
- Hostname activation and nginx/Apache setup wizard remain planned. Bootstrap
  IP HTTPS works independently of aaPanel or InfraGuard.
- Permanent purge is deferred. Stop/restore preserves identity and history.
- Test-VM acceptance and a real owner-configured Telegram test are separate
  evidence from offline suites. No test result alone proves live delivery.

## Verification status

Development candidate, not a production release.

- Final integrated discovery: `python3 -m unittest discover -s tests -t .`
  — **199 tests OK, 0 skipped, exit 0** (83.125 s), independently run by
  Codex with source hashes unchanged throughout discovery.
- Ubuntu 24.04 test VM backend-only discovery: **165 tests OK, 0 skipped,
  exit 0** (31.877 s), isolated temporary state, no external sends.
- Gemini browser/static discovery: **29 tests OK, 0 skipped, exit 0**.
  Browser-absent negative path: 4 passed, 25 explicitly skipped, exit 0.
- Independent backend re-review and final UI review: no remaining High or
  Medium findings. The accepted Low limits are listed above.
- Real Telegram confirmation remains owner-controlled after UI configuration;
  offline tests never establish live delivery.
