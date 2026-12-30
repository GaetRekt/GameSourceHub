from __future__ import annotations

from app.logging_utils import warn as _log_warn

import calendar
import hashlib
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app import db
from app.plugins import PLUGINS
from app.services.maintenance import get_settings as maintenance_settings, run_cleanup
from app.services.publish_workflow import DEFAULT_UNIFIED_FILES, publish_export_files
from app.services import admission
from app.services.runner import after_pc_batch, after_rom_batch, run_source

POLL_SECONDS = 5
# 0.1.445: the loop sleeps until the nearest due time (at least POLL_SECONDS, at most
# MAX_WAIT_SECONDS) instead of reading every schedule every 5 s, 17,280 times a day.
# Creating, changing or retrying a schedule wakes it at once (wake()).
MAX_WAIT_SECONDS = 60
_stop = threading.Event()
_wake = threading.Event()
_thread: threading.Thread | None = None
_lock = threading.RLock()
_last_cleanup_monotonic = 0.0
# 0.1.445: the first launches wait for the start-up ROM rebuild (or this many seconds), so a
# restart, often right after an out-of-memory kill, does not stack due scans on top of it.
_START_AFTER: threading.Event | None = None


def _startup_delay_max() -> float:
    try:
        return max(0.0, float(os.getenv("GSH_SCHEDULER_STARTUP_DELAY_MAX_SECONDS", "900")))
    except ValueError:
        return 900.0


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        return None


def _zone(name: str | None):
    value = str(name or os.environ.get("TZ") or "Europe/Paris")
    try:
        return ZoneInfo(value)
    except ZoneInfoNotFoundError:
        return timezone.utc


def _parse_hm(value: str | None) -> tuple[int, int]:
    raw = str(value or "04:00")
    try:
        h, m = raw.split(":", 1)
        hh, mm = int(h), int(m)
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return hh, mm
    except Exception:
        pass
    raise ValueError("Heure invalide, format attendu HH:MM")


def normalize_trigger(trigger_type: str, trigger: dict[str, Any] | None, *, mode: str = "incremental") -> dict[str, Any]:
    kind = str(trigger_type or "interval").lower()
    t = dict(trigger or {})
    if kind == "interval":
        every = max(1, int(t.get("every") or 6))
        unit = str(t.get("unit") or "hours")
        if unit not in {"minutes", "hours", "days"}:
            raise ValueError("Unité d'intervalle invalide")
        minutes = every * ({"minutes": 1, "hours": 60, "days": 1440}[unit])
        if minutes < 15:
            raise ValueError("Intervalle minimum : 15 minutes")
        if mode == "full" and minutes < 360:
            raise ValueError("Un scan complet automatique doit être espacé d'au moins 6 heures")
        return {"every": every, "unit": unit, "catch_up": bool(t.get("catch_up", False))}
    if kind == "daily":
        _parse_hm(t.get("time"))
        return {"time": str(t.get("time") or "04:00"), "catch_up": bool(t.get("catch_up", False))}
    if kind == "weekly":
        _parse_hm(t.get("time"))
        days = sorted({int(x) for x in (t.get("weekdays") or [6]) if 0 <= int(x) <= 6})
        if not days:
            raise ValueError("Choisis au moins un jour de la semaine")
        return {"time": str(t.get("time") or "04:00"), "weekdays": days, "catch_up": bool(t.get("catch_up", False))}
    if kind == "monthly":
        _parse_hm(t.get("time"))
        day = max(1, min(int(t.get("day") or 1), 31))
        return {"time": str(t.get("time") or "04:00"), "day": day, "catch_up": bool(t.get("catch_up", False))}
    raise ValueError("Type de planification inconnu")


def _apply_jitter(candidate: datetime, schedule: dict[str, Any], after: datetime) -> datetime:
    minutes = max(0, min(int(schedule.get("jitter_minutes") or 0), 120))
    if minutes <= 0:
        return candidate
    # Deterministic per occurrence: a restart/re-preview does not move an already
    # calculated occurrence around randomly.
    key = f"{schedule.get('id') or schedule.get('name') or schedule.get('source_slug')}|{candidate.astimezone(timezone.utc).isoformat()}"
    n = int(hashlib.sha256(key.encode("utf-8")).hexdigest()[:8], 16)
    offset = (n % (minutes * 2 + 1)) - minutes
    jittered = candidate + timedelta(minutes=offset)
    if jittered <= after:
        jittered = after + timedelta(minutes=1)
    return jittered


def next_run(schedule: dict[str, Any], *, after: datetime | None = None) -> str:
    now_utc = (after or _utcnow()).astimezone(timezone.utc)
    tz = _zone(schedule.get("timezone"))
    local = now_utc.astimezone(tz)
    kind = schedule.get("trigger_type") or "interval"
    t = normalize_trigger(kind, schedule.get("trigger") or {}, mode=schedule.get("mode") or "incremental")

    if kind == "interval":
        delta = timedelta(**{t["unit"]: int(t["every"])})
        candidate = now_utc + delta
        return _iso(_apply_jitter(candidate, schedule, now_utc)) or ""

    hh, mm = _parse_hm(t.get("time"))
    candidate: datetime | None = None
    if kind == "daily":
        candidate = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if candidate <= local:
            candidate += timedelta(days=1)
    elif kind == "weekly":
        allowed = set(t["weekdays"])
        for offset in range(0, 8):
            day = local + timedelta(days=offset)
            c = day.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if day.weekday() in allowed and c > local:
                candidate = c
                break
    elif kind == "monthly":
        year, month = local.year, local.month
        for _ in range(0, 14):
            last = calendar.monthrange(year, month)[1]
            day = min(int(t["day"]), last)
            c = local.replace(year=year, month=month, day=day, hour=hh, minute=mm, second=0, microsecond=0)
            if c > local:
                candidate = c
                break
            month += 1
            if month == 13:
                month = 1
                year += 1
    if candidate is None:
        raise RuntimeError("Impossible de calculer la prochaine exécution")
    candidate_utc = candidate.astimezone(timezone.utc)
    return _iso(_apply_jitter(candidate_utc, schedule, now_utc)) or ""


def normalize_schedule_payload(payload: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    current = dict(existing or {})
    source_slug = str(payload.get("source_slug", current.get("source_slug", ""))).strip()
    if source_slug not in PLUGINS:
        raise ValueError("Source inconnue")
    mode = str(payload.get("mode", current.get("mode", "incremental")))
    if mode not in {"incremental", "full"}:
        raise ValueError("Mode invalide")
    trigger_type = str(payload.get("trigger_type", current.get("trigger_type", "interval")))
    trigger = normalize_trigger(trigger_type, payload.get("trigger", current.get("trigger", {})), mode=mode)
    timezone_name = str(payload.get("timezone", current.get("timezone") or os.environ.get("TZ") or "Europe/Paris")).strip()
    try:
        ZoneInfo(timezone_name)
    except Exception:
        raise ValueError(f"Fuseau horaire inconnu : {timezone_name}")

    publish_files = payload.get("publish_files", current.get("publish_files", DEFAULT_UNIFIED_FILES)) or []
    publish_files = [str(x) for x in publish_files if str(x).startswith("exports/") and str(x).endswith(".json")]
    retry_count = max(0, min(int(payload.get("retry_count", current.get("retry_count", 1)) or 0), 5))
    retry_delay = max(1, min(int(payload.get("retry_delay_minutes", current.get("retry_delay_minutes", 15)) or 15), 1440))
    jitter = max(0, min(int(payload.get("jitter_minutes", current.get("jitter_minutes", 0)) or 0), 120))
    busy_retry = max(1, min(int(payload.get("busy_retry_minutes", current.get("busy_retry_minutes", 5)) or 5), 120))

    return {
        "name": str(payload.get("name", current.get("name") or f"{PLUGINS[source_slug].name} automatique")).strip()[:120],
        "source_slug": source_slug,
        "enabled": bool(payload.get("enabled", current.get("enabled", True))),
        "mode": mode,
        "trigger_type": trigger_type,
        "trigger": trigger,
        "timezone": timezone_name,
        "auto_publish": bool(payload.get("auto_publish", current.get("auto_publish", False))),
        "publish_files": publish_files or list(DEFAULT_UNIFIED_FILES),
        "retry_count": retry_count,
        "retry_delay_minutes": retry_delay,
        "jitter_minutes": jitter,
        "busy_retry_minutes": busy_retry,
        "respect_source_enabled": bool(payload.get("respect_source_enabled", current.get("respect_source_enabled", True))),
    }


def wake() -> None:
    """A schedule changed: the loop recomputes its next due time now."""
    _wake.set()


def prepare_schedule_runtime(schedule: dict[str, Any], *, force_recalculate: bool = False) -> dict[str, Any]:
    try:
        if not schedule.get("enabled"):
            db.update_schedule_runtime(
                schedule["id"], next_run_at=None, retry_at=None, retry_attempt=0,
                busy_retry_at=None, busy_retry_attempt=0,
            )
            return db.get_schedule(schedule["id"]) or schedule
        due = _parse_iso(schedule.get("next_run_at"))
        now = _utcnow()
        catch_up = bool((schedule.get("trigger") or {}).get("catch_up", False))
        if force_recalculate or due is None or (due < now and not catch_up):
            db.update_schedule_runtime(schedule["id"], next_run_at=next_run(schedule, after=now))
        return db.get_schedule(schedule["id"]) or schedule
    finally:
        # 0.1.445: after the writes. Woken before them, the loop could read the old due
        # time, compute its wait and sleep up to MAX_WAIT_SECONDS on the stale row.
        wake()


def _completion(schedule_id: int, attempt: int):
    def done(success: bool, job_id: int, summary: dict[str, Any]):
        schedule = db.get_schedule(schedule_id)
        if not schedule:
            return
        if bool((summary or {}).get("cancelled")):
            # A manual stop is intentional, not a transient scraper failure: do not
            # schedule an automatic retry of the occurrence the user just cancelled.
            db.update_schedule_runtime(
                schedule_id,
                retry_at=None,
                retry_attempt=0,
                busy_retry_at=None,
                busy_retry_attempt=0,
                last_status="cancelled",
                last_job_id=job_id,
            )
            return
        if success:
            status = "success"
            db.update_schedule_runtime(
                schedule_id, retry_at=None, retry_attempt=0, busy_retry_at=None, busy_retry_attempt=0
            )
            unified_state = (summary or {}).get("unified")
            rom_state = (summary or {}).get("rom_unified")
            rom_deferred = isinstance(rom_state, dict) and bool(rom_state.get("deferred"))
            if schedule.get("auto_publish") and ((isinstance(unified_state, dict) and unified_state.get("deferred")) or rom_deferred):
                # 0.1.445: the PC rebuild of this source was deferred to a batch whose other
                # scans still run. Rebuilding here started a second PC (and ROM) rebuild
                # next to them; publish once the batch rebuild is done instead.
                # 0.1.454: the same for a ROM scan whose rebuild went to the ROM batch.
                publish_later = _publish_after_batch(schedule_id, schedule.get("publish_files"), job_id)
                waiter = after_rom_batch if rom_deferred else after_pc_batch
                if waiter(schedule["source_slug"], publish_later) == "ready":
                    publish_later(True)  # the batch rebuild already ran
                else:
                    summary["auto_publish"] = {"ok": None, "pending": "rom_batch_rebuild" if rom_deferred else "pc_batch_rebuild"}
                    db.update_schedule_runtime(schedule_id, last_status="publish_pending_batch", last_job_id=job_id)
                fresh = db.get_schedule(schedule_id) or schedule
                due = _parse_iso(fresh.get("next_run_at"))
                if due is None or due <= _utcnow():
                    db.update_schedule_runtime(schedule_id, next_run_at=next_run(fresh, after=_utcnow()))
                return
            if schedule.get("auto_publish"):
                try:
                    # The job normally rebuilt the unified catalogue already; rebuild again
                    # only when that step was deferred to a multi-source batch (v0.1.120
                    # coalescing), otherwise the publication would ship a stale catalogue.
                    if isinstance(unified_state, dict):
                        needs_rebuild = bool(unified_state.get("deferred"))
                    else:
                        # ROM jobs rebuild ROMDeck themselves and never touch the PC catalogue.
                        needs_rebuild = "rom_unified" not in (summary or {})
                    result = publish_export_files(
                        schedule.get("publish_files"), log=lambda m: db.add_log(job_id, m), rebuild=needs_rebuild,
                    )
                    summary["auto_publish"] = result
                    if result.get("failed"):
                        status = "publish_failed"
                    elif result.get("published"):
                        actions = {x.get("action") for x in result.get("published", [])}
                        status = "published" if actions - {"unchanged"} else "unchanged"
                except Exception as exc:
                    db.add_log(job_id, f"❌ Publication automatique: {exc}")
                    summary["auto_publish"] = {"ok": False, "error": str(exc)}
                    status = "publish_failed"
            fresh = db.get_schedule(schedule_id) or schedule
            due = _parse_iso(fresh.get("next_run_at"))
            if due is None or due <= _utcnow():
                db.update_schedule_runtime(schedule_id, next_run_at=next_run(fresh, after=_utcnow()))
            db.update_schedule_runtime(schedule_id, last_status=status, last_job_id=job_id)
            return

        db.update_schedule_runtime(schedule_id, busy_retry_at=None, busy_retry_attempt=0)
        failure = (summary or {}).get("failure") or {}
        if isinstance(failure, dict) and failure.get("retryable") is False:
            # 0.1.454 (SP-06): a refusal that will not change by itself (access refused,
            # sign-in required, Cloudflare challenge) is not retried: each retry was the
            # same failure. The next regular occurrence still runs.
            db.update_schedule_runtime(
                schedule_id, retry_at=None, retry_attempt=0, last_status="failed", last_job_id=job_id
            )
            reason = failure.get("message") or failure.get("reason") or "échec non temporaire"
            db.add_log(job_id, f"Pas de nouvelle tentative automatique : {reason}")
            return
        retry_count = int(schedule.get("retry_count") or 0)
        if attempt <= retry_count:
            retry_at = _utcnow() + timedelta(minutes=int(schedule.get("retry_delay_minutes") or 15))
            db.update_schedule_runtime(
                schedule_id,
                retry_at=_iso(retry_at),
                retry_attempt=attempt + 1,
                last_status="retry_pending",
                last_job_id=job_id,
            )
            db.add_log(job_id, f"🔁 Nouvelle tentative #{attempt + 1} prévue à {_iso(retry_at)}")
            wake()
        else:
            db.update_schedule_runtime(
                schedule_id, retry_at=None, retry_attempt=0, last_status="failed", last_job_id=job_id
            )
    return done


def _publish_after_batch(schedule_id: int, files, job_id: int):
    """The automatic publication of a schedule whose PC rebuild went to a batch (0.1.445):
    called with ``ok`` once that rebuild is done, it publishes without rebuilding again."""
    def log(message: str) -> None:
        if job_id is not None:
            db.add_log(job_id, message)

    def publish(ok: bool) -> None:
        if not ok:
            log("❌ Publication automatique : la reconstruction du lot a échoué.")
            db.update_schedule_runtime(schedule_id, last_status="publish_failed", last_job_id=job_id)
            return
        status = "publish_failed"
        try:
            result = publish_export_files(files, log=log, rebuild=False)
            if not result.get("failed") and result.get("published"):
                actions = {x.get("action") for x in result.get("published", [])}
                status = "published" if actions - {"unchanged"} else "unchanged"
            elif not result.get("failed"):
                status = "success"
        except Exception as exc:
            log(f"❌ Publication automatique: {exc}")
        db.update_schedule_runtime(schedule_id, last_status=status, last_job_id=job_id)
    return publish


def _resume_pending_publications() -> list[int]:
    """0.1.445 review: a publication waiting for a batch rebuild (``publish_pending_batch``)
    lives in memory only. After a restart, queue that source's PC rebuild again and publish
    once it is done, instead of leaving the schedule waiting for ever."""
    from app.services import runner

    resumed: list[int] = []
    for schedule in db.list_schedules(enabled_only=True):
        if schedule.get("last_status") != "publish_pending_batch" or not schedule.get("auto_publish"):
            continue
        slug = schedule.get("source_slug")
        if not slug:
            continue
        job_id = schedule.get("last_job_id")
        try:
            # 0.1.454: a ROM source waits for the ROM batch, not for a PC rebuild.
            cls = PLUGINS.get(slug)
            rom = cls is not None and str(getattr(cls, "domain", "game")) == "rom"
            (runner.queue_rom_rebuild if rom else runner.queue_pc_rebuild)(slug, job_id)
            publish_later = _publish_after_batch(schedule["id"], schedule.get("publish_files"), job_id)
            if (after_rom_batch if rom else after_pc_batch)(slug, publish_later) == "ready":
                publish_later(True)
            resumed.append(int(schedule["id"]))
        except Exception as exc:
            _log_warn("scheduler", "pending publication not resumed", exc=exc)
    return resumed


def _defer_busy(schedule: dict[str, Any], attempt: int, exc: Exception):
    minutes = int(schedule.get("busy_retry_minutes") or 5)
    at = _utcnow() + timedelta(minutes=minutes)
    db.update_schedule_runtime(
        schedule["id"],
        busy_retry_at=_iso(at),
        busy_retry_attempt=attempt,
        last_status=f"deferred_busy: {exc}",
    )
    wake()


def _launch(
    schedule: dict[str, Any], *, attempt: int = 1, retry: bool = False, defer_busy: bool = True
) -> int | None:
    source_slug = schedule["source_slug"]
    if schedule.get("respect_source_enabled", True) and not db.get_source_config(source_slug).get("enabled", True):
        db.update_schedule_runtime(
            schedule["id"], last_status="skipped_disabled", retry_at=None, retry_attempt=0,
            busy_retry_at=None, busy_retry_attempt=0,
        )
        return None
    try:
        if defer_busy:
            # 0.1.445: a scheduled scan does not start next to a rebuild, a publication or
            # when memory is short; the occurrence is kept and tried again after
            # busy_retry_minutes. « Run now » (defer_busy=False) starts the job, which then
            # waits in stage WAITING if needed.
            kind = "scan_full" if (schedule.get("mode") or "incremental") == "full" else "scan_incremental"
            decision = admission.decide(kind)
            if not decision.admitted:
                raise RuntimeError(f"admission: {decision.code}")
        job_id = run_source(
            source_slug,
            schedule.get("mode") or "incremental",
            origin="schedule-retry" if retry else "schedule",
            schedule_id=schedule["id"],
            attempt=attempt,
            completion=_completion(schedule["id"], attempt),
        )
        db.update_schedule_runtime(
            schedule["id"],
            last_run_at=_iso(_utcnow()),
            last_status="running",
            last_job_id=job_id,
            busy_retry_at=None,
            busy_retry_attempt=0,
            retry_at=None if retry else schedule.get("retry_at"),
        )
        return job_id
    except RuntimeError as exc:
        if defer_busy:
            _defer_busy(schedule, attempt, exc)
            return None
        raise


def run_schedule_now(schedule_id: int) -> int | None:
    schedule = db.get_schedule(schedule_id)
    if not schedule:
        raise KeyError(schedule_id)
    return _launch(schedule, attempt=1, retry=False, defer_busy=False)


def _tick():
    now = _utcnow()
    for schedule in db.list_schedules(enabled_only=True):
        try:
            _tick_schedule(schedule, now)
        except Exception as exc:
            # One broken schedule (removed plugin, corrupted trigger...) used to abort
            # the whole tick every 5 s, silently starving every other schedule.
            status_text = f"error: {type(exc).__name__}: {exc}"[:500]
            if schedule.get("last_status") != status_text:
                try:
                    db.update_schedule_runtime(schedule["id"], last_status=status_text)
                except Exception:
                    pass


def _tick_schedule(schedule: dict[str, Any], now: datetime) -> None:
    busy_at = _parse_iso(schedule.get("busy_retry_at"))
    if busy_at:
        if busy_at <= now:
            attempt = max(1, int(schedule.get("busy_retry_attempt") or 1))
            db.update_schedule_runtime(schedule["id"], busy_retry_at=None, last_status="busy_retry_running")
            _launch(schedule, attempt=attempt, retry=(attempt > 1), defer_busy=True)
        # An unresolved occurrence always has priority over the next regular run.
        return

    retry_at = _parse_iso(schedule.get("retry_at"))
    if retry_at:
        if retry_at <= now:
            attempt = max(2, int(schedule.get("retry_attempt") or 2))
            db.update_schedule_runtime(schedule["id"], retry_at=None, last_status="retry_running")
            _launch(schedule, attempt=attempt, retry=True, defer_busy=True)
        # Do not start a fresh regular occurrence while a failed one is awaiting retry.
        return

    due = _parse_iso(schedule.get("next_run_at"))
    if due is None:
        db.update_schedule_runtime(schedule["id"], next_run_at=next_run(schedule, after=now))
        return
    if due <= now:
        # Claim this occurrence before launch. If the source is busy, a separate
        # busy_retry_at keeps this occurrence alive while next_run_at remains the
        # next regular occurrence.
        db.update_schedule_runtime(schedule["id"], next_run_at=next_run(schedule, after=now), last_status="queued")
        schedule = db.get_schedule(schedule["id"]) or schedule
        _launch(schedule, attempt=1, retry=False, defer_busy=True)


def _maybe_cleanup(force: bool = False):
    global _last_cleanup_monotonic
    now_mono = time.monotonic()
    interval = int(maintenance_settings().get("cleanup_interval_hours", 6)) * 3600
    if force or not _last_cleanup_monotonic or now_mono - _last_cleanup_monotonic >= interval:
        run_cleanup()
        _last_cleanup_monotonic = now_mono


def _wait_seconds(now: datetime | None = None) -> float:
    """Seconds until the nearest busy retry, retry, regular run or cleanup, bounded."""
    now = now or datetime.now(timezone.utc)
    soonest = float(MAX_WAIT_SECONDS)
    for schedule in db.list_schedules(enabled_only=True):
        dues = [_parse_iso(schedule.get(f)) for f in ("busy_retry_at", "retry_at", "next_run_at")]
        if dues[2] is None:
            return float(POLL_SECONDS)  # _tick_schedule computes its next run
        for due in dues:
            if due is not None:
                soonest = min(soonest, (due - now).total_seconds())
    if _last_cleanup_monotonic:
        try:
            interval = int(maintenance_settings().get("cleanup_interval_hours", 6)) * 3600
            soonest = min(soonest, _last_cleanup_monotonic + interval - time.monotonic())
        except Exception:
            pass
    # Second-precision due times: a small margin so the tick sees them as due.
    return max(float(POLL_SECONDS), min(float(MAX_WAIT_SECONDS), soonest + 0.05))


def _sleep(seconds: float) -> bool:
    """Wait ``seconds`` or until wake()/stop; True when the scheduler stops."""
    if _wake.wait(seconds):
        _wake.clear()
    return _stop.is_set()


def _loop():
    for s in db.list_schedules(enabled_only=True):
        try:
            prepare_schedule_runtime(s)
        except Exception as exc:
            db.update_schedule_runtime(s["id"], last_status=f"invalid: {exc}")
    try:
        _maybe_cleanup(force=True)
    except Exception:
        pass
    after = _START_AFTER
    if after is not None:
        deadline = time.monotonic() + _startup_delay_max()
        while not after.is_set() and not _stop.is_set() and time.monotonic() < deadline:
            after.wait(min(POLL_SECONDS, max(0.0, deadline - time.monotonic())))
    try:
        _resume_pending_publications()
    except Exception:
        pass
    _wake.clear()
    wait = float(POLL_SECONDS)
    while not _sleep(wait):
        try:
            _tick()
            _maybe_cleanup()
            wait = _wait_seconds()
        except Exception:
            # The scheduler must never kill the application. Individual schedule errors
            # are visible through last_status and regular jobs keep their own logs.
            time.sleep(1)
            wait = float(POLL_SECONDS)


def start_scheduler(*, after: threading.Event | None = None):
    """``after`` (0.1.445): the first tick waits for it, at most
    GSH_SCHEDULER_STARTUP_DELAY_MAX_SECONDS (900 s)."""
    global _thread, _START_AFTER
    with _lock:
        if _thread and _thread.is_alive():
            return
        _START_AFTER = after
        _stop.clear()
        _wake.clear()
        _thread = threading.Thread(target=_loop, name="gamesource-scheduler", daemon=True)
        _thread.start()


def stop_scheduler():
    _stop.set()
    _wake.set()
    t = _thread
    if t and t.is_alive():
        t.join(timeout=2)


def status() -> dict[str, Any]:
    return {
        "running": bool(_thread and _thread.is_alive()),
        "poll_seconds": POLL_SECONDS,
        "container_timezone": os.environ.get("TZ") or "system",
        "now_utc": _iso(_utcnow()),
        "last_cleanup": db.get_app_config("maintenance_last_cleanup", None),
        "waiting_for_startup": bool(_START_AFTER is not None and not _START_AFTER.is_set()),
    }
