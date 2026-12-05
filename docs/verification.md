# Verification

## 0.1.0.dev1 (current development checkpoint)

Development checkpoint with manual subdomain (reverse-proxy) access. Not a
production release; no release tag.

| Evidence | Result | Exit |
|---|---|---|
| Local full discovery: `python3 -m unittest discover -s tests -t .` | 222 tests OK, 0 skipped, 91.308 s | 0 |
| Ubuntu test VM (Python 3.12.3, kernel 6.8.0-151), same command | 222 tests ran: 193 executed, 29 browser tests skipped (no browser on the VM), 0 failures, 0 errors, 42.475 s | 0 |
| Isolated real-nginx VM acceptance (synthetic copy; Ubuntu, Python 3.12.3, nginx 1.24.0) | 21/21 checks passed | 0 |
| Browser on that VM through nginx (Gemini) | 10/10 checks passed, 0 JavaScript exceptions or console errors | 0 |

The VM unittest run skipped the 29 browser tests because no browser is
installed there; the local run executed all of them. The separate browser
acceptance on the VM (below) used a real browser through nginx.

**Isolated nginx acceptance (21 checks):** exact verified backup of the
previous configuration; every database row and the credentials preserved;
same-target retry is a no-op; Host, Origin, CSRF and Secure-cookie rules
enforced; HTTPS on nginx forwarding to loopback HTTP; a save and a service
restart; audited rollback that preserved all three sites. An earlier run of the
external verifier failed only because its own expectation said two sites while
the browser test had created a third; that expectation was corrected, no
application change was needed, and a fresh complete rerun passed 21/21.

**Browser through nginx on the VM (10 checks):** sign-in; the frontend
certificate reported truthfully as unknown to the application; a new site saved
and still present after a full page reload; a channel shown masked and
disabled with no credential echo; sign-out.

**Scope of this evidence:** synthetic isolated processes on the test VM, now
stopped. The VM's existing monitoring service was not stopped or upgraded, and
no account, DNS, system nginx or service-unit changes were made. 93
application, UI, test and packaging files byte-match the source tested on the
VM. This is not a real-domain, production or dedicated-account deployment. Tests use
temporary state, controlled loopback servers, fake external targets and
synthetic credentials; no real Telegram message is sent by verification.
The owner's live notification test, the reviewed dedicated-account migration
and any real-server cutover are separate owner-gated steps, not covered by
this evidence.

## 0.1.0.dev0 (historical accepted preview)

Date: 2026-12-05. Application version: **0.1.0.dev0** (historical).

The owner accepted this version after testing the standalone panel on the
Ubuntu VM. Its accepted source-manifest SHA-256 is
`b868ab5fa0264a15e7d8718a0873dcf50b1e91ead05a71843287d43acd923012`.
All 55 application/frontend files in the export source match that baseline.
The export adds packaging, documentation and tests; it does not change the
running application or transfer instance state.

| Evidence | Result | Exit |
|---|---|---|
| Full source discovery: `python3 -m unittest discover -s tests -t . < /dev/null` | 199 tests OK, 0 skipped, 83.125 s | 0 |
| Export tests: `python3 -m unittest tests.test_source_export -v < /dev/null` | 5 tests OK, 0 skipped | 0 |
| Accepted application: Ubuntu backend-only discovery | 165 tests OK, 0 skipped, 31.877 s | 0 |
| Accepted application: browser/static discovery | 29 tests OK, 0 skipped, 57.518 s | 0 |
| Accepted application: live VM auto-refresh acceptance | 14 checks passed, 0 failed | 0 |

Export coverage includes reproducibility, runtime-material exclusion,
symlink refusal, no overwrite, complete UI inclusion and a relocated CLI.
Offline tests use temporary state and synthetic credentials. No real
Telegram message is initiated by release verification. The owner's live
notification acceptance is separate from automated test evidence.

Checksums for the final archive are in `SHA256SUMS`; its file-level manifest
is `SOURCE.sha256` inside the archive. `BUILD-INFO.json` records the source
manifest digest. There is no commit or public-release tag at this checkpoint;
those remain owner-gated steps after the export is reviewed.
