"""Build a deterministic, source-only preview archive without runtime state."""

import argparse
import ast
import gzip
import hashlib
import io
import json
import os
import re
from pathlib import Path
import tarfile
import tomllib

ROOT_FILES = (".gitignore", "AGENTS.md", "README.md", "pyproject.toml")
OPTIONAL_FILES = ("LICENSE", "NOTICE", "COPYING")
TREES = {"domain_manager": {".py"}, "frontend": {".js", ".css", ".html"},
         "tests": {".py", ".html"}, "docs": {".md"}, "packaging": {".py", ".service"}}


def collect(root):
    """Explicit roots/extensions; links are rejected rather than dereferenced."""
    root = Path(root)
    files = {}
    for name in ROOT_FILES:
        path = root / name
        if path.is_symlink() or not path.is_file():
            raise ValueError("Missing or linked required source file: " + name)
        files[name] = path.read_bytes()
    for name in OPTIONAL_FILES:
        path = root / name
        if path.is_symlink():
            raise ValueError("Linked license/notice file: " + name)
        if path.is_file():
            files[name] = path.read_bytes()
    for name, extensions in TREES.items():
        folder = root / name
        if folder.is_symlink() or not folder.is_dir():
            raise ValueError("Missing or linked source directory: " + name)
        for path in sorted(folder.rglob("*")):
            relative = path.relative_to(root)
            if path.is_symlink():
                raise ValueError("Source symlinks are refused: " + str(relative))
            if any(part.startswith(".") for part in relative.parts):
                continue
            if "__pycache__" in relative.parts or path.suffix not in extensions:
                continue
            if not path.is_file():
                continue
            if not re.fullmatch(r"[A-Za-z0-9_./-]+", relative.as_posix()):
                raise ValueError("Unsupported source path: " + repr(relative.as_posix()))
            # No configuration/secret JSON, databases, TLS material, screenshots,
            # logs, VCS data or arbitrary output directories enter this allowlist.
            files[relative.as_posix()] = path.read_bytes()
    return dict(sorted(files.items()))


def version(files):
    value = None
    for statement in ast.parse(files["domain_manager/__init__.py"].decode()).body:
        if isinstance(statement, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__version__"
                                                   for t in statement.targets):
            value = ast.literal_eval(statement.value)
    metadata = tomllib.loads(files["pyproject.toml"].decode())["project"]["version"]
    if (not isinstance(value, str) or not value or not value[0].isdigit() or ".." in value
            or value != metadata or any(c not in "0123456789abcdefghijklmnopqrstuvwxyz.-" for c in value)):
        raise ValueError("Application and project versions must match")
    return value


def build(root, output):
    files = collect(root)
    app_version = version(files)
    name = "domain-manager-" + app_version
    manifest = "".join(hashlib.sha256(raw).hexdigest() + "  " + path + "\n" for path, raw in files.items())
    info = {"schema": 1, "name": "domain-manager", "version": app_version,
            "distribution": "source-development-preview", "source_file_count": len(files),
            "source_manifest_sha256": hashlib.sha256(manifest.encode()).hexdigest(),
            "entry_point": "python3 -m domain_manager"}
    members = {**files, "SOURCE.sha256": manifest.encode(),
               "BUILD-INFO.json": (json.dumps(info, indent=2, sort_keys=True) + "\n").encode()}
    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode="wb", filename="", mtime=0) as zipped:
        with tarfile.open(fileobj=zipped, mode="w", format=tarfile.PAX_FORMAT) as archive:
            for path, raw in sorted(members.items()):
                entry = tarfile.TarInfo(name + "/" + path)
                entry.size, entry.mode, entry.mtime = len(raw), 0o644, 0
                entry.uid = entry.gid = 0
                entry.uname = entry.gname = ""
                archive.addfile(entry, io.BytesIO(raw))
    raw = buffer.getvalue()
    digest = hashlib.sha256(raw).hexdigest()
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    outputs = {name + ".tar.gz": raw,
               "SHA256SUMS": (digest + "  " + name + ".tar.gz\n").encode(),
               "BUILD-INFO.json": (json.dumps({**info, "archive_sha256": digest}, indent=2, sort_keys=True) + "\n").encode()}
    for filename in outputs:
        if (output / filename).exists() or (output / filename).is_symlink():
            raise ValueError("Refusing to overwrite existing export: " + filename)
    for filename, content in outputs.items():
        fd = os.open(output / filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
    return output / (name + ".tar.gz"), info


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args()
    try:
        archive, info = build(Path(__file__).resolve().parents[1], args.output_dir)
    except (OSError, ValueError) as error:
        parser.exit(2, "Export refused: " + str(error) + "\n")
    print(archive)
    print("Source files:", info["source_file_count"])
    print("Source manifest SHA-256:", info["source_manifest_sha256"])


if __name__ == "__main__":
    main()
