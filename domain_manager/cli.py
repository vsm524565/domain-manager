"""Command line: init, create-admin, set-password, check, serve.

    domain-manager init --state-dir DIR --address IP [--port 9443] [--tls-cert F --tls-key F]
    domain-manager create-admin USERNAME --state-dir DIR [--password-stdin]
    domain-manager set-password USERNAME --state-dir DIR [--password-stdin]
    domain-manager check --state-dir DIR
    domain-manager serve --state-dir DIR [--frontend DIR]

Passwords are read from the terminal without echo (asked twice), or with
--password-stdin from one line of standard input (for automation). They are
never accepted as arguments and never printed or logged. No command changes
anything outside the state directory.
"""

import argparse
import getpass
import json
import os
import shutil
import sys
from pathlib import Path

from . import __version__, api, auth, channels, config, migrations, proxy_access, runtime, server, store

DEFAULT_STATE = os.environ.get("DOMAIN_MANAGER_STATE", "/var/lib/domain-manager")


def _fail(message):
    print(f"error: {message}", file=sys.stderr)
    return 1


def _paths(state_dir):
    state = Path(state_dir).resolve()
    return state, state / store.DB_NAME, state / "tls"


def cmd_init(args):
    state, db_path, tls_dir = _paths(args.state_dir)
    address = config.check_address(args.address)
    port = config.check_port(args.port)
    if args.proxy_origin:
        if args.tls_cert or args.tls_key:
            return _fail("proxy-origin uses proxy-managed TLS; do not supply backend TLS files")
        built = proxy_access.build(state, args.proxy_origin, port, address)
        if state.exists() and any(state.iterdir()):
            return _fail(f"{state} is not empty; init only creates a new instance")
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(state, 0o700)
        store.create(db_path).close()
        config.save(state, built)
        print(f"Initialized {state}: public origin {built['origin']}; loopback HTTP {address}:{port}")
        print("Configure HTTPS on your reverse proxy; monitoring is disabled and no admin exists yet.")
        return 0
    if (args.tls_cert is None) != (args.tls_key is None):
        return _fail("--tls-cert and --tls-key go together")
    if state.exists() and any(state.iterdir()):
        return _fail(f"{state} is not empty; init only creates a new instance")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(state, 0o700)
    tls_dir.mkdir(mode=0o700)
    cert, key = tls_dir / "cert.pem", tls_dir / "key.pem"
    if args.tls_cert:
        config.check_pair(args.tls_cert, args.tls_key)
        shutil.copyfile(args.tls_cert, cert)
        fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(Path(args.tls_key).read_bytes())
        os.chmod(cert, 0o644)
        mode = "provided"
    else:
        config.generate_self_signed(address, cert, key)
        mode = "self_signed"
    built = config.build(state, address, port, mode, cert, key)
    store.create(db_path)
    config.save(state, built)
    print(f"Initialized {state}")
    print(f"  origin: {built['origin']}")
    print(f"  certificate SHA-256: {config.fingerprint(cert)}")
    print(f"Next: domain-manager create-admin <username> --state-dir {state}")
    return 0


def cmd_configure_access(args):
    state, _, _ = _paths(args.state_dir)
    if args.restore_from and args.port is not None:
        return _fail("--port cannot be combined with --restore-from; the backup supplies the port.")
    try:
        changed, backup = proxy_access.configure(state, origin=args.proxy_origin,
                                                 port=config.DEFAULT_PORT if args.port is None else args.port,
                                                 restore_from=args.restore_from)
    except (OSError, ValueError) as error:
        return _fail("Access configuration could not be completed. Check the validated configuration and private access audit before retrying.")
    if not changed:
        print("Access configuration already matches; no write performed.")
        return 0
    print(f"Access configuration saved; verified previous config: {backup}")
    print("Accounts, sites, schedules and Telegram settings are unchanged. Restart serve after configuring the proxy.")
    return 0


def _read_password(args):
    if args.password_stdin:
        line = sys.stdin.readline()
        return line[:-1] if line.endswith("\n") else line
    if not sys.stdin.isatty():
        raise ValueError("no terminal: run interactively, or pass --password-stdin explicitly")
    first = getpass.getpass("New password: ")
    if first != getpass.getpass("Repeat the password: "):
        raise ValueError("the passwords do not match")
    return first


def _set(args, create):
    state, db_path, _ = _paths(args.state_dir)
    with migrations.instance_lock(state):
        db = store.open_existing(db_path)
        try:
            auth.check_username(args.username)
            password = _read_password(args)
            auth.set_password(db, args.username, password, create=create)
        except ValueError as error:
            return _fail(str(error))
    print(f"{'Created' if create else 'Updated'} user {args.username}"
          + ("" if create else " (all of its sessions were signed out)"))
    return 0


def cmd_create_admin(args):
    return _set(args, create=True)


def cmd_set_password(args):
    return _set(args, create=False)


def cmd_check(args):
    state, db_path, _ = _paths(args.state_dir)
    conf = config.load(state)
    db = store.open_existing(db_path)
    users = db.read().execute("SELECT COUNT(*) FROM users").fetchone()[0]
    sites = db.read().execute("SELECT COUNT(*) FROM sites").fetchone()[0]
    print(f"OK {state}: origin {conf['origin']}, users {users}, sites {sites}, "
          f"schema {store.SCHEMA_VERSION}, version {__version__}")
    if users == 0:
        print("  no user yet: domain-manager create-admin <username>")
    return 0


def cmd_serve(args):
    state, db_path, _ = _paths(args.state_dir)
    conf = config.load(state)
    with migrations.instance_lock(state), migrations.runtime_lock(state):
        db = store.open_existing(db_path)
        workers = None
        if runtime.monitoring_enabled(db.read()):
            from . import netpolicy, telegram
            policy = netpolicy.Policy()
            workers = runtime.Workers(db, state, policy, telegram.TelegramSender(policy))
        server.serve(api.App(db, conf), args.frontend, workers)
    return 0


def cmd_migrate(args):
    state, db_path, _ = _paths(args.state_dir)
    old, new, backup = migrations.migrate(state, db_path)
    if backup is None:
        print(f"Already at schema version {new}; nothing to do.")
    else:
        print(f"Migrated schema {old} -> {new}. Verified backup: {backup}")
        print("Monitoring stays disabled until: domain-manager monitoring enable")
    return 0


def cmd_monitoring(args):
    state, db_path, _ = _paths(args.state_dir)
    with migrations.instance_lock(state):
        db = store.open_existing(db_path)
        if args.action in ("enable", "disable"):
            runtime.set_monitoring(db, args.action == "enable")
            print(f"Monitoring {args.action}d; restart serve for it to take effect.")
        enabled = runtime.monitoring_enabled(db.read())
        print(f"monitoring_enabled: {str(enabled).lower()}")
    return 0


def _read_secret(args):
    """(token, chat_id): terminal without echo, or two lines with --secret-stdin."""
    if args.secret_stdin:
        token, chat_id = sys.stdin.readline().strip(), sys.stdin.readline().strip()
    elif not sys.stdin.isatty():
        raise ValueError("no terminal: run interactively, or pass --secret-stdin explicitly")
    else:
        token = getpass.getpass("Telegram bot token: ").strip()
        chat_id = getpass.getpass("Telegram chat ID: ").strip()
    return token, chat_id


def cmd_channel(args):
    state, db_path, _ = _paths(args.state_dir)
    with migrations.instance_lock(state):
        db = store.open_existing(db_path)
        try:
            if args.command == "channel-add":
                token, chat_id = _read_secret(args)
                channel_id = channels.add(db, state, args.label, token, chat_id, enabled=False)
                print(f"Added disabled channel {channel_id} (destination {channels.mask(chat_id)})")
                print("Review it in Notifications, then explicitly enable it before a test send.")
            elif args.command == "channel-rotate":
                token, chat_id = _read_secret(args)
                version = channels.rotate(db, state, args.channel_id, token, chat_id)
                print(f"Channel {args.channel_id}: credentials version {version} "
                      f"(destination {channels.mask(chat_id)}); queued messages keep their bound credentials")
            else:
                enable = args.command == "channel-enable"
                with db.write() as tx:
                    if tx.execute("SELECT 1 FROM channels WHERE channel_id = ?", (args.channel_id,)).fetchone() is None:
                        raise ValueError("no such channel")
                    channels.set_enabled(tx, args.channel_id, enable)
                    tx.execute("INSERT INTO audit (at, actor, op, summary) VALUES (?, 'cli', ?, ?)",
                               (store.utcnow(), "channel.enable" if enable else "channel.disable",
                                json.dumps({"channel_id": args.channel_id})))
                print(f"Channel {args.channel_id} {'enabled' if enable else 'disabled'}")
        except ValueError as error:
            return _fail(str(error))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="domain-manager", description=__doc__.splitlines()[0])
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name, func, help_text):
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("--state-dir", default=DEFAULT_STATE)
        sub.set_defaults(func=func)
        return sub

    init = add("init", cmd_init, "create a new instance (state, TLS, database)")
    init.add_argument("--address", required=True, help="the IP address browsers use")
    init.add_argument("--port", type=int, default=config.DEFAULT_PORT)
    init.add_argument("--tls-cert")
    init.add_argument("--tls-key")
    init.add_argument("--proxy-origin", help="public HTTPS hostname origin; requires --address 127.0.0.1")
    access = add("configure-access", cmd_configure_access, "configure manual domain proxy access (stop serve first)")
    access.add_argument("--port", type=int)
    mode = access.add_mutually_exclusive_group(required=True)
    mode.add_argument("--proxy-origin", help="public HTTPS origin, such as https://monitor.example.com")
    mode.add_argument("--restore-from", help="this instance's private access backup file")
    for name, func in (("create-admin", cmd_create_admin), ("set-password", cmd_set_password)):
        sub = add(name, func, f"{name.replace('-', ' ')} (password asked interactively)")
        sub.add_argument("username")
        sub.add_argument("--password-stdin", action="store_true")
    add("check", cmd_check, "validate configuration and database")
    serve_cmd = add("serve", cmd_serve, "run the HTTPS service")
    serve_cmd.add_argument("--frontend")
    add("migrate", cmd_migrate, "upgrade the database schema (stop serve first; verified backup)")
    monitoring = add("monitoring", cmd_monitoring, "enable, disable or show monitoring")
    monitoring.add_argument("action", choices=("enable", "disable", "status"))
    channel_add = add("channel-add", cmd_channel, "add a Telegram channel (credentials asked, not echoed)")
    channel_add.add_argument("kind", choices=("telegram",))
    channel_add.add_argument("--label", required=True)
    channel_add.add_argument("--secret-stdin", action="store_true")
    for name in ("channel-rotate", "channel-enable", "channel-disable"):
        sub = add(name, cmd_channel, name.replace("-", " "))
        sub.add_argument("channel_id")
        if name == "channel-rotate":
            sub.add_argument("--secret-stdin", action="store_true")
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (config.ConfigError, FileNotFoundError, RuntimeError, migrations.MigrationError) as error:
        return _fail(str(error))


if __name__ == "__main__":
    sys.exit(main())
