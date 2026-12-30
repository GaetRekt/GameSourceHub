from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app import db
from app.paths import state_root

ROOT = state_root()
DATA_DIR = ROOT / "data"
DIAG_ROOT = DATA_DIR / "identity-diagnostics"
EXPORT_INDEX = ROOT / "exports" / "unified" / "catalog.index.json"
IGDB_CACHE = DATA_DIR / "identity-cache" / "igdb-title-exact.json"
IGDB_GAME_CACHE = DATA_DIR / "identity-cache" / "igdb-games.json"
STEAM_CACHE = DATA_DIR / "identity-cache" / "steam-apps.json"


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _safe(value: Any, depth: int = 0) -> Any:
    if depth > 5:
        return "<max-depth>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:4000]
    if isinstance(value, dict):
        out = {}
        for key, val in list(value.items())[:300]:
            k = str(key)[:200]
            if any(token in k.casefold() for token in ("secret", "token", "password", "api_key", "cookie", "authorization")):
                out[k] = "<redacted>"
            else:
                out[k] = _safe(val, depth + 1)
        return out
    if isinstance(value, (list, tuple, set)):
        return [_safe(v, depth + 1) for v in list(value)[:500]]
    return str(value)[:4000]


class IdentityDiagnosticCollector:
    """Structured evidence for one Steam/IGDB re-index pass.

    Source-job diagnostics cannot explain a background identity pass.  This collector
    stores the exact cleaned lookup title, provider candidates and decision/reason for
    each title so a user can export one ZIP and reproduce/debug matching decisions
    without exposing Twitch/Steam secrets.
    """

    def __init__(self, *, reason: str, force_refresh: bool):
        DIAG_ROOT.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.run_id = f"identity-{stamp}-{os.getpid()}"
        self.dir = DIAG_ROOT / self.run_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.events_path = self.dir / "events.jsonl"
        self.summary_path = self.dir / "summary.json"
        self._fh = self.events_path.open("w", encoding="utf-8", buffering=1)
        self._lock = threading.RLock()
        self._count = 0
        self.started_at = _now()
        self.reason = str(reason)
        self.force_refresh = bool(force_refresh)
        self.emit("identity_run_started", status="running", reason=self.reason, force_refresh=self.force_refresh)
        (DIAG_ROOT / "LATEST").write_text(self.run_id, encoding="utf-8")
        self._prune()

    def _prune(self) -> None:
        keep = max(2, min(int(os.getenv("GSH_IDENTITY_DIAG_KEEP", "5") or 5), 20))
        runs = sorted([p for p in DIAG_ROOT.glob("identity-*") if p.is_dir()], key=lambda p: p.stat().st_mtime, reverse=True)
        for old in runs[keep:]:
            shutil.rmtree(old, ignore_errors=True)

    def emit(self, event: str, *, status: str | None = None, reason: str | None = None, **fields: Any) -> None:
        row = {"ts": _now(), "event": str(event), "run_id": self.run_id}
        if status:
            row["status"] = str(status)
        if reason:
            row["reason"] = str(reason)
        for k, v in fields.items():
            key = str(k)
            if any(token in key.casefold() for token in ("secret", "token", "password", "api_key", "cookie", "authorization")):
                row[key] = "<redacted>"
            else:
                row[key] = _safe(v)
        encoded = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._fh.write(encoded + "\n")
            self._count += 1

    def finalize(self, *, result: dict[str, Any] | None = None, error: str | None = None) -> dict[str, Any]:
        with self._lock:
            payload = {
                "schema": "gamesourcehub-identity-diagnostics-v1",
                "run_id": self.run_id,
                "reason": self.reason,
                "force_refresh": self.force_refresh,
                "started_at": self.started_at,
                "finished_at": _now(),
                "events": self._count,
                "success": error is None,
                "error": error,
                "result": _safe(result or {}),
            }
            self.emit("identity_run_finished", status="success" if error is None else "failed", error=error, result=result or {})
            self._fh.flush()
            try:
                os.fsync(self._fh.fileno())
            except OSError:
                pass
            self._fh.close()
            self.summary_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            return payload


def _latest_dir() -> Path | None:
    try:
        run_id = (DIAG_ROOT / "LATEST").read_text(encoding="utf-8").strip()
    except Exception:
        run_id = ""
    if run_id:
        p = DIAG_ROOT / run_id
        if p.is_dir():
            return p
    runs = sorted([p for p in DIAG_ROOT.glob("identity-*") if p.is_dir()], key=lambda p: p.stat().st_mtime, reverse=True)
    return runs[0] if runs else None


def build_latest_identity_diagnostic_zip() -> Path:
    run = _latest_dir()
    if run is None:
        raise FileNotFoundError("Aucun diagnostic identité disponible")
    out = DIAG_ROOT / "gamesourcehub-identity-diagnostics-latest.zip"
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{out.name}.", suffix=".tmp", dir=str(out.parent))
    os.close(fd)
    tmp = Path(tmp_name)

    bindings = db.list_identity_bindings()
    steam_meta: dict[str, Any] = {"present": STEAM_CACHE.is_file()}
    if STEAM_CACHE.is_file():
        try:
            raw = json.loads(STEAM_CACHE.read_text(encoding="utf-8"))
            steam_meta.update({"source": raw.get("source"), "fetched_at": raw.get("fetched_at"), "apps": len(raw.get("apps") or [])})
        except Exception as exc:
            steam_meta["error"] = str(exc)

    readme = (
        "GameSourceHub identity diagnostic bundle\n"
        "=========================================\n\n"
        "events.jsonl          Per-title Steam/IGDB lookup evidence and decisions.\n"
        "summary.json          Result/stats for the background identity pass.\n"
        "bindings.json         Persisted identity bindings (no provider secrets).\n"
        "catalog.index.json    Unified compact index used by the review UI, when present.\n"
        "igdb-title-cache.json IGDB title lookup cache with titles/status/ids, when present.\n"
        "igdb-game-cache.json  Bound IGDB metadata/artwork cache, when present.\n"
        "run-history.json      Summaries of recent identity passes.\n"
        "steam-cache-meta.json Steam app-list cache metadata only (not the huge list).\n\n"
        "Twitch Client Secret, Steam Web API key, OAuth tokens and auth headers are never included.\n"
    )
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            zf.writestr("README.txt", readme)
            for name in ("events.jsonl", "summary.json"):
                p = run / name
                if p.is_file():
                    zf.write(p, name)
            # Keep every persisted binding. The generic _safe(list) helper intentionally
            # caps arbitrary event arrays at 500 entries, which made pre-0.1.66 identity
            # diagnostics silently omit most of a 20k-binding catalogue.
            safe_bindings = [_safe(row) for row in bindings]
            zf.writestr("bindings.json", json.dumps(safe_bindings, indent=2, ensure_ascii=False))
            zf.writestr("steam-cache-meta.json", json.dumps(_safe(steam_meta), indent=2, ensure_ascii=False))
            history = []
            for d in sorted([p for p in DIAG_ROOT.glob("identity-*") if p.is_dir()], key=lambda p: p.stat().st_mtime, reverse=True)[:5]:
                summary = d / "summary.json"
                if summary.is_file():
                    try:
                        history.append(_safe(json.loads(summary.read_text(encoding="utf-8"))))
                    except Exception:
                        pass
            zf.writestr("run-history.json", json.dumps(history, indent=2, ensure_ascii=False))
            if EXPORT_INDEX.is_file():
                zf.write(EXPORT_INDEX, "catalog.index.json")
            if IGDB_CACHE.is_file():
                zf.write(IGDB_CACHE, "igdb-title-cache.json")
            if IGDB_GAME_CACHE.is_file():
                zf.write(IGDB_GAME_CACHE, "igdb-game-cache.json")
        os.replace(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)
    return out
