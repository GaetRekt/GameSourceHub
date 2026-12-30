"""How long a « index_preparing » answer should still last (0.1.436).

GameDeck GD-GSH-INDEX-503-20261203: on 3 December the release lists answered 503 with a fixed
``retry_after`` of 2 s for 25 minutes (01:37 to 02:01 UTC), while a catalogue rebuild finished
its exports; GameDeck waits 3 minutes at most, then gives up. The delay now comes from what is
actually running:

- a unified catalogue build (publication): the duration of the previous build minus the time
  already spent by the current one, when both are known;
- otherwise the store snapshot is being rebuilt from a new index: the duration of its previous
  rebuild.

An estimate, not a promise: bounded to 5 s..600 s, with its basis named.
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any

MIN_SECONDS = 5
MAX_SECONDS = 600
DEFAULT_PUBLICATION_SECONDS = 60
DEFAULT_SNAPSHOT_SECONDS = 30
MIN_BUILD_REMAINING = 60


def _clamp(value: float) -> int:
    return int(min(MAX_SECONDS, max(MIN_SECONDS, round(value))))


def _last_build_seconds() -> float | None:
    from app.paths import state_root
    path = Path(state_root()) / 'data' / 'diagnostics' / 'pc-build-memory.json'
    try:
        reports = json.loads(path.read_text(encoding='utf-8')).get('reports') or []
        latest = max((r for r in reports if isinstance(r, dict) and r.get('at')), key=lambda r: str(r['at']), default=None)
        seconds = float((latest or {}).get('seconds') or 0)
        return seconds if seconds > 0 else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _started(job: dict[str, Any] | None) -> float | None:
    raw = (job or {}).get('started_at') or (job or {}).get('created_at')
    try:
        return datetime.fromisoformat(str(raw).replace('Z', '+00:00')).timestamp() if raw else None
    except ValueError:
        return None


def snapshot_wait(*, now: float | None = None) -> dict[str, Any]:
    """{'seconds', 'cause', 'basis'} for a stale browse snapshot."""
    now = time.time() if now is None else now
    from app.services.exporter import unified_build_in_progress
    if unified_build_in_progress():
        from app.services.publish_jobs import active_publish_job
        last, started = _last_build_seconds(), _started(active_publish_job())
        if last and started:
            # Remaining time of the build, then the store snapshot rebuild that follows it. A build
            # that already runs longer than the previous one is not about to end: at least a minute.
            remaining = max(MIN_BUILD_REMAINING, last - (now - started))
            return {'seconds': _clamp(remaining + _store_rebuild_seconds()), 'cause': 'catalog_build_in_progress',
                    'basis': 'previous_build_duration_minus_elapsed'}
        return {'seconds': DEFAULT_PUBLICATION_SECONDS, 'cause': 'catalog_build_in_progress', 'basis': 'default'}
    seconds = _store_rebuild_seconds(default=None)
    if seconds:
        return {'seconds': _clamp(seconds), 'cause': 'store_snapshot_rebuild', 'basis': 'previous_store_rebuild_duration'}
    return {'seconds': DEFAULT_SNAPSHOT_SECONDS, 'cause': 'store_snapshot_rebuild', 'basis': 'default'}


def _store_rebuild_seconds(default: float | None = DEFAULT_SNAPSHOT_SECONDS) -> float | None:
    from app.services import storefront as sf
    try:
        from contextlib import closing
        with closing(sf._read_conn()) as con:
            row = con.execute("SELECT value FROM metadata WHERE key='build_seconds'").fetchone()
        value = float(row[0]) if row else 0.0
        return value if value > 0 else default
    except Exception:
        return default
