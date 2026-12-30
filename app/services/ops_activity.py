"""What is running right now, and job listings for the console (0.1.445).

Read-only and bounded. Kept outside app/db.py on purpose (the deployment guard treats a
db.py change as a schema change): it only reads the existing ``jobs`` table.

- ``active()``: running/queued scan jobs, the in-memory publication (the automatic
  rebuild + publication of link health is never written to the jobs table) and the state
  of the link-health automation. Cheap enough to be computed on every overview poll.
- ``list_jobs()``: the jobs list with optional filters, for the Jobs page.
- ``trim_job_summaries()``: the counters of each summary only (``/api/jobs?fields=list``).
- ``latest_scans()`` / ``interrupted_since()``: the Overview card and memory tile.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Iterable

from app import db

ACTIVE_STATUSES = ("running", "queued")
AUTOMATION_SOURCE = "link-health"
# Jobs of the link-health automation: rechecks and the link refresh of the exports (0.1.445).
AUTOMATION_SOURCES = (AUTOMATION_SOURCE, "link-refresh")
MAX_LIST = 500
_FIELDS = "id,source_slug,mode,status,progress,stage,stage_progress,detail,started_at,finished_at,origin,attempt"


def _clean(text: Any, limit: int = 80) -> str:
    return str(text or "")[:limit]


def _iso_seconds(value: Any) -> float | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        when = datetime.fromisoformat(raw.replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return None
    if when.tzinfo is None:  # SQLite CURRENT_TIMESTAMP is UTC
        when = when.replace(tzinfo=timezone.utc)
    return when.timestamp()


def running_jobs(limit: int = 20) -> list[dict[str, Any]]:
    marks = ",".join("?" for _ in ACTIVE_STATUSES)
    with db.connect() as con:
        rows = con.execute(
            f"SELECT {_FIELDS} FROM jobs WHERE status IN ({marks}) ORDER BY id DESC LIMIT ?",
            (*ACTIVE_STATUSES, max(1, min(int(limit), 50))),
        ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        out.append({
            "id": int(item.get("id") or 0),
            "source": _clean(item.get("source_slug")),
            "mode": _clean(item.get("mode"), 32),
            "status": _clean(item.get("status"), 32),
            "origin": _clean(item.get("origin"), 32),
            "stage": _clean(item.get("stage"), 40),
            "progress": round(max(0.0, min(1.0, float(item.get("progress") or 0))), 3),
            "started_at": _clean(item.get("started_at"), 40),
        })
    return out


def _publication(now: float) -> dict[str, Any] | None:
    try:
        from app.services.publish_jobs import active_publish_job
        row = active_publish_job()
    except Exception:
        return None
    if not row:
        return None
    started = _iso_seconds(row.get("started_at")) or _iso_seconds(row.get("created_at"))
    automatic = False
    try:
        from app.services import link_health_automation as automation
        automatic = bool(automation._PUBLISH) and automation._PUBLISH == row.get("job_id")
    except Exception:
        pass
    return {
        "job_id": _clean(row.get("job_id"), 40),
        "status": _clean(row.get("status"), 32),
        "rebuild": bool(row.get("rebuild")),
        "files": len(row.get("files") or []),  # count only, never the list
        "started_at": _clean(row.get("started_at") or row.get("created_at"), 40),
        "elapsed_seconds": None if started is None else max(0, round(now - started)),
        "trigger": "link_health_automation" if automatic else "manual",
    }


def _link_health() -> dict[str, Any] | None:
    try:
        from app.services import link_health as health, link_health_automation as automation
        state = health.status()
        return {
            "enabled": bool(state.get("enabled")),
            "running": bool(automation._RUNNING),
            "lastError": automation._LAST_ERROR,
            "exportsCurrent": bool(health.exports_current()),
        }
    except Exception:
        return None


def active() -> dict[str, Any]:
    """Work running now. Never file lists, URLs or log lines."""
    now = datetime.now(timezone.utc).timestamp()
    jobs = running_jobs()
    publication = _publication(now)
    return {
        "jobs": jobs,
        "publish": publication,
        "linkHealth": _link_health(),
        "count": len(jobs) + (1 if publication else 0),
    }


def interrupted_since(started_epoch: float) -> int:
    """Jobs the restart marked interrupted (detail ``application_restart``) since this start."""
    since = datetime.fromtimestamp(max(0.0, started_epoch - 600), timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    with db.connect() as con:
        row = con.execute(
            "SELECT COUNT(*) FROM jobs WHERE status='interrupted' AND detail='application_restart' AND finished_at>=?",
            (since,),
        ).fetchone()
    return int(row[0] or 0)


def latest_scans(limit: int = 8) -> list[dict[str, Any]]:
    """Latest jobs without the hourly link-health rechecks, failed/interrupted first kept by the caller."""
    with db.connect() as con:
        rows = con.execute(
            "SELECT id,source_slug,status,mode,started_at FROM jobs WHERE source_slug NOT IN (?,?) ORDER BY id DESC LIMIT ?",
            (*AUTOMATION_SOURCES, max(1, min(int(limit), 30))),
        ).fetchall()
    return [{
        "id": int(r["id"] or 0),
        "source": _clean(r["source_slug"]),
        "status": _clean(r["status"] or "unknown", 32),
        "mode": _clean(r["mode"], 32),
        "started_at": _clean(r["started_at"], 40),
    } for r in rows]


def _split(value: str | Iterable[str] | None) -> list[str]:
    if value is None:
        return []
    parts = value.split(",") if isinstance(value, str) else list(value)
    return [p.strip()[:80] for p in parts if str(p).strip()][:20]


def list_jobs(*, source: str = "", status: str = "", exclude_source: str = "", limit: int = 100) -> list[dict[str, Any]]:
    """Same rows as ``db.list_jobs`` (same fields, newest first), filtered in SQL and bounded."""
    where, args = [], []
    sources, statuses, excluded = _split(source), _split(status), _split(exclude_source)
    if sources:
        where.append(f"source_slug IN ({','.join('?' for _ in sources)})")
        args += sources
    if statuses:
        where.append(f"status IN ({','.join('?' for _ in statuses)})")
        args += statuses
    if excluded:
        where.append(f"source_slug NOT IN ({','.join('?' for _ in excluded)})")
        args += excluded
    sql = "SELECT * FROM jobs" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ?"
    args.append(max(1, min(int(limit or 100), MAX_LIST)))
    with db.connect() as con:
        rows = con.execute(sql, args).fetchall()
    out = []
    for r in rows:
        item = dict(r)
        try:
            item["summary"] = json.loads(item.pop("summary_json") or "{}")
        except Exception:
            item["summary"] = {}
        out.append(item)
    return out


LIST_SUMMARY_KEYS = ("items", "new_items", "updated_items", "removed_items")


def trim_job_summaries(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """0.1.454: copies of the job rows whose summary keeps only the list counters."""
    out = []
    for row in rows:
        item = dict(row)
        summary = item.get("summary")
        if isinstance(summary, dict):
            item["summary"] = {key: summary.get(key) for key in LIST_SUMMARY_KEYS if key in summary}
        out.append(item)
    return out
