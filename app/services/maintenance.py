from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app import db
from app.services.diagnostics import cleanup_diagnostics, purge_job_diagnostics

DEFAULTS: dict[str, Any] = {
    "retention_days": 90,
    "export_guard_enabled": True,
    "max_drop_percent": 60,
    "guard_min_items": 20,
    "cleanup_interval_hours": 6,
}


def get_settings() -> dict[str, Any]:
    raw = db.get_app_config("maintenance", {}) or {}
    out = dict(DEFAULTS)
    out.update(raw)
    return normalize_settings(out)


def normalize_settings(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "retention_days": max(1, min(int(payload.get("retention_days", 90) or 90), 3650)),
        "export_guard_enabled": bool(payload.get("export_guard_enabled", True)),
        "max_drop_percent": max(1, min(int(payload.get("max_drop_percent", 60) or 60), 99)),
        "guard_min_items": max(1, min(int(payload.get("guard_min_items", 20) or 20), 1000000)),
        "cleanup_interval_hours": max(1, min(int(payload.get("cleanup_interval_hours", 6) or 6), 168)),
    }


def set_settings(payload: dict[str, Any]) -> dict[str, Any]:
    data = normalize_settings(payload)
    db.set_app_config("maintenance", data)
    return data


def run_cleanup() -> dict[str, Any]:
    settings = get_settings()
    result = db.cleanup_old_jobs(settings["retention_days"])
    result["client_requests"] = db.cleanup_old_client_requests(settings["retention_days"])
    try:
        result.update(cleanup_diagnostics(settings["retention_days"]))
        result["diagnostic_cleanup_ok"] = True
    except Exception as exc:
        # DB retention has already committed. A filesystem/permission issue must not
        # turn a successful database cleanup into a misleading global failure.
        result.update({
            "diagnostic_dirs": 0,
            "diagnostic_files": 0,
            "diagnostic_cleanup_ok": False,
            "diagnostic_cleanup_error": type(exc).__name__,
        })
    result.update({
        "retention_days": settings["retention_days"],
        "ran_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
    })
    db.set_app_config("maintenance_last_cleanup", result)
    return result


def purge_finished_jobs(*, keep_last: int = 20) -> dict[str, Any]:
    """Purge completed jobs/logs plus their generated diagnostics immediately."""
    result = db.purge_finished_jobs(keep_last=keep_last)
    job_ids = result.pop("purged_job_ids", [])
    try:
        result.update(purge_job_diagnostics(job_ids))
        result["diagnostic_cleanup_ok"] = True
    except Exception as exc:
        # The DB purge is already committed and must stay reported as successful.
        # Diagnostics are secondary artefacts and can be cleaned on the next pass.
        result.update({
            "diagnostic_dirs": 0,
            "diagnostic_files": 0,
            "diagnostic_cleanup_ok": False,
            "diagnostic_cleanup_error": type(exc).__name__,
        })
    result["ran_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return result
