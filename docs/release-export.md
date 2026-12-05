# Development preview export: 0.1.0.dev1

This export is application version **0.1.0.dev1**, a development checkpoint
that adds manual subdomain (reverse-proxy) access to the 0.1.0.dev0 preview.
It is not a production release and has no release tag. Its verification
evidence, including the completed isolated nginx VM acceptance, is in
[verification.md](verification.md).

History: the owner accepted **0.1.0.dev0** on the test VM on 2026-12-05
(archive `domain-manager-0.1.0.dev0.tar.gz`); that acceptance and its test
counts are historical and do not cover dev1.

## Contents and build

The supported export is a source archive with Python modules, the complete
vanilla-JS frontend, tests, documentation and the lab user-service template.
It contains no `.git` history, database, runtime configuration, credential
store, TLS key/certificate, log or real-user screenshot. Runtime state and
source releases stay separate. Tests contain synthetic credentials only.

```sh
python3 packaging/export_source.py --output-dir /path/to/empty/export-directory
cd /path/to/empty/export-directory
sha256sum -c SHA256SUMS
tar -xzf domain-manager-0.1.0.dev1.tar.gz
cd domain-manager-0.1.0.dev1
sha256sum -c SOURCE.sha256
python3 -m domain_manager --version
```

`BUILD-INFO.json` records the version, source file count, source-manifest
digest and archive digest (outside the archive). Archive metadata and gzip
timestamps are fixed; the same sources and toolchain produce identical bytes.
Existing exports are never overwritten. Symlinks in source trees are refused.
The source allowlist includes optional LICENSE/NOTICE/COPYING files if present.

Do not use an export to transfer a configured instance. A state transfer
contains credentials and must be a separate, private, explicitly approved
operation. No real-server state transfer is included in this export.

## Service account

Production requires a dedicated startup account (for example
`domain-manager`) that owns the private state directory and is used by
nothing else. A shared web-server account such as aaPanel's `www` is
unsuitable for multi-site production. Run `init`, `create-admin`, `check`,
`migrate`, `configure-access` and `serve` as that account. This guide gives no
account or permission commands; create and review them for the specific host.

## Fresh server preparation

Requirements: Python 3.11+, IANA time zone data and `openssl`. There is no
Node build, InfraGuard service or hosting-panel dependency. These commands
run from the extracted source directory; pip/wheel deployment is not the
validated distribution format in this preview.

```sh
python3 -m domain_manager init --state-dir "$HOME/.local/state/domain-manager" --address SERVER_IP --port 9443
python3 -m domain_manager create-admin admin --state-dir "$HOME/.local/state/domain-manager"
python3 -m domain_manager check --state-dir "$HOME/.local/state/domain-manager"
python3 -m domain_manager serve --state-dir "$HOME/.local/state/domain-manager"
```

Use a new private state directory. `init` refuses existing state. The
administrator password is asked interactively; there is no default password.
This starts the UI with monitoring disabled. After reviewing configuration,
stop `serve`, explicitly enable monitoring, and start it again only when
outbound public-website checks are intended:

```sh
python3 -m domain_manager monitoring enable --state-dir "$HOME/.local/state/domain-manager"
python3 -m domain_manager serve --state-dir "$HOME/.local/state/domain-manager"
```

Bootstrap access is `https://SERVER_IP:9443` with a self-signed certificate
for that IP. For a named HTTPS origin behind nginx or Apache instead, initialize
with loopback HTTP and the public origin (no backend certificate is created):

```sh
python3 -m domain_manager init --state-dir "$HOME/.local/state/domain-manager" \
  --address 127.0.0.1 --port 9443 --proxy-origin https://monitor.example.com
```

The manual proxy requirements (HTTPS frontend, `Host` preservation,
per-client login limit, same-host trust) are in the
[API contract](api-contract.md), section "Manual subdomain setup". Choose exposure/firewall rules for the actual server separately.
The lab service template and its user-lingering choice are documented in
[test-vm-setup.md](test-vm-setup.md); installing a production service, changing
host accounts, DNS, TLS, proxies or firewall rules requires a separate plan
and approval.

Configure Telegram through Notifications: add credentials, save a disabled
channel, explicitly enable it, then confirm a test. Verify `sent`, not merely
HTTP 202/queued. Never place credentials in shell arguments, URLs or Git.

## Existing instance to 0.1.0.dev1

Existing state is never initialized again or deleted. With the service
stopped, keep a verified private backup of the whole state directory, then
run `check` as the state owner from the new source. To switch an existing
instance to a named origin, run `configure-access --proxy-origin ...` (it
writes a verified private backup of the previous configuration and an audit
record); accounts, sites, history, schedules and Telegram settings are
unchanged. Roll back with `configure-access --restore-from <printed backup>`
plus the previous frontend settings and release. An existing laboratory
instance running as a shared account needs the reviewed ownership migration
described in the API contract before production use.

## Updates and rollback

1. Verify the new archive and source checksums before changing the service.
2. Keep the old release directory. Stop this project's service only.
3. Take a private SQLite backup and retain the matching configuration,
   credential store and TLS material. Verify database integrity and file modes.
4. For schema v1, run `migrate` with the service stopped; it creates a verified
   backup. Schema v2 needs no migration for this export. Never migrate while
   an old server process is still running.
5. Point the service at the new extracted source while keeping the same
   private state directory. Start it and verify HTTPS, authentication,
   scheduled observations, incidents and outbox status.
6. If it fails, stop the service before restoring the matching backup and
   prior release. Never overwrite live SQLite/WAL files or discard queued
   delivery evidence. An interrupted send can be unknown and retry once;
   exactly-once delivery is not promised.

No install/update command is executed automatically by unpacking the archive.

## Scope and next checkpoints

Implemented: site inventory, schedules, stop/restore, DNS/HTTPS/TLS/HTTP
monitoring, incidents, Telegram setup/delivery and 5/10/20-second status
refresh. HTTP checks HTTPS redirection, not merely whether port 80 answers.
DNS checks public resolution, not equality with an operator-specified record.

Also implemented in dev1: manual reverse-proxy access (`configure-access`,
loopback HTTP behind an HTTPS frontend) with private backups and audit.

Not included: expected-record drift detection, mail-DNS/registration checks,
the automatic hostname activation wizard, reverse-proxy, DNS or certificate
automation, permanent purge or a production installer. See [GAPS.md](GAPS.md). Intermittent DNS failures were
observed in the test VM; the 5-second bounded DNS retry improves resilience
but does not establish production resolver reliability.

The repository is public: never commit credentials, instance state, private
backups or real monitoring data. Remaining owner-gated steps: any release
tag, real-server cutover
(including the dedicated-account migration) and a live Telegram test. The
accepted test VM is not changed by this export work.
