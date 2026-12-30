"""0.1.423: resident memory of the PC catalogue rebuild, phase by phase.

Asked by the owner on 1 December 2026 (« réduire la mémoire qu'elle consomme, faut optimiser au
max cet outil »): the rebuild reached the 5 GiB container limit after the first RuTracker batch,
and the existing per-phase timings said nothing about memory. A light thread reads the
process's resident memory every 0.2 s while a rebuild runs; each phase records its memory
before, its peak and its memory after. The report is returned with the build result and the
last ones are kept in ``data/diagnostics/pc-build-memory.json`` (numbers and phase names only).

Phases do not nest: a phase that starts while another one is open closes it first. The time
between two named phases is recorded too (« after <phase> », ``gap``), so a rise outside any
named phase still shows. Outside a rebuild every call is a no-op.

0.1.454: stages (``stage_mark``/``stage_close``) time the parts of one long phase without
closing it, for example each provider of ``identity_provider_lookup`` (« identity:pcgw »):
wall time, processor time of this process and the request counters the provider already
keeps. They only go to this report (``stages``), never into a catalogue header.
"""
from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

_INTERVAL = 0.2
_KEEP_REPORTS = 8
_current: "BuildMemory | None" = None
_current_lock = threading.Lock()


def _status_mib(field: str) -> float:
    try:
        with open("/proc/self/status", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith(field):
                    return round(int(line.split()[1]) / 1024.0, 1)
    except (OSError, ValueError, IndexError):
        pass
    return 0.0


def rss_mib() -> float:
    return _status_mib("VmRSS:")


def reset_high_water() -> bool:
    """Reset the kernel's peak resident memory of this process (``VmHWM``) to its current value.

    The sampling thread cannot run while one C call holds the interpreter (``json.loads`` of a
    200 MB manifest takes seconds): the kernel's own peak sees those moments."""
    try:
        with open("/proc/self/clear_refs", "w", encoding="ascii") as handle:
            handle.write("5")
        return True
    except OSError:
        return False


def high_water_mib() -> float:
    return _status_mib("VmHWM:")


class BuildMemory:
    def __init__(self, interval: float = _INTERVAL, max_seconds: float = 6 * 3600):
        self.interval = interval
        self.max_seconds = max_seconds
        self.phases: list[dict[str, Any]] = []
        self._open: dict[str, Any] | None = None
        self._phase_peak = 0.0
        self._overall_peak = 0.0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._started = time.monotonic()
        self._start_rss = rss_mib()
        self._kernel_peak = reset_high_water()
        self._thread = threading.Thread(target=self._run, name="gsh-build-memory", daemon=True)
        self.stages: list[dict[str, Any]] = []
        self._stage: dict[str, Any] | None = None

    def _sample(self) -> float:
        rss = rss_mib()
        with self._lock:
            self._phase_peak = max(self._phase_peak, rss)
            self._overall_peak = max(self._overall_peak, rss)
        return rss

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            if time.monotonic() - self._started > self.max_seconds:
                return
            self._sample()

    def start(self) -> "BuildMemory":
        self._sample()
        self._thread.start()
        return self

    def begin(self, name: str) -> None:
        if self._open is not None:
            self.end()
        if self._kernel_peak:
            reset_high_water()
        rss = rss_mib()
        with self._lock:
            self._phase_peak = rss
            self._overall_peak = max(self._overall_peak, rss)
            self._open = {"phase": str(name)[:80], "beforeMiB": rss, "_t": time.monotonic()}

    def end(self, *, gap: bool = True) -> None:
        if self._open is None:
            return
        rss = self._sample()
        kernel = high_water_mib() if self._kernel_peak else 0.0
        with self._lock:
            row = self._open
            self._open = None
            row["peakMiB"] = round(max(self._phase_peak, rss, kernel), 1)
            self._overall_peak = max(self._overall_peak, row["peakMiB"])
            row["afterMiB"] = rss
            row["seconds"] = round(time.monotonic() - row.pop("_t"), 2)
            # A gap that lasted under half a second without a rise is noise.
            if not (row.get("gap") and row["seconds"] < 0.5 and row["peakMiB"] - row["beforeMiB"] < 5):
                self.phases.append(row)
            if gap and not row.get("gap"):
                self._phase_peak = rss
                if self._kernel_peak:
                    reset_high_water()
                self._open = {"phase": f"after {row['phase']}"[:80], "gap": True, "beforeMiB": rss, "_t": time.monotonic()}

    def stage_mark(self, name: str, counters: dict[str, Any] | None = None) -> None:
        """Close the open stage (with ``counters``, its request counters) and open ``name``."""
        self.stage_close(counters)
        self._stage = {"stage": str(name)[:80], "_t": time.monotonic(), "_cpu": time.process_time(),
                       "_rss": rss_mib()}

    def stage_close(self, counters: dict[str, Any] | None = None) -> None:
        row = self._stage
        if row is None:
            return
        self._stage = None
        rss = rss_mib()
        out = {
            "stage": row["stage"],
            "seconds": round(time.monotonic() - row["_t"], 2),
            "cpuSeconds": round(time.process_time() - row["_cpu"], 2),
            "beforeMiB": row["_rss"],
            "afterMiB": rss,
        }
        clean = _counters(counters)
        if clean:
            out["requests"] = clean
        with self._lock:
            if len(self.stages) < 200:
                self.stages.append(out)

    def stop(self) -> dict[str, Any]:
        self.stage_close()
        self.end(gap=False)
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=2)
        final = rss_mib()
        top = sorted(self.phases, key=lambda r: r["peakMiB"] - r["beforeMiB"], reverse=True)[:5]
        return {
            "contractVersion": 1,
            "intervalSeconds": self.interval,
            "kernelPeak": self._kernel_peak,
            "startMiB": self._start_rss,
            "peakMiB": round(max(self._overall_peak, final), 1),
            "endMiB": final,
            "seconds": round(time.monotonic() - self._started, 1),
            "largestRises": [{"phase": r["phase"], "riseMiB": round(r["peakMiB"] - r["beforeMiB"], 1)} for r in top],
            "phases": self.phases,
            "stages": self.stages,
        }


def start() -> BuildMemory:
    global _current
    meter = BuildMemory().start()
    with _current_lock:
        _current = meter
    return meter


def finish(meter: BuildMemory) -> dict[str, Any]:
    global _current
    report = meter.stop()
    with _current_lock:
        if _current is meter:
            _current = None
    _remember(report)
    return report


def begin(name: str) -> None:
    meter = _current
    if meter is not None:
        meter.begin(name)


def end() -> None:
    meter = _current
    if meter is not None:
        meter.end()


_COUNTER_KEYS = ("requests", "network_titles", "network_ids", "network_errors", "cached", "cache_hits")


def _counters(counters: Any) -> dict[str, int]:
    """The request counters of a provider's statistics (numbers only)."""
    if not isinstance(counters, dict):
        return {}
    out: dict[str, int] = {}
    for key in _COUNTER_KEYS:
        value = counters.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        out[key] = int(value)
    return out


def stage_mark(name: str, counters: dict[str, Any] | None = None) -> None:
    """Start the stage ``name`` of the current rebuild (closing the previous stage with
    ``counters``). Outside a rebuild: nothing. Never raises."""
    meter = _current
    if meter is not None:
        try:
            meter.stage_mark(name, counters)
        except Exception:
            pass


def stage_close(counters: dict[str, Any] | None = None) -> None:
    meter = _current
    if meter is not None:
        try:
            meter.stage_close(counters)
        except Exception:
            pass


@contextmanager
def phase(name: str):
    begin(name)
    try:
        yield
    finally:
        end()


def _remember(report: dict[str, Any]) -> None:
    try:
        from app.paths import state_root
        path = Path(state_root()) / "data" / "diagnostics" / "pc-build-memory.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            kept = json.loads(path.read_text(encoding="utf-8")).get("reports") or []
        except (OSError, ValueError, AttributeError):
            kept = []
        kept = ([{"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **report}] + list(kept))[:_KEEP_REPORTS]
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"reports": kept}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass  # diagnostics never fail a rebuild
