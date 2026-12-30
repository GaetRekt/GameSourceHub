from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import threading
import time
import uuid
from typing import Any, Iterable

from app import db
from app.services.publish_workflow import publish_export_files

_LOCK = threading.RLock()
_JOBS: dict[str, dict[str, Any]] = {}
_MAX_JOBS = 20


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _prune() -> None:
    completed = [
        (jid, row) for jid, row in _JOBS.items()
        if row.get("status") in {"done", "error"}
    ]
    completed.sort(key=lambda x: str(x[1].get("finished_at") or x[1].get("started_at") or ""))
    while len(_JOBS) > _MAX_JOBS and completed:
        jid, _row = completed.pop(0)
        _JOBS.pop(jid, None)


def _active_job() -> dict[str, Any] | None:
    for row in _JOBS.values():
        if row.get("status") in {"queued", "running"}:
            return row
    return None


def active_publish_job() -> dict[str, Any] | None:
    """The queued or running publication, if any (0.1.355: checked before a deployment)."""
    with _LOCK:
        row = _active_job()
        return None if row is None else {k: row.get(k) for k in ("job_id", "status", "created_at", "started_at", "rebuild", "files")}


def _snapshot(row: dict[str, Any]) -> dict[str, Any]:
    return deepcopy(row)


def start_publish_job(files: Iterable[str] | None = None, *, rebuild: bool = True, rebuild_domains: Iterable[str] | None = None) -> dict[str, Any]:
    requested = [str(x) for x in (files or []) if str(x).strip()]
    with _LOCK:
        active = _active_job()
        if active:
            raise RuntimeError(
                f"Une publication est déjà en cours (job {active.get('job_id')}). "
                "Attends sa fin avant d'en lancer une autre."
            )
        job_id = uuid.uuid4().hex[:16]
        row: dict[str, Any] = {
            "job_id": job_id,
            "status": "queued",
            "created_at": _now(),
            "started_at": None,
            "finished_at": None,
            "elapsed_seconds": 0.0,
            "files": requested,
            "rebuild": bool(rebuild),
            "logs": [],
            "result": None,
            "error": None,
        }
        _JOBS[job_id] = row
        _prune()

    def add_log(message: str) -> None:
        with _LOCK:
            current = _JOBS.get(job_id)
            if not current:
                return
            logs = current.setdefault("logs", [])
            logs.append(str(message))
            if len(logs) > 80:
                del logs[:-80]

    def worker() -> None:
        started = time.monotonic()
        with _LOCK:
            current = _JOBS[job_id]
            current["status"] = "running"
            current["started_at"] = _now()
        try:
            if rebuild and rebuild_domains is not None:
                # 0.1.445: the link automation rebuilds only the stale domain(s).
                result = publish_export_files(requested or None, log=add_log, rebuild_domains=list(rebuild_domains))
            elif rebuild:
                result = publish_export_files(requested or None, log=add_log)
            else:
                add_log('📁 Publication des exports existants, sans reconstruction')
                result = publish_export_files(requested or None, log=add_log, rebuild=False)
            with _LOCK:
                current = _JOBS[job_id]
                current["result"] = result
                # A batch can finish without raising while every upload fails.
                # Report it as an error instead of claiming publication succeeded.
                if not isinstance(result, dict) or not result.get("ok"):
                    failures = result.get("failed", []) if isinstance(result, dict) else []
                    detail = "; ".join(
                        f"{str(item.get('file', '?'))[:100]}: {str(item.get('error', 'échec'))[:250]}"
                        for item in failures[:3] if isinstance(item, dict)
                    )
                    current["error"] = ("Publication incomplète : " + detail)[:1000] if detail else "Publication échouée : aucun fichier publié"
                    current["status"] = "error"
                else:
                    current["status"] = "done"
        except Exception as exc:
            with _LOCK:
                current = _JOBS[job_id]
                current["error"] = f"{type(exc).__name__}: {exc}"
                current["status"] = "error"
        finally:
            with _LOCK:
                current = _JOBS[job_id]
                current["elapsed_seconds"] = round(time.monotonic() - started, 2)
                current["finished_at"] = _now()
            db.close_thread_connections()

    try:
        threading.Thread(target=worker, name=f"gsh-publish-{job_id}", daemon=True).start()
    except Exception:
        # Never strand a queued job if the OS cannot allocate a worker thread.
        with _LOCK:
            _JOBS.pop(job_id, None)
        raise
    with _LOCK:
        return _snapshot(_JOBS[job_id])


def get_publish_job(job_id: str) -> dict[str, Any] | None:
    with _LOCK:
        row = _JOBS.get(str(job_id))
        if not row:
            return None
        snap = _snapshot(row)
        if row.get("status") == "running" and row.get("started_at"):
            # Do not parse wall-clock timestamps for precision; expose a coarse live
            # elapsed value based on the latest log age only when finished is absent.
            snap["running"] = True
        else:
            snap["running"] = False
        return snap
