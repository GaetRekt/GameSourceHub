"""Remove the work files an interrupted build left behind (0.1.394).

The derived indexes (console snapshot, PC storefront, download index) are written to a
temporary file next to their target, then renamed. A process killed in the middle leaves
that file forever: after the restart loop of 28 November 2026, ``data/discovery`` held
580 orphan ``rom-store-*.sqlite3`` files, 1.25 GB. Nothing ever reads them again.

Only files whose name starts with a known work prefix are removed, and only when they
have not been written for two hours: a build takes minutes, so one in progress in this
process or another is never touched. The targets themselves (``rom-store.sqlite3``,
``storefront.sqlite3``, ``store-downloads.sqlite3``) do not match the prefixes.
"""
from __future__ import annotations

import time
from pathlib import Path

PREFIXES = ('rom-store-', 'storefront-', 'downloads-')
_SUFFIXES = ('.sqlite3', '.sqlite3-journal', '.sqlite3-wal', '.sqlite3-shm')
MIN_AGE_SECONDS = 7200.0


def sweep(folder: Path, *, prefixes=PREFIXES, older_than: float = MIN_AGE_SECONDS, now: float | None = None) -> dict:
    """Delete stale work files in ``folder``; return how many and how many bytes."""
    removed = freed = 0
    now = time.time() if now is None else now
    try:
        entries = list(Path(folder).iterdir())
    except OSError:
        return {'removed': 0, 'freedBytes': 0}
    for entry in entries:
        name = entry.name
        if not name.startswith(tuple(prefixes)) or not name.endswith(_SUFFIXES):
            continue
        try:
            st = entry.lstat()
            if not entry.is_file() or entry.is_symlink() or now - st.st_mtime < older_than:
                continue
            entry.unlink()
        except OSError:
            continue
        removed += 1
        freed += st.st_size
    return {'removed': removed, 'freedBytes': freed}
