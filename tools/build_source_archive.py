#!/usr/bin/env python3
"""Build a GameSourceHub source ZIP without any runtime/user data.

The source archive is safe to extract over an existing installation: it never contains
``data/`` or ``exports/`` so it cannot overwrite catalogues, databases, cookies or caches.
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
from pathlib import Path
import zipfile

RUNTIME_TOP_LEVEL = {"data", "exports", "dist", "htmlcov", ".pytest_cache"}
SKIP_NAMES = {"__pycache__", ".pytest_cache", ".git", ".mypy_cache", ".ruff_cache"}
SKIP_PATTERNS = (
    "*.pyc", "*.pyo", "*.db", "*.db-wal", "*.db-shm", "*.sqlite", "*.sqlite3",
    ".coverage", ".coverage.*", "coverage.xml", "*.prof", "*.pstats", "*.bak",
)


def allowed(rel: Path) -> bool:
    if not rel.parts:
        return False
    if rel.parts[0] in RUNTIME_TOP_LEVEL:
        return False
    if any(part in SKIP_NAMES for part in rel.parts):
        return False
    return not any(fnmatch.fnmatch(rel.name, pat) for pat in SKIP_PATTERNS)


def build(root: Path, output: Path) -> tuple[int, str]:
    root = root.resolve()
    output = output.resolve()
    files = [
        p for p in root.rglob("*")
        if p.is_file() and p.resolve() != output and allowed(p.relative_to(root))
    ]
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for path in sorted(files):
            zf.write(path, path.relative_to(root).as_posix())

    # Refuse the artifact if a future edit accidentally bypasses the filter.
    with zipfile.ZipFile(output) as zf:
        names = zf.namelist()
        bad = [n for n in names if n.startswith(("data/", "exports/", "dist/")) or any(f"/{part}/" in f"/{n}" for part in ("__pycache__", ".pytest_cache"))]
        if bad:
            output.unlink(missing_ok=True)
            raise SystemExit(f"Unsafe runtime files in source archive: {bad[:10]}")
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    return len(files), digest


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".")
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    count, digest = build(Path(args.root), Path(args.output))
    print(f"files={count}")
    print(f"sha256={digest}")


if __name__ == "__main__":
    main()
