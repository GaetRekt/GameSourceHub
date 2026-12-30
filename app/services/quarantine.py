from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from app.paths import state_root

ROOT = state_root()
QUARANTINE_DIR = ROOT / "data" / "quarantine"
MAX_ITEMS = 2000
_LOCK = threading.RLock()


def _path(slug: str) -> Path:
    QUARANTINE_DIR.mkdir(parents=True, exist_ok=True)
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in str(slug or "source"))
    return QUARANTINE_DIR / f"{safe}.json"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load(slug: str) -> list[dict[str, Any]]:
    with _LOCK:
        path = _path(slug)
        if not path.exists():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return []
    items = raw.get("urls") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    out = []
    for row in items:
        if isinstance(row, str) and row.strip():
            out.append({"url": row.strip(), "reason": "unknown", "hits": 1})
        elif isinstance(row, dict) and str(row.get("url") or "").strip():
            out.append(row)
    return out


def save(slug: str, rows: list[dict[str, Any]]) -> None:
    with _LOCK:
        path = _path(slug)
        payload = {"updated_at": _now(), "count": len(rows), "urls": rows[:MAX_ITEMS]}
        data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


def add_many(slug: str, urls: list[str], *, reason: str = "no_supported_download_uri") -> int:
    with _LOCK:
        current = {str(x.get("url")): x for x in load(slug)}
        added = 0
        for url in urls:
            url = str(url or "").strip()
            if not url:
                continue
            if url in current:
                current[url]["hits"] = int(current[url].get("hits") or 1) + 1
                current[url]["reason"] = reason
                current[url]["last_seen"] = _now()
            else:
                current[url] = {"url": url, "reason": reason, "hits": 1, "first_seen": _now(), "last_seen": _now()}
                added += 1
        save(slug, list(current.values()))
        return added



def peek_urls(slug: str, limit: int = 80) -> list[str]:
    """Return queued URLs without removing them.

    Scrapers should only discard a quarantined URL after a successful replay. This
    prevents an interrupted process from losing pending retries.
    """
    rows = load(slug)
    if not rows:
        return []
    taken = rows[: max(1, int(limit))]
    return [str(x.get("url")) for x in taken if x.get("url")]

def pop_urls(slug: str, limit: int = 80) -> list[str]:
    with _LOCK:
        rows = load(slug)
        if not rows:
            return []
        taken = rows[: max(1, int(limit))]
        rest = rows[len(taken) :]
        save(slug, rest)
        return [str(x.get("url")) for x in taken if x.get("url")]


def discard(slug: str, urls: list[str]) -> None:
    drop = {str(u).strip() for u in urls if str(u).strip()}
    if not drop:
        return
    with _LOCK:
        save(slug, [row for row in load(slug) if str(row.get("url") or "").strip() not in drop])


def count(slug: str) -> int:
    return len(load(slug))
