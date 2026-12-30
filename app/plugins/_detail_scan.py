"""Shared safety rails for native detail-page scrapers (FitGirl, DODI).

v0.1.182:

* ``DetailScanGuard`` stops sending detail requests once a run of consecutive network
  failures shows the site is down or behind a challenge. Every remaining card used to
  be fetched (with retries) and logged one by one: thousands of requests and log
  lines for a single outage. Cards that are skipped keep their cached release.
* per-card failure warnings are capped; the rest are summarised in one line.
* the detail cache is committed in small batches, so an interrupted Full scan
  (container restart, crash) keeps the pages it already fetched instead of
  re-downloading all of them on the next run.
"""
from __future__ import annotations

import threading
from typing import Any, Callable

FAILURE_LIMIT = 25
LOG_LIMIT = 20
COMMIT_EVERY = 50


class ScanAborted(RuntimeError):
    """Card skipped because the circuit opened after repeated failures."""


class DetailScanGuard:
    def __init__(self, label: str, log: Callable[[str], Any], *, failure_limit: int = FAILURE_LIMIT,
                 log_limit: int = LOG_LIMIT, commit_every: int = COMMIT_EVERY) -> None:
        self.label = label
        self.log = log
        self.failure_limit = max(1, int(failure_limit))
        self.log_limit = max(0, int(log_limit))
        self.commit_every = max(1, int(commit_every))
        self._open = threading.Event()
        self._lock = threading.Lock()
        self.consecutive_failures = 0
        self.logged = 0
        self.suppressed = 0
        self.skipped = 0
        self.pending_writes = 0

    @property
    def is_open(self) -> bool:
        return self._open.is_set()

    def check(self) -> None:
        """Called by worker threads before a request."""
        if self._open.is_set():
            raise ScanAborted("circuit ouvert")

    def success(self) -> None:
        with self._lock:
            self.consecutive_failures = 0

    def failure(self, exc: BaseException | None) -> None:
        """Account one fetched card; called by the worker that fetched it, so the
        circuit opens as soon as the failures happen, not when results are consumed."""
        opened = False
        with self._lock:
            if isinstance(exc, ScanAborted):
                self.skipped += 1
                return
            if exc is None:
                return  # page parsed but without usable download: not a network failure
            self.consecutive_failures += 1
            if self.consecutive_failures >= self.failure_limit and not self._open.is_set():
                self._open.set()
                opened = True
                count = self.consecutive_failures
        if opened:
            self.log(
                f"⛔ {self.label}: {count} échecs réseau consécutifs "
                f"({type(exc).__name__}) — fiches restantes non demandées, cache conservé."
            )

    def warn(self, message: str, exc: BaseException | None) -> None:
        if isinstance(exc, ScanAborted):
            return  # summarised by finish()
        if self.logged < self.log_limit:
            self.logged += 1
            self.log(message)
        else:
            self.suppressed += 1

    def wrote(self, db: Any) -> None:
        if db is None:
            return
        self.pending_writes += 1
        if self.pending_writes >= self.commit_every:
            db.commit()
            self.pending_writes = 0

    def finish(self) -> None:
        if self.suppressed:
            self.log(f"⚠️ {self.label}: {self.suppressed} autre(s) fiche(s) en échec (détail non journalisé).")
        if self.skipped:
            self.log(f"⏭️ {self.label}: {self.skipped} fiche(s) non demandée(s) après l'arrêt de sécurité.")

    def metrics(self) -> dict[str, Any]:
        return {
            "circuit_opened": self.is_open,
            "skipped_after_circuit": self.skipped,
            "failure_logs_suppressed": self.suppressed,
        }
