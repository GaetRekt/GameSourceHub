"""One server-wide limit on Chromium browsers (0.1.445).

Five places start a headless Chromium (scan fallback, Zovo, free hosters, PearCrypt, the
human step / account sign-in), each with only a local lock: four parallel resolves could
each start one (~0.8 GB each) next to a rebuild. A browser now takes a slot for its whole
life, up to ``quit()``:

* ``GSH_BROWSER_SLOTS`` (default 3, 0 = no limit) browsers at most;
* ``GSH_BROWSER_RESERVED_SLOTS`` (default 1) of them are kept for the person and the clients
  (human step, account sign-in, Zovo/hoster/PearCrypt resolves asked by GameDeck): browsers
  owned by a scan (``scan:<slug>``) never take more than ``limit − reserved``;
* a slot is also refused while other heavy work runs and memory is short (admission); the
  scan that owns the browser is not counted against it (its own hold is ignored);
* ``acquire(…, timeout)`` waits that long, then raises ``BrowserBusy``. Client requests
  wait a few seconds and answer with their existing « browser unavailable » result; scans
  wait longer, cancellably.

``lean_arguments()`` adds memory-limiting flags (JS heap, one renderer, no back/forward
cache): measured locally, a JS-heavy page loop peaked at ~1.2 GiB with the old flags and
0.66–0.74 GiB with these.
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable

from app.services import admission


class BrowserBusy(RuntimeError):
    """No browser slot within the time allowed (``reason``: ``slots`` or ``memory``)."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(f"browser_busy:{reason}")


_COND = threading.Condition(threading.Lock())
_ACTIVE: dict[str, dict[str, Any]] = {}
_REFUSED = {"count": 0, "last": None}


def limit() -> int:
    try:
        return max(0, int(os.getenv("GSH_BROWSER_SLOTS", "3")))
    except ValueError:
        return 3


def reserved() -> int:
    """Slots never taken by scan browsers (GSH_BROWSER_RESERVED_SLOTS), at most ``limit − 1``."""
    cap = limit()
    if not cap:
        return 0
    try:
        wanted = max(0, int(os.getenv("GSH_BROWSER_RESERVED_SLOTS", "1")))
    except ValueError:
        wanted = 1
    return min(wanted, cap - 1)


def scan_limit() -> int:
    """How many browsers scans may hold together (0 = no limit)."""
    cap = limit()
    return cap - reserved() if cap else 0


def is_scan_owner(owner: str) -> bool:
    return str(owner or "").startswith("scan:")


class Slot:
    def __init__(self, name: str, owner: str):
        self.name = name
        self.owner = owner
        self._released = False

    def release(self) -> None:
        with _COND:
            if self._released:
                return
            self._released = True
            _ACTIVE.pop(self.name, None)
            _COND.notify_all()
        admission.release(self.name)

    @property
    def released(self) -> bool:
        return self._released

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


def acquire(owner: str, *, timeout: float, cancel_check: Callable[[], None] | None = None,
            poll: float = 0.5, clock: Callable[[], float] = time.monotonic,
            ignore: tuple[str, ...] | list[str] = ()) -> Slot:
    """Take a browser slot or raise ``BrowserBusy`` after ``timeout`` seconds.

    ``owner`` ``scan:<slug>``: a scan's browser. It is not memory-checked against that
    scan's own admission hold (same name), and scans together keep ``reserved()`` slots
    free. ``ignore``: other holds of the caller not to count."""
    deadline = clock() + max(0.0, float(timeout))
    name = admission.unique_name(f"browser:{owner}")
    scan = is_scan_owner(owner)
    skip = (name, *tuple(ignore), *((owner,) if scan else ()))
    reason = "slots"
    while True:
        if cancel_check is not None:
            cancel_check()
        with _COND:
            cap = limit()
            scans = sum(1 for v in _ACTIVE.values() if v.get("scan"))
            if not cap or (len(_ACTIVE) < cap and (not scan or scans < scan_limit())):
                decision = admission.decide("browser", ignore=skip)
                if decision.admitted:
                    _ACTIVE[name] = {"owner": owner, "since": time.time(), "scan": scan}
                    admission.hold("browser", name)
                    return Slot(name, owner)
                reason = "memory"
            else:
                reason = "slots"
            remaining = deadline - clock()
            if remaining <= 0:
                _REFUSED["count"] += 1
                _REFUSED["last"] = {"owner": owner, "reason": reason,
                                    "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
                raise BrowserBusy(reason)
            _COND.wait(min(poll, remaining))


def status() -> dict[str, Any]:
    with _COND:
        return {"limit": limit(), "reserved": reserved(), "scanLimit": scan_limit(), "active": len(_ACTIVE),
                "scanActive": sum(1 for v in _ACTIVE.values() if v.get("scan")),
                "owners": sorted(v["owner"] for v in _ACTIVE.values()),
                "refused": _REFUSED["count"], "lastRefusal": dict(_REFUSED["last"]) if _REFUSED["last"] else None}


def lean_arguments(existing: list[str] | tuple[str, ...] = (), *, js_heap: bool = True) -> list[str]:
    """Memory-limiting Chromium flags not already in ``existing`` (``--disable-features`` merged)."""
    present = {str(a).split("=", 1)[0] for a in existing}
    out: list[str] = []
    heap = int(admission._env_mb("GSH_BROWSER_JS_HEAP_MB", 256))
    if js_heap and heap and "--js-flags" not in present:
        out.append(f"--js-flags=--max-old-space-size={heap}")
    for flag in ("--renderer-process-limit=1", "--disable-gpu", "--disable-extensions"):
        if flag.split("=", 1)[0] not in present:
            out.append(flag)
    wanted = ["BackForwardCache", "Translate", "MediaRouter"]
    merged = []
    for arg in existing:
        if str(arg).startswith("--disable-features="):
            merged += [x for x in str(arg).split("=", 1)[1].split(",") if x]
    features = merged + [x for x in wanted if x not in merged]
    if features != merged or not merged:
        out.append("--disable-features=" + ",".join(features))
    return out


def apply_lean(options: Any, *, js_heap: bool = True) -> None:
    """Add ``lean_arguments`` to Selenium ``Options`` (a second ``--disable-features`` is
    replaced by the merged one: Chromium only reads the last)."""
    existing = list(getattr(options, "arguments", []) or [])
    extra = lean_arguments(existing, js_heap=js_heap)
    if any(a.startswith("--disable-features=") for a in extra):
        args = getattr(options, "_arguments", None)
        if isinstance(args, list):
            args[:] = [a for a in args if not str(a).startswith("--disable-features=")]
    for arg in extra:
        options.add_argument(arg)


def client_wait_seconds() -> float:
    """How long a client request waits for a browser slot (GSH_BROWSER_CLIENT_WAIT_SECONDS)."""
    return admission._env_mb("GSH_BROWSER_CLIENT_WAIT_SECONDS", 10)


def scan_wait_seconds() -> float:
    """How long a scan's page waits for a browser slot (GSH_BROWSER_SCAN_WAIT_SECONDS)."""
    return admission._env_mb("GSH_BROWSER_SCAN_WAIT_SECONDS", 300)


def is_busy(exc: BaseException) -> bool:
    return isinstance(exc, BrowserBusy)
