# Accepted preview verification

Date: 2026-12-05. Application version: **0.1.0.dev0**.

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
