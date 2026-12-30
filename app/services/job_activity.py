"""0.1.445: is a job queued or running, without reading the jobs themselves.

The link-health automation (every minute) and the idle memory watch asked
``db.list_jobs(limit=100)``, which loads and decodes the summary of 100 jobs (0.9 ms
locally), only for this yes/no. Same window as before: the most recent jobs only.
"""
from __future__ import annotations


def any_active_job(window: int = 100) -> bool:
    from app import db
    with db.connect() as con:
        row = con.execute(
            "SELECT 1 FROM (SELECT status FROM jobs ORDER BY id DESC LIMIT ?) "
            "WHERE status IN ('queued','running') LIMIT 1", (int(window),)).fetchone()
    return row is not None


def newest_job_marker() -> tuple | None:
    """(id, status, finished_at) of the newest job, None without jobs. It changes when a job
    is created or ends, even one that started and ended between two looks."""
    from app import db
    with db.connect() as con:
        row = con.execute("SELECT id, status, finished_at FROM jobs ORDER BY id DESC LIMIT 1").fetchone()
    return tuple(row) if row is not None else None
