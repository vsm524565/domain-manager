"""CLI bootstrap (no default password, private modes) and import independence."""

import ast
import contextlib
import io
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from domain_manager import cli
from tests.helpers import HAS_OPENSSL, PASSWORD

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "domain_manager"


def run_cli(*argv, stdin=""):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(sys, "stdin", io.StringIO(stdin)), contextlib.redirect_stdout(out), \
            contextlib.redirect_stderr(err):
        code = cli.main(list(argv))
    return code, out.getvalue(), err.getvalue()


@unittest.skipUnless(HAS_OPENSSL, "openssl command not installed")
class Bootstrap(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dm-cli-"))
        self.state = self.tmp / "state"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def mode(self, path):
        return stat.S_IMODE(os.stat(path).st_mode)

    def test_init_creates_private_state_and_ip_certificate(self):
        code, out, _ = run_cli("init", "--state-dir", str(self.state), "--address", "127.0.0.1", "--port", "9555")
        self.assertEqual(code, 0)
        self.assertIn("origin: https://127.0.0.1:9555", out)
        self.assertEqual(self.mode(self.state), 0o700)
        self.assertEqual(self.mode(self.state / "tls"), 0o700)
        self.assertEqual(self.mode(self.state / "tls" / "key.pem"), 0o600)
        self.assertEqual(self.mode(self.state / "config.json"), 0o600)
        self.assertEqual(self.mode(self.state / "domain-manager.db"), 0o600)
        self.assertNotIn("PRIVATE KEY", out)
        code, out, _ = run_cli("check", "--state-dir", str(self.state))
        self.assertEqual(code, 0)
        self.assertIn("users 0", out)

    def test_init_refuses_existing_instance_and_bad_addresses(self):
        run_cli("init", "--state-dir", str(self.state), "--address", "127.0.0.1")
        code, _, err = run_cli("init", "--state-dir", str(self.state), "--address", "127.0.0.1")
        self.assertEqual(code, 1)
        self.assertIn("not empty", err)
        for bad in ("0.0.0.0", "::", "example.com", "224.0.0.1"):
            code, _, err = run_cli("init", "--state-dir", str(self.tmp / f"s-{bad}"), "--address", bad)
            self.assertEqual(code, 1, bad)

    def test_create_admin_requires_tty_or_explicit_stdin_and_hides_password(self):
        run_cli("init", "--state-dir", str(self.state), "--address", "127.0.0.1")
        # run_cli's stdin is a StringIO: not a terminal.
        code, _, err = run_cli("create-admin", "admin", "--state-dir", str(self.state), stdin=PASSWORD + "\n")
        self.assertEqual(code, 1)
        self.assertIn("--password-stdin", err)
        code, out, err = run_cli("create-admin", "admin", "--state-dir", str(self.state), "--password-stdin",
                                 stdin=PASSWORD + "\n")
        self.assertEqual(code, 0, err)
        self.assertNotIn(PASSWORD, out + err)
        for path in self.state.rglob("*"):
            if path.is_file():
                self.assertNotIn(PASSWORD.encode(), path.read_bytes(), path)
        code, _, err = run_cli("create-admin", "admin", "--state-dir", str(self.state), "--password-stdin",
                               stdin=PASSWORD + "\n")
        self.assertEqual(code, 1)
        code, _, err = run_cli("create-admin", "weak", "--state-dir", str(self.state), "--password-stdin",
                               stdin="short\n")
        self.assertEqual(code, 1)
        self.assertIn("12-1024", err)

    def test_password_is_never_an_argument(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            cli.main(["create-admin", "admin", "--password", PASSWORD])

    def test_cli_channel_setup_is_private_and_disabled_until_enabled(self):
        from domain_manager import store
        from tests.monitor_helpers import TOKEN, CHAT
        run_cli("init", "--state-dir", str(self.state), "--address", "127.0.0.1")
        code, out, err = run_cli("channel-add", "telegram", "--label", "Existing", "--state-dir", str(self.state),
                                 "--secret-stdin", stdin=TOKEN + "\n" + CHAT + "\n")
        self.assertEqual(code, 0, err)
        self.assertIn("disabled channel", out)
        self.assertNotIn(TOKEN, out + err)
        self.assertNotIn(CHAT, out + err)
        db = store.open_existing(self.state / store.DB_NAME)
        try:
            row = db.read().execute("SELECT channel_id,enabled FROM channels").fetchone()
            self.assertFalse(row["enabled"])
            code, _, err = run_cli("channel-enable", row["channel_id"], "--state-dir", str(self.state))
            self.assertEqual(code, 0, err)
            self.assertTrue(db.read().execute("SELECT enabled FROM channels").fetchone()[0])
        finally:
            db.close()


class Independence(unittest.TestCase):
    FORBIDDEN = ("infraguard", "operator_", "receiver", "alert_", "panel_gateway", "domain_bridge",
                 "isolation", "dssa", "bridge")

    def test_only_stdlib_and_own_package_imports(self):
        stdlib = set(sys.stdlib_module_names)
        for source in PACKAGE.glob("*.py"):
            tree = ast.parse(source.read_text(), str(source))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0:
                    names = [node.module]
                for name in names:
                    top = name.split(".")[0]
                    self.assertTrue(top in stdlib or top == "domain_manager", f"{source.name}: {name}")
                    self.assertFalse(any(f in name for f in self.FORBIDDEN), f"{source.name}: {name}")

    def test_imports_clean_in_isolated_interpreter(self):
        # Only modules added by importing domain_manager count (interpreter
        # startup may load site hooks such as _distutils_hack or sitecustomize).
        code = (f"import sys; sys.path.insert(0, {str(ROOT)!r}); before = set(sys.modules); "
                "import domain_manager.cli, domain_manager.server; "
                "bad = sorted(m for m in set(sys.modules) - before if m.split('.')[0] not in "
                "sys.stdlib_module_names and m.split('.')[0] != 'domain_manager' "
                "and not m.startswith('_sysconfigdata_')); print(bad)")   # stdlib platform data
        run = subprocess.run([sys.executable, "-I", "-c", code], cwd=ROOT, capture_output=True, text=True,
                             timeout=60, env={"PATH": os.environ.get("PATH", "")})
        self.assertEqual((run.returncode, run.stdout.strip()), (0, "[]"), run.stderr)

    def test_modules_stay_bounded(self):
        for source in PACKAGE.glob("*.py"):
            self.assertLessEqual(len(source.read_text().splitlines()), 400, source.name)


if __name__ == "__main__":
    unittest.main()
