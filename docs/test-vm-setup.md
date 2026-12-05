# Ubuntu test VM setup

The standalone lab instance binds **192.168.56.109:9443**, separate from
InfraGuard's existing **127.0.0.1:9443**. It uses Python and vanilla JS only.
No nginx, Apache, aaPanel, InfraGuard service or firewall configuration is
changed. This user-scoped lab setup is not the production installer.

The user unit uses `NoNewPrivileges=yes`; effective capabilities are checked
as zero after startup. It does not use `CapabilityBoundingSet=` because this
unprivileged Ubuntu user manager cannot drop that set (exit 218). A future
dedicated system-service installer must define and verify its own sandbox.

## Layout and service

- Code: `~/.local/share/domain-manager/releases/<source-digest>/`.
- Current release: `~/.local/share/domain-manager/current` symlink.
- Private state: `~/.local/state/domain-manager/` (0700).
- User unit: `~/.config/systemd/user/domain-manager.service`.
- User lingering allows this test service to survive SSH logout and reboot.
  `loginctl show-user vivek -p Linger` verifies it. It was enabled for this
  owner-authorized lab installation; no root credential was requested.

The original local preview database is copied using SQLite's backup API,
not by copying an active WAL file. Sessions are removed from the **copy**.
The local preview is unchanged. The copied database is migrated with a
verified backup. The account password and saved sites are preserved. A new
self-signed certificate is issued for this VM's IP, rather than copying the
local preview's TLS private key. No Telegram credentials are imported.

## Acceptance

1. Verify deployed source hashes and run `domain_manager check`.
2. Verify the service binds only the VM IP on 9443; existing InfraGuard
   loopback and DSSA listeners remain unchanged.
3. Verify unauthenticated API access is refused, HTTPS login page and static
   modules load, TLS SAN contains the VM IP, and no default account is created.
4. Verify scheduler/checker/delivery heartbeats and a genuine scheduled check
   produce observations. No private or loopback monitoring targets are allowed.
5. Sign in with the existing preview account. In Notifications, add Telegram
   bot token and numeric chat ID in the password fields. Saving creates a
   disabled channel and sends nothing. Enable explicitly, then confirm a test.
6. A test's HTTP 202 means queued. Confirm its notification record becomes
   `sent`; `unknown` means it may have arrived and a retry may duplicate it.
7. Stop/restore retains site identity/history; restored checks start a new
   generation. Restart preserves data and does not replay confirmed messages.

Status auto-refresh is available in the top bar: Off / 5 / 10 / 20 seconds,
default 10 seconds, plus Refresh now. One browser reload is needed after a
source upgrade to load new JavaScript; later status updates happen in place.
The interval changes display updates only, not the monitoring cron schedules.
TLS defaults to hourly at :00 and HTTP at :15; Pending before the first
scheduled result is expected. Persistent check errors remain visible.

Real Telegram credentials are entered by the owner in the UI, never in chat
or shell arguments. The owner-controlled confirmation is the authorization
for a real test send. Offline tests use synthetic credentials and senders.

## Operations and rollback

```sh
systemctl --user status domain-manager.service
systemctl --user restart domain-manager.service
journalctl --user -u domain-manager.service --no-pager -n 40
```

Before upgrades, preserve the prior release symlink target and make a SQLite
backup with the service stopped. For rollback, stop the service first, restore
the matching database/configuration backup, repoint the release symlink, then
start the service. Never replace state with a source archive. To remove only
this test deployment from service, disable/stop its user unit; do not touch
InfraGuard or DSSA. Retain private state until the owner approves deletion.
