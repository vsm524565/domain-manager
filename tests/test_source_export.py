"""Export isolation, reproducibility and standalone relocation."""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("source_export", ROOT / "packaging/export_source.py")
export = importlib.util.module_from_spec(spec)
spec.loader.exec_module(export)


class SourceExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="dm-export-test-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def test_reproducible_archive_includes_ui_and_relocatable_cli(self):
        first, info = export.build(ROOT, self.base / "first")
        second, _ = export.build(ROOT, self.base / "second")
        self.assertEqual(first.read_bytes(), second.read_bytes())
        unpack = self.base / "unpack"
        unpack.mkdir()
        with tarfile.open(first) as archive:
            self.assertTrue(all(m.isfile() and not m.name.startswith("/") and ".." not in Path(m.name).parts
                                for m in archive.getmembers()))
            archive.extractall(unpack, filter="data")
        source = next(unpack.iterdir())
        self.assertTrue((source / "frontend/index.html").is_file())
        self.assertTrue((source / "frontend/js/auto-refresh.js").is_file())
        self.assertEqual(json.loads((source / "BUILD-INFO.json").read_text())["version"], info["version"])
        run = subprocess.run([sys.executable, "-m", "domain_manager", "--version"], cwd=source,
                             capture_output=True, text=True, env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"})
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.strip(), info["version"])

    def test_runtime_material_and_unknown_directories_never_enter_export(self):
        source = self.base / "source"
        shutil.copytree(ROOT, source, ignore=shutil.ignore_patterns(".git", "__pycache__", "dist", "build"))
        marker = ("PRIVATE-FIXTURE-" + os.urandom(24).hex()).encode()
        for relative in ["state/secrets.json", "state/domain-manager.db", "frontend/private.key",
                         "domain_manager/secrets.json", "tests/credentials.json", "docs/private.pem",
                         "domain_manager/.hidden.py", "frontend/.private.js",
                         "unrelated/should-not-ship.py", ".git/private"]:
            p = source / relative
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(marker)
        files = export.collect(source)
        self.assertFalse(any(marker in v for v in files.values()))

    def test_symlink_sources_are_refused(self):
        source = self.base / "source"
        shutil.copytree(ROOT, source, ignore=shutil.ignore_patterns(".git", "__pycache__", "dist", "build"))
        secret = self.base / "private.txt"
        secret.write_text("private runtime data")
        (source / "frontend/leak.js").symlink_to(secret)
        with self.assertRaisesRegex(ValueError, "symlinks are refused"):
            export.collect(source)
        (source / "frontend/leak.js").unlink()
        (source / "frontend/line\nbreak.js").write_text("not a safe manifest path")
        with self.assertRaisesRegex(ValueError, "Unsupported source path"):
            export.collect(source)

    def test_invalid_or_mismatched_versions_are_refused(self):
        original = export.collect(ROOT)
        for value in ["", ".", "..", "0..1", "../escape", "preview"]:
            files = dict(original)
            files["domain_manager/__init__.py"] = ("__version__ = " + repr(value)).encode()
            files["pyproject.toml"] = ('[project]\nversion = "' + value + '"\n').encode()
            with self.assertRaises(ValueError):
                export.version(files)
        files = dict(original)
        files["pyproject.toml"] = b'[project]\nversion="99.0.0"\n'
        with self.assertRaises(ValueError):
            export.version(files)

    def test_existing_artifacts_are_preserved(self):
        output = self.base / "export"
        archive, _ = export.build(ROOT, output)
        before = archive.read_bytes()
        with self.assertRaisesRegex(ValueError, "overwrite existing export"):
            export.build(ROOT, output)
        self.assertEqual(archive.read_bytes(), before)
