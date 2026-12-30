"""Bounded operational snapshot for the admin dashboard and support bundles.

No environment dump, credentials, full catalogue, raw URLs or host network
configuration are collected. Results are cached for a short TTL so opening the
admin dashboard does not continuously scan the 24-hour activity journal.
"""
from __future__ import annotations

import os
import resource
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app import db
from app.paths import state_root

_STARTED = time.monotonic()
_STARTED_EPOCH = time.time()
_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, Any] = {"at": 0.0, "db": "", "value": None}
# 0.1.445: the overview polls every 30 s; a 15 s cache was missed by every poll.
_CACHE_SECONDS = 30.0


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _int_file(path: str) -> int | None:
    try:
        raw = Path(path).read_text(encoding="ascii").strip()
        return None if raw == "max" else max(0, int(raw))
    except (OSError, ValueError):
        return None


def _rss_bytes() -> int:
    # VmRSS is the actual current RSS. ru_maxrss is only a peak, not current RAM.
    try:
        with open("/proc/self/status", encoding="ascii") as fp:
            for line in fp:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    # On Linux ru_maxrss is in KiB. On macOS it is bytes.
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(peak * (1 if os.uname().sysname == "Darwin" else 1024))


def _process() -> dict[str, Any]:
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return {
        "rss_bytes": _rss_bytes(),
        "cpu_user_seconds": round(usage.ru_utime, 2),
        "cpu_system_seconds": round(usage.ru_stime, 2),
        "uptime_seconds": round(max(0, time.monotonic() - _STARTED)),
        "threads": threading.active_count(),
        "cgroup_memory_bytes": _int_file("/sys/fs/cgroup/memory.current"),
        "cgroup_memory_limit_bytes": _int_file("/sys/fs/cgroup/memory.max"),
        "cgroup_oom_events": _cgroup_oom_events(),
        "idle_memory_cleanup": _idle_memory_cleanup(),
        **_memory_breakdown(),
        **_memory_inventory(),
    }


def _memory_breakdown() -> dict[str, Any]:
    """0.1.445: anonymous memory and reclaimable file cache of the cgroup (``cgroup_memory_bytes``
    counts the cache too), and the memory the admission of heavy work considers available."""
    try:
        from app.services.admission import memory_reading
        reading = memory_reading()
    except Exception:
        return {}
    return {"cgroup_anon_bytes": reading.get("anonBytes"), "cgroup_file_bytes": reading.get("fileBytes"),
            "cgroup_reclaimable_bytes": reading.get("reclaimableBytes"),
            "memory_available_bytes": reading.get("availableBytes")}


def _heavy_work() -> dict[str, Any] | None:
    try:
        from app.services.admission import status
        return status()
    except Exception:
        return None


def _memory_inventory() -> dict[str, Any]:
    """0.1.445: what the idle RSS is made of: live malloc allocations versus pages kept,
    memo entries and the size of the read caches (counts only, no content)."""
    import sys
    out: dict[str, Any] = {"malloc_in_use_bytes": None, "fragmentation_estimate_bytes": None,
                           "memo_entries": None, "cache_entries": {}}
    try:
        from app.services.memory_cleanup import fragmentation_estimate_bytes, malloc_in_use_bytes
        in_use = malloc_in_use_bytes()
        out["malloc_in_use_bytes"] = in_use
        if in_use is not None:
            out["fragmentation_estimate_bytes"] = fragmentation_estimate_bytes(_rss_bytes())
    except Exception:
        pass
    try:
        from app import memo
        out["memo_entries"] = sum(int(v.get("size") or 0) for v in memo.stats().values())
    except Exception:
        pass
    caches = {"storefront_browse": ("app.services.storefront", "_BROWSE_CACHE"),
              "discovery_home": ("app.services.discovery_store", "_HOME_CACHE"),
              "rom_games": ("app.services.rom_discovery", "_GAMES_CACHE"),
              "rom_facets": ("app.services.rom_discovery", "_FACETS_CACHE"),
              "rom_families": ("app.services.rom_families", "_CACHE"),
              "media_game": ("app.services.media_cache", "_GAME_MEDIA_CACHE"),
              "media_asset_context": ("app.services.media_cache", "_ASSET_CONTEXT_CACHE"),
              "hoster_results": ("app.services.download_resolution", "_HOSTER_RESULT_CACHE")}
    for name, (module, attribute) in caches.items():
        value = getattr(sys.modules.get(module), attribute, None)
        if value is not None:
            try:
                out["cache_entries"][name] = len(value)
            except TypeError:
                pass
    admin = getattr(sys.modules.get("app.services.catalog_admin"), "_CACHE", None)
    out["cache_entries"]["identities_view_loaded"] = bool(isinstance(admin, dict) and admin.get("groups") is not None)
    return out


def _idle_memory_cleanup() -> dict[str, Any] | None:
    try:
        from app.services.memory_cleanup import idle_status
        return idle_status()
    except Exception:
        return None


def _cgroup_oom_events() -> int | None:
    try:
        with open("/sys/fs/cgroup/memory.events", encoding="ascii") as fp:
            for line in fp:
                key, _, value = line.partition(" ")
                if key == "oom_kill":
                    return int(value.strip())
    except (OSError, ValueError):
        pass
    return None


def _storage() -> dict[str, Any]:
    root = state_root()
    try:
        usage = shutil.disk_usage(root)
        disk = {"total_bytes": usage.total, "free_bytes": usage.free}
    except OSError:
        disk = {"total_bytes": None, "free_bytes": None}
    path = Path(db.DB_PATH)
    return {
        **disk,
        "db_bytes": _file_size(path),
        "db_wal_bytes": _file_size(Path(str(path) + "-wal")),
        "db_shm_bytes": _file_size(Path(str(path) + "-shm")),
    }


def snapshot(*, fresh: bool = False) -> dict[str, Any]:
    """Cheap, privacy-aware 24-hour summary. Single writer prevents stampedes.

    0.1.445: ``active`` (work running now) is read on every call, outside the cache, so a
    scan or the automatic rebuild shows up at once; the 24 h figures stay cached."""
    return {**_cached_snapshot(fresh=fresh), "active": _active()}


def _active() -> dict[str, Any] | None:
    try:
        from app.services.ops_activity import active
        return active()
    except Exception:
        return None


def _cached_snapshot(*, fresh: bool = False) -> dict[str, Any]:
    marker = str(db.DB_PATH)
    with _CACHE_LOCK:
        old = _CACHE.get("value")
        if not fresh and old is not None and _CACHE.get("db") == marker and time.monotonic() - _CACHE["at"] < _CACHE_SECONDS:
            return dict(old)
        from app.services.api_health import cached_summary
        summary = cached_summary(24, fresh=fresh)
        jobs = db.list_jobs(30)
        status_counts: dict[str, int] = {}
        for item in jobs:
            status = str(item.get("status") or "unknown")
            status_counts[status] = status_counts.get(status, 0) + 1
        # Publish booleans only, never the credential contents.
        from app.security import auth_enabled
        result = {
            "schema": "gamesourcehub-ops-v1",
            "security": {"authentication_enabled": auth_enabled()},
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "process": _process(),
            "heavyWork": _heavy_work(),
            "storage": _storage(),
            "api24h": summary,
            "recent_jobs": {
                "sample_size": len(jobs),
                "statuses": status_counts,
                "latest": [
                    {
                        "id": int(item.get("id") or 0),
                        "source": str(item.get("source_slug") or "")[:80],
                        "status": str(item.get("status") or "unknown")[:32],
                        "started_at": str(item.get("started_at") or "")[:40],
                    }
                    for item in jobs[:8]
                ],
                # 0.1.445: the same card without the hourly link-health rechecks.
                "latest_scans": _latest_scans(),
                "interrupted_since_start": _interrupted_since_start(),
            },
            "started_at": datetime.fromtimestamp(_STARTED_EPOCH, timezone.utc).isoformat(timespec="seconds"),
        }
        _CACHE.update({"at": time.monotonic(), "db": marker, "value": result})
        return dict(result)


def _latest_scans() -> list[dict[str, Any]]:
    try:
        from app.services.ops_activity import latest_scans
        return latest_scans(8)
    except Exception:
        return []


def _interrupted_since_start() -> int | None:
    try:
        from app.services.ops_activity import interrupted_since
        return interrupted_since(_STARTED_EPOCH)
    except Exception:
        return None


def recent_activity_sample(*, limit: int = 600) -> dict[str, Any]:
    """Bounded request evidence: never export raw IPs, URLs, tokens or payloads."""
    rows = db.list_client_requests(limit=max(1, min(int(limit), 2000)))
    fields = (
        "created_at", "action", "client", "client_version", "status_code",
        "duration_ms", "source", "resolver", "target_host", "final_host",
        "outcome", "readiness", "cache_status", "media_kind", "game_id",
        "game_title", "bytes_sent", "resource_bytes", "identity_source",
    )
    safe = []
    for r in rows:
        item: dict[str, Any] = {}
        for name in fields:
            v = r.get(name)
            if isinstance(v, str):
                # Domain/label fields only, NEVER free-form details or request path.
                v = v[:240].replace("\n", " ").replace("\r", " ")
            item[name] = v
        safe.append(item)
    anomalies = [
        r for r in safe if int(r.get("status_code") or 0) >= 400
        or int(r.get("duration_ms") or 0) >= 2000
        or str(r.get("readiness") or "") == "broken"
        or str(r.get("outcome") or "") in {"resolved_not_direct", "served_fallback"}
    ]
    return {
        "schema": "gamesourcehub-activity-sample-v1",
        "window": f"most recent {len(rows)} recorded requests (not all requests; rate limiting applies)",
        "anomalies": anomalies[:300],
        "anomalies_total_in_sample": len(anomalies),
        "records": safe[:200],
        "raw_ips_omitted": True,
        "urls_and_tokens_omitted": True,
    }
