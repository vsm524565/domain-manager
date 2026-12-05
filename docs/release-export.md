# Accepted preview export: 0.1.0.dev0

The owner accepted the standalone test-VM version on 2026-12-05. This export
keeps its application version **0.1.0.dev0** and labels it a development
preview. It does not imply a production release or add unsupported features.
The exact commands, test counts and accepted baseline are in
[verification.md](verification.md).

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
tar -xzf domain-manager-0.1.0.dev0.tar.gz
cd domain-manager-0.1.0.dev0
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
for that IP. Choose exposure/firewall rules for the actual server separately.
The lab service template and its user-lingering choice are documented in
[test-vm-setup.md](test-vm-setup.md); installing a production service, changing
host accounts, DNS, TLS, proxies or firewall rules requires a separate plan
and approval.

Configure Telegram through Notifications: add credentials, save a disabled
channel, explicitly enable it, then confirm a test. Verify `sent`, not merely
HTTP 202/queued. Never place credentials in shell arguments, URLs or Git.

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

Not included: expected-record drift detection, mail-DNS/registration checks,
hostname activation wizard, reverse-proxy automation, permanent purge or a
production installer. See [GAPS.md](GAPS.md). Intermittent DNS failures were
observed in the test VM; the 5-second bounded DNS retry improves resilience
but does not establish production resolver reliability.

After export verification: approve an initial local source commit, choose the
separate repository name/visibility, then separately approve repository
creation/push. Tagging, publication and real-server deployment remain separate
approval steps. The accepted test VM is not changed by this export work.
