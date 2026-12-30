"""Admission of heavy work inside the container (0.1.445).

On 19 December 2026 two scans started while a PC rebuild ran and the container went past
its 5 GiB limit; on 11 December a scan ran next to the download-index build. Each heavy job
had its own guard, none saw the others. This module is the one place that decides whether a
heavy job may start now:

* ``memory_reading()`` / ``available_bytes()``: memory the container can still use. The
  cgroup counts its file cache in ``memory.current``; clean file pages are given back by the
  kernel before it kills anything, so they are not « used ». The result stays bounded by the
  host's ``MemAvailable`` (the VM can be short too). Outside a container: ``MemAvailable``.
* ``active()``: the heavy work running now, read from the modules' own state (build locks,
  publish job, download-index thread) plus the holds registered here (admitted scans,
  Chromium browsers).
* ``decide(kind)``: admitted, or deferred with a reason. A job is never refused when nothing
  else heavy runs (an estimate must not starve the server); it is deferred when a conflicting
  job runs, or when other heavy work runs and memory is short.
* ``acquire(kind, name)``: decide and, when admitted, register the hold atomically, so two
  queued jobs cannot both be admitted on the same free memory.
* ``wait(kind, …)``: wait until admitted, cancellable, with a ceiling.
* ``big_build(name)``: the PC rebuild and the ROM rebuild (a 2.5 GiB child process) never
  run together.
* 0.1.454: a job admitted less than ``GSH_ADMISSION_RAMP_SECONDS`` ago (600 by default, 0 =
  off) has not taken its memory yet; its need is subtracted from the reading
  (``Decision.promisedBytes``), so two scans are not admitted on the same free memory.

Nothing here kills or interrupts a job that already runs. ``GSH_ADMISSION=0`` turns every
check off (previous behaviour).
"""
from __future__ import annotations

import itertools
import os
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

CGROUP_ROOT = "/sys/fs/cgroup"
MEMINFO = "/proc/meminfo"
MIB = 1 << 20
_UNLIMITED = 1 << 60

# Memory a job is expected to add when it starts (MiB), overridable with
# GSH_ADMISSION_<KIND>_MB. Peaks measured on production data where known: PC rebuild
# 2.1–3.8 GiB above idle, ROM child 2.5 GiB, a Full scan of a large source ~1 GiB of items.
DEFAULT_NEED_MB = {
    "scan_incremental": 512,
    "scan_full": 1536,
    "pc_build": 2048,
    "rom_build": 2560,
    "rom_snapshot": 1024,
    "download_index": 512,
    "publish": 2048,
    "browser": 768,
}

# Heavy work that must not be running when a job of this kind starts, whatever the memory.
CONFLICTS = {
    "scan": frozenset({"pc_build", "rom_build", "rom_snapshot", "download_index", "publish"}),
    "pc_build": frozenset({"rom_build"}),
    "rom_build": frozenset({"pc_build"}),
    "rom_snapshot": frozenset({"pc_build", "rom_build"}),
    "publish": frozenset({"pc_build", "rom_build", "rom_snapshot", "rom_identity", "scan", "pc_batch_pending",
                          "rom_batch_pending"}),
    "download_index": frozenset(),
    "browser": frozenset(),
}

# Activities that only matter for ordering, not for memory.
_NOT_MEMORY = frozenset({"pc_batch_pending", "rom_batch_pending"})

# French labels of the reasons; the console translates them (static/i18n_en.js).
LABELS = {
    "pc_build": "reconstruction du catalogue PC en cours",
    "rom_build": "reconstruction du catalogue ROM en cours",
    "rom_snapshot": "préparation du catalogue ROM en cours",
    "rom_identity": "enrichissement des jeux console en cours",
    "download_index": "préparation de l’index des téléchargements en cours",
    "publish": "publication en cours",
    "pc_batch_pending": "reconstruction du catalogue PC en attente",
    "rom_batch_pending": "reconstruction du catalogue consoles en attente",
    "scan": "scan en cours",
    "catalog_admin": "vue Identités en préparation",
    "browser": "navigateur du serveur en cours d’utilisation",
    "memory": "mémoire insuffisante",
}


def enabled() -> bool:
    return os.getenv("GSH_ADMISSION", "1").strip().casefold() not in {"0", "false", "no", "off"}


def _env_mb(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.getenv(name, str(default))))
    except ValueError:
        return float(default)


def need_bytes(kind: str) -> int:
    default = DEFAULT_NEED_MB.get(kind, 512)
    return int(_env_mb(f"GSH_ADMISSION_{kind.upper()}_MB", default) * MIB)


def reserve_bytes() -> int:
    """Kept free on top of a job's need (dirty pages, the request workers, estimate errors)."""
    return int(_env_mb("GSH_ADMISSION_RESERVE_MB", 512) * MIB)


def family(kind: str) -> str:
    return "scan" if kind.startswith("scan") else kind


# ---------------------------------------------------------------------------- memory

def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None


def _read_int(path: Path) -> int | None:
    raw = _read_text(path)
    if raw is None or not raw.isdigit():
        return None
    return int(raw)


def _read_stat(path: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    raw = _read_text(path)
    for line in (raw or "").splitlines():
        key, _, value = line.partition(" ")
        if value.strip().isdigit():
            out[key] = int(value.strip())
    return out


def _mem_available(meminfo: Path) -> int | None:
    raw = _read_text(meminfo)
    for line in (raw or "").splitlines():
        if line.startswith("MemAvailable:"):
            try:
                return int(line.split()[1]) * 1024
            except (IndexError, ValueError):
                return None
    return None


def memory_reading(cgroup_root: str | os.PathLike | None = None, meminfo: str | os.PathLike | None = None) -> dict[str, Any]:
    """What the container uses and can still use, in bytes (``None`` when unknown).

    cgroup v2: ``used = memory.current − clean file cache`` where the clean file cache is
    ``active_file + inactive_file − file_dirty − file_writeback`` (shmem is on the anon
    lists, so it stays counted). ``room = memory.max − used``. cgroup v1 reads the
    equivalent ``total_*`` counters. ``availableBytes`` is ``min(room, MemAvailable)``.
    """
    root = Path(cgroup_root or CGROUP_ROOT)
    info = Path(meminfo or MEMINFO)
    reading: dict[str, Any] = {
        "source": "unknown", "limitBytes": None, "currentBytes": None, "anonBytes": None,
        "fileBytes": None, "reclaimableBytes": None, "usedBytes": None, "roomBytes": None,
        "memAvailableBytes": _mem_available(info), "availableBytes": None,
    }
    limit = current = None
    stat: dict[str, int] = {}
    if (root / "memory.current").exists() or (root / "memory.max").exists():
        raw_limit = _read_text(root / "memory.max")
        limit = int(raw_limit) if raw_limit and raw_limit.isdigit() and int(raw_limit) < _UNLIMITED else None
        current = _read_int(root / "memory.current")
        stat = _read_stat(root / "memory.stat")
        if current is not None:
            reading["source"] = "cgroup2"
            clean = (stat.get("active_file", 0) + stat.get("inactive_file", 0)
                     - stat.get("file_dirty", 0) - stat.get("file_writeback", 0))
            reading.update(anonBytes=stat.get("anon"), fileBytes=stat.get("file"))
    else:
        v1 = root / "memory"
        current = _read_int(v1 / "memory.usage_in_bytes")
        raw_limit = _read_int(v1 / "memory.limit_in_bytes")
        limit = raw_limit if raw_limit is not None and raw_limit < _UNLIMITED else None
        stat = _read_stat(v1 / "memory.stat")
        if current is not None:
            reading["source"] = "cgroup1"
            clean = (stat.get("total_active_file", stat.get("active_file", 0))
                     + stat.get("total_inactive_file", stat.get("inactive_file", 0))
                     - stat.get("total_dirty", stat.get("dirty", 0))
                     - stat.get("total_writeback", stat.get("writeback", 0)))
            reading.update(anonBytes=stat.get("total_rss", stat.get("rss")), fileBytes=stat.get("total_cache", stat.get("cache")))
    if current is not None:
        clean = max(0, min(int(clean), current))
        used = current - clean
        reading.update(currentBytes=current, reclaimableBytes=clean, usedBytes=used)
        if limit is not None:
            reading.update(limitBytes=limit, roomBytes=max(0, limit - used))
    elif reading["memAvailableBytes"] is not None:
        reading["source"] = "host"
    candidates = [v for v in (reading["roomBytes"], reading["memAvailableBytes"]) if v is not None]
    reading["availableBytes"] = min(candidates) if candidates else None
    return reading


def available_bytes(cgroup_root: str | os.PathLike | None = None, meminfo: str | os.PathLike | None = None) -> int:
    """Memory this process can still use; 0 when unknown (same contract as before 0.1.445)."""
    value = memory_reading(cgroup_root, meminfo)["availableBytes"]
    return int(value or 0)


# ----------------------------------------------------------------------- activities

_LOCK = threading.RLock()
_HOLDS: dict[str, dict[str, Any]] = {}
_WAITING: dict[str, dict[str, Any]] = {}
_LAST: dict[str, dict[str, Any]] = {}
_COUNTER = itertools.count(1)
# Waiting uses these (tests replace them: no real pause).
_sleep = time.sleep
_clock = time.monotonic
# Wall clock of the holds' ``since`` (tests replace it to age a hold).
_now = time.time


def _loaded(name: str):
    """A module only when it is already imported: one never loaded runs nothing."""
    return sys.modules.get(f"app.services.{name}")


def _indicators() -> dict[str, str]:
    """Heavy work visible through the modules' own state: {name: category}."""
    probes = {
        "pc_build": lambda m: m.unified_build_in_progress(),
        "rom_build": lambda m: m._BUILD_LOCK.locked(),
        "rom_snapshot": lambda m: m._LOCK.locked() or (m._BACKGROUND is not None and m._BACKGROUND.is_alive()),
        "rom_identity": lambda m: m._LOCK.locked(),
        "download_index": lambda m: bool(m._PREPARE_STATE.get("running")),
        "publish": lambda m: m.active_publish_job() is not None,
        "pc_batch_pending": lambda m: bool(m._pc_batch_dirty),
        "rom_batch_pending": lambda m: bool(m._rom_batch_dirty),
        "catalog_admin": lambda m: m._BUILD_LOCK.locked(),
    }
    modules = {"pc_build": "exporter", "rom_build": "rom_exporter", "rom_snapshot": "rom_discovery",
               "rom_identity": "rom_identity", "download_index": "store_downloads", "publish": "publish_jobs",
               "pc_batch_pending": "runner", "rom_batch_pending": "runner", "catalog_admin": "catalog_admin"}
    out: dict[str, str] = {}
    for name, probe in probes.items():
        module = _loaded(modules[name])
        if module is None:
            continue
        try:
            if probe(module):
                out[name] = name
        except Exception:
            pass  # unreadable state: not counted
    return out


def active() -> dict[str, str]:
    """Heavy work running now: {name: category}. Holds are named ``scan:<slug>``, ``browser:…``."""
    found = _indicators()
    with _LOCK:
        for name, hold in _HOLDS.items():
            found[name] = hold["category"]
    big = _BIG.get("name")
    if big:
        found.setdefault(big, big)
    return found


@dataclass
class Decision:
    kind: str
    admitted: bool
    reason: str | None = None
    conflicts: list[str] = field(default_factory=list)
    others: list[str] = field(default_factory=list)
    availableBytes: int | None = None
    requiredBytes: int | None = None
    at: float = field(default_factory=time.time)
    # Memory the jobs admitted a moment ago will still take (0.1.454, SP-07).
    promisedBytes: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "admitted": self.admitted, "reason": self.reason,
                "conflicts": list(self.conflicts), "others": list(self.others),
                "availableBytes": self.availableBytes, "requiredBytes": self.requiredBytes,
                "promisedBytes": self.promisedBytes,
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.at))}

    @property
    def code(self) -> str:
        """Short language-neutral code (``heavy_work:pc_build``, ``memory``)."""
        if self.admitted:
            return "admitted"
        if self.reason == "memory":
            return "memory"
        return f"heavy_work:{self.reason}"

    def detail(self) -> str:
        """French text shown in the console while a job waits (English in i18n_en.js)."""
        if self.admitted:
            return ""
        if self.reason == "memory":
            free = max(0, (self.availableBytes or 0) - (self.promisedBytes or 0))
            return (f"En attente avant de démarrer : mémoire insuffisante "
                    f"({free / (1 << 30):.1f} Gio disponibles, "
                    f"{(self.requiredBytes or 0) / (1 << 30):.1f} Gio requis)")
        return "En attente avant de démarrer : " + LABELS.get(str(self.reason), str(self.reason))


def decide(kind: str, *, ignore: Iterable[str] = (), reading: dict[str, Any] | None = None,
           activities: dict[str, str] | None = None) -> Decision:
    """May a job of ``kind`` start now? Pure apart from reading the current state.

    ``ignore``: names or categories not to count (a job's own hold, or the PC build that
    starts the download index at its very end). The names of the job this thread works for
    (``acting_for``) are never counted either: a scan's own hold does not defer the work the
    scan itself starts (its browser, the download index after its rebuild)."""
    if not enabled():
        return Decision(kind, True, reason="disabled")
    ignored = set(ignore) | set(own_names())
    running = activities if activities is not None else active()
    running = {n: c for n, c in running.items() if n not in ignored and c not in ignored}
    blocked = CONFLICTS.get(family(kind), frozenset())
    conflicts = sorted(n for n, c in running.items() if c in blocked)
    others = sorted(n for n, c in running.items() if c not in _NOT_MEMORY)
    if conflicts:
        first = running[conflicts[0]]
        return _remember(Decision(kind, False, reason=first, conflicts=conflicts, others=others))
    if not others:
        return _remember(Decision(kind, True, reason="alone"))
    required = need_bytes(kind) + reserve_bytes()
    reading = reading if reading is not None else memory_reading()
    available = reading.get("availableBytes")
    if available is None or _env_mb("GSH_ADMISSION_MEMORY", 1) == 0:
        return _remember(Decision(kind, True, reason="memory_unknown", others=others, requiredBytes=required))
    promised = _promised_bytes(running)
    if int(available) - promised < required:
        return _remember(Decision(kind, False, reason="memory", others=others, availableBytes=int(available),
                                  requiredBytes=required, promisedBytes=promised))
    return _remember(Decision(kind, True, reason="memory_ok", others=others, availableBytes=int(available),
                              requiredBytes=required, promisedBytes=promised))


def ramp_seconds() -> float:
    """How long a newly admitted job counts as still growing (GSH_ADMISSION_RAMP_SECONDS)."""
    return _env_mb("GSH_ADMISSION_RAMP_SECONDS", 600)


def _promised_bytes(running: dict[str, str]) -> int:
    """0.1.454 (SP-07): memory the holds admitted less than ``ramp_seconds()`` ago have not
    taken yet. A scan admitted on the free memory starts small and grows for minutes; a
    second scan admitted on the same reading a few seconds later went past the limit
    together with it. ``running`` is already without the ignored holds."""
    ramp = ramp_seconds()
    if ramp <= 0:
        return 0
    now = _now()
    total = 0
    with _LOCK:
        for name, held in _HOLDS.items():
            if name not in running or running[name] in _NOT_MEMORY:
                continue
            if now - float(held.get("since") or 0) < ramp:
                total += need_bytes(str(held.get("kind") or ""))
    return total


def _remember(decision: Decision) -> Decision:
    if not decision.admitted:
        with _LOCK:
            _LAST[decision.kind] = decision.to_dict()
    return decision


def last_deferral(kind: str) -> dict[str, Any] | None:
    with _LOCK:
        value = _LAST.get(kind)
        return dict(value) if value else None


# ------------------------------------------------------------------ acting for a job

_SCOPE = threading.local()


def own_names() -> tuple[str, ...]:
    """Holds of the job this thread works for (``acting_for``)."""
    return tuple(getattr(_SCOPE, "names", ()) or ())


def own_cancel_check() -> Callable[[], None] | None:
    return getattr(_SCOPE, "cancel_check", None)


def enter_scope(*names: str, cancel_check: Callable[[], None] | None = None) -> tuple[Any, Any]:
    """Mark this thread as working for the job holding ``names`` (see ``acting_for``).
    Returns the token ``leave_scope`` needs to restore the previous scope."""
    token = (getattr(_SCOPE, "names", ()), getattr(_SCOPE, "cancel_check", None))
    _SCOPE.names = tuple(token[0] or ()) + tuple(n for n in names if n)
    if cancel_check is not None:
        _SCOPE.cancel_check = cancel_check
    return token


def leave_scope(token: tuple[Any, Any]) -> None:
    _SCOPE.names, _SCOPE.cancel_check = token


@contextmanager
def acting_for(*names: str, cancel_check: Callable[[], None] | None = None):
    """Work done on this thread for a job that already holds ``names`` (0.1.445 review):
    ``decide`` does not count those holds, and ``big_build`` checks ``cancel_check`` while
    it waits, so a cancelled job does not wait hours for another rebuild."""
    token = enter_scope(*names, cancel_check=cancel_check)
    try:
        yield
    finally:
        leave_scope(token)


# ----------------------------------------------------------------------------- holds

def acquire(kind: str, name: str, *, ignore: Iterable[str] = ()) -> Decision:
    """Decide and, when admitted, register ``name`` as running (one atomic step)."""
    with _LOCK:
        decision = decide(kind, ignore=tuple(ignore) + (name,))
        if decision.admitted:
            _HOLDS[name] = {"category": family(kind), "kind": kind, "since": _now()}
        return decision


def hold(kind: str, name: str) -> None:
    """Register work that runs whatever the decision (a forced start, a browser)."""
    with _LOCK:
        _HOLDS[name] = {"category": family(kind), "kind": kind, "since": _now()}


def release(name: str) -> None:
    with _LOCK:
        _HOLDS.pop(name, None)


def unique_name(prefix: str) -> str:
    return f"{prefix}#{next(_COUNTER)}"


def wait(kind: str, name: str, *, cancel_check: Callable[[], None] | None = None,
         on_wait: Callable[[Decision], None] | None = None, poll: float | None = None,
         max_wait: float | None = None, sleep: Callable[[float], None] | None = None,
         clock: Callable[[], float] | None = None, ignore: Iterable[str] = ()) -> tuple[Decision, float]:
    """Wait until ``kind`` is admitted, then hold ``name``. Returns (decision, seconds waited).

    ``on_wait`` is called with each new deferral reason. ``cancel_check`` raises to stop.
    After ``max_wait`` seconds (GSH_ADMISSION_MAX_WAIT_MINUTES, 0 = none) the job starts
    anyway, as before 0.1.445, with the reason ``max_wait``."""
    sleep = sleep or _sleep
    clock = clock or _clock
    poll = poll if poll is not None else max(1.0, _env_mb("GSH_ADMISSION_POLL_SECONDS", 5))
    if max_wait is None:
        max_wait = _env_mb("GSH_ADMISSION_MAX_WAIT_MINUTES", 480) * 60
    started = clock()
    last_reason = None
    try:
        while True:
            if cancel_check is not None:
                cancel_check()
            decision = acquire(kind, name, ignore=ignore)
            if decision.admitted:
                return decision, clock() - started
            with _LOCK:
                _WAITING[name] = {"kind": kind, "since": started, "reason": decision.code, "detail": decision.detail()}
            if decision.code != last_reason:
                last_reason = decision.code
                if on_wait is not None:
                    on_wait(decision)
            if max_wait and clock() - started >= max_wait:
                hold(kind, name)
                forced = Decision(kind, True, reason="max_wait", conflicts=decision.conflicts, others=decision.others,
                                  availableBytes=decision.availableBytes, requiredBytes=decision.requiredBytes)
                return forced, clock() - started
            sleep(poll)
    finally:
        with _LOCK:
            _WAITING.pop(name, None)


# ----------------------------------------------------------------------- big builds

_BIG_COND = threading.Condition(threading.Lock())
_BIG: dict[str, Any] = {"name": None, "thread": None, "depth": 0, "since": None, "waiting": 0}


class BigBuildBusy(RuntimeError):
    def __init__(self, running: str):
        self.running = running
        super().__init__(f"heavy_work:{running}")


_BIG_POLL = 5.0  # seconds between two cancellation checks while a build waits


@contextmanager
def big_build(name: str, *, wait: bool = True, on_wait: Callable[[str], None] | None = None,
              poll: float | None = None, cancel_check: Callable[[], None] | None = None):
    """The PC rebuild and the ROM rebuild one at a time (reentrant in one thread).

    Taken before the build's own lock, so a build waiting here holds nothing. ``wait=False``
    raises ``BigBuildBusy`` instead of waiting (requests that must answer at once).
    ``cancel_check`` (default: the one of ``acting_for``) is called at each poll while the
    build waits; whatever it raises stops the wait."""
    if not enabled():
        yield
        return
    if cancel_check is None:
        cancel_check = own_cancel_check()
    poll = _BIG_POLL if poll is None else poll
    me = threading.get_ident()
    running = None
    with _BIG_COND:
        if _BIG["thread"] == me:
            _BIG["depth"] += 1
        elif _BIG["thread"] is None:
            _BIG.update(name=name, thread=me, depth=1, since=time.time())
        else:
            running = str(_BIG["name"])
    if running is not None:
        if not wait:
            raise BigBuildBusy(running)
        if on_wait is not None:
            on_wait(running)
        with _BIG_COND:
            _BIG["waiting"] += 1
            try:
                while _BIG["thread"] is not None:
                    if cancel_check is not None:
                        cancel_check()
                    _BIG_COND.wait(poll)
                _BIG.update(name=name, thread=me, depth=1, since=time.time())
            finally:
                _BIG["waiting"] -= 1
    try:
        yield
    finally:
        with _BIG_COND:
            _BIG["depth"] -= 1
            if _BIG["depth"] <= 0:
                _BIG.update(name=None, thread=None, depth=0, since=None)
                _BIG_COND.notify_all()


def big_build_running() -> str | None:
    with _BIG_COND:
        return _BIG["name"]


# ---------------------------------------------------------------------------- status

def status() -> dict[str, Any]:
    """Additive block for /api/ops/overview and the runner status."""
    reading = memory_reading()
    with _LOCK:
        holds = [{"name": n, "kind": h["kind"],
                  "since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(h["since"]))} for n, h in sorted(_HOLDS.items())]
        waiting = [{"name": n, "kind": w["kind"], "reason": w["reason"], "detail": w["detail"]}
                   for n, w in sorted(_WAITING.items())]
        last = {k: dict(v) for k, v in _LAST.items()}
    with _BIG_COND:
        big = {"name": _BIG["name"], "waiting": _BIG["waiting"],
               "since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(_BIG["since"])) if _BIG["since"] else None}
    try:
        from app.services import browser_slots
        browsers = browser_slots.status()
    except Exception:
        browsers = None
    return {"enabled": enabled(), "memory": reading, "reserveBytes": reserve_bytes(),
            "active": sorted(active()), "holds": holds, "waiting": waiting, "bigBuild": big,
            "lastDeferrals": last, "browsers": browsers}
