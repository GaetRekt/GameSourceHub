"""24 h API health with error classes (0.1.305).

Kept outside app/db.py on purpose: the deployment guard treats any db.py change as
a schema change. This module only reads ``client_requests`` (no schema change).

- A structured 409 (stale selection, context mismatch) is a correct answer.
- 503/429 ask the client to retry (snapshot rebuild, rate limit).
- Anonymous loopback calls are administrative probes inside the container
  (``client='internal'``): listed, but removed from the client figures.
"""
from __future__ import annotations

import copy
import threading
import time
from typing import Any, Callable

from app import db

# 0.1.445: the 24 h aggregates scan the whole window. The overview (every 30 s) and the
# Clients & API page (every 30 s) share one result for at most this many seconds instead
# of recomputing it on every poll. Callers always get a copy (main.py edits host rows).
DASHBOARD_MAX_AGE = 30.0
_MEMO_LOCK = threading.Lock()
_MEMO: dict[tuple, tuple[float, Any]] = {}


def summary(hours: int = 24) -> dict[str, Any]:
    base = db.client_request_summary(hours)
    try:
        return _classified(base, hours)
    except Exception:
        # The dashboard must never fail because of the refinement: keep the 0.1.304 figures.
        return base


def _classified(base: dict[str, Any], hours: int) -> dict[str, Any]:
    if not isinstance(base, dict) or "total" not in base:
        return base
    hours = max(1, min(int(hours or 24), 24 * 365))
    with db.connect() as con:
        row = con.execute(
            """SELECT SUM(CASE WHEN client<>'internal' AND status_code>=500 AND status_code<>503 THEN 1 ELSE 0 END) AS server_errors,
                      SUM(CASE WHEN client<>'internal' AND status_code IN (429,503) THEN 1 ELSE 0 END) AS retryable,
                      SUM(CASE WHEN client<>'internal' AND status_code=409 THEN 1 ELSE 0 END) AS refusals,
                      SUM(CASE WHEN client<>'internal' AND status_code>=400 AND status_code<500 AND status_code NOT IN (409,429) THEN 1 ELSE 0 END) AS client_errors,
                      SUM(CASE WHEN client='internal' THEN 1 ELSE 0 END) AS internal_total,
                      SUM(CASE WHEN client='internal' AND status_code>=400 THEN 1 ELSE 0 END) AS internal_errors,
                      SUM(CASE WHEN client='internal' AND action='catalog_download' THEN 1 ELSE 0 END) AS internal_catalog,
                      COALESCE(SUM(CASE WHEN client='internal' AND action='catalog_download' THEN bytes_sent ELSE 0 END),0) AS internal_catalog_bytes
                 FROM client_requests WHERE created_at >= datetime('now', ?)""",
            (f"-{hours} hours",),
        ).fetchone()
        internal_actions = dict(con.execute(
            "SELECT action,COUNT(*) FROM client_requests WHERE created_at >= datetime('now', ?) AND client='internal' GROUP BY action",
            (f"-{hours} hours",)).fetchall())
    n = lambda key: int(row[key] or 0)
    out = dict(base)
    total = max(0, int(base["total"]) - n("internal_total"))
    errors = max(0, int(base["errors"]) - n("internal_errors"))
    out.update(total=total, errors=errors, error_pct=round(100.0 * errors / total, 1) if total else 0.0,
               catalog_downloads=max(0, int(base["catalog_downloads"]) - n("internal_catalog")),
               catalog_bytes=max(0, int(base["catalog_bytes"]) - n("internal_catalog_bytes")))
    out["actions"] = {k: v - int(internal_actions.get(k, 0)) for k, v in base["actions"].items() if v - int(internal_actions.get(k, 0)) > 0}
    pct = lambda value: (100.0 * value / total) if total else 0.0
    server, retryable, client_errors = n("server_errors"), n("retryable"), n("client_errors")
    score = 100.0 - pct(server) * 4.0 - pct(client_errors) * 2.0 - pct(retryable) * 1.0 \
        - float(base["media_slow_pct"]) * 1.5 - float(base["media_fallback_pct"]) * 0.5
    out.update(health_score=round(max(0.0, min(100.0, score)), 1), healthScoreVersion=2,
               server_errors=server, retryable_unavailable=retryable, business_refusals=n("refusals"),
               client_errors=client_errors, attention_errors=server + client_errors,
               internal_requests=n("internal_total"))
    return out


def _memo(name: str, hours: int, compute: Callable[[], Any], *, fresh: bool, max_age: float) -> Any:
    key = (name, str(db.DB_PATH), int(hours))
    with _MEMO_LOCK:
        kept = _MEMO.get(key)
        if not fresh and kept is not None and time.monotonic() - kept[0] < max_age:
            return copy.deepcopy(kept[1])
        value = compute()
        _MEMO[key] = (time.monotonic(), value)
        return copy.deepcopy(value)


def cached_summary(hours: int = 24, *, fresh: bool = False, max_age: float = DASHBOARD_MAX_AGE) -> dict[str, Any]:
    """``summary(hours)`` shared by the dashboards for ``max_age`` seconds."""
    return _memo("summary", hours, lambda: summary(hours), fresh=fresh, max_age=max_age)


def dashboard(hours: int = 24, *, fresh: bool = False, max_age: float = DASHBOARD_MAX_AGE) -> dict[str, Any]:
    """Summary, active clients and media hosts of the Clients & API page, shared for ``max_age``."""
    return {
        "summary": cached_summary(hours, fresh=fresh, max_age=max_age),
        "clients": _memo("clients", hours, lambda: db.client_request_clients(hours, 30), fresh=fresh, max_age=max_age),
        "mediaHosts": _memo("hosts", hours, lambda: db.client_request_media_hosts(hours, 20), fresh=fresh, max_age=max_age),
    }


def clear_cache() -> None:
    with _MEMO_LOCK:
        _MEMO.clear()
