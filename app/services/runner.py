from __future__ import annotations

import os
import re
import threading
import time
import traceback
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable

from app import __version__, db
from app.plugins import PLUGINS
from app.services.exporter import (
    build_unified, export_source, incremental_baseline_status,
    recover_incremental_baseline_from_unified, refresh_unified_source_state,
)
from app.services.diagnostics import DiagnosticCollector
from app.services import rom_exporter
from app.services.rom_exporter import export_rom_source, build_rom_unified
from app.services import admission, source_runtime
from app.services.source_config_migrations import migrate_source_config_defaults

# Sources are independent and each plugin applies its own polite request pacing.
# Four workers let GoG/SteamRIP/Online-Fix/Hydra run together without turning one
# slow full scan into a global queue. Keep an environment override for small hosts.
def _memory_bytes() -> int:
    """Memory available to this process: cgroup limit when set, otherwise MemTotal."""
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            with open(path) as handle:
                value = handle.read().strip()
            if value.isdigit() and int(value) < 1 << 60:
                return int(value)
        except OSError:
            pass
    try:
        with open("/proc/meminfo") as handle:
            for line in handle:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


def _memory_available_bytes() -> int:
    """Memory this process can still use, 0 when unknown.

    0.1.445: computed by ``admission.memory_reading``. The previous ``memory.max −
    memory.current`` counted the file cache as used: the idle production server read
    0.26 GiB free while about 3 GiB were really available, so the provisional rebuild
    guard below always waited."""
    return admission.available_bytes()


def _memory_worker_cap(total: int) -> int:
    """0.1.316: five full scans started together on the 6 GiB VM pushed the process to
    5.7 GiB and the kernel killed it (16 November 2026, three times). Full scans each hold
    a whole source manifest; on small hosts they now queue instead of running together.
    ``GSH_SCRAPER_MEMORY_CAP=0`` keeps the previous behaviour."""
    if os.getenv("GSH_SCRAPER_MEMORY_CAP", "1").strip() == "0" or total <= 0:
        return 8
    gib = total / (1 << 30)
    return 1 if gib < 5 else 2 if gib < 10 else 8


_pool_workers_requested = max(1, min(int(os.getenv("GSH_SCRAPER_WORKERS", "4")), 8))
_pool_workers = min(_pool_workers_requested, _memory_worker_cap(_memory_bytes()))
_pool = ThreadPoolExecutor(max_workers=_pool_workers, thread_name_prefix="scraper")
_running: set[str] = set()
_lock = threading.Lock()
_job_controls: dict[int, "_JobControl"] = {}
# 0.1.445: sources whose job waits for admission (see admission.py): not running yet, so
# not a peer that holds back the coalesced PC rebuild.
_admission_waiting: set[str] = set()
# 0.1.454 (SP-09): last admission deferral code of each waiting source (``memory``,
# ``heavy_work:pc_build``…), cleared once it is admitted or ends.
_admission_reason: dict[str, str] = {}
# Waiting PC sources held back only by memory or by another scan's activity are peers of
# the coalesced PC rebuild: they start once memory allows, and a rebuild started now would
# run next to them, then again for them. Waiters held back by a rebuild or a publication
# are not (they cannot start before it), nor any waiter past _PC_BATCH_MAX_WAIT.
_BATCH_PEER_WAIT_CODES = frozenset({"memory", "heavy_work:scan", "heavy_work:browser"})

# PC unified rebuild coalescing. When several independent scrapers finish together,
# rebuilding identity after *each* source wastes minutes and can publish intermediate
# states. Single-source jobs remain synchronous; concurrent jobs defer to one final
# rebuild after the batch goes quiet.
_pc_batch_lock = threading.RLock()
_pc_batch_timer: threading.Timer | None = None
_pc_batch_dirty: set[str] = set()
_pc_batch_job_ids: list[int] = []
_PC_BATCH_DELAY = max(0.5, min(float(os.getenv("GSH_UNIFIED_BATCH_DELAY", "2.0")), 15.0))
# Upper bound on how long finished sources may wait for a still-running peer. Five minutes is long enough to coalesce ordinary concurrent scans; without
# it, a quick incremental scan finishing during a multi-hour Full scan of another
# source stayed out of the unified catalogue until that Full scan ended.
_PC_BATCH_MAX_WAIT = max(30.0, min(float(os.getenv("GSH_UNIFIED_BATCH_MAX_WAIT_MINUTES", "5")) * 60.0, 6 * 3600.0))
_pc_batch_first_at: float | None = None
# Consecutive failed coalesced rebuilds: the retry delay backs off exponentially so a
# persistent failure (disk full, corrupt export) cannot loop a full rebuild every 5 s.
_pc_batch_failures = 0
_pc_batch_provisional_done = False
_PC_BATCH_RETRY_MAX = 15 * 60.0
_PC_BATCH_POST_PROVISIONAL_POLL = max(5.0, min(float(os.getenv("GSH_UNIFIED_POST_PROVISIONAL_POLL", "30")), 300.0))
# 0.1.383: on 26 November 2026 (20:50 UTC) the provisional rebuild started five minutes
# after FitGirl finished, while the Game PC ISO Full was still running, and took the
# process to 5.6 GiB on the 6 GiB VM: the kernel killed it and the Full was lost. A
# provisional rebuild now waits until this much memory is available; the rebuild at the
# end of the batch (no scan left running) is never held back.
_PC_PROVISIONAL_MIN_AVAILABLE = max(0, int(float(os.getenv("GSH_UNIFIED_PROVISIONAL_MIN_AVAILABLE_MB", "4096")) * (1 << 20)))
_PC_PROVISIONAL_MEMORY_POLL = 60.0
_pc_batch_memory_wait_logged = False
# 0.1.445: work to do once the PC rebuild that includes a deferred source is done (the
# automatic publication of a schedule): [(slug, callback(ok))]. ``_pc_batch_inflight`` holds
# the callbacks of the rebuilds running now.
_pc_batch_after: list[tuple[str, Callable[[bool], None]]] = []
_pc_batch_inflight: list[dict[str, Any]] = []

# 0.1.454 (SP-01 b): ROM unified rebuild coalescing, as for the PC catalogue. Two ROM scans
# finishing together rebuilt the whole ROM catalogue twice (a 2.5 GiB child process for
# about 15 minutes each). Same delay and maximum wait as the PC batch.
_rom_batch_lock = threading.RLock()
_rom_batch_timer: threading.Timer | None = None
_rom_batch_dirty: set[str] = set()
_rom_batch_job_ids: list[int] = []
_rom_batch_first_at: float | None = None
_rom_batch_failures = 0
_rom_batch_provisional_done = False
_rom_batch_after: list[tuple[str, Callable[[bool], None]]] = []
_rom_batch_inflight: list[dict[str, Any]] = []

CompletionFn = Callable[[bool, int, dict[str, Any]], None]


class JobCancelled(BaseException):
    """Cooperative cancellation signal that ordinary scraper ``except Exception`` blocks do not swallow."""


@dataclass
class _JobControl:
    job_id: int
    slug: str
    cancel_event: threading.Event
    completion: CompletionFn | None = None
    future: Future | None = None


class _BufferedJobLogger:
    """Batch SQLite log writes and derive coarse live progress from scraper logs."""

    _RATIO_RE = re.compile(r"\[(\d+)\s*/\s*(\d+)\]")
    _PERCENT_RE = re.compile(r"(?<![0-9])([0-9]{1,3}(?:[.,][0-9]+)?)\s*%")

    def __init__(
        self,
        job_id: int,
        *,
        cancel_event: threading.Event | None = None,
        batch_size: int = 10,
        flush_seconds: float = 0.65,
    ):
        self.job_id = int(job_id)
        self.cancel_event = cancel_event
        self._cancel_checks_enabled = True
        self.batch_size = max(1, int(batch_size))
        self.flush_seconds = max(0.1, float(flush_seconds))
        self._buffer: list[str] = []
        self._last_flush = time.monotonic()
        self._last_progress_write = 0.0
        self._lock = threading.RLock()
        self._stage = "PREPARE"
        self._stage_base = 0.0
        self._stage_span = 0.0

    def check_cancelled(self) -> None:
        if self._cancel_checks_enabled and self.cancel_event is not None and self.cancel_event.is_set():
            raise JobCancelled("Annulation demandée par l’utilisateur")

    def disable_cancel_checks(self) -> None:
        self._cancel_checks_enabled = False

    def stage(self, stage: str, progress: float, stage_progress: float = 0.0, detail: str = "", *, span: float = 0.0) -> None:
        self.check_cancelled()
        with self._lock:
            # A stage boundary is also a log boundary. Without this flush, the final
            # SCRAPE message could sit in memory while Unified/identity ran for
            # several minutes, then receive the later SQLite insertion timestamp.
            now = time.monotonic()
            self._flush_locked(now)
            self._stage = str(stage)
            self._stage_base = max(0.0, min(1.0, float(progress)))
            self._stage_span = max(0.0, min(1.0, float(span)))
            db.update_job_progress(self.job_id, progress=self._stage_base, stage=self._stage, stage_progress=stage_progress, detail=detail)
            self._last_progress_write = time.monotonic()

    def _progress_from_message(self, message: str) -> float | None:
        if self._stage != "SCRAPE":
            return None
        m = self._RATIO_RE.search(message)
        if m:
            current, total = int(m.group(1)), int(m.group(2))
            if total > 0 and 0 <= current <= total:
                return current / total
        m = self._PERCENT_RE.search(message)
        if m:
            try:
                value = float(m.group(1).replace(',', '.')) / 100.0
            except ValueError:
                return None
            if 0 <= value <= 1:
                return value
        return None

    def __call__(self, message: Any) -> None:
        self.check_cancelled()
        text = str(message)
        with self._lock:
            self._buffer.append(text)
            now = time.monotonic()
            ratio = self._progress_from_message(text)
            if ratio is not None and now - self._last_progress_write >= 0.35:
                global_progress = self._stage_base + self._stage_span * ratio
                db.update_job_progress(self.job_id, progress=global_progress, stage=self._stage, stage_progress=ratio, detail=text[-1000:])
                self._last_progress_write = now
            if len(self._buffer) >= self.batch_size or now - self._last_flush >= self.flush_seconds:
                self._flush_locked(now)

    def _flush_locked(self, now: float | None = None) -> None:
        if not self._buffer:
            self._last_flush = now or time.monotonic()
            return
        batch = self._buffer
        self._buffer = []
        db.add_logs(self.job_id, batch)
        self._last_flush = now or time.monotonic()

    def flush(self) -> None:
        with self._lock:
            self._flush_locked()


def _running_game_sources(*, exclude: str | None = None) -> list[str]:
    with _lock:
        slugs = [x for x in _running if x not in _admission_waiting]
    out = []
    for key in slugs:
        if exclude and key == exclude:
            continue
        cls = PLUGINS.get(key)
        if cls is not None and str(getattr(cls, "domain", "game")) != "rom":
            out.append(key)
    return sorted(out)


def _running_rom_sources(*, exclude: str | None = None) -> list[str]:
    """ROM sources scanning now (not those still waiting for admission)."""
    with _lock:
        slugs = [x for x in _running if x not in _admission_waiting]
    out = []
    for key in slugs:
        if exclude and key == exclude:
            continue
        cls = PLUGINS.get(key)
        if cls is not None and str(getattr(cls, "domain", "game")) == "rom":
            out.append(key)
    return sorted(out)


def _waiting_game_peers(*, exclude: str | None = None) -> list[str]:
    """PC sources waiting for admission because of memory or another scan only (SP-09)."""
    with _lock:
        waiting = [(x, _admission_reason.get(x)) for x in _admission_waiting if x in _running]
    out = []
    for key, code in waiting:
        if (exclude and key == exclude) or code not in _BATCH_PEER_WAIT_CODES:
            continue
        cls = PLUGINS.get(key)
        if cls is not None and str(getattr(cls, "domain", "game")) != "rom":
            out.append(key)
    return sorted(out)


def _pc_batch_peers(*, exclude: str | None = None, include_waiting: bool = True) -> list[str]:
    running = _running_game_sources(exclude=exclude) if exclude else _running_game_sources()
    if not include_waiting:
        return running
    return sorted(set(running) | set(_waiting_game_peers(exclude=exclude)))


def _background_pc_unified_flush() -> None:
    global _pc_batch_timer, _pc_batch_first_at, _pc_batch_failures, _pc_batch_provisional_done, _pc_batch_memory_wait_logged
    with _pc_batch_lock:
        waited = time.monotonic() - (_pc_batch_first_at or time.monotonic())
        # A waiting scan holds the batch back only within the maximum wait (SP-09).
        active = _pc_batch_peers(include_waiting=waited < _PC_BATCH_MAX_WAIT)
        if active and _pc_batch_dirty and not _pc_batch_provisional_done and waited >= _PC_BATCH_MAX_WAIT and _PC_PROVISIONAL_MIN_AVAILABLE:
            available = _memory_available_bytes()
            if available and available < _PC_PROVISIONAL_MIN_AVAILABLE:
                # A finished Full often leaves freed but unreturned pages; give them back
                # before deciding (gc + malloc_trim, never evicts a live cache).
                try:
                    from app.services.memory_cleanup import release_unused_memory
                    release_unused_memory()
                except Exception:
                    pass
                available = _memory_available_bytes() or available
            if available and available < _PC_PROVISIONAL_MIN_AVAILABLE:
                if not _pc_batch_memory_wait_logged and _pc_batch_job_ids:
                    _pc_batch_memory_wait_logged = True
                    try:
                        db.add_log(_pc_batch_job_ids[-1],
                            f"⏳ Unified provisoire en attente : {available / (1 << 30):.1f} Gio de mémoire disponible, "
                            f"{_PC_PROVISIONAL_MIN_AVAILABLE / (1 << 30):.1f} Gio requis pendant un autre scan "
                            f"({', '.join(active)}). Reconstruction dès que la mémoire le permet ou en fin de lot.")
                    except Exception:
                        pass
                timer = threading.Timer(_PC_PROVISIONAL_MEMORY_POLL, _background_pc_unified_flush)
                timer.daemon = True
                _pc_batch_timer = timer
                timer.start()
                return
        _pc_batch_memory_wait_logged = False
        if active and _pc_batch_dirty:
            # One provisional rebuild is enough to prevent a quick source from being
            # hidden for the whole duration of a long peer. Older code restarted the
            # max-wait window after every later source completion, so a 90-minute
            # Online-Fix Full could trigger several 5-minute identity rebuilds. After
            # the first provisional publication, keep collecting dirty sources and do
            # the next full identity pass only when the active batch goes quiet.
            if _pc_batch_provisional_done:
                timer = threading.Timer(_PC_BATCH_POST_PROVISIONAL_POLL, _background_pc_unified_flush)
                timer.daemon = True
                _pc_batch_timer = timer
                timer.start()
                return
            if waited < _PC_BATCH_MAX_WAIT:
                timer = threading.Timer(_PC_BATCH_DELAY, _background_pc_unified_flush)
                timer.daemon = True
                _pc_batch_timer = timer
                timer.start()
                return
        dirty = sorted(_pc_batch_dirty)
        job_ids = list(_pc_batch_job_ids)
        first_at = _pc_batch_first_at
        was_provisional = bool(active)
        _pc_batch_dirty.clear()
        _pc_batch_job_ids.clear()
        _pc_batch_timer = None
        _pc_batch_first_at = None
        inflight = _start_inflight(dirty) if dirty else None
    if not dirty:
        if not active:
            with _pc_batch_lock:
                _pc_batch_provisional_done = False
        return
    target_job = job_ids[-1] if job_ids else None
    try:
        result = build_unified()
        with _pc_batch_lock:
            _pc_batch_failures = 0
            _pc_batch_provisional_done = was_provisional
        _finish_inflight(inflight, True)
        if target_job:
            scan = dict((result or {}).get("identity_scan") or {})
            db.add_log(target_job,
                f"🔗 Unified batch: {len(dirty)} source(s) agrégée(s) en une passe · "
                f"{int(result.get('items') or 0)} release(s) · sans_match={int(scan.get('unresolved') or 0)}")
    except Exception as exc:
        if target_job:
            try: db.add_log(target_job, f"❌ Unified batch différé: {type(exc).__name__}: {exc}")
            except Exception: pass
        # Do not lose a completed source merely because the coalesced rebuild failed
        # (temporary SQLite/filesystem error, interrupted export, etc.). Requeue the
        # exact batch and retry later. Merge safely with any newer batch that may have
        # arrived while build_unified() was running.
        with _pc_batch_lock:
            if was_provisional:
                _pc_batch_provisional_done = False
        _requeue_failed_batch(inflight, dirty, job_ids, first_at)


def _requeue_failed_batch(inflight: dict[str, Any] | None, dirty, job_ids=(), first_at: float | None = None) -> None:
    """A PC rebuild carrying a batch failed or was cancelled: put its sources and the
    publications waiting for it back, and arm the retry (timer flush and, since the
    0.1.445 review, a scan that consumed the batch)."""
    global _pc_batch_timer, _pc_batch_first_at, _pc_batch_failures
    with _pc_batch_lock:
        if inflight is not None:
            # The publications wait for the retry of this rebuild.
            if inflight in _pc_batch_inflight:
                _pc_batch_inflight.remove(inflight)
            _pc_batch_after.extend(inflight["after"])
            inflight["after"] = []
        if not dirty and not _pc_batch_dirty:
            return
        _pc_batch_dirty.update(dirty)
        for jid in job_ids:
            if jid not in _pc_batch_job_ids:
                _pc_batch_job_ids.append(jid)
        if _pc_batch_first_at is None:
            _pc_batch_first_at = first_at or time.monotonic()
        _pc_batch_failures += 1
        if _pc_batch_timer is None:
            retry_delay = min(_PC_BATCH_RETRY_MAX, max(5.0, _PC_BATCH_DELAY) * (2 ** min(_pc_batch_failures - 1, 10)))
            timer = threading.Timer(retry_delay, _background_pc_unified_flush)
            timer.daemon = True
            _pc_batch_timer = timer
            timer.start()


def _defer_pc_unified(slug: str, job_id: int | None) -> None:
    global _pc_batch_timer, _pc_batch_first_at
    with _pc_batch_lock:
        if not _pc_batch_dirty:
            _pc_batch_first_at = time.monotonic()
        _pc_batch_dirty.add(slug)
        if job_id is not None:
            _pc_batch_job_ids.append(int(job_id))
        if _pc_batch_timer is not None:
            try: _pc_batch_timer.cancel()
            except Exception: pass
        timer = threading.Timer(_PC_BATCH_DELAY, _background_pc_unified_flush)
        timer.daemon = True
        _pc_batch_timer = timer
        timer.start()


def queue_pc_rebuild(slug: str, job_id: int | None = None) -> None:
    """Ask for a batched PC rebuild including ``slug`` (0.1.445 review: an automatic
    publication left waiting by a restart is retried through the normal batch)."""
    _defer_pc_unified(slug, job_id)


def _start_inflight(slugs) -> dict[str, Any]:
    """Under ``_pc_batch_lock``: the rebuild about to run carries the waiting callbacks."""
    wanted = set(slugs)
    entry = {"slugs": wanted, "after": [x for x in _pc_batch_after if x[0] in wanted]}
    _pc_batch_after[:] = [x for x in _pc_batch_after if x[0] not in wanted]
    _pc_batch_inflight.append(entry)
    return entry


def _finish_inflight(entry: dict[str, Any] | None, ok: bool) -> None:
    if entry is None:
        return
    with _pc_batch_lock:
        if entry in _pc_batch_inflight:
            _pc_batch_inflight.remove(entry)
        callbacks = list(entry["after"])
        entry["after"].clear()
    for _slug, callback in callbacks:
        try:
            callback(ok)
        except Exception:
            traceback.print_exc()


def after_pc_batch(slug: str, callback: Callable[[bool], None]) -> str:
    """Run ``callback(ok)`` once the PC rebuild that includes ``slug`` (deferred to a batch)
    is done. ``queued``/``in_flight``: it will be called; ``ready``: no rebuild pending for
    this source, the caller runs it now (0.1.445, automatic publication of schedules)."""
    with _pc_batch_lock:
        if slug in _pc_batch_dirty:
            _pc_batch_after.append((slug, callback))
            return "queued"
        for entry in reversed(_pc_batch_inflight):
            if slug in entry["slugs"]:
                entry["after"].append((slug, callback))
                return "in_flight"
    return "ready"


# ------------------------------------------------------------ ROM batch (0.1.454)

def _arm_rom_timer(delay: float) -> None:
    """Under ``_rom_batch_lock``."""
    global _rom_batch_timer
    if _rom_batch_timer is not None:
        try: _rom_batch_timer.cancel()
        except Exception: pass
    timer = threading.Timer(delay, _background_rom_unified_flush)
    timer.daemon = True
    _rom_batch_timer = timer
    timer.start()


def _defer_rom_unified(slug: str, job_id: int | None) -> None:
    global _rom_batch_first_at
    with _rom_batch_lock:
        if not _rom_batch_dirty:
            _rom_batch_first_at = time.monotonic()
        _rom_batch_dirty.add(slug)
        if job_id is not None:
            _rom_batch_job_ids.append(int(job_id))
        _arm_rom_timer(_PC_BATCH_DELAY)


def queue_rom_rebuild(slug: str, job_id: int | None = None) -> None:
    """Ask for a batched ROM rebuild including ``slug`` (a publication left waiting by a
    restart, as ``queue_pc_rebuild``)."""
    _defer_rom_unified(slug, job_id)


def _start_rom_inflight(slugs) -> dict[str, Any]:
    """Under ``_rom_batch_lock``."""
    wanted = set(slugs)
    entry = {"slugs": wanted, "after": [x for x in _rom_batch_after if x[0] in wanted]}
    _rom_batch_after[:] = [x for x in _rom_batch_after if x[0] not in wanted]
    _rom_batch_inflight.append(entry)
    return entry


def _finish_rom_inflight(entry: dict[str, Any] | None, ok: bool) -> None:
    if entry is None:
        return
    with _rom_batch_lock:
        if entry in _rom_batch_inflight:
            _rom_batch_inflight.remove(entry)
        callbacks = list(entry["after"])
        entry["after"].clear()
    for _slug, callback in callbacks:
        try:
            callback(ok)
        except Exception:
            traceback.print_exc()


def after_rom_batch(slug: str, callback: Callable[[bool], None]) -> str:
    """``after_pc_batch`` for a ROM scan whose rebuild went to the ROM batch."""
    with _rom_batch_lock:
        if slug in _rom_batch_dirty:
            _rom_batch_after.append((slug, callback))
            return "queued"
        for entry in reversed(_rom_batch_inflight):
            if slug in entry["slugs"]:
                entry["after"].append((slug, callback))
                return "in_flight"
    return "ready"


def _requeue_failed_rom_batch(inflight: dict[str, Any] | None, dirty, job_ids=(), first_at: float | None = None) -> None:
    global _rom_batch_first_at, _rom_batch_failures
    with _rom_batch_lock:
        if inflight is not None:
            if inflight in _rom_batch_inflight:
                _rom_batch_inflight.remove(inflight)
            _rom_batch_after.extend(inflight["after"])
            inflight["after"] = []
        if not dirty and not _rom_batch_dirty:
            return
        _rom_batch_dirty.update(dirty)
        for jid in job_ids:
            if jid not in _rom_batch_job_ids:
                _rom_batch_job_ids.append(jid)
        if _rom_batch_first_at is None:
            _rom_batch_first_at = first_at or time.monotonic()
        _rom_batch_failures += 1
        if _rom_batch_timer is None:
            _arm_rom_timer(min(_PC_BATCH_RETRY_MAX, max(5.0, _PC_BATCH_DELAY) * (2 ** min(_rom_batch_failures - 1, 10))))


def _consume_deferred_rom_batch_tracked() -> tuple[list[str], dict[str, Any] | None]:
    global _rom_batch_timer, _rom_batch_first_at, _rom_batch_provisional_done
    with _rom_batch_lock:
        dirty = sorted(_rom_batch_dirty)
        entry = _start_rom_inflight(dirty) if dirty else None
        _rom_batch_first_at = None
        _rom_batch_dirty.clear()
        _rom_batch_job_ids.clear()
        if _rom_batch_timer is not None:
            try: _rom_batch_timer.cancel()
            except Exception: pass
        _rom_batch_timer = None
        _rom_batch_provisional_done = False
        return dirty, entry


def _background_rom_unified_flush() -> None:
    """The ROM batch timer: one rebuild once no ROM scan runs, or after the maximum wait
    (then a single provisional rebuild while a long scan goes on, as for the PC batch).
    Runs on the timer thread, never on a scraper worker."""
    global _rom_batch_timer, _rom_batch_first_at, _rom_batch_failures, _rom_batch_provisional_done
    active = _running_rom_sources()
    with _rom_batch_lock:
        waited = time.monotonic() - (_rom_batch_first_at or time.monotonic())
        if active and _rom_batch_dirty:
            if _rom_batch_provisional_done:
                _arm_rom_timer(_PC_BATCH_POST_PROVISIONAL_POLL)
                return
            if waited < _PC_BATCH_MAX_WAIT:
                _arm_rom_timer(_PC_BATCH_DELAY)
                return
        dirty = sorted(_rom_batch_dirty)
        job_ids = list(_rom_batch_job_ids)
        first_at = _rom_batch_first_at
        was_provisional = bool(active)
        _rom_batch_dirty.clear()
        _rom_batch_job_ids.clear()
        _rom_batch_timer = None
        _rom_batch_first_at = None
        inflight = _start_rom_inflight(dirty) if dirty else None
    if not dirty:
        if not active:
            with _rom_batch_lock:
                _rom_batch_provisional_done = False
        return
    target_job = job_ids[-1] if job_ids else None
    try:
        result = build_rom_unified()
        with _rom_batch_lock:
            _rom_batch_failures = 0
            _rom_batch_provisional_done = was_provisional
        _finish_rom_inflight(inflight, True)
        if target_job:
            db.add_log(target_job,
                f"🎮 Catalogue consoles : {len(dirty)} source(s) réunie(s) en une reconstruction · "
                f"{int((result or {}).get('games') or 0)} jeu(x)")
    except Exception as exc:
        if target_job:
            try: db.add_log(target_job, f"❌ Reconstruction du catalogue consoles différée : {type(exc).__name__}: {exc}")
            except Exception: pass
        with _rom_batch_lock:
            if was_provisional:
                _rom_batch_provisional_done = False
        _requeue_failed_rom_batch(inflight, dirty, job_ids, first_at)


def _rom_rebuild_unneeded(summary: dict[str, Any]) -> bool:
    """0.1.454 (SP-01 a): a ROM scan whose games did not change needs no ROM rebuild.

    Only when its export reports no change, no other finished ROM source waits for the
    batch, and the last ROM build succeeded with exactly the ``games`` rows on disk now
    (``rom_exporter.unified_inputs_unchanged``). ``GSH_SKIP_UNCHANGED_UNIFIED=0`` restores
    the rebuild, as for the PC catalogue."""
    if os.getenv("GSH_SKIP_UNCHANGED_UNIFIED", "1").strip().casefold() in {"0", "false", "no", "off"}:
        return False
    if (summary.get("changed") or {}).get("rom_source") is not False:
        return False
    with _rom_batch_lock:
        if _rom_batch_dirty:
            return False
    try:
        return bool(rom_exporter.unified_inputs_unchanged())
    except Exception:
        return False


def _consume_deferred_pc_batch() -> list[str]:
    dirty, _entry = _consume_deferred_pc_batch_tracked(track=False)
    return dirty


def _consume_deferred_pc_batch_tracked(*, track: bool = True) -> tuple[list[str], dict[str, Any] | None]:
    global _pc_batch_timer, _pc_batch_first_at, _pc_batch_provisional_done
    with _pc_batch_lock:
        dirty = sorted(_pc_batch_dirty)
        entry = _start_inflight(dirty) if track and dirty else None
        _pc_batch_first_at = None
        _pc_batch_dirty.clear()
        _pc_batch_job_ids.clear()
        if _pc_batch_timer is not None:
            try: _pc_batch_timer.cancel()
            except Exception: pass
        _pc_batch_timer = None
        _pc_batch_provisional_done = False
        return dirty, entry


def _unified_rebuild_unneeded(summary: dict[str, Any], coalesced: list[str]) -> bool:
    """0.1.445: a PC scan whose exports did not change needs no unified rebuild.

    Only when no other finished source waits for a rebuild, the last unified build
    succeeded with exactly the manifests on disk now, and the published catalogues are
    current for the link state. ``GSH_SKIP_UNCHANGED_UNIFIED=0`` restores the rebuild."""
    if os.getenv("GSH_SKIP_UNCHANGED_UNIFIED", "1").strip().casefold() in {"0", "false", "no", "off"}:
        return False
    if coalesced or any((summary.get("changed") or {}).values()):
        return False
    with _pc_batch_lock:
        if _pc_batch_dirty:
            return False
    try:
        from app.services import exporter, link_health
        return bool(link_health.exports_current()) and exporter.unified_inputs_unchanged()
    except Exception:
        return False


FAILED_PAGES_TOLERATED_MIN = 3        # failed pages always accepted in a Full scan
FAILED_PAGES_TOLERATED_RATIO = 0.002  # and up to 0.2 % of the pages read


def failed_pages_tolerated(metrics):
    """0.1.459: a Full scan that read every page but a handful (network errors that outlived the
    retries) is still complete enough to publish. A crawl cut by its budget never is."""
    try:
        failed = int(metrics.get("failed_pages") or 0)
        scanned = int(metrics.get("pages_scanned") or 0)
    except (TypeError, ValueError):
        return False
    if failed <= 0 or metrics.get("budget_exhausted"):
        return False
    return failed <= max(FAILED_PAGES_TOLERATED_MIN, int(scanned * FAILED_PAGES_TOLERATED_RATIO))


def partial_full_export_allowed(plugin, metrics):
    """A resumable Full scan may publish what it read so far (moved from romsfun_scan in 0.1.407).

    Only for a source declaring ``resumable_full``, whose journal saved a checkpoint with no
    failed page and that still has pages or items left for the next run.
    """
    return (getattr(plugin,'resumable_full',False) is True and metrics.get('scan_exhaustive') is False
        and metrics.get('checkpoint_saved') is True and metrics.get('continuation_required') is True
        and type(metrics.get('failed_pages')) is int and metrics['failed_pages']==0
        and bool(metrics.get('checkpoint_generation'))
        and (metrics.get('queued_pages',0)>0 or metrics.get('unexported_items',0)>0))


def run_source(
    slug: str,
    mode: str = "incremental",
    *,
    origin: str = "manual",
    schedule_id: int | None = None,
    attempt: int = 1,
    completion: CompletionFn | None = None,
    exhaustive: bool = False,
):
    if slug not in PLUGINS:
        raise KeyError(slug)
    if mode not in {"incremental", "full"}:
        raise ValueError("Mode invalide")
    with _lock:
        if slug in _running:
            raise RuntimeError(f"{slug} est déjà en cours")
        _running.add(slug)
    try:
        job_id = db.create_job(slug, mode, origin=origin, schedule_id=schedule_id, attempt=attempt)
        control = _JobControl(job_id=job_id, slug=slug, cancel_event=threading.Event(), completion=completion)
        with _lock:
            _job_controls[job_id] = control
        future = _pool.submit(_work, job_id, slug, mode, origin, attempt, completion, control.cancel_event,
                              exhaustive and mode == "full")
        with _lock:
            current = _job_controls.get(job_id)
            if current is not None:
                current.future = future
    except BaseException:
        # Never leave a source permanently "already running" (until restart) because
        # the job row could not be created or the pool refused the task.
        with _lock:
            _running.discard(slug)
            if "job_id" in locals():
                _job_controls.pop(int(job_id), None)
        raise
    return job_id


def _finish_queued_cancel(control: _JobControl) -> None:
    """Finalize a job cancelled before its worker started."""
    summary = {
        "cancelled": True,
        "cancel_reason": "user_request",
        "cancelled_before_start": True,
    }
    try:
        db.add_log(control.job_id, "⏹️ Job annulé avant le démarrage du worker.")
        db.finish_job(control.job_id, "cancelled", summary)
    finally:
        with _lock:
            _running.discard(control.slug)
            _job_controls.pop(control.job_id, None)
        if control.completion is not None:
            try:
                control.completion(False, control.job_id, summary)
            except Exception:
                traceback.print_exc()


def cancel_job(job_id: int) -> dict[str, Any]:
    """Request safe cancellation of one active scraper job.

    Python worker threads cannot be force-killed safely. Running jobs therefore stop
    cooperatively at the next cancellation checkpoint. Jobs still queued in the
    shared executor are cancelled immediately.
    """
    job_id = int(job_id)
    row = db.get_job(job_id, after_log_id=0, log_limit=50)
    if row is None:
        raise KeyError(job_id)
    if row.get("finished_at") is not None or row.get("status") != "running":
        return {
            "accepted": False,
            "job_id": job_id,
            "status": row.get("status"),
            "already_finished": True,
        }
    with _lock:
        control = _job_controls.get(job_id)
        if control is None:
            return {
                "accepted": False,
                "job_id": job_id,
                "status": row.get("status"),
                "reason": "worker_not_managed_by_current_process",
            }
        already_requested = control.cancel_event.is_set()
        control.cancel_event.set()
        future = control.future
    if not already_requested:
        try:
            db.update_job_progress(
                job_id,
                stage="CANCELLING",
                detail="Annulation demandée — arrêt au prochain checkpoint sûr",
            )
            db.add_log(job_id, "⏹️ Annulation demandée par l’utilisateur; arrêt au prochain checkpoint sûr.")
        except Exception:
            pass
    cancelled_before_start = bool(future is not None and future.cancel())
    if cancelled_before_start:
        _finish_queued_cancel(control)
        return {
            "accepted": True,
            "job_id": job_id,
            "status": "cancelled",
            "cancelled_before_start": True,
        }
    return {
        "accepted": True,
        "job_id": job_id,
        "status": "cancelling",
        "already_requested": already_requested,
        "cancelled_before_start": False,
    }


def is_running(slug: str) -> bool:
    with _lock:
        return slug in _running


def runtime_status() -> dict[str, Any]:
    with _lock:
        running = sorted(_running)
        waiting = sorted(_admission_waiting)
    # ``waiting_sources`` (0.1.445): jobs started but waiting for admission (still counted
    # in running_count, as before).
    return {"pool_workers": _pool_workers, "running_sources": running, "running_count": len(running),
            "waiting_sources": waiting}


def _await_admission(logger: "_BufferedJobLogger", slug: str, mode: str) -> dict[str, Any]:
    """0.1.445: a scan starts only when no conflicting heavy work runs and memory allows it.

    Manual, scheduled and queued jobs alike: the job stays at stage WAITING (cancellable)
    instead of starting next to a rebuild. Returns what the job summary records."""
    kind = "scan_full" if mode == "full" else "scan_incremental"
    name = f"scan:{slug}"
    with _lock:
        _admission_waiting.add(slug)
    reasons: list[str] = []

    def on_wait(decision) -> None:
        reasons.append(decision.code)
        with _lock:
            _admission_reason[slug] = decision.code
        logger(f"⏳ {decision.detail()}.")
        logger.stage("WAITING", 0.02, 0.0, decision.detail())

    try:
        decision, waited = admission.wait(kind, name, cancel_check=logger.check_cancelled, on_wait=on_wait)
    finally:
        with _lock:
            _admission_waiting.discard(slug)
            _admission_reason.pop(slug, None)
    if decision.reason == "max_wait":
        logger(f"⚠️ Attente maximale atteinte ({waited / 60:.0f} min) : démarrage malgré l’attente « {reasons[-1] if reasons else decision.code} ».")
    elif reasons:
        logger(f"▶ Démarrage après {waited / 60:.1f} min d’attente.")
    return {"waitedSeconds": round(waited, 1), "reasons": reasons, "admittedBy": decision.reason}


def _rom_unified_step(slug: str, job_id: int, summary: dict[str, Any], log, logger) -> None:
    """The ROM catalogue after a ROM scan's export (0.1.454): skipped when nothing it reads
    changed, deferred to the ROM batch while other ROM scans run, else rebuilt here with the
    sources the batch collected."""
    if _rom_rebuild_unneeded(summary):
        summary["rom_unified"] = {"skipped": True, "reason": "source_unchanged"}
        log("ℹ️ Catalogue consoles : aucune variante changée depuis la dernière reconstruction réussie, reconstruction inutile.")
        return
    peers = _running_rom_sources(exclude=slug)
    if peers:
        _defer_rom_unified(slug, job_id)
        summary["rom_unified"] = {
            "deferred": True, "batch_pending": True, "waiting_for": peers,
            "reason": "concurrent_source_jobs",
        }
        log("⏳ Catalogue consoles différé : d’autres sources consoles sont encore en cours ("
            + ", ".join(peers) + "). Une seule reconstruction sera faite en fin de lot.")
        return
    coalesced, batch_entry = _consume_deferred_rom_batch_tracked()
    if coalesced:
        log("🧩 Catalogue consoles : sources terminées du lot réunies : " + ", ".join(coalesced))
    try:
        logger.check_cancelled()
        summary["rom_unified"] = build_rom_unified()
    except BaseException:
        if coalesced or batch_entry is not None:
            _requeue_failed_rom_batch(batch_entry, coalesced)
            if coalesced:
                log("↩️ Catalogue consoles : sources du lot remises en attente de reconstruction : " + ", ".join(coalesced))
        raise
    _finish_rom_inflight(batch_entry, True)


def _work(
    job_id: int,
    slug: str,
    mode: str,
    origin: str,
    attempt: int,
    completion: CompletionFn | None,
    cancel_event: threading.Event | None = None,
    exhaustive: bool = False,
):
    if cancel_event is None:
        cancel_event = threading.Event()
    logger = _BufferedJobLogger(job_id, cancel_event=cancel_event)
    log = logger
    summary: dict[str, Any] = {}
    success = False
    cancelled = False
    diagnostics: DiagnosticCollector | None = None
    caught_error: str | None = None
    effective_mode = mode
    plugin = None
    scope_token = None
    try:
        logger.stage("PREPARE", 0.01, 0.0, "Initialisation de la source")
        try:
            diagnostics = DiagnosticCollector(job_id, slug, mode)
        except Exception as diag_exc:
            log(f"⚠️ Diagnostic structuré indisponible: {diag_exc}")
        # Persist narrow historical-default migrations before defaults are merged.
        # This is also a safety net for workers started outside the normal FastAPI
        # lifespan (tests, CLI helpers, embedded runners).
        migrate_source_config_defaults(slug)
        state = db.get_source_config(slug)
        cls = PLUGINS[slug]
        cfg = {f.key: f.default for f in cls.fields if f.default is not None}
        cfg.update(state.get("config") or {})
        if diagnostics is not None:
            cfg["__diagnostics"] = diagnostics
        cfg["__cancel_check"] = logger.check_cancelled
        logger.check_cancelled()
        requested_mode = mode
        effective_mode = mode
        source_runtime.begin_attempt(
            slug, job_id=job_id, requested_mode=requested_mode,
            origin=origin, attempt=attempt,
        )
        suffix = f" · origine={origin}" + (f" · tentative={attempt}" if attempt > 1 else "")
        log(f"▶ {cls.name} — mode={requested_mode}{suffix}")

        if requested_mode == "incremental" and bool(getattr(cls, "authoritative_snapshot", False)):
            effective_mode = "full"
            log(
                f"ℹ️ {cls.name}: la source expose un snapshot autoritaire complet; "
                "le refresh incrémental est traité comme un Full sans risque de troncature."
            )
            if diagnostics is not None:
                diagnostics.emit(
                    "effective_scan_mode", status="ok", reason="authoritative_snapshot",
                    requested_mode=requested_mode, effective_mode=effective_mode,
                )

        admission_info = _await_admission(logger, slug, effective_mode)
        # Work this thread does from now on is the scan's: its own hold is not counted
        # against it (browser, download index after its rebuild) and a rebuild waiting for
        # another one stops when the job is cancelled.
        scope_token = admission.enter_scope(f"scan:{slug}", cancel_check=logger.check_cancelled)
        baseline_complete_for_export: bool | None = None
        logger.stage("BASELINE", 0.05, 0.0, "Validation de la baseline", span=0.04)
        # 0.1.445: only PC sources keep their baseline in the PC manifests. A ROM source
        # (exported through export_rom_source, which merges with its own state) found none
        # there and then loaded the whole PC unified catalogue twice, in vain: +1.3 GiB at
        # the start of every ROM incremental, the likely trigger of the OOMs of 11 and 19 Dec.
        if (requested_mode == "incremental" and bool(getattr(cls, "incremental_requires_baseline", False))
                and str(getattr(cls, "domain", "game")) != "rom"):
            min_items = int(getattr(cls, "incremental_baseline_min_items", 0) or 0)
            baseline = incremental_baseline_status(slug, min_items=min_items)
            if not baseline["usable"]:
                recovered = recover_incremental_baseline_from_unified(
                    slug, cls.name, min_items=min_items
                )
                if recovered.get("recovered"):
                    log(
                        f"♻️ Baseline {cls.name} restaurée depuis le catalogue unifié: "
                        f"{recovered['items']} entrée(s)."
                    )
                    baseline = incremental_baseline_status(slug, min_items=min_items)
            if baseline["usable"]:
                baseline_complete_for_export = True
                log(
                    f"🧩 Baseline incrémentale: {baseline['items']} entrée(s) conservées "
                    f"({baseline['provenance']})."
                )
                if diagnostics is not None:
                    diagnostics.emit(
                        "incremental_baseline", status="ok", reason="baseline_available", **baseline,
                    )
            else:
                # Strict incremental semantics: an Incremental request must never silently
                # become a Full scan. Merge the recent delta with whatever state still exists
                # and mark the source snapshot partial until the user explicitly launches Full.
                effective_mode = "incremental"
                baseline_complete_for_export = False
                log(
                    f"⚠️ {cls.name}: aucune baseline complète exploitable "
                    f"({baseline['items']} entrée(s), minimum {baseline['min_items']}). "
                    "Mode Incremental strict conservé: seules les nouveautés/récentes seront scannées "
                    "et fusionnées avec l'état existant. Le catalogue de cette source restera marqué partiel "
                    "jusqu'à un Scan complet explicite."
                )
                if diagnostics is not None:
                    diagnostics.emit(
                        "incremental_baseline", status="partial", reason="strict_incremental_without_full_baseline",
                        requested_mode=requested_mode, effective_mode=effective_mode, **baseline,
                    )

        plugin = cls(cfg, log)
        # 0.1.380: « Scan complet » reads the whole site: page budgets give way to the
        # safety ceiling and partial caches are not reused. Refreshes keep their budget.
        plugin.exhaustive_full = bool(exhaustive)
        if exhaustive:
            log(f"📖 {cls.name}: scan complet demandé — lecture jusqu’à la dernière page, sans cache partiel.")
        logger.stage("SCRAPE", 0.10, 0.0, f"Scan {cls.name}", span=0.68)
        items = plugin.scan(mode=effective_mode)
        logger.check_cancelled()
        logger.stage("SCRAPE", 0.78, 1.0, f"{len(items)} release(s) exploitables")
        scanned_count = len(items)
        if effective_mode == "full":
            scan_metrics = dict(getattr(plugin, "scan_metrics", None) or {})
            partial_full=partial_full_export_allowed(plugin,scan_metrics)
            if (str(getattr(cls, "domain", "game")) == "rom" and scan_metrics.get("scan_exhaustive") is False
                    and not partial_full and failed_pages_tolerated(scan_metrics)):
                # 0.1.459 (Ziperto, 29 Dec 2026): a 5-hour Full of 18,659 pages was thrown away
                # for one page that kept failing. A few failed pages out of thousands are
                # accepted; those pages are read again by the next scan.
                log(f"⚠️ {cls.name}: {scan_metrics.get('failed_pages')} page(s) en échec sur "
                    f"{scan_metrics.get('pages_scanned')} lues ; scan complet accepté, ces pages seront relues au prochain scan.")
                scan_metrics["failed_pages_tolerated"] = scan_metrics.get("failed_pages")
                scan_metrics["scan_exhaustive"] = True
                try:
                    plugin.scan_metrics = scan_metrics
                except Exception:
                    pass
            if str(getattr(cls, "domain", "game")) == "rom" and scan_metrics.get("scan_exhaustive") is False and not partial_full:
                budget_exhausted = bool(scan_metrics.get("budget_exhausted"))
                failed_pages = int(scan_metrics.get("failed_pages") or 0)
                retry_failures = int(scan_metrics.get("request_retry_failures") or 0)
                reasons = []
                if budget_exhausted:
                    reasons.append("plafond de crawl atteint")
                if failed_pages:
                    reasons.append(f"{failed_pages} page(s) en échec après les retries réseau")
                if not reasons:
                    reasons.append("crawl incomplet")
                detail = " · ".join(reasons)
                if diagnostics is not None:
                    diagnostics.emit(
                        "full_snapshot_guard", status="error", reason="rom_scan_not_exhaustive",
                        pages_scanned=scan_metrics.get("pages_scanned"),
                        budget_exhausted=budget_exhausted,
                        failed_pages=failed_pages,
                        request_retries=scan_metrics.get("request_retries"),
                        request_retry_successes=scan_metrics.get("request_retry_successes"),
                        request_retry_failures=retry_failures,
                        skipped_download_budget=scan_metrics.get("skipped_download_budget"),
                    )
                action = (
                    "augmente les plafonds du scraper puis relance"
                    if budget_exhausted and not failed_pages
                    else "vérifie les erreurs réseau persistantes puis relance"
                    if failed_pages and not budget_exhausted
                    else "vérifie les plafonds et les erreurs réseau puis relance"
                )
                raise RuntimeError(
                    f"{cls.name}: Full ROM non exhaustif — {detail}. "
                    f"Le snapshot précédent est conservé; {action}."
                )
            full_min = int(getattr(cls, "full_snapshot_min_items", 0) or 0)
            if full_min and len(items) < full_min:
                if diagnostics is not None:
                    diagnostics.emit(
                        "full_snapshot_guard", status="error", reason="snapshot_too_small",
                        items=len(items), minimum=full_min,
                    )
                raise RuntimeError(
                    f"{cls.name}: Full incomplet suspect: {len(items)} entrée(s) exploitables, "
                    f"minimum de sécurité {full_min}. Aucun snapshot complet ne sera publié; "
                    "vérifie pagination/cookies/anti-bot puis relance le Full."
                )
        log(f"📥 Scraper: {len(items)} release(s) brute(s) avec données exploitables.")
        logger.check_cancelled()
        logger.stage("EXPORT", 0.82, 0.0, "Écriture du snapshot source", span=0.08)
        if str(getattr(cls, "domain", "game")) == "rom":
            summary = export_rom_source(
                slug, cls.name, items,
                incremental=(effective_mode != "full" or (effective_mode == "full" and partial_full)),
                scan_metrics=getattr(plugin, "scan_metrics", None),
            )
            logger.check_cancelled()
            logger.stage("UNIFIED", 0.91, 0.0, "Fusion du catalogue ROM unifié", span=0.06)
            logger.check_cancelled()
            _rom_unified_step(slug, job_id, summary, log, logger)
            logger.check_cancelled()
            rom_metrics = dict(getattr(plugin, "scan_metrics", None) or {})
            # 0.1.366: Axekin and edge|emulation do not report these two counts; read them
            # from the scanned items instead of printing 0.
            rom_metrics.setdefault("platforms_scanned", len({getattr(x, "platform", None) for x in items} - {None}))
            rom_metrics.setdefault("download_links", sum(len(getattr(x, "artifacts", None) or []) for x in items))
            if rom_metrics:
                log(
                    "🎮 ROM: "
                    f"{rom_metrics.get('platforms_scanned', 0)} plateforme(s) · "
                    f"{rom_metrics.get('download_links', 0)} lien(s) direct(s) · "
                    f"{rom_metrics.get('game_pages', rom_metrics.get('pages_scanned', 0))} page(s) jeu/catalogue · "
                    f"{rom_metrics.get('failed_pages', 0)} erreur(s) de page"
                )
        else:
            summary = export_source(
                slug, cls.name, items,
                incremental=(effective_mode != "full" and not bool(getattr(cls, "authoritative_snapshot", False))),
                scan_mode=effective_mode,
                baseline_complete=(
                    True if effective_mode == "full" or bool(getattr(cls, "authoritative_snapshot", False))
                    else baseline_complete_for_export
                ),
                scan_metrics=getattr(plugin, "scan_metrics", None),
            )
            # 0.1.384: the scanned items are exported; do not keep them alive during the
            # unified rebuild that follows in this thread (about 1 GiB for Game PC ISO).
            items = []
            logger.check_cancelled()
            logger.stage("UNIFIED", 0.91, 0.0, "Fusion du catalogue PC unifié", span=0.06)
            # 0.1.454 (SP-09): a scan waiting for memory joins the batch too.
            peers = _pc_batch_peers(exclude=slug)
            if peers:
                _defer_pc_unified(slug, job_id)
                summary["unified"] = {
                    "deferred": True, "batch_pending": True, "waiting_for": peers,
                    "reason": "concurrent_source_jobs",
                }
                log(
                    "⏳ Unified différé: d'autres sources sont encore en cours ("
                    + ", ".join(peers) + "). Une seule reconstruction sera faite en fin de batch."
                )
            else:
                coalesced, batch_entry = _consume_deferred_pc_batch_tracked()
                if coalesced:
                    log("🧩 Unified: agrégation des sources terminées du batch: " + ", ".join(coalesced))
                if _unified_rebuild_unneeded(summary, coalesced):
                    # 0.1.445: nothing this scan wrote is new for the unified catalogue: the
                    # last build succeeded with these very manifests and its exports are
                    # current. The rebuild took hours and over 3 GiB for an identical result.
                    summary["unified"] = {"skipped": True, "reason": "source_unchanged"}
                    log("ℹ️ Unified: aucun changement de la source depuis la dernière fusion réussie, reconstruction inutile.")
                    _finish_inflight(batch_entry, True)
                else:
                    try:
                        logger.check_cancelled()
                        try:
                            from app.services.memory_cleanup import release_unused_memory
                            release_unused_memory()
                        except Exception:
                            pass
                        summary["unified"] = build_unified()
                    except BaseException:
                        # 0.1.445 review: the sources taken from the batch and the publications
                        # waiting for them go back to the batch and its retry, as when the
                        # timer's rebuild fails; this job being cancelled must not lose them.
                        if coalesced or batch_entry is not None:
                            _requeue_failed_batch(batch_entry, coalesced)
                            if coalesced:
                                log("↩️ Unified: sources du batch remises en attente de reconstruction: " + ", ".join(coalesced))
                        raise
                    _finish_inflight(batch_entry, True)
                    logger.check_cancelled()
                    try:
                        scan = dict((summary.get("unified") or {}).get("identity_scan") or {})
                        reconcile = dict(scan.get("final_reconcile") or {})
                        log(
                            f"🧩 Identité runtime GameSourceHub={__version__} · normalizer=v{int(scan.get('normalizer_version') or 0)} · "
                            f"réconciliés={int(reconcile.get('resolved_groups') or 0)} · "
                            f"complétés={int(reconcile.get('completed_groups') or 0)} · "
                            f"sans_match={int(scan.get('unresolved') or 0)}"
                        )
                    except Exception:
                        pass
        logger.stage("FINALIZE", 0.97, 0.5, "Finalisation et diagnostics", span=0.02)
        if admission_info.get("reasons"):
            summary["admission"] = admission_info
        summary["requested_mode"] = requested_mode
        summary["effective_mode"] = effective_mode
        success = True
        source_runtime.finish_attempt(
            slug, status="success", effective_mode=effective_mode,
            items=int(summary.get("items", scanned_count) or 0), job_id=job_id,
        )
        if str(getattr(cls, "domain", "game")) != "rom":
            try:
                refresh_unified_source_state(slug)
            except Exception as state_exc:
                log(f"⚠️ État runtime source non republié dans unified: {state_exc}")
        if plugin is not None and hasattr(plugin, "on_export_success"):
            try:
                plugin.on_export_success(mode=effective_mode, summary=summary)
            except Exception as hook_exc:
                log(f"⚠️ Post-export plugin ignoré: {hook_exc}")
        log(
            f"✅ Scrape/export: {summary['items']} entrées, {summary['uris']} URI · "
            f"+{summary.get('new_items', 0)} nouvelles · {summary.get('updated_items', 0)} modifiées · "
            f"-{summary.get('removed_items', 0)} retirées"
        )
        if effective_mode == "incremental":
            fresh_count = int(summary.get("fresh_scanned", scanned_count) or 0)
            published_count = int(summary.get("items", 0) or 0)
            if published_count > fresh_count:
                log(
                    f"🧩 Overlay incrémental: {fresh_count} entrée(s) fraîchement scannée(s) "
                    f"→ snapshot publié de {published_count} entrée(s); historique conservé."
                )
            elif not bool(baseline_complete_for_export):
                log(
                    f"⚠️ Snapshot partiel: {published_count} entrée(s) publiées faute de baseline historique. "
                    "Le delta n'efface toutefois plus les snapshots complets durables des autres sources."
                )
        d = summary.get("dedupe") or {}
        if d.get("duplicate_items_merged") or d.get("duplicate_uris_removed"):
            log(
                "🧹 Déduplication source: "
                f"{d.get('duplicate_items_merged', 0)} entrée(s) fusionnée(s) · "
                f"{d.get('duplicate_uris_removed', 0)} URI dupliquée(s) retirée(s)."
            )
        integrity = summary.get("dedupe_integrity") or {}
        if integrity:
            log(
                "🛡️ Intégrité déduplication: "
                f"raw={integrity.get('raw_items', 0)} → {integrity.get('materialized_items', 0)} · "
                f"cluster max={integrity.get('largest_cluster_items', 0)} entrée(s)/"
                f"{integrity.get('largest_cluster_distinct_titles', 0)} titre(s)."
            )
        ud = (summary.get("unified") or {}).get("dedupe") or {}
        if ud.get("duplicate_items_merged") or ud.get("duplicate_uris_removed"):
            log(
                "🔗 Unified: "
                f"{ud.get('input_items', 0)} → {ud.get('output_items', 0)} release(s) · "
                f"{ud.get('duplicate_items_merged', 0)} doublon(s) inter-sources fusionné(s)."
            )
        q = summary.get("quality") or {}
        if q:
            log(
                "📊 Qualité métadonnées: "
                f"version {q.get('version_pct', 0)}% · taille {q.get('size_pct', 0)}% · "
                f"date {q.get('date_pct', 0)}% · paquets {q.get('package_uri_pct', 0)}% · "
                f"modes {q.get('mode_pct', 0)}% · direct {q.get('items_with_direct_pct', 0)}% · "
                f"resolver {q.get('items_with_resolver_pct', 0)}% · "
                f"READY {q.get('ready_uri_pct', 0)}% · RUNTIME {q.get('runtime_uri_pct', 0)}%"
            )
        if not any((summary.get("changed") or {}).values()):
            log("ℹ️ Aucun changement sémantique: exports existants conservés à l'identique.")
    except JobCancelled as exc:
        cancelled = True
        caught_error = str(exc)
        logger.disable_cancel_checks()
        summary = {
            "cancelled": True,
            "cancel_reason": "user_request",
            "requested_mode": locals().get("requested_mode", mode),
            "effective_mode": effective_mode,
        }
        try:
            db.update_job_progress(
                job_id,
                stage="CANCELLED",
                stage_progress=0.0,
                detail="Annulé par l’utilisateur",
            )
        except Exception:
            pass
        try:
            source_runtime.finish_attempt(
                slug,
                status="cancelled",
                effective_mode=effective_mode,
                error="user_request",
                items=None,
                job_id=job_id,
            )
            if plugin is None or str(getattr(plugin.__class__, "domain", "game")) != "rom":
                refresh_unified_source_state(slug)
        except Exception as state_exc:
            log(f"⚠️ État d’annulation source non republié: {state_exc}")
        log("⏹️ Job annulé par l’utilisateur. Aucun export/unified supplémentaire ne sera lancé.")
    except Exception as exc:
        # v0.1.182: the failure is the verdict. A cancel landing while this handler
        # logs must not turn into a JobCancelled that skips finish_job().
        logger.disable_cancel_checks()
        caught_error = str(exc)
        from app.net import request_failure_info
        failure = request_failure_info(exc)
        summary = {"error": str(exc)}
        if failure:
            summary["failure"] = failure
            summary["error"] = failure["message"]
            caught_error = failure["message"]
            log(f"⚠️ {failure['message']}")
        try:
            db.update_job_progress(job_id, stage="ERROR", stage_progress=0.0,
                detail=failure["message"] if failure else str(exc))
        except Exception:
            pass
        try:
            source_runtime.finish_attempt(
                slug, status="failed", effective_mode=effective_mode,
                error=summary["error"], items=summary.get("items"), job_id=job_id,
            )
            if plugin is None or str(getattr(plugin.__class__, "domain", "game")) != "rom":
                refresh_unified_source_state(slug)
        except Exception as state_exc:
            log(f"⚠️ État d'échec source non republié: {state_exc}")
        log(f"❌ {exc}")
        log(traceback.format_exc())
    finally:
        # v0.1.182: past this point the work is done (or failed). Every log line below
        # used to re-check the cancel flag: a cancel arriving after the last checkpoint
        # escaped as BaseException, skipped finish_job() and left the source marked as
        # running until the next restart.
        logger.disable_cancel_checks()
        if completion is not None:
            try:
                completion(success, job_id, summary)
            except Exception as exc:
                log(f"⚠️ Post-traitement automatique: {exc}")
                log(traceback.format_exc())
                summary.setdefault("automation_error", str(exc))
        if diagnostics is not None:
            try:
                diag_summary = diagnostics.finalize(success=success, summary=summary, error=caught_error)
                summary["diagnostics"] = {
                    "schema": diag_summary.get("schema"),
                    "events": diag_summary.get("events", 0),
                    "statuses": diag_summary.get("statuses", {}),
                    "reasons": diag_summary.get("reasons", {}),
                    "download": f"/api/jobs/{job_id}/diagnostics",
                }
                log(f"🧪 Diagnostic structuré: {diag_summary.get('events', 0)} événement(s) exportable(s).")
            except Exception as diag_exc:
                log(f"⚠️ Finalisation diagnostic ignorée: {diag_exc}")
        try:
            if success:
                log("✅ Job terminé")
            elif cancelled:
                log("⏹️ Job terminé avec statut cancelled")
            # Flush pending lines before the final status is visible to the UI.
            logger.flush()
            db.finish_job(job_id, "success" if success else "cancelled" if cancelled else "failed", summary)
        except Exception:
            # A locked/full database at the very end must not keep the source marked
            # as running forever; the startup recovery will flag the job row.
            traceback.print_exc()
        finally:
            with _lock:
                _running.discard(slug)
                _admission_reason.pop(slug, None)
                _job_controls.pop(int(job_id), None)
            admission.release(f"scan:{slug}")
            if scope_token is not None:
                admission.leave_scope(scope_token)
            # Worker-pool threads are long lived, but a source job can be followed by
            # hours of inactivity. Release its SQLite handle now instead of pinning a
            # descriptor/WAL reader until the next job or process shutdown.
            db.close_thread_connections()
