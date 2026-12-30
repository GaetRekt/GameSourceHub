from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any
from app.paths import state_root

ROOT = state_root()
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "app.db"
_lock = threading.RLock()
_local = threading.local()
_MAX_CACHED_CONNECTIONS = 4
_initialized: set[tuple[str, tuple[int, int] | None]] = set()
_identity_generation = 0


class _ThreadConnectionCache(dict):
    """Per-thread SQLite cache that closes connections when the thread exits.

    ``threading.local`` drops a thread's values when that thread terminates, but a
    plain dict merely decrefs the sqlite connections.  Python 3.13 now warns when a
    connection reaches GC without an explicit ``close()``, and short-lived FastAPI /
    background threads made those warnings visible during long test or admin runs.
    Keep the hot-path cache, but make its ownership deterministic.
    """

    def close_all(self) -> None:
        for conn, _ident in list(self.values()):
            try:
                conn.close()
            except Exception:
                pass
        self.clear()

    def __del__(self):  # pragma: no cover - exercised by thread teardown / GC
        try:
            self.close_all()
        except Exception:
            pass


def _file_identity(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _open_connection(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA temp_store=MEMORY")
    # ``synchronous`` is a per-connection setting. v0.1.119 only applied NORMAL on the
    # init_db() connection, so every other commit (job logs, thousands of identity
    # binding upserts per pass) ran with FULL = one fsync each. WAL + NORMAL cannot
    # corrupt the database; at worst the last commits before a power cut are lost.
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def connect():
    """Return this thread's cached connection to ``DB_PATH``.

    Every helper below uses ``with connect() as db:`` (transaction scope only; the
    sqlite3 context manager never closes). v0.1.119 opened a brand-new connection
    plus three PRAGMAs on every call and relied on garbage collection to close it,
    which costs ~0.5 ms per call — thousands of times per identity pass — and leaks
    file handles on interpreters without refcounting. Connections are now cached
    per thread and per database file; a replaced/deleted file gets a new connection.
    """
    path = str(DB_PATH)
    ident = _file_identity(path)
    cache = getattr(_local, "conns", None)
    if cache is None:
        cache = _local.conns = _ThreadConnectionCache()
    entry = cache.get(path)
    if entry is not None and ident is not None and entry[1] == ident:
        return entry[0]
    if entry is not None:
        cache.pop(path, None)
        _close_quietly(entry[0])
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = _open_connection(path)
    ident = _file_identity(path)
    needs_schema = (path, ident) not in _initialized
    if not needs_schema:
        # Inode numbers are recycled: a deleted then recreated database can present
        # the same (dev, inode) pair, so double-check that the schema really exists.
        present = conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN "
            "('source_config','app_config','jobs','job_logs','identity_bindings','identity_reviews','schedules','client_requests')"
        ).fetchone()[0]
        needs_schema = int(present or 0) < 8
    if needs_schema:
        # A fresh/replaced database file (first start, deleted DB, test sandbox) gets
        # its schema before the first query instead of failing with "no such table".
        try:
            with _lock:
                _create_schema(conn)
            _initialized.add((path, ident))
        except Exception:
            _close_quietly(conn)
            raise
    cache[path] = (conn, ident)
    while len(cache) > _MAX_CACHED_CONNECTIONS:
        oldest = next(iter(cache))
        _close_quietly(cache.pop(oldest)[0])
    return conn


def _close_quietly(conn: sqlite3.Connection) -> None:
    try:
        conn.close()
    except Exception:
        pass


def close_thread_connections() -> None:
    cache = getattr(_local, "conns", None)
    if cache is None:
        return
    if isinstance(cache, _ThreadConnectionCache):
        cache.close_all()
        return
    for conn, _ident in list(cache.values()):
        _close_quietly(conn)
    cache.clear()


def identity_state_version() -> tuple[str, tuple[int, int] | None, int]:
    """Cheap change token for identity bindings/reviews (catalog-admin cache key)."""
    path = str(DB_PATH)
    connect()  # materialize the file first so its identity does not flip None -> inode
    return (path, _file_identity(path), _identity_generation)


def _bump_identity_generation() -> None:
    global _identity_generation
    _identity_generation += 1


def _ensure_column(db: sqlite3.Connection, table: str, column: str, ddl: str):
    cols = {row[1] for row in db.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def init_db(*, force: bool = False):
    """Create/migrate the schema. Cheap after the first call for a given DB file.

    Health checks, catalog-admin and reindex requests call this repeatedly; the
    schema script itself now runs once per database file (see ``connect``).
    """
    conn = connect()
    if force:
        with _lock:
            _create_schema(conn)
    try:
        os.chmod(DB_PATH, 0o600)
    except OSError:
        pass


def _create_schema(db: sqlite3.Connection) -> None:
    with db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS source_config(
              slug TEXT PRIMARY KEY,
              enabled INTEGER NOT NULL DEFAULT 1,
              config_json TEXT NOT NULL DEFAULT '{}',
              updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS app_config(
              key TEXT PRIMARY KEY,
              value_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS jobs(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              source_slug TEXT NOT NULL,
              mode TEXT NOT NULL,
              status TEXT NOT NULL,
              progress REAL NOT NULL DEFAULT 0,
              stage TEXT NOT NULL DEFAULT 'START',
              stage_progress REAL NOT NULL DEFAULT 0,
              detail TEXT NOT NULL DEFAULT '',
              started_at TEXT DEFAULT CURRENT_TIMESTAMP,
              finished_at TEXT,
              summary_json TEXT DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS job_logs(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              job_id INTEGER NOT NULL,
              created_at TEXT DEFAULT CURRENT_TIMESTAMP,
              message TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_job_logs_job_id ON job_logs(job_id);
            CREATE INDEX IF NOT EXISTS idx_jobs_source_id ON jobs(source_slug,id DESC);
            CREATE INDEX IF NOT EXISTS idx_jobs_finished_at ON jobs(finished_at DESC,id DESC);
            CREATE TABLE IF NOT EXISTS identity_bindings(
              binding_key TEXT PRIMARY KEY,
              canonical_title TEXT NOT NULL,
              steam_appid INTEGER,
              igdb_id TEXT,
              external_ids_json TEXT NOT NULL DEFAULT '{}',
              confidence REAL NOT NULL DEFAULT 0,
              match_method TEXT NOT NULL DEFAULT 'unknown',
              locked INTEGER NOT NULL DEFAULT 0,
              updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_identity_bindings_steam ON identity_bindings(steam_appid);
            CREATE TABLE IF NOT EXISTS identity_reviews(
              binding_key TEXT PRIMARY KEY,
              status TEXT NOT NULL DEFAULT 'approved',
              note TEXT NOT NULL DEFAULT '',
              reviewed_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS client_requests(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              created_at TEXT DEFAULT CURRENT_TIMESTAMP,
              client TEXT NOT NULL DEFAULT 'api',
              client_version TEXT NOT NULL DEFAULT '',
              action TEXT NOT NULL,
              method TEXT NOT NULL DEFAULT '',
              path TEXT NOT NULL DEFAULT '',
              remote_addr TEXT NOT NULL DEFAULT '',
              user_agent TEXT NOT NULL DEFAULT '',
              source TEXT NOT NULL DEFAULT '',
              resolver TEXT NOT NULL DEFAULT '',
              target_host TEXT NOT NULL DEFAULT '',
              final_host TEXT NOT NULL DEFAULT '',
              status_code INTEGER NOT NULL DEFAULT 0,
              duration_ms INTEGER NOT NULL DEFAULT 0,
              outcome TEXT NOT NULL DEFAULT '',
              readiness TEXT NOT NULL DEFAULT '',
              identity_source TEXT NOT NULL DEFAULT 'api',
              resource_id TEXT NOT NULL DEFAULT '',
              cache_status TEXT NOT NULL DEFAULT '',
              bytes_sent INTEGER NOT NULL DEFAULT 0,
              resource_bytes INTEGER NOT NULL DEFAULT 0,
              media_kind TEXT NOT NULL DEFAULT '',
              game_id TEXT NOT NULL DEFAULT '',
              game_title TEXT NOT NULL DEFAULT '',
              detail TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_client_requests_created ON client_requests(id DESC);
            CREATE INDEX IF NOT EXISTS idx_client_requests_action ON client_requests(action,id DESC);
            CREATE INDEX IF NOT EXISTS idx_client_requests_time ON client_requests(created_at);
            CREATE INDEX IF NOT EXISTS idx_client_requests_action_time ON client_requests(action,created_at);
            CREATE INDEX IF NOT EXISTS idx_client_requests_client_remote_time ON client_requests(client,remote_addr,created_at);
            CREATE TABLE IF NOT EXISTS schedules(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              name TEXT NOT NULL,
              source_slug TEXT NOT NULL,
              enabled INTEGER NOT NULL DEFAULT 1,
              mode TEXT NOT NULL DEFAULT 'incremental',
              trigger_type TEXT NOT NULL DEFAULT 'interval',
              trigger_json TEXT NOT NULL DEFAULT '{}',
              timezone TEXT NOT NULL DEFAULT 'Europe/Paris',
              auto_publish INTEGER NOT NULL DEFAULT 0,
              publish_files_json TEXT NOT NULL DEFAULT '[]',
              retry_count INTEGER NOT NULL DEFAULT 1,
              retry_delay_minutes INTEGER NOT NULL DEFAULT 15,
              respect_source_enabled INTEGER NOT NULL DEFAULT 1,
              next_run_at TEXT,
              retry_at TEXT,
              retry_attempt INTEGER NOT NULL DEFAULT 0,
              last_run_at TEXT,
              last_status TEXT,
              last_job_id INTEGER,
              created_at TEXT DEFAULT CURRENT_TIMESTAMP,
              updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        # Non-destructive migrations from older GameSourceHub databases.
        _ensure_column(db, "jobs", "progress", "REAL NOT NULL DEFAULT 0")
        _ensure_column(db, "jobs", "stage", "TEXT NOT NULL DEFAULT 'START'")
        _ensure_column(db, "jobs", "stage_progress", "REAL NOT NULL DEFAULT 0")
        _ensure_column(db, "jobs", "detail", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(db, "jobs", "origin", "TEXT NOT NULL DEFAULT 'manual'")
        _ensure_column(db, "jobs", "schedule_id", "INTEGER")
        _ensure_column(db, "jobs", "attempt", "INTEGER NOT NULL DEFAULT 1")
        _ensure_column(db, "schedules", "jitter_minutes", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(db, "schedules", "busy_retry_minutes", "INTEGER NOT NULL DEFAULT 5")
        _ensure_column(db, "schedules", "busy_retry_at", "TEXT")
        _ensure_column(db, "schedules", "busy_retry_attempt", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(db, "client_requests", "identity_source", "TEXT NOT NULL DEFAULT 'api'")
        _ensure_column(db, "client_requests", "resource_id", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(db, "client_requests", "cache_status", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(db, "client_requests", "bytes_sent", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(db, "client_requests", "resource_bytes", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(db, "client_requests", "media_kind", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(db, "client_requests", "game_id", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(db, "client_requests", "game_title", "TEXT NOT NULL DEFAULT ''")
        db.execute("CREATE INDEX IF NOT EXISTS idx_client_requests_remote_time ON client_requests(remote_addr,created_at)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_client_requests_action_time ON client_requests(action,created_at)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_client_requests_client_remote_time ON client_requests(client,remote_addr,created_at)")
        db.commit()


def get_source_config(slug: str) -> dict[str, Any]:
    with connect() as db:
        row = db.execute("SELECT * FROM source_config WHERE slug=?", (slug,)).fetchone()
    if not row:
        return {"enabled": True, "config": {}}
    try:
        config = json.loads(row["config_json"] or "{}")
        if not isinstance(config, dict):
            raise ValueError("config_json n'est pas un objet JSON")
        return {"enabled": bool(row["enabled"]), "config": config}
    except Exception as exc:
        # A single legacy/corrupted row must never make /api/plugins disappear.
        # Keep it readable in the UI so the user can repair/save that source.
        return {"enabled": bool(row["enabled"]), "config": {}, "config_error": str(exc)}


def list_source_configs() -> dict[str, dict[str, Any]]:
    with connect() as db:
        rows = db.execute("SELECT * FROM source_config ORDER BY slug").fetchall()
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        slug = str(row["slug"])
        try:
            config = json.loads(row["config_json"] or "{}")
            if not isinstance(config, dict):
                raise ValueError("config_json n'est pas un objet JSON")
            out[slug] = {"enabled": bool(row["enabled"]), "config": config}
        except Exception as exc:
            out[slug] = {"enabled": bool(row["enabled"]), "config": {}, "config_error": str(exc)}
    return out


def set_source_config(slug: str, enabled: bool, config: dict[str, Any]):
    with _lock, connect() as db:
        db.execute(
            """INSERT INTO source_config(slug,enabled,config_json,updated_at)
               VALUES(?,?,?,CURRENT_TIMESTAMP)
               ON CONFLICT(slug) DO UPDATE SET enabled=excluded.enabled,config_json=excluded.config_json,updated_at=CURRENT_TIMESTAMP""",
            (slug, 1 if enabled else 0, json.dumps(config, ensure_ascii=False)),
        )
        db.commit()


def get_app_config(key: str, default=None):
    with connect() as db:
        row = db.execute("SELECT value_json FROM app_config WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def list_app_config() -> dict[str, Any]:
    with connect() as db:
        rows = db.execute("SELECT key,value_json FROM app_config ORDER BY key").fetchall()
    out: dict[str, Any] = {}
    for row in rows:
        try:
            out[str(row["key"])] = json.loads(row["value_json"])
        except Exception:
            out[str(row["key"])] = None
    return out


def set_app_config(key: str, value):
    with _lock, connect() as db:
        db.execute(
            "INSERT INTO app_config(key,value_json) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
            (key, json.dumps(value, ensure_ascii=False)),
        )
        db.commit()


def create_job(source_slug: str, mode: str, *, origin: str = "manual", schedule_id: int | None = None, attempt: int = 1) -> int:
    with _lock, connect() as db:
        cur = db.execute(
            "INSERT INTO jobs(source_slug,mode,status,origin,schedule_id,attempt) VALUES(?,?,'running',?,?,?)",
            (source_slug, mode, origin, schedule_id, int(attempt)),
        )
        db.commit()
        return int(cur.lastrowid)


def update_job_progress(job_id: int, *, progress: float | None = None, stage: str | None = None, stage_progress: float | None = None, detail: str | None = None):
    parts: list[str] = []
    values: list[Any] = []
    if progress is not None:
        parts.append("progress=?")
        values.append(max(0.0, min(1.0, float(progress))))
    if stage is not None:
        parts.append("stage=?")
        values.append(str(stage)[:64])
    if stage_progress is not None:
        parts.append("stage_progress=?")
        values.append(max(0.0, min(1.0, float(stage_progress))))
    if detail is not None:
        parts.append("detail=?")
        values.append(str(detail)[:1000])
    if not parts:
        return
    values.append(int(job_id))
    with _lock, connect() as db:
        db.execute(f"UPDATE jobs SET {', '.join(parts)} WHERE id=?", values)
        db.commit()


def add_log(job_id: int, message: str):
    add_logs(job_id, [message])


def add_logs(job_id: int, messages: list[str]):
    rows = [(int(job_id), str(message)[:12000]) for message in messages if str(message).strip()]
    if not rows:
        return
    with _lock, connect() as db:
        db.executemany("INSERT INTO job_logs(job_id,message) VALUES(?,?)", rows)
        db.commit()


def finish_job(job_id: int, status: str, summary: dict[str, Any]):
    with _lock, connect() as db:
        if status == "success":
            db.execute(
                "UPDATE jobs SET status=?,progress=1,stage='DONE',stage_progress=1,detail='',finished_at=CURRENT_TIMESTAMP,summary_json=? WHERE id=?",
                (status, json.dumps(summary, ensure_ascii=False), job_id),
            )
        elif status == "cancelled":
            db.execute(
                "UPDATE jobs SET status=?,stage='CANCELLED',stage_progress=0,detail='Annulé par l’utilisateur',finished_at=CURRENT_TIMESTAMP,summary_json=? WHERE id=?",
                (status, json.dumps(summary, ensure_ascii=False), job_id),
            )
        else:
            detail = str((summary or {}).get("error") or status)[:1000]
            db.execute(
                "UPDATE jobs SET status=?,stage='ERROR',stage_progress=0,detail=?,finished_at=CURRENT_TIMESTAMP,summary_json=? WHERE id=?",
                (status, detail, json.dumps(summary, ensure_ascii=False), job_id),
            )
        db.commit()


def recover_interrupted_jobs() -> int:
    """Mark jobs left as running after a process/container restart as interrupted."""
    with _lock, connect() as db:
        rows = db.execute("SELECT id,summary_json FROM jobs WHERE status='running'").fetchall()
        for row in rows:
            try:
                summary = json.loads(row["summary_json"] or "{}")
            except Exception:
                summary = {}
            summary["interrupted"] = True
            summary["interrupted_reason"] = "application_restart"
            db.execute(
                "UPDATE jobs SET status='interrupted',stage='INTERRUPTED',stage_progress=0,detail='application_restart',finished_at=CURRENT_TIMESTAMP,summary_json=? WHERE id=?",
                (json.dumps(summary, ensure_ascii=False), int(row["id"])),
            )
            db.execute(
                "INSERT INTO job_logs(job_id,message) VALUES(?,?)",
                (int(row["id"]), "⚠️ Job marqué interrupted après redémarrage de GameSourceHub."),
            )
            db.execute(
                "UPDATE schedules SET last_status='interrupted',updated_at=CURRENT_TIMESTAMP WHERE last_job_id=?",
                (int(row["id"]),),
            )
        db.commit()
        return len(rows)


_DELETE_BATCH = 500


def _delete_job_ids(db: sqlite3.Connection, ids: list[int]) -> dict[str, int]:
    """Delete completed job rows and dependent records inside one transaction.

    ``schedules.last_job_id`` is intentionally not a foreign key for backwards
    compatibility, so clear it explicitly before removing the referenced job.
    """
    clean_ids = sorted({int(x) for x in ids if int(x) > 0})
    if not clean_ids:
        return {"jobs": 0, "logs": 0, "schedule_refs": 0}
    log_count = schedule_refs = 0
    # v0.1.172: bounded ``IN (...)`` batches. Debian's SQLite (python:3.12-slim) caps a
    # statement at 32 766 parameters; "purge everything" on a long-lived instance with
    # hourly schedules could exceed it and fail with "too many SQL variables".
    for offset in range(0, len(clean_ids), _DELETE_BATCH):
        batch = clean_ids[offset:offset + _DELETE_BATCH]
        placeholders = ",".join("?" for _ in batch)
        log_count += int(db.execute(
            f"SELECT COUNT(*) FROM job_logs WHERE job_id IN ({placeholders})", batch
        ).fetchone()[0] or 0)
        schedule_refs += int(db.execute(
            f"SELECT COUNT(*) FROM schedules WHERE last_job_id IN ({placeholders})", batch
        ).fetchone()[0] or 0)
        db.execute(
            f"UPDATE schedules SET last_job_id=NULL,updated_at=CURRENT_TIMESTAMP WHERE last_job_id IN ({placeholders})",
            batch,
        )
        db.execute(f"DELETE FROM job_logs WHERE job_id IN ({placeholders})", batch)
        db.execute(f"DELETE FROM jobs WHERE id IN ({placeholders})", batch)
    return {"jobs": len(clean_ids), "logs": log_count, "schedule_refs": schedule_refs}


def cleanup_old_jobs(retention_days: int) -> dict[str, int]:
    days = max(1, int(retention_days))
    modifier = f"-{days} days"
    with _lock, connect() as db:
        ids = [
            int(r[0])
            for r in db.execute(
                "SELECT id FROM jobs WHERE finished_at IS NOT NULL AND datetime(finished_at) < datetime('now', ?)",
                (modifier,),
            ).fetchall()
        ]
        result = _delete_job_ids(db, ids)
        db.commit()
        # Preserve the historical cleanup response shape used by callers/tests.
        return {"jobs": result["jobs"], "logs": result["logs"]}


def purge_finished_jobs(*, keep_last: int = 20) -> dict[str, Any]:
    """Immediately purge completed jobs while never touching active jobs.

    ``keep_last`` protects the N most recently *finished* jobs globally. A job is
    eligible only when ``finished_at`` is set, which excludes every currently
    running job even if a future/unknown status is introduced.
    """
    keep = max(0, min(int(keep_last or 0), 10000))
    with _lock, connect() as db:
        rows = db.execute(
            "SELECT id FROM jobs WHERE finished_at IS NOT NULL ORDER BY finished_at DESC,id DESC"
        ).fetchall()
        ids = [int(r[0]) for r in rows[keep:]]
        result = _delete_job_ids(db, ids)
        db.commit()
    result["keep_last"] = keep
    result["purged_job_ids"] = ids
    return result


def list_jobs(limit=50):
    with connect() as db:
        rows = db.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["summary"] = json.loads(d.pop("summary_json") or "{}")
        out.append(d)
    return out


def list_jobs_for_source(source_slug: str, limit: int = 100) -> list[dict[str, Any]]:
    with connect() as db:
        rows = db.execute(
            "SELECT * FROM jobs WHERE source_slug=? ORDER BY id DESC LIMIT ?", (source_slug, int(limit))
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["summary"] = json.loads(d.pop("summary_json") or "{}")
        except Exception:
            d["summary"] = {}
        out.append(d)
    return out


def get_job(job_id: int, *, after_log_id: int = 0, log_limit: int = 600):
    """Return a job and a bounded/incremental log window.

    The old UI re-downloaded the complete log every two seconds. Full scrapes can
    contain thousands of lines, so expose a cursor and only return new rows after
    the initial tail window.
    """
    limit = max(50, min(int(log_limit or 600), 2000))
    after = max(0, int(after_log_id or 0))
    with connect() as db:
        r = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        total = int(db.execute("SELECT COUNT(*) FROM job_logs WHERE job_id=?", (job_id,)).fetchone()[0] or 0)
        if after:
            logs = db.execute(
                "SELECT id,created_at,message FROM job_logs WHERE job_id=? AND id>? ORDER BY id LIMIT ?",
                (job_id, after, limit),
            ).fetchall()
        else:
            # Initial open: only send the most recent tail, then switch to cursor mode.
            rows = db.execute(
                "SELECT id,created_at,message FROM job_logs WHERE job_id=? ORDER BY id DESC LIMIT ?",
                (job_id, limit),
            ).fetchall()
            logs = list(reversed(rows))
    if not r:
        return None
    d = dict(r)
    d["summary"] = json.loads(d.pop("summary_json") or "{}")
    d["logs"] = [dict(x) for x in logs]
    d["log_total"] = total
    d["logs_truncated"] = (after == 0 and total > len(logs))
    d["last_log_id"] = int(logs[-1]["id"]) if logs else after
    d["logs_has_more"] = bool(after and len(logs) >= limit)
    return d


def iter_job_logs(job_id: int, *, batch_size: int = 512):
    """Bounded keyset traversal for support ZIPs, with no giant list in RAM."""
    after = 0
    batch_size = max(1, min(int(batch_size), 2048))
    while True:
        with connect() as con:
            rows = con.execute(
                "SELECT id,created_at,message FROM job_logs "
                "WHERE job_id=? AND id>? ORDER BY id LIMIT ?",
                (int(job_id), after, batch_size),
            ).fetchall()
        if not rows:
            return
        for row in rows:
            after = int(row["id"])
            yield dict(row)
        if len(rows) < batch_size:
            return


def get_all_job_logs(job_id: int) -> list[dict[str, Any]]:
    """Return the complete ordered log for explicit export/diagnostics."""
    with connect() as db:
        rows = db.execute(
            "SELECT id,created_at,message FROM job_logs WHERE job_id=? ORDER BY id",
            (int(job_id),),
        ).fetchall()
    return [dict(x) for x in rows]


CLIENT_REQUESTS_MAX_ROWS = 100_000
_client_request_inserts = 0


def add_client_request(data: dict[str, Any]) -> int:
    fields = (
        "client", "client_version", "action", "method", "path", "remote_addr", "user_agent",
        "source", "resolver", "target_host", "final_host", "status_code", "duration_ms",
        "outcome", "readiness", "identity_source", "resource_id", "cache_status", "bytes_sent",
        "resource_bytes", "media_kind", "game_id", "game_title", "detail",
    )
    values = [data.get(key, "") for key in fields]
    values[11] = int(values[11] or 0)
    values[12] = max(0, int(values[12] or 0))
    values[18] = max(0, int(values[18] or 0))
    values[19] = max(0, int(values[19] or 0))
    global _client_request_inserts
    with _lock, connect() as db:
        cur = db.execute(
            f"INSERT INTO client_requests({','.join(fields)}) VALUES({','.join('?' for _ in fields)})",
            values,
        )
        row_id = int(cur.lastrowid)
        _client_request_inserts += 1
        if _client_request_inserts % 256 == 0:
            # v0.1.164: /api/download-resolver/* may be public (GSH_PUBLIC_RESOLVER=1).
            # Retention alone (days) does not bound a flood between two cleanups.
            db.execute("DELETE FROM client_requests WHERE id <= ?", (row_id - CLIENT_REQUESTS_MAX_ROWS,))
        db.commit()
        return row_id


def list_client_requests(
    limit: int = 200, *, after_id: int = 0, client: str = "", action: str = ""
) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit or 200), 2000))
    clauses: list[str] = []
    args: list[Any] = []
    if int(after_id or 0) > 0:
        clauses.append("id>?")
        args.append(int(after_id))
    if str(client or "").strip():
        clauses.append("client=?")
        args.append(str(client).strip())
    if str(action or "").strip():
        clauses.append("action=?")
        args.append(str(action).strip())
    sql = "SELECT * FROM client_requests"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += (" ORDER BY id" if int(after_id or 0) > 0 else " ORDER BY id DESC") + " LIMIT ?"
    args.append(limit)
    with connect() as db:
        rows = db.execute(sql, args).fetchall()
    return [dict(x) for x in rows]


def client_request_summary(hours: int = 24) -> dict[str, Any]:
    hours = max(1, min(int(hours or 24), 24 * 365))
    modifier = f"-{hours} hours"
    with connect() as db:
        row = db.execute(
            """SELECT COUNT(*) AS total,
                      SUM(CASE WHEN status_code>=400 THEN 1 ELSE 0 END) AS errors,
                      SUM(CASE WHEN client='gamedeck' THEN 1 ELSE 0 END) AS gamedeck_requests,
                      COUNT(DISTINCT CASE WHEN client='gamedeck' THEN remote_addr END) AS active_gamedeck_ips,
                      SUM(CASE WHEN action='resolve' THEN 1 ELSE 0 END) AS resolves,
                      SUM(CASE WHEN action='catalog_download' THEN 1 ELSE 0 END) AS catalog_downloads,
                      SUM(CASE WHEN action='catalog_download' AND status_code=304 THEN 1 ELSE 0 END) AS catalog_not_modified,
                      COALESCE(SUM(CASE WHEN action='catalog_download' THEN bytes_sent ELSE 0 END),0) AS catalog_bytes,
                      COALESCE(SUM(CASE WHEN action='catalog_download' AND status_code=304 THEN resource_bytes ELSE 0 END),0) AS catalog_saved_bytes,
                      SUM(CASE WHEN action='media_game' THEN 1 ELSE 0 END) AS media_metadata_requests,
                      SUM(CASE WHEN action='media_game' AND status_code=304 THEN 1 ELSE 0 END) AS media_metadata_not_modified,
                      COALESCE(SUM(CASE WHEN action='media_game' THEN bytes_sent ELSE 0 END),0) AS media_metadata_bytes,
                      COALESCE(SUM(CASE WHEN action='media_game' AND status_code=304 THEN resource_bytes ELSE 0 END),0) AS media_metadata_saved_bytes,
                      SUM(CASE WHEN action='media_asset' THEN 1 ELSE 0 END) AS media_requests,
                      SUM(CASE WHEN action='media_asset' AND cache_status IN ('hit','coalesced') THEN 1 ELSE 0 END) AS media_hits,
                      SUM(CASE WHEN action='media_asset' AND cache_status='coalesced' THEN 1 ELSE 0 END) AS media_coalesced,
                      SUM(CASE WHEN action='media_asset' AND cache_status IN ('miss','refresh') THEN 1 ELSE 0 END) AS media_misses,
                      SUM(CASE WHEN action='media_asset' AND cache_status='stale' THEN 1 ELSE 0 END) AS media_stale,
                      SUM(CASE WHEN action='media_asset' AND status_code=304 THEN 1 ELSE 0 END) AS media_not_modified,
                      SUM(CASE WHEN action='media_asset' AND outcome='served_fallback' THEN 1 ELSE 0 END) AS media_fallbacks,
                      SUM(CASE WHEN action='media_asset' AND duration_ms>=2000 THEN 1 ELSE 0 END) AS media_slow,
                      SUM(CASE WHEN action='media_game' AND status_code=404 THEN 1 ELSE 0 END) AS media_game_not_found,
                      COALESCE(SUM(CASE WHEN action='media_asset' THEN bytes_sent ELSE 0 END),0) AS media_bytes,
                      COALESCE(SUM(CASE WHEN action='media_asset' AND status_code=304 THEN resource_bytes ELSE 0 END),0) AS media_saved_bytes,
                      SUM(CASE WHEN readiness='ready' THEN 1 ELSE 0 END) AS ready,
                      AVG(CASE WHEN action='resolve' THEN duration_ms END) AS avg_resolve_ms,
                      AVG(CASE WHEN action='media_asset' THEN duration_ms END) AS avg_media_ms,
                      AVG(CASE WHEN action='catalog_download' THEN duration_ms END) AS avg_catalog_ms
                 FROM client_requests
                WHERE created_at >= datetime('now', ?)""",
            (modifier,),
        ).fetchone()
        clients = db.execute(
            """SELECT client,COUNT(*) AS count FROM client_requests
                WHERE created_at >= datetime('now', ?)
                GROUP BY client ORDER BY count DESC""",
            (modifier,),
        ).fetchall()
        actions = db.execute(
            """SELECT action,COUNT(*) AS count FROM client_requests
                WHERE created_at >= datetime('now', ?)
                GROUP BY action ORDER BY count DESC""",
            (modifier,),
        ).fetchall()
    media_requests = int(row["media_requests"] or 0)
    media_hits = int(row["media_hits"] or 0)
    total = int(row["total"] or 0)
    errors = int(row["errors"] or 0)
    media_slow = int(row["media_slow"] or 0)
    media_fallbacks = int(row["media_fallbacks"] or 0)
    error_pct = round((100.0 * errors / total), 1) if total else 0.0
    slow_pct = round((100.0 * media_slow / media_requests), 1) if media_requests else 0.0
    fallback_pct = round((100.0 * media_fallbacks / media_requests), 1) if media_requests else 0.0
    # Operational score for the dashboard only: intentionally simple and explainable.
    # It is not an SLA and never affects request routing.
    health_score = max(0.0, min(100.0, 100.0 - error_pct * 4.0 - slow_pct * 1.5 - fallback_pct * 0.5))
    return {
        "hours": hours,
        "total": total,
        "errors": errors,
        "error_pct": error_pct,
        "media_slow_pct": slow_pct,
        "media_fallback_pct": fallback_pct,
        "health_score": round(health_score, 1),
        "gamedeck_requests": int(row["gamedeck_requests"] or 0),
        "active_gamedeck_ips": int(row["active_gamedeck_ips"] or 0),
        "resolves": int(row["resolves"] or 0),
        "catalog_downloads": int(row["catalog_downloads"] or 0),
        "catalog_not_modified": int(row["catalog_not_modified"] or 0),
        "catalog_bytes": int(row["catalog_bytes"] or 0),
        "catalog_saved_bytes": int(row["catalog_saved_bytes"] or 0),
        "media_metadata_requests": int(row["media_metadata_requests"] or 0),
        "media_metadata_not_modified": int(row["media_metadata_not_modified"] or 0),
        "media_metadata_bytes": int(row["media_metadata_bytes"] or 0),
        "media_metadata_saved_bytes": int(row["media_metadata_saved_bytes"] or 0),
        "media_requests": media_requests,
        "media_hits": media_hits,
        "media_coalesced": int(row["media_coalesced"] or 0),
        "media_misses": int(row["media_misses"] or 0),
        "media_stale": int(row["media_stale"] or 0),
        "media_not_modified": int(row["media_not_modified"] or 0),
        "media_fallbacks": int(row["media_fallbacks"] or 0),
        "media_slow": int(row["media_slow"] or 0),
        "media_game_not_found": int(row["media_game_not_found"] or 0),
        "media_bytes": int(row["media_bytes"] or 0),
        "media_saved_bytes": int(row["media_saved_bytes"] or 0),
        "media_hit_pct": round((100.0 * media_hits / media_requests), 1) if media_requests else 0.0,
        "ready": int(row["ready"] or 0),
        "avg_resolve_ms": round(float(row["avg_resolve_ms"] or 0.0), 1),
        "avg_media_ms": round(float(row["avg_media_ms"] or 0.0), 1),
        "avg_catalog_ms": round(float(row["avg_catalog_ms"] or 0.0), 1),
        "clients": {str(x["client"]): int(x["count"] or 0) for x in clients},
        "actions": {str(x["action"]): int(x["count"] or 0) for x in actions},
    }


def client_request_media_hosts(hours: int = 24, limit: int = 20) -> list[dict[str, Any]]:
    """Per-origin media health for the GameDeck/API dashboard."""
    hours = max(1, min(int(hours or 24), 24 * 365))
    limit = max(1, min(int(limit or 20), 100))
    modifier = f"-{hours} hours"
    with connect() as db:
        rows = db.execute(
            """SELECT CASE WHEN target_host<>'' THEN target_host ELSE final_host END AS host,
                      COUNT(*) AS requests,
                      SUM(CASE WHEN status_code>=400 THEN 1 ELSE 0 END) AS errors,
                      SUM(CASE WHEN cache_status IN ('hit','coalesced') THEN 1 ELSE 0 END) AS hits,
                      SUM(CASE WHEN cache_status IN ('miss','refresh') THEN 1 ELSE 0 END) AS misses,
                      SUM(CASE WHEN outcome='served_fallback' THEN 1 ELSE 0 END) AS fallbacks,
                      SUM(CASE WHEN duration_ms>=2000 THEN 1 ELSE 0 END) AS slow,
                      COALESCE(SUM(bytes_sent),0) AS bytes,
                      ROUND(AVG(duration_ms),1) AS avg_ms,
                      MAX(duration_ms) AS max_ms
                 FROM client_requests
                WHERE action='media_asset' AND created_at >= datetime('now', ?)
                  AND (target_host<>'' OR final_host<>'')
                GROUP BY host
                ORDER BY errors DESC,slow DESC,avg_ms DESC,requests DESC
                LIMIT ?""",
            (modifier, limit),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        requests_n = int(item.get("requests") or 0)
        errors_n = int(item.get("errors") or 0)
        slow_n = int(item.get("slow") or 0)
        fallbacks_n = int(item.get("fallbacks") or 0)
        error_pct = (100.0 * errors_n / requests_n) if requests_n else 0.0
        slow_pct = (100.0 * slow_n / requests_n) if requests_n else 0.0
        fallback_pct = (100.0 * fallbacks_n / requests_n) if requests_n else 0.0
        item["error_pct"] = round(error_pct, 1)
        item["slow_pct"] = round(slow_pct, 1)
        item["fallback_pct"] = round(fallback_pct, 1)
        item["health_score"] = round(max(0.0, min(100.0, 100.0 - error_pct * 5.0 - slow_pct * 2.0 - fallback_pct)), 1)
        out.append(item)
    return out


def client_request_clients(hours: int = 24, limit: int = 20) -> list[dict[str, Any]]:
    hours = max(1, min(int(hours or 24), 24 * 365))
    limit = max(1, min(int(limit or 20), 200))
    modifier = f"-{hours} hours"
    with connect() as db:
        rows = db.execute(
            # v0.1.196: plain aggregation + one lookup of each client's latest row. The
            # former ROW_NUMBER() window materialised and sorted every column of every
            # row of the window (~0.75 s at the 100 000-row cap, on each dashboard refresh).
            """SELECT g.client,g.remote_addr,
                      COALESCE((SELECT c.client_version FROM client_requests c WHERE c.id=g.last_id),'') AS client_version,
                      g.versions_seen,g.last_seen,g.requests,g.media_requests,g.catalog_downloads,g.resolves,g.errors,
                      g.media_bytes,g.media_saved_bytes,g.catalog_bytes,g.catalog_saved_bytes,g.inferred_requests,
                      g.ambiguous_requests
                 FROM (
               SELECT client,remote_addr,MAX(id) AS last_id,
                      GROUP_CONCAT(DISTINCT NULLIF(client_version,'')) AS versions_seen,
                      MAX(created_at) AS last_seen,
                      COUNT(*) AS requests,
                      SUM(CASE WHEN action='media_asset' THEN 1 ELSE 0 END) AS media_requests,
                      SUM(CASE WHEN action='catalog_download' THEN 1 ELSE 0 END) AS catalog_downloads,
                      SUM(CASE WHEN action='resolve' THEN 1 ELSE 0 END) AS resolves,
                      SUM(CASE WHEN status_code>=400 THEN 1 ELSE 0 END) AS errors,
                      COALESCE(SUM(CASE WHEN action='media_asset' THEN bytes_sent ELSE 0 END),0) AS media_bytes,
                      COALESCE(SUM(CASE WHEN action='media_asset' AND status_code=304 THEN resource_bytes ELSE 0 END),0) AS media_saved_bytes,
                      COALESCE(SUM(CASE WHEN action='catalog_download' THEN bytes_sent ELSE 0 END),0) AS catalog_bytes,
                      COALESCE(SUM(CASE WHEN action='catalog_download' AND status_code=304 THEN resource_bytes ELSE 0 END),0) AS catalog_saved_bytes,
                      SUM(CASE WHEN identity_source IN ('recent_ip','recent_ip_ambiguous') THEN 1 ELSE 0 END) AS inferred_requests,
                      SUM(CASE WHEN identity_source='recent_ip_ambiguous' THEN 1 ELSE 0 END) AS ambiguous_requests
                 FROM client_requests
                WHERE created_at >= datetime('now', ?)
                GROUP BY client,remote_addr
                      ) g
                ORDER BY g.last_seen DESC LIMIT ?""",
            (modifier, limit),
        ).fetchall()
    return [dict(row) for row in rows]


def cleanup_old_client_requests(retention_days: int) -> int:
    days = max(1, int(retention_days))
    with _lock, connect() as db:
        cur = db.execute(
            # created_at is CURRENT_TIMESTAMP text ("YYYY-MM-DD HH:MM:SS"), the same format
            # as datetime(): comparing the raw column keeps idx_client_requests_time usable.
            "DELETE FROM client_requests WHERE created_at < datetime('now', ?)",
            (f"-{days} days",),
        )
        db.commit()
        return max(0, int(cur.rowcount or 0))


def _schedule_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if not row:
        return None
    d = dict(row)
    d["enabled"] = bool(d.get("enabled"))
    d["auto_publish"] = bool(d.get("auto_publish"))
    d["respect_source_enabled"] = bool(d.get("respect_source_enabled", 1))
    d["trigger"] = json.loads(d.pop("trigger_json") or "{}")
    d["publish_files"] = json.loads(d.pop("publish_files_json") or "[]")
    return d


def list_schedules(*, enabled_only: bool = False) -> list[dict[str, Any]]:
    sql = "SELECT * FROM schedules"
    if enabled_only:
        sql += " WHERE enabled=1"
    sql += " ORDER BY source_slug,name,id"
    with connect() as db:
        rows = db.execute(sql).fetchall()
    return [_schedule_dict(r) for r in rows if r]


def get_schedule(schedule_id: int) -> dict[str, Any] | None:
    with connect() as db:
        row = db.execute("SELECT * FROM schedules WHERE id=?", (int(schedule_id),)).fetchone()
    return _schedule_dict(row)


def create_schedule(data: dict[str, Any]) -> int:
    with _lock, connect() as db:
        cur = db.execute(
            """INSERT INTO schedules(
                 name,source_slug,enabled,mode,trigger_type,trigger_json,timezone,
                 auto_publish,publish_files_json,retry_count,retry_delay_minutes,respect_source_enabled,
                 jitter_minutes,busy_retry_minutes,next_run_at,retry_at,retry_attempt,busy_retry_at,busy_retry_attempt,
                 last_run_at,last_status,last_job_id,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)""",
            (
                data["name"], data["source_slug"], 1 if data.get("enabled", True) else 0,
                data.get("mode") or "incremental", data.get("trigger_type") or "interval",
                json.dumps(data.get("trigger") or {}, ensure_ascii=False), data.get("timezone") or "Europe/Paris",
                1 if data.get("auto_publish") else 0, json.dumps(data.get("publish_files") or [], ensure_ascii=False),
                int(data.get("retry_count") or 0), int(data.get("retry_delay_minutes") or 15),
                1 if data.get("respect_source_enabled", True) else 0,
                int(data.get("jitter_minutes") or 0), int(data.get("busy_retry_minutes") or 5),
                data.get("next_run_at"), data.get("retry_at"), int(data.get("retry_attempt") or 0),
                data.get("busy_retry_at"), int(data.get("busy_retry_attempt") or 0),
                data.get("last_run_at"), data.get("last_status"), data.get("last_job_id"),
            ),
        )
        db.commit()
        return int(cur.lastrowid)


def update_schedule(schedule_id: int, data: dict[str, Any]):
    with _lock, connect() as db:
        db.execute(
            """UPDATE schedules SET
                 name=?,source_slug=?,enabled=?,mode=?,trigger_type=?,trigger_json=?,timezone=?,
                 auto_publish=?,publish_files_json=?,retry_count=?,retry_delay_minutes=?,respect_source_enabled=?,
                 jitter_minutes=?,busy_retry_minutes=?,updated_at=CURRENT_TIMESTAMP
               WHERE id=?""",
            (
                data["name"], data["source_slug"], 1 if data.get("enabled", True) else 0,
                data.get("mode") or "incremental", data.get("trigger_type") or "interval",
                json.dumps(data.get("trigger") or {}, ensure_ascii=False), data.get("timezone") or "Europe/Paris",
                1 if data.get("auto_publish") else 0, json.dumps(data.get("publish_files") or [], ensure_ascii=False),
                int(data.get("retry_count") or 0), int(data.get("retry_delay_minutes") or 15),
                1 if data.get("respect_source_enabled", True) else 0,
                int(data.get("jitter_minutes") or 0), int(data.get("busy_retry_minutes") or 5),
                int(schedule_id),
            ),
        )
        db.commit()


def delete_schedule(schedule_id: int):
    with _lock, connect() as db:
        db.execute("DELETE FROM schedules WHERE id=?", (int(schedule_id),))
        db.commit()


def update_schedule_runtime(schedule_id: int, **values):
    allowed = {
        "next_run_at", "retry_at", "retry_attempt", "busy_retry_at", "busy_retry_attempt",
        "last_run_at", "last_status", "last_job_id",
    }
    clean = {k: v for k, v in values.items() if k in allowed}
    if not clean:
        return
    cols = ",".join(f"{k}=?" for k in clean)
    params = list(clean.values()) + [int(schedule_id)]
    with _lock, connect() as db:
        db.execute(f"UPDATE schedules SET {cols},updated_at=CURRENT_TIMESTAMP WHERE id=?", params)
        db.commit()


def list_identity_bindings() -> list[dict[str, Any]]:
    with connect() as dbh:
        rows = dbh.execute("SELECT * FROM identity_bindings ORDER BY canonical_title").fetchall()
    return [dict(r) for r in rows]


def get_identity_binding(binding_key: str) -> dict[str, Any] | None:
    """Fetch one binding without materialising/sorting the whole identity table."""
    with connect() as dbh:
        row = dbh.execute("SELECT * FROM identity_bindings WHERE binding_key=?", (str(binding_key),)).fetchone()
    return dict(row) if row is not None else None


def compact_match_method(method: Any) -> str:
    """``a+b+b+a`` -> ``a+b`` (order of first occurrence kept)."""
    out: list[str] = []
    seen: set[str] = set()
    for part in str(method or "").split("+"):
        part = part.strip()
        if part and part not in seen:
            seen.add(part)
            out.append(part)
    return "+".join(out)


def compact_identity_match_methods() -> int:
    """One transaction rewriting only rows whose method repeats a token.

    Provenance text only: ids are untouched, so the identity generation is not bumped.
    """
    with _lock, connect() as dbh:
        rows = dbh.execute("SELECT binding_key, match_method FROM identity_bindings").fetchall()
        changes = []
        for row in rows:
            current = str(row["match_method"] or "")
            compact = compact_match_method(current)
            if compact != current:
                changes.append((compact, row["binding_key"]))
        if changes:
            dbh.executemany("UPDATE identity_bindings SET match_method=? WHERE binding_key=?", changes)
            dbh.commit()
    return len(changes)


def upsert_identity_binding(binding_key: str, canonical_title: str, external_ids: dict[str, Any], *, confidence: float, match_method: str, locked: bool = False):
    match_method = compact_match_method(match_method)
    ids = {str(k): str(v) for k, v in (external_ids or {}).items() if str(k).strip() and str(v).strip()}
    steam = None
    try:
        steam = int(ids.get("steam_appid") or 0) or None
    except (TypeError, ValueError):
        pass
    igdb = ids.get("igdb_id")
    # Canonical serialization makes persisted rows deterministic. The semantic
    # comparison below also understands legacy/non-canonical JSON so merely changing
    # dict insertion order never causes a write or identity-generation bump.
    ids_json = json.dumps(ids, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    with _lock, connect() as dbh:
        existing = dbh.execute(
            "SELECT locked,canonical_title,steam_appid,igdb_id,external_ids_json,confidence,match_method FROM identity_bindings WHERE binding_key=?",
            (binding_key,),
        ).fetchone()
        if existing and bool(existing["locked"]) and not locked:
            return
        existing_ids: dict[str, str] = {}
        if existing:
            try:
                parsed = json.loads(existing["external_ids_json"] or "{}")
                if isinstance(parsed, dict):
                    existing_ids = {str(k): str(v) for k, v in parsed.items() if str(k).strip() and str(v).strip()}
            except (TypeError, ValueError, json.JSONDecodeError):
                existing_ids = {}
        if existing and (
            bool(existing["locked"]) == bool(locked)
            and str(existing["canonical_title"] or "") == str(canonical_title or "")
            and existing["steam_appid"] == steam
            and (existing["igdb_id"] or None) == (igdb or None)
            and existing_ids == ids
            and float(existing["confidence"] or 0) == float(confidence)
            and str(existing["match_method"] or "") == match_method
        ):
            # Identical row: no write, no commit, no identity-generation bump (the
            # identity pass re-asserts thousands of unchanged bindings every run).
            return
        dbh.execute("""INSERT INTO identity_bindings(binding_key,canonical_title,steam_appid,igdb_id,external_ids_json,confidence,match_method,locked,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                       ON CONFLICT(binding_key) DO UPDATE SET canonical_title=excluded.canonical_title,steam_appid=excluded.steam_appid,igdb_id=excluded.igdb_id,external_ids_json=excluded.external_ids_json,confidence=excluded.confidence,match_method=excluded.match_method,locked=excluded.locked,updated_at=CURRENT_TIMESTAMP""",
                    (binding_key, canonical_title, steam, igdb, ids_json, float(confidence), match_method, 1 if locked else 0))
        dbh.commit()
    _bump_identity_generation()


def delete_identity_binding(binding_key: str):
    with _lock, connect() as dbh:
        dbh.execute("DELETE FROM identity_bindings WHERE binding_key=?", (binding_key,))
        dbh.commit()
    _bump_identity_generation()


def list_identity_reviews() -> list[dict[str, Any]]:
    with connect() as dbh:
        rows = dbh.execute("SELECT * FROM identity_reviews ORDER BY reviewed_at DESC,binding_key").fetchall()
    return [dict(r) for r in rows]


def upsert_identity_review(binding_key: str, status: str, *, note: str = ""):
    with _lock, connect() as dbh:
        dbh.execute("""INSERT INTO identity_reviews(binding_key,status,note,reviewed_at) VALUES(?,?,?,CURRENT_TIMESTAMP)
                       ON CONFLICT(binding_key) DO UPDATE SET status=excluded.status,note=excluded.note,reviewed_at=CURRENT_TIMESTAMP""",
                    (str(binding_key), str(status), str(note)[:2000]))
        dbh.commit()
    _bump_identity_generation()


def delete_identity_review(binding_key: str):
    with _lock, connect() as dbh:
        dbh.execute("DELETE FROM identity_reviews WHERE binding_key=?", (str(binding_key),))
        dbh.commit()
    _bump_identity_generation()
