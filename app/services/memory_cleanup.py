"""Return unused allocator pages after large catalogue operations, best effort."""
from __future__ import annotations

import gc
import os
import sys
import threading
import time


def release_unused_memory() -> dict:
    # This never evicts persistent caches or live objects. glibc may keep freed
    # pages in thread arenas after a multi-gigabyte pass; GC alone cannot return
    # those pages to the OS. Unsupported allocators simply skip trimming.
    from app.services.ops_observability import _rss_bytes
    before = _rss_bytes()
    collected = gc.collect()
    trimmed = False
    if sys.platform.startswith("linux") and os.getenv("GSH_MEMORY_TRIM", "1").casefold() not in {"0", "false", "no", "off"}:
        try:
            import ctypes
            trim = ctypes.CDLL(None).malloc_trim
            trim.argtypes = [ctypes.c_size_t]
            trim.restype = ctypes.c_int
            trimmed = bool(trim(0))
        except (OSError, AttributeError, TypeError):
            pass
    after = _rss_bytes()
    return {"rss_before_bytes": before, "rss_after_bytes": after,
            "released_bytes": max(0, before - after), "gc_collected": collected,
            "allocator_trimmed": trimmed}


# ---------------------------------------------------------------------------
# 0.1.394: idle clean-up. On 28 November 2026 the production process held 3.4 GiB five
# hours after its start, with nothing running: an enrichment, a refused snapshot build
# and two background rebuilds had each left several hundred MiB of freed pages that no
# clean-up ever returned. Each known place now gives its memory back; this watch is the
# safety net for the ones nobody thought of. It runs gc + malloc_trim, only above a
# threshold, and never while a build, an enrichment or a job runs. The only thing it drops
# is the console's Identités view when nobody has used it for 20 minutes (one to two GiB,
# rebuilt at the next visit); no cache that serves the clients is touched.
_IDLE: dict = {"thread": None, "stop": threading.Event(), "last": None, "passes": 0}
_IDLE_INTERVAL = 300.0
_IDLE_QUIET_AFTER_SMALL_GAIN = 1800.0
# 0.1.445: consecutive clean-ups that free little wait twice as long each time (30 min,
# 1 h, 2 h ... 12 h); anything that runs (build, job, enrichment) starts again from 30 min.
# Production held 1.6 GiB idle and each 30-minute pass gave back 25 MB, for a full gc.
_IDLE_QUIET_MAX = 12 * 3600.0
_SMALL_GAIN_BYTES = 64 << 20
# Below this much memory not held by malloc (RSS minus allocated bytes), what the process
# holds is live: a clean-up has nothing to give back.
_FRAGMENTATION_FLOOR = 128 << 20


def malloc_in_use_bytes() -> int | None:
    """Bytes allocated through glibc malloc (mallinfo2: uordblks + hblkhd), else None."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        import ctypes

        class _MallInfo2(ctypes.Structure):
            _fields_ = [(name, ctypes.c_size_t) for name in (
                "arena", "ordblks", "smblks", "hblks", "hblkhd", "usmblks", "fsmblks", "uordblks", "fordblks", "keepcost")]
        call = ctypes.CDLL(None).mallinfo2
        call.argtypes = []
        call.restype = _MallInfo2
        info = call()
        return int(info.uordblks) + int(info.hblkhd)
    except (OSError, AttributeError, TypeError, ValueError):
        return None


def fragmentation_estimate_bytes(rss: int | None = None) -> int | None:
    """RSS not explained by live malloc allocations (freed pages kept, code, mappings)."""
    in_use = malloc_in_use_bytes()
    if in_use is None:
        return None
    if rss is None:
        from app.services.ops_observability import _rss_bytes
        rss = _rss_bytes()
    return max(0, int(rss) - in_use)


def idle_threshold_bytes() -> int:
    """RSS above which an idle server gives memory back (GSH_MEMORY_IDLE_TRIM_MIB, 0 = off)."""
    try:
        return max(0, int(os.getenv("GSH_MEMORY_IDLE_TRIM_MIB", "1024"))) << 20
    except ValueError:
        return 1024 << 20


def _busy() -> bool:
    """True while something large runs: its memory is in use and a full gc would only slow it."""
    try:
        from app.services import rom_discovery, rom_identity
        from app.services.exporter import unified_build_in_progress
        if rom_discovery._LOCK.locked() or rom_identity._LOCK.locked() or unified_build_in_progress():
            return True
        from app.services.job_activity import any_active_job
        return any_active_job(20)
    except Exception:
        return True  # unknown state: do nothing


def _drop_idle_views() -> bool:
    """Views kept only for the console and unused for a while (see catalog_admin.evict_if_idle)."""
    try:
        from app.services import catalog_admin
        return bool(catalog_admin.evict_if_idle())
    except Exception:
        return False


def _job_marker() -> tuple | None:
    try:
        from app.services.job_activity import newest_job_marker
        return newest_job_marker()
    except Exception:
        return None


def idle_trim_once(*, now: float | None = None) -> dict | None:
    """One watch tick; returns the clean-up result when one ran."""
    threshold = idle_threshold_bytes()
    if not threshold:
        return None
    from app.services.ops_observability import _rss_bytes
    now = time.monotonic() if now is None else now
    if _drop_idle_views():
        _IDLE["views_dropped"] = int(_IDLE.get("views_dropped") or 0) + 1
        _IDLE["pending"] = True  # its memory is still to be given back, now or at the next tick
    pending = bool(_IDLE.get("pending"))
    last = _IDLE.get("last")
    rss = None
    if not pending:
        rss = _rss_bytes()
        if rss < threshold:
            return None
    if _busy():
        _IDLE["small_streak"] = 0  # something runs: its memory is worth a look afterwards
        return None
    marker = _job_marker()
    # Work seen only through what it left: a job that started and ended between two ticks
    # (newest job changed) or memory grown since the last clean-up. Its freed memory is
    # worth a look now, not after the long quiet period of an unchanged process.
    grew = bool(rss is not None and last and last.get("rss_after_bytes")
                and rss - int(last["rss_after_bytes"]) > _SMALL_GAIN_BYTES)
    new_work = marker is not None and _IDLE.get("job_marker") is not None and marker != _IDLE.get("job_marker")
    if grew or new_work:
        _IDLE["small_streak"] = 0
    streak = max(1, int(_IDLE.get("small_streak") or 1))
    quiet = min(_IDLE_QUIET_MAX, _IDLE_QUIET_AFTER_SMALL_GAIN * (2 ** (streak - 1)))
    if not pending and not (grew or new_work) and last and last.get("released_bytes", 0) < _SMALL_GAIN_BYTES and now - last.get("monotonic", 0) < quiet:
        return None  # what is held is in use: do not repeat a clean-up that frees nothing
    if not pending:
        fragmented = fragmentation_estimate_bytes(rss)
        if fragmented is not None and fragmented < _FRAGMENTATION_FLOOR:
            _IDLE["skipped_live"] = int(_IDLE.get("skipped_live") or 0) + 1
            return None  # 0.1.445: live objects, nothing for gc + malloc_trim to give back
    _IDLE["pending"] = False
    _IDLE["job_marker"] = marker
    result = release_unused_memory()
    result.update(monotonic=now, at=time.time())
    _IDLE["last"] = result
    _IDLE["passes"] += 1
    _IDLE["small_streak"] = (int(_IDLE.get("small_streak") or 0) + 1) if result.get("released_bytes", 0) < _SMALL_GAIN_BYTES else 0
    return result


def idle_status() -> dict:
    last = _IDLE.get("last") or {}
    return {"enabled": bool(idle_threshold_bytes()), "threshold_bytes": idle_threshold_bytes(),
            "passes": _IDLE["passes"], "views_dropped": int(_IDLE.get("views_dropped") or 0), "last_at": last.get("at"),
            "last_released_bytes": last.get("released_bytes"), "last_rss_after_bytes": last.get("rss_after_bytes"),
            "skipped_live": int(_IDLE.get("skipped_live") or 0), "small_gain_streak": int(_IDLE.get("small_streak") or 0)}


def start_idle_trim(interval: float = _IDLE_INTERVAL) -> bool:
    if os.getenv("PYTEST_CURRENT_TEST") or not idle_threshold_bytes():
        return False
    thread = _IDLE.get("thread")
    if thread is not None and thread.is_alive():
        return False
    _IDLE["stop"].clear()

    def loop() -> None:
        while not _IDLE["stop"].wait(interval):
            try:
                idle_trim_once()
            except Exception:
                pass

    _IDLE["thread"] = threading.Thread(target=loop, name="gsh-idle-memory", daemon=True)
    _IDLE["thread"].start()
    return True


def stop_idle_trim() -> None:
    _IDLE["stop"].set()
