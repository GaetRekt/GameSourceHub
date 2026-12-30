from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app import db
from app.plugins import PLUGINS
from app.services import quarantine as quarantine_mod
from app.paths import state_root

ROOT = state_root()
EXPORTS = ROOT / "exports"
STATE_MANIFESTS = ROOT / "data" / "source-manifests"
COMPLETE_MANIFESTS = ROOT / "data" / "source-manifests-complete"
CHECKPOINTS = ROOT / "data" / "checkpoints"


def _parse_db_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _duration(job: dict[str, Any] | None) -> float | None:
    if not job:
        return None
    a = _parse_db_time(job.get("started_at"))
    b = _parse_db_time(job.get("finished_at"))
    if not a or not b:
        return None
    return round(max(0.0, (b - a).total_seconds()), 1)


def _quality_from_items(items: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(items)
    if not total:
        return {"total": 0, "version_pct": 0.0, "size_pct": 0.0, "date_pct": 0.0, "mode_pct": 0.0, "page_url_pct": 0.0, "package_uri_pct": 0.0}

    def pct(n: int) -> float:
        return round(n * 100.0 / total, 1)

    uri_total = sum(len(x.get("uris") or []) for x in items if isinstance(x, dict))
    uri_classified = sum(
        1 for x in items if isinstance(x, dict) for u in (x.get("uris") or [])
        if isinstance(u, dict) and str(u.get("package_type") or "unknown") != "unknown"
    )
    package_type_counts: dict[str, int] = {}
    for x in items:
        if not isinstance(x, dict):
            continue
        for u in x.get("uris") or []:
            if isinstance(u, dict):
                key = str(u.get("package_type") or "unknown")
                package_type_counts[key] = package_type_counts.get(key, 0) + 1
    return {
        "total": total,
        "version_pct": pct(sum(1 for x in items if x.get("version"))),
        "size_pct": pct(sum(1 for x in items if x.get("size_bytes") is not None or x.get("size_text"))),
        "date_pct": pct(sum(1 for x in items if x.get("published_at") or x.get("updated_at") or x.get("release_date"))),
        "published_pct": pct(sum(1 for x in items if x.get("published_at"))),
        "updated_pct": pct(sum(1 for x in items if x.get("updated_at"))),
        "mode_pct": pct(sum(1 for x in items if x.get("multiplayer") is not None or x.get("coop") is not None)),
        "genre_pct": pct(sum(1 for x in items if x.get("genres"))),
        "password_pct": pct(sum(1 for x in items if x.get("archive_password"))),
        "steam_appid_pct": pct(sum(1 for x in items if x.get("steam_appid"))),
        "page_url_pct": pct(sum(1 for x in items if x.get("page_url"))),
        "package_uri_pct": round(uri_classified * 100.0 / uri_total, 1) if uri_total else 0.0,
        "package_type_counts": package_type_counts,
    }


_FULL_STATS_LOCK = threading.Lock()
_FULL_STATS_CACHE: dict[str, tuple[tuple[int, int, int], dict[str, Any]]] = {}


def _file_version(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (int(st.st_size), int(st.st_mtime_ns), int(st.st_ino))


def _overview(path: Path, list_key: str = "items") -> dict[str, Any] | None:
    # Shared with the results summary: header keys + item count, streamed and
    # memoised per file version (size, mtime, inode).
    from app.services.state_backup import _document_overview

    return _document_overview(path) if list_key == "items" else _document_overview(path, list_key)


def _legacy_item_stats(path: Path) -> dict[str, Any] | None:
    """items/uris/quality for a manifest whose header lacks them (pre-stats layout).

    Parsed once per file version; a manifest written by GameSourceHub carries them
    in ``stats`` and never comes here.
    """
    version = _file_version(path)
    if version is None:
        return None
    key = str(path)
    with _FULL_STATS_LOCK:
        cached = _FULL_STATS_CACHE.get(key)
        if cached is not None and cached[0] == version:
            return dict(cached[1])
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    items = raw.get("items") if isinstance(raw, dict) else None
    items = [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []
    out = {
        "items": len(items),
        "uris": sum(len(x.get("uris") or []) for x in items),
        "quality": _quality_from_items(items),
    }
    with _FULL_STATS_LOCK:
        if len(_FULL_STATS_CACHE) >= 256:
            _FULL_STATS_CACHE.clear()
        _FULL_STATS_CACHE[key] = (version, out)
    return dict(out)


ROM_MANIFESTS = ROOT / "data" / "romdeck-source-manifests"


def _manifest_stats(slug: str, domain: str = "game") -> dict[str, Any]:
    """Health card of one source manifest.

    v0.1.196: the Santé tab used to ``json.loads`` every current *and* complete
    manifest (~1 s for 170 MiB of manifests, per click) only to read the header and
    count items, and computed a quality block it then discarded. The header and the
    count now come from the streamed, memoised overview; items are only parsed for an
    old manifest whose ``stats`` lack them.
    """
    candidates = [
        (STATE_MANIFESTS / f"{slug}.json", "durable_current"),
        (EXPORTS / "manifest" / f"{slug}.json", "exports_manifest"),
        (COMPLETE_MANIFESTS / f"{slug}.json", "durable_complete"),
    ]
    # 0.1.308: ROM sources keep their manifests elsewhere and list "games"; the Santé tab
    # showed them "Jamais lancé" / 0 entries despite successful scans.
    list_key = "items"
    if domain == "rom":
        candidates = [(ROM_MANIFESTS / f"{slug}.json", "durable_current"),
                      (EXPORTS / "romdeck" / "manifests" / f"{slug}.json", "exports_manifest")]
        list_key = "games"
    head = None
    count = 0
    chosen = None
    provenance = None
    errors = []
    for path, label in candidates:
        if not path.exists():
            continue
        overview = _overview(path, list_key)
        if overview is not None and isinstance(overview.get("head"), dict):
            head = overview["head"]
            count = int(overview.get("count") or 0)
            chosen = path
            provenance = label
            break
        errors.append(f"{label}: JSON illisible ou incomplet")
    if head is None or chosen is None:
        return {"exists": False, "items": 0, "uris": 0, "quality": _quality_from_items([]), "errors": errors}
    try:
        stats = dict(head.get("stats") or {}) if isinstance(head.get("stats"), dict) else {}
        if domain == "rom":
            stats.setdefault("items", count)
            stats.setdefault("uris", None)
            stats.setdefault("quality", _quality_from_items([]))
        elif not all(k in stats for k in ("items", "uris", "quality")):
            legacy = _legacy_item_stats(chosen) or {"items": count, "uris": 0, "quality": _quality_from_items([])}
            for key, value in legacy.items():
                stats.setdefault(key, value)
        scan = head.get("scan") if isinstance(head.get("scan"), dict) else {}
        complete_path = COMPLETE_MANIFESTS / f"{slug}.json"
        complete_items = 0
        if complete_path.exists():
            complete = _overview(complete_path)
            complete_items = int((complete or {}).get("count") or 0)
        return {
            "exists": True, "generated_at": head.get("generatedAt"), "provenance": provenance,
            "baseline_complete": scan.get("baseline_complete") is True,
            "scan_mode": scan.get("mode"),
            "fresh_scanned": scan.get("fresh_scanned"),
            "published_items": scan.get("published_items"),
            "complete_snapshot_items": complete_items,
            **stats,
        }
    except Exception as exc:
        return {"exists": True, "error": str(exc), "items": 0, "uris": 0, "quality": _quality_from_items([])}


def _checkpoint_stats(slug: str) -> dict[str, Any]:
    path = CHECKPOINTS / f"{slug}-full.json"
    if not path.exists():
        return {"exists": False, "items": 0}
    overview = _overview(path)
    if overview is None:
        return {"exists": True, "items": 0, "error": "JSON illisible ou incomplet"}
    head = overview.get("head") if isinstance(overview.get("head"), dict) else {}
    return {
        "exists": True,
        "items": int(overview.get("count") or 0),
        "updated_at": head.get("updated_at"),
        "catalog_pages": head.get("catalog_pages"),
    }


_FAILURE_REASONS: dict[int, str | None] = {}


def _failure_reason(job: dict[str, Any] | None) -> str | None:
    """0.1.309: the Santé card names why the last run failed instead of only « Erreur ».

    Finished job logs are immutable: read the last 200 lines once per job, newest first,
    and keep the explicit failure line (❌ …) or the final exception message.
    """
    if not job or job.get("status") not in {"failed", "interrupted"}:
        return None
    job_id = int(job.get("id") or 0)
    if job_id in _FAILURE_REASONS:
        return _FAILURE_REASONS[job_id]
    reason = None
    try:
        with db.connect() as con:
            rows = con.execute("SELECT message FROM job_logs WHERE job_id=? ORDER BY id DESC LIMIT 200", (job_id,)).fetchall()
        lines = [str(r["message"] or "") for r in rows]
        for line in lines:
            text = line.split("] ", 1)[-1].strip()
            if text.startswith(("❌", "⛔")):
                reason = text.lstrip("❌⛔ ").strip()
                break
        if reason is None:
            for line in lines:
                text = line.strip()
                if text and ("Error:" in text or "Exception:" in text) and not text.startswith(("File ", "raise ", "return ")):
                    reason = text.split(": ", 1)[-1] if text.startswith(("RuntimeError", "curl_cffi", "requests")) else text
                    break
        if reason is None and job.get("status") == "interrupted":
            reason = "Interrompu (arrêt ou redémarrage du serveur pendant l'exécution)"
    except Exception:
        reason = None
    reason = reason[:300] if reason else None
    if len(_FAILURE_REASONS) > 512:
        _FAILURE_REASONS.clear()
    _FAILURE_REASONS[job_id] = reason
    return reason


def source_health(slug: str) -> dict[str, Any]:
    cls = PLUGINS[slug]
    jobs = db.list_jobs_for_source(slug, 100)
    latest = jobs[0] if jobs else None
    last_success = next((x for x in jobs if x.get("status") == "success"), None)
    last_failure = next((x for x in jobs if x.get("status") in {"failed", "interrupted"}), None)
    failures = 0
    for job in jobs:
        if job.get("status") == "success":
            break
        if job.get("status") in {"failed", "interrupted"}:
            failures += 1
    config = db.get_source_config(slug)
    schedules = [x for x in db.list_schedules() if x.get("source_slug") == slug and x.get("enabled")]
    manifest = _manifest_stats(slug, getattr(cls, "domain", "game"))
    checkpoint = _checkpoint_stats(slug)
    quarantined = quarantine_mod.count(slug)
    if latest and latest.get("status") == "running":
        status = "running"
    elif failures:
        status = "error" if failures >= 2 else "warning"
    elif quarantined >= 25:
        status = "warning"
    elif manifest.get("exists") or last_success:
        status = "ok"
    else:
        status = "idle"
    return {
        "slug": slug,
        # 0.1.408: the name chosen in the console when there is one.
        "name": (__import__("app.source_packages", fromlist=["clean_display_name"]).clean_display_name(
                     dict(config.get("config") or {}).get("display_name"))
                 or __import__("app.services.source_labels", fromlist=["display"]).display(cls.name)),
        "status": status,
        "enabled": bool(config.get("enabled", True)),
        "active_schedules": len(schedules),
        "last_job": latest,
        "last_attempt_at": (latest or {}).get("finished_at") or (latest or {}).get("started_at"),
        "last_attempt_started_at": (latest or {}).get("started_at"),
        "last_attempt_status": (latest or {}).get("status"),
        "last_attempt_mode": (latest or {}).get("mode"),
        "last_attempt_error": ((latest or {}).get("summary") or {}).get("error"),
        "last_success_at": (last_success or {}).get("finished_at"),
        "last_failure_at": (last_failure or {}).get("finished_at"),
        "last_failure_reason": _failure_reason(last_failure) if failures else None,
        "last_duration_seconds": _duration(last_success or latest),
        "consecutive_failures": failures,
        "quarantine_items": quarantined,
        "checkpoint": checkpoint,
        "manifest": manifest,
    }


def all_sources_health() -> list[dict[str, Any]]:
    return [source_health(slug) for slug in PLUGINS]
