from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from datetime import datetime, timezone
from typing import Any

from app import __version__, db
from app.paths import state_root


ROOT = state_root()
SOURCE_MANIFEST_DIRS = (ROOT / "data" / "source-manifests", ROOT / "data" / "source-manifests-complete")
UNIFIED_OUTPUTS = (ROOT / "exports" / "unified" / "catalog.json", ROOT / "exports" / "unified" / "catalog.index.json")


def _normalizer_version() -> int:
    try:
        from app.services.identity import _LOOKUP_NORMALIZER_VERSION
        return int(_LOOKUP_NORMALIZER_VERSION)
    except Exception:
        return 0



def _has_durable_manifest_items() -> bool:
    """Return True as soon as one durable source manifest contains at least one item."""
    from app.services.catalog_integrity import probe
    for directory in SOURCE_MANIFEST_DIRS:
        try:
            for path in directory.glob('*.json'):
                if path.is_file() and probe(path).get('_itemsPresence')==1:return True
        except OSError:pass
    return False


def _unified_output_health() -> dict[str, Any]:
    """Cheap content check used to detect zero/test catalog poisoning."""
    from app.services.catalog_integrity import probe
    state={'valid':False,'items':None,'games':None,'recovery_only':False,'countsArePresence':True}
    for output in (UNIFIED_OUTPUTS[1],UNIFIED_OUTPUTS[0]):
        payload=probe(output)
        if not payload:continue
        scan=payload.get('identityScan')
        if isinstance(scan,dict) and scan.get('recovery_only'):state['recovery_only']=True
        state.update(items=payload.get('_itemsPresence'),games=payload.get('_gamesPresence'))
        state['valid']=state['items'] is not None or state['games'] is not None
        if state['valid']:return state
    return state




def startup_recovery_blocked() -> dict[str, Any]:
    """Circuit-breaker for repeated crash/restart identity recovery loops.

    If the latest N identity jobs are all interrupted startup recoveries, another
    automatic pass would just reproduce the crash (for example a host OOM).  Manual
    reindex remains available and a successful/manual run naturally resets the tail.
    """
    try:
        limit = max(1, min(int(os.getenv("GSH_IDENTITY_STARTUP_RECOVERY_MAX_FAILURES", "2") or 2), 10))
    except ValueError:
        limit = 2
    try:
        rows = db.list_jobs_for_source("identity-igdb", limit=max(limit, 5))
    except Exception:
        return {"blocked": False, "consecutive": 0, "limit": limit}
    consecutive = 0
    ids: list[int] = []
    for row in rows:
        if str(row.get("origin") or "") == "startup_recovery" and str(row.get("status") or "") == "interrupted":
            consecutive += 1
            try:
                ids.append(int(row.get("id")))
            except Exception:
                pass
            if consecutive >= limit:
                break
            continue
        break
    return {
        "blocked": consecutive >= limit,
        "consecutive": consecutive,
        "limit": limit,
        "job_ids": ids,
        "reason": "consecutive_interrupted_startup_recovery" if consecutive >= limit else None,
    }

def startup_reindex_needed() -> bool:
    """Return True only when durable source state is newer than unified outputs.

    Before v0.1.78 every container restart launched a full Steam/IGDB identity pass, even
    when the catalogue had not changed. That made routine deploys spend tens of minutes
    re-processing 15k+ games. Source scans already rebuild the unified catalogue, so a
    startup pass is useful only for recovery from a missing/stale export (or when the
    operator explicitly forces the legacy behavior with an environment variable).
    """
    forced = str(os.getenv("GSH_IDENTITY_REINDEX_ON_STARTUP") or "").strip().lower()
    if forced in {"1", "true", "yes", "on"}:
        return True
    if forced in {"0", "false", "no", "off"}:
        return False

    # Content beats mtime: an empty/test unified file must never be considered healthy
    # merely because it was extracted more recently than the user's durable manifests.
    output_health = _unified_output_health()
    if output_health.get("recovery_only"):
        return True
    if _has_durable_manifest_items():
        item_count = output_health.get("items")
        game_count = output_health.get("games")
        if item_count == 0 or game_count == 0:
            return True

    # Re-run once after an application upgrade when the identity normalizer changed.
    # v0.1.78+ skipped startup reindex whenever source manifests were older than the
    # unified export; that also meant improved matching code could remain dormant after
    # a deploy until the operator happened to rescan a source.  The compact export now
    # carries the normalizer version, so compare it before applying the mtime shortcut.
    current_normalizer = _normalizer_version()
    if current_normalizer:
        seen_normalizer = None
        # Prefer the compact index: the full catalog can exceed tens of MB.
        for output in (UNIFIED_OUTPUTS[1], UNIFIED_OUTPUTS[0]):
            try:
                if not output.is_file():
                    continue
                from app.services.catalog_integrity import probe
                payload = probe(output)
                scan = payload.get("identityScan") if isinstance(payload, dict) else None
                if isinstance(scan, dict) and scan.get("normalizer_version") is not None:
                    seen_normalizer = int(scan.get("normalizer_version"))
                    break
            except Exception:
                continue
        if seen_normalizer != current_normalizer:
            return True

    manifests: list[Path] = []
    for directory in SOURCE_MANIFEST_DIRS:
        try:
            manifests.extend(p for p in directory.glob("*.json") if p.is_file())
        except Exception:
            pass
    if not manifests:
        return False
    if any(not p.is_file() for p in UNIFIED_OUTPUTS):
        return True
    try:
        latest_source = max(p.stat().st_mtime_ns for p in manifests)
        oldest_output = min(p.stat().st_mtime_ns for p in UNIFIED_OUTPUTS)
    except Exception:
        return False
    return latest_source > oldest_output

_STATE_LOCK = threading.Lock()
_STATE: dict[str, Any] = {
    "running": False,
    "queued": False,
    "phase": "idle",
    "reason": None,
    "requested_at": None,
    "started_at": None,
    "finished_at": None,
    "last_error": None,
    "last_result": None,
    "force_refresh": False,
    "current": 0,
    "total": 0,
    "detail": "",
    "progress": {},
    "diagnostic_run_id": None,
    "rerun_requested": False,
    "rerun_reason": None,
    "rerun_force_refresh": False,
    "job_id": None,
    "cancel_requested": False,
}


class IdentityReindexCancelled(BaseException):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def status() -> dict[str, Any]:
    with _STATE_LOCK:
        return dict(_STATE)


def cancel_reindex(job_id: int) -> dict[str, Any]:
    """Request cooperative cancellation of the currently persisted identity job."""
    job_id = int(job_id)
    with _STATE_LOCK:
        current_job = _STATE.get("job_id")
        active = bool(_STATE.get("running") or _STATE.get("queued"))
        if not active or current_job is None or int(current_job) != job_id:
            return {"accepted": False, "job_id": job_id, "reason": "identity_job_not_active"}
        already = bool(_STATE.get("cancel_requested"))
        _STATE["cancel_requested"] = True
        _STATE["detail"] = "Annulation demandée — arrêt au prochain checkpoint sûr"
        _STATE["rerun_requested"] = False
        _STATE["rerun_reason"] = None
        _STATE["rerun_force_refresh"] = False
    if not already:
        try:
            db.update_job_progress(job_id, stage="CANCELLING", detail="Annulation demandée — arrêt au prochain checkpoint sûr")
            db.add_log(job_id, "⏹️ Annulation de la passe identité demandée par l’utilisateur.")
        except Exception:
            pass
    return {"accepted": True, "job_id": job_id, "status": "cancelling", "already_requested": already}


def request_reindex(*, reason: str, force_refresh: bool = False, queue_if_running: bool = False) -> dict[str, Any]:
    with _STATE_LOCK:
        if _STATE.get("running") or _STATE.get("queued"):
            if queue_if_running:
                _STATE["rerun_requested"] = True
                _STATE["rerun_reason"] = str(reason or "queued")
                _STATE["rerun_force_refresh"] = bool(_STATE.get("rerun_force_refresh") or force_refresh)
                return {"accepted": True, "already_running": True, "queued_after_current": True, **dict(_STATE)}
            return {"accepted": False, "already_running": True, **dict(_STATE)}
        _STATE.update({
            "queued": True,
            "phase": "queued",
            "reason": reason,
            "requested_at": _now(),
            "last_error": None,
            "force_refresh": bool(force_refresh),
            "current": 0,
            "total": 0,
            "detail": "",
            "progress": {},
            "diagnostic_run_id": None,
            "rerun_requested": False,
            "rerun_reason": None,
            "rerun_force_refresh": False,
            "job_id": None,
            "cancel_requested": False,
        })

    # Identity re-indexes used to live only in this process-local state.  That made
    # Jobs & Logs and the global support export claim ``jobs=0`` while a several-minute
    # IGDB pass was actively running. Persist the pass like any source job so progress,
    # failures and diagnostics survive the UI tab and become exportable.
    job_id = None
    try:
        db.init_db()
        job_id = db.create_job("identity-igdb", "reindex", origin=str(reason or "manual")[:64])
        db.add_log(
            job_id,
            f"🔎 Passe identité demandée · GameSourceHub={__version__} · "
            f"normalizer=v{_normalizer_version()} · reason={reason} · force_refresh={bool(force_refresh)}",
        )
    except Exception:
        job_id = None
    with _STATE_LOCK:
        _STATE["job_id"] = job_id

    def _worker() -> None:
        log_state = {"phase": None, "current": -1, "at": 0.0}
        def _check_cancel() -> None:
            with _STATE_LOCK:
                if bool(_STATE.get("cancel_requested")):
                    raise IdentityReindexCancelled("Annulation demandée par l’utilisateur")
        try:
            with _STATE_LOCK:
                _STATE.update({"queued": False, "running": True, "phase": "waiting_for_scans", "started_at": _now()})
            if job_id is not None:
                try:
                    db.update_job_progress(job_id, progress=0.0, stage="WAITING", stage_progress=0.0, detail="Attente de la fin des scans source")
                    db.add_log(job_id, "⏳ Attente de la fin des scans source éventuels…")
                except Exception:
                    pass
            # Never rebuild exports while a source job is writing its own snapshot.
            while True:
                _check_cancel()
                try:
                    from app.services.runner import runtime_status
                    if int(runtime_status().get("running_count") or 0) <= 0:
                        break
                except Exception:
                    break
                time.sleep(1.0)
            with _STATE_LOCK:
                _STATE["phase"] = "identity_scan"
            from app.services.exporter import build_unified

            def _progress(payload: dict[str, Any]) -> None:
                _check_cancel()
                phase = str(payload.get("phase") or "identity_scan")
                current = int(payload.get("current") or 0)
                total = int(payload.get("total") or 0)
                detail = str(payload.get("detail") or "")
                with _STATE_LOCK:
                    _STATE["phase"] = phase
                    _STATE["current"] = current
                    _STATE["total"] = total
                    _STATE["detail"] = detail
                    _STATE["progress"] = dict(payload)
                if job_id is not None:
                    try:
                        # Providers report per title/batch; persisting every callback
                        # meant a SQLite write per item. Phase changes and 0.5 s ticks are
                        # enough for the UI, which polls every ~1.5 s.
                        tick = time.monotonic()
                        if phase == log_state.get("db_phase") and tick - float(log_state.get("db_at") or 0.0) < 0.5:
                            return
                        log_state["db_phase"] = phase
                        log_state["db_at"] = tick
                        frac = (current / total) if total > 0 else 0.0
                        stage_frac = max(0.0, min(1.0, frac))
                        # v0.1.184: provider matching owns 0..98% and the new streamed
                        # export phase owns the final 98..99.9%.  Do not make the UI
                        # jump from 99% back to 0% when low-memory serialization begins.
                        if phase in {"export", "export_stream"}:
                            overall = 0.98 + (0.019 * stage_frac)
                        else:
                            overall = max(0.0, min(0.98, frac))
                        db.update_job_progress(
                            job_id,
                            progress=overall,
                            stage=phase.upper()[:64],
                            stage_progress=stage_frac,
                            detail=detail,
                        )
                        now_mono = time.monotonic()
                        phase_changed = log_state["phase"] != phase
                        advanced = current >= int(log_state["current"] or -1) + 100
                        heartbeat = now_mono - float(log_state["at"] or 0.0) >= 15.0
                        if phase_changed or advanced or heartbeat:
                            suffix = f" · {current}/{total}" if total > 0 else ""
                            db.add_log(job_id, f"⏳ {phase}: {detail or 'traitement en cours'}{suffix}")
                            log_state.update({"phase": phase, "current": current, "at": now_mono})
                    except Exception:
                        pass

            import inspect
            kwargs = {"force_identity_refresh": force_refresh}
            collector = None
            try:
                params = inspect.signature(build_unified).parameters
                accepts_kwargs = any(
                    p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
                )
                # build_unified is intentionally wrapped by catalog-admin override
                # reapplication.  That wrapper exposes *args/**kwargs, so checking only
                # named parameters silently disabled progress + identity diagnostics in
                # production even though the underlying builder supports both.
                if "identity_progress" in params or accepts_kwargs:
                    kwargs["identity_progress"] = _progress
                if "identity_diagnostics" in params or accepts_kwargs:
                    from app.services.identity_diagnostics import IdentityDiagnosticCollector
                    collector = IdentityDiagnosticCollector(reason=reason, force_refresh=force_refresh)
                    kwargs["identity_diagnostics"] = collector
                    with _STATE_LOCK:
                        _STATE["diagnostic_run_id"] = collector.run_id
            except Exception:
                kwargs["identity_progress"] = _progress
            try:
                _check_cancel()
                result = build_unified(**kwargs)
                _check_cancel()
                if collector is not None:
                    collector.finalize(result=result)
            except Exception as exc:
                if collector is not None:
                    try:
                        collector.finalize(error=f"{type(exc).__name__}: {exc}")
                    except Exception:
                        pass
                raise
            with _STATE_LOCK:
                _STATE.update({
                    "phase": "done",
                    "last_result": result,
                    "last_error": None,
                    "finished_at": _now(),
                    "current": int(_STATE.get("total") or _STATE.get("current") or 0),
                    "detail": "Passe identité terminée",
                })
            if job_id is not None:
                try:
                    scan = dict((result or {}).get("identity_scan") or {})
                    reconcile = dict(scan.get("final_reconcile") or {})
                    db.add_log(
                        job_id,
                        "🧩 Réconciliation locale · "
                        f"résolus={int(reconcile.get('resolved_groups') or 0)} · "
                        f"complétés={int(reconcile.get('completed_groups') or 0)} · "
                        f"compact={int(reconcile.get('compact_propagated_groups') or 0)} · "
                        f"année={int(reconcile.get('year_propagated_groups') or 0)} · "
                        f"historique={int(reconcile.get('history_fallback_groups') or 0)}",
                    )
                    db.add_log(
                        job_id,
                        f"✅ Passe identité terminée · version={__version__} · normalizer=v{int(scan.get('normalizer_version') or _normalizer_version())} · "
                        f"liés={int(scan.get('groups') or 0)-int(scan.get('unresolved') or 0)} · sans_match={int(scan.get('unresolved') or 0)}",
                    )
                    db.finish_job(job_id, "success", result or {})
                except Exception:
                    pass
        except IdentityReindexCancelled:
            with _STATE_LOCK:
                _STATE.update({
                    "phase": "cancelled",
                    "last_error": None,
                    "finished_at": _now(),
                    "detail": "Passe identité annulée",
                })
            if job_id is not None:
                try:
                    summary = {"cancelled": True, "cancel_reason": "user_request", "identity_reindex": True}
                    db.add_log(job_id, "⏹️ Passe identité annulée par l’utilisateur.")
                    db.finish_job(job_id, "cancelled", summary)
                except Exception:
                    pass
        except Exception as exc:
            error_text = f"{type(exc).__name__}: {exc}"
            with _STATE_LOCK:
                _STATE.update({
                    "phase": "error",
                    "last_error": error_text,
                    "finished_at": _now(),
                })
            if job_id is not None:
                try:
                    db.add_log(job_id, f"❌ Passe identité échouée · {error_text}")
                    db.finish_job(job_id, "failed", {"error": error_text})
                except Exception:
                    pass
        finally:
            rerun = None
            with _STATE_LOCK:
                _STATE["running"] = False
                _STATE["queued"] = False
                _STATE["cancel_requested"] = False
                if _STATE.get("rerun_requested"):
                    rerun = (
                        str(_STATE.get("rerun_reason") or "queued"),
                        bool(_STATE.get("rerun_force_refresh")),
                    )
                    _STATE["rerun_requested"] = False
                    _STATE["rerun_reason"] = None
                    _STATE["rerun_force_refresh"] = False
            db.close_thread_connections()
            if rerun is not None:
                # Start a fresh worker after the current one has fully released its
                # serializer. This is used by state restore to guarantee that an
                # in-flight pre-restore identity pass is followed by a pass over the
                # newly restored manifests.
                request_reindex(reason=rerun[0], force_refresh=rerun[1], queue_if_running=False)

    threading.Thread(target=_worker, name="gsh-identity-reindex", daemon=True).start()
    return {"accepted": True, **status()}
