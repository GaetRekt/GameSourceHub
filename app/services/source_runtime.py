from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

from app.catalog import utc_now
from app.paths import state_root

ROOT = state_root()
RUNTIME_DIR: Path | None = None  # override for tests; default follows GSH_ROOT dynamically
SCHEMA = "gamesourcehub-source-runtime-v1"
_LOCK = threading.RLock()


def _runtime_dir() -> Path:
    return RUNTIME_DIR if RUNTIME_DIR is not None else state_root() / "data" / "source-runtime"


def _path(slug: str) -> Path:
    safe = "".join(ch for ch in str(slug or "") if ch.isalnum() or ch in {"-", "_"})
    if not safe:
        raise ValueError("slug source invalide")
    return _runtime_dir() / f"{safe}.json"


def read_state(slug: str) -> dict[str, Any]:
    path = _path(slug)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA:
        return {}
    return raw


def _write(slug: str, raw: dict[str, Any]) -> dict[str, Any]:
    path = _path(slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(raw)
    payload["schema"] = SCHEMA
    payload["source"] = slug
    # One temp file per writer. A shared .tmp filename races against another
    # process; crashes must never leave a half-written JSON state file.
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
    return payload


def begin_attempt(
    slug: str,
    *,
    job_id: int,
    requested_mode: str,
    origin: str,
    attempt: int = 1,
) -> dict[str, Any]:
    with _LOCK:
        raw = read_state(slug)
        raw.update({
            "last_attempt_at": utc_now(),
            "last_attempt_finished_at": None,
            "last_attempt_status": "running",
            "last_attempt_job_id": int(job_id),
            "last_attempt_mode": requested_mode,
            "last_effective_mode": requested_mode,
            "last_attempt_origin": origin,
            "last_attempt_number": int(attempt),
            "last_error": None,
        })
        return _write(slug, raw)


def finish_attempt(
    slug: str,
    *,
    status: str,
    effective_mode: str | None = None,
    error: str | None = None,
    items: int | None = None,
    job_id: int | None = None,
) -> dict[str, Any]:
    status = str(status or "failed")
    now = utc_now()
    with _LOCK:
        raw = read_state(slug)
        raw["last_attempt_finished_at"] = now
        raw["last_attempt_status"] = status
        if effective_mode:
            raw["last_effective_mode"] = effective_mode
        if job_id is not None:
            raw["last_attempt_job_id"] = int(job_id)
        raw["last_error"] = str(error)[:4000] if error else None
        if items is not None:
            raw["last_attempt_items"] = int(items)
        if status == "success":
            raw["last_success_at"] = now
            raw["last_success_mode"] = effective_mode or raw.get("last_effective_mode") or raw.get("last_attempt_mode")
            raw["last_success_items"] = int(items) if items is not None else raw.get("last_success_items")
            raw["last_success_job_id"] = int(job_id) if job_id is not None else raw.get("last_attempt_job_id")
        return _write(slug, raw)


def public_state(slug: str) -> dict[str, Any]:
    raw = read_state(slug)
    if not raw:
        return {}
    keys = (
        "last_attempt_at", "last_attempt_finished_at", "last_attempt_status",
        "last_attempt_job_id", "last_attempt_mode", "last_effective_mode",
        "last_attempt_origin", "last_attempt_number", "last_attempt_items",
        "last_error", "last_success_at", "last_success_mode", "last_success_items",
        "last_success_job_id",
    )
    return {k: raw.get(k) for k in keys if k in raw}


def list_slugs() -> list[str]:
    directory = _runtime_dir()
    if not directory.exists():
        return []
    return sorted(p.stem for p in directory.glob("*.json") if p.is_file())


def reconcile_interrupted_jobs(db_module, slugs) -> int:
    """Repair runtime state left as running after a process/container restart."""
    changed = 0
    for slug in slugs:
        raw = read_state(slug)
        if raw.get("last_attempt_status") != "running":
            continue
        jobs = db_module.list_jobs_for_source(slug, 1)
        latest = jobs[0] if jobs else None
        if not latest or latest.get("status") not in {"failed", "interrupted"}:
            continue
        summary = latest.get("summary") or {}
        finish_attempt(
            slug,
            status=str(latest.get("status") or "interrupted"),
            effective_mode=latest.get("mode"),
            error=summary.get("error") or summary.get("interrupted_reason") or "application_restart",
            items=summary.get("items") if isinstance(summary, dict) else None,
            job_id=latest.get("id"),
        )
        changed += 1
    return changed
