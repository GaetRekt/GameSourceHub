from __future__ import annotations

import json
import io
import os
import re
import shutil
import tempfile
import threading
import zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app import db
from app.plugins import PLUGINS
from app.paths import state_root
from app.services import ops_observability

ROOT = state_root()
DATA_DIR = ROOT / "data"
DIAG_ROOT = DATA_DIR / "diagnostics"
EXPORTS = ROOT / "exports"

_EMBEDDED_URL_RE = re.compile(r"(?:https?://|magnet:\?)[^\s|\"'<>]+", re.I)
_SENSITIVE_QS_RE = re.compile(r"(?:token|auth|key|secret|password|passwd|session|sid|cookie|signature|sig)", re.I)


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")




def _display_path(path: Path) -> str:
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)

def sanitize_url(value: str | None) -> str | None:
    """Keep URLs useful for scraper debugging while redacting obvious secrets."""
    if not value:
        return value
    text = str(value)
    if text.startswith("magnet:"):
        # BTIH is enough to identify a magnet during diagnostics; tracker params are noisy.
        try:
            query = dict(parse_qsl(urlsplit(text).query, keep_blank_values=True))
            xt = query.get("xt")
            dn = query.get("dn")
            kept = [("xt", xt)] if xt else []
            if dn:
                kept.append(("dn", dn[:240]))
            return "magnet:?" + urlencode(kept)
        except Exception:
            return "magnet:<redacted>"
    try:
        parts = urlsplit(text)
    except Exception:
        return text[:2000]
    if not parts.scheme or not parts.netloc:
        return text[:2000]
    query = []
    for key, val in parse_qsl(parts.query, keep_blank_values=True):
        query.append((key, "<redacted>" if _SENSITIVE_QS_RE.search(key) else val[:500]))
    # URL userinfo is a real credential surface (https://user:pass@host/...) and
    # fragments are commonly used by web apps for bearer/session material.  Neither
    # is needed to debug a scraper request, so never put them in support bundles.
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        netloc = host + (f":{parts.port}" if parts.port else "")
    except ValueError:
        netloc = host
    return urlunsplit((parts.scheme, netloc, parts.path, urlencode(query), ""))[:3000]


def _unique_temp_path(out: Path) -> Path:
    """Reserve a unique sibling temp path for concurrent diagnostic exports."""
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{out.name}.", suffix=".tmp", dir=str(out.parent))
    os.close(fd)
    return Path(name)


def _safe_value(value: Any, *, depth: int = 0) -> Any:
    if depth > 5:
        return "<max-depth>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if value.startswith(("http://", "https://", "magnet:")) and not any(ch.isspace() for ch in value.strip()):
            return sanitize_url(value)
        text = value[:4000]
        if "://" in text or "magnet:" in text:
            # Multi-line settings (one feed URL per line, ``name|url``): sanitize each
            # embedded URL. Handing the whole value to urlsplit() silently dropped the
            # newlines and exported the feeds glued into one bogus URL.
            return _EMBEDDED_URL_RE.sub(lambda m: str(sanitize_url(m.group(0)) or ""), text)
        return text
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in list(value.items())[:200]:
            key = str(k)[:200]
            # "sid" inside residual/resident and numeric auth/password metrics
            # are not credentials. Actual secrets (including camelCase keys) stay
            # redacted; query-string policy remains deliberately conservative.
            metric = isinstance(v, (int, float, bool)) and key in {"auth_errors", "password_pct", "authentication_enabled", "authentication_required"}
            checked_key = re.sub(r"([a-z])([A-Z])", r"\1_\2", key).casefold()
            sensitive = bool(re.search(r"(?:token|auth|key|secret|password|passwd|session|cookie|signature)", checked_key)) or bool(re.search(r"(?:^|[_-])(?:sid|sig)(?:$|[_-])", checked_key))
            if sensitive and not metric:
                out[key] = "<redacted>"
            else:
                out[key] = _safe_value(v, depth=depth + 1)
        return out
    if isinstance(value, (list, tuple, set)):
        return [_safe_value(v, depth=depth + 1) for v in list(value)[:300]]
    return str(value)[:4000]


class DiagnosticCollector:
    """Thread-safe JSONL diagnostic stream attached to a scraper job.

    The normal human-readable job log stays compact.  This collector stores the
    machine-readable evidence needed to understand why discovered pages were
    accepted or rejected without spamming SQLite with thousands of verbose rows.
    """

    def __init__(self, job_id: int, source_slug: str, mode: str):
        self.job_id = int(job_id)
        self.source_slug = str(source_slug)
        self.mode = str(mode)
        self.started_at = utc_now()
        self.dir = DIAG_ROOT / f"job-{self.job_id:06d}-{self.source_slug}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.events_path = self.dir / "events.jsonl"
        self.summary_path = self.dir / "diagnostic-summary.json"
        self._fh = self.events_path.open("a", encoding="utf-8", buffering=1)
        self._lock = threading.RLock()
        self._events = 0
        self._event_types: Counter[str] = Counter()
        self._statuses: Counter[str] = Counter()
        self._reasons: Counter[str] = Counter()
        self._finalized = False
        self.emit("job_started", status="running", mode=self.mode)

    def emit(self, event: str, *, status: str | None = None, reason: str | None = None, **fields: Any) -> None:
        row: dict[str, Any] = {
            "ts": utc_now(),
            "job_id": self.job_id,
            "source": self.source_slug,
            "event": str(event),
        }
        if status:
            row["status"] = str(status)
        if reason:
            row["reason"] = str(reason)
        row.update(_safe_value(fields))
        encoded = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            if self._finalized:
                return
            self._fh.write(encoded + "\n")
            self._events += 1
            self._event_types[str(event)] += 1
            if status:
                self._statuses[str(status)] += 1
            if reason:
                self._reasons[str(reason)] += 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "schema": "gamesourcehub-diagnostics-v1",
                "job_id": self.job_id,
                "source": self.source_slug,
                "mode": self.mode,
                "started_at": self.started_at,
                "events": self._events,
                "event_types": dict(self._event_types),
                "statuses": dict(self._statuses),
                "reasons": dict(self._reasons),
                "events_file": _display_path(self.events_path),
            }

    def finalize(self, *, success: bool, summary: dict[str, Any] | None = None, error: str | None = None) -> dict[str, Any]:
        with self._lock:
            if self._finalized:
                try:
                    return json.loads(self.summary_path.read_text(encoding="utf-8"))
                except Exception:
                    return self.snapshot()
            self.emit(
                "job_finished",
                status="success" if success else "failed",
                reason="completed" if success else ((summary or {}).get("failure") or {}).get("reason", "exception"),
                error=error,
                export_summary=summary or {},
            )
            payload = self.snapshot()
            payload.update({
                "finished_at": utc_now(),
                "success": bool(success),
                "error": _safe_value(error),
                "export_summary": _safe_value(summary or {}),
            })
            self._fh.flush()
            try:
                os.fsync(self._fh.fileno())
            except OSError:
                pass
            self._fh.close()
            # Freeze the source manifest produced by this exact job. A later scan of
            # the same source must not change the evidence contained in this bundle.
            manifest_rel = (summary or {}).get("manifest") if isinstance(summary, dict) else None
            if manifest_rel:
                try:
                    manifest_src = (ROOT / str(manifest_rel)).resolve()
                    if ROOT in manifest_src.parents and manifest_src.is_file():
                        shutil.copy2(manifest_src, self.dir / "source-manifest.json")
                        payload["source_manifest_snapshot"] = _display_path(self.dir / "source-manifest.json")
                except Exception as snapshot_exc:
                    payload["source_manifest_snapshot_error"] = str(snapshot_exc)
            self._finalized = True
            self.summary_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            return payload


def diagnostic_dir_for_job(job_id: int, source_slug: str | None = None) -> Path | None:
    DIAG_ROOT.mkdir(parents=True, exist_ok=True)
    if source_slug:
        p = DIAG_ROOT / f"job-{int(job_id):06d}-{source_slug}"
        return p if p.exists() else None
    matches = sorted(DIAG_ROOT.glob(f"job-{int(job_id):06d}-*"))
    return matches[0] if matches else None


def _safe_config_for_job(source_slug: str) -> dict[str, Any]:
    if source_slug not in PLUGINS:
        return {}
    cls = PLUGINS[source_slug]
    state = db.get_source_config(source_slug)
    cfg = {f.key: f.default for f in cls.fields if f.default is not None}
    cfg.update(state.get("config") or {})
    secret_keys = {f.key for f in cls.fields if f.secret}
    return {k: ("<redacted>" if k in secret_keys and v else _safe_value(v)) for k, v in cfg.items()}


def _job_full_logs(job_id: int) -> list[dict[str, Any]]:
    return db.get_all_job_logs(job_id)


def render_job_logs_text(job_id: int) -> str:
    job = db.get_job(job_id, after_log_id=0, log_limit=50)
    if not job:
        raise KeyError(job_id)
    lines = [
        f"GameSourceHub job #{job_id}",
        f"source={job.get('source_slug')} mode={job.get('mode')} status={job.get('status')}",
        f"started_at={job.get('started_at')} finished_at={job.get('finished_at') or ''}",
        "",
    ]
    for row in _job_full_logs(job_id):
        lines.append(f"[{row.get('created_at')}] {row.get('message')}")
    return "\n".join(lines) + "\n"


_LOG_SECRET_RE = re.compile(
    r"(?i)\b(token|secret|password|passwd|authorization|cookie|session|api[-_]?key|client[-_]?secret)"
    r"(\s*[=:]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_LOG_BEARER_RE = re.compile(r"(?i)\bBearer\s+[^\s,;]+")


def _safe_support_log_line(text: str) -> str:
    """Redact common credentials in automatic support exports (review still needed)."""
    text = str(_safe_value(text))
    text = _LOG_BEARER_RE.sub("Bearer <redacted>", text)
    return _LOG_SECRET_RE.sub(lambda m: m.group(1) + m.group(2) + "<redacted>", text)


def _iter_global_job_log_lines(jobs: list[dict[str, Any]]):
    yield "GameSourceHub jobs/logs export\n"
    yield f"generated_at={utc_now()}\n"
    yield f"jobs={len(jobs)}\n\n"
    if not jobs:
        yield "Aucun job présent dans la base courante.\n"
    for job in reversed(jobs):
        jid = int(job.get("id") or 0)
        yield "=" * 78 + "\n"
        yield f"JOB #{jid} source={job.get('source_slug')} mode={job.get('mode')} status={job.get('status')}\n"
        yield f"started_at={job.get('started_at')} finished_at={job.get('finished_at') or ''}\n"
        summary = job.get("summary") or {}
        if summary:
            yield "summary=" + json.dumps(_safe_value(summary), ensure_ascii=False, separators=(",", ":")) + "\n"
        for row in db.iter_job_logs(jid):
            msg = str(row.get("message") or "")
            # Basic sanitization for an automatically exported support bundle.
            # Sensitive filenames/URLs can still require a manual review by the owner.
            msg = _safe_support_log_line(msg)
            yield f"[{row.get('created_at')}] {msg}\n"
        yield "\n"


def render_all_job_logs_text(*, limit: int = 500) -> str:
    """Return a support-friendly aggregate of recent jobs.

    The Jobs page used to expose only per-job exports. On a fresh deployment (or
    when the user simply has not selected a card yet) the buttons therefore appeared
    dead. Keep per-job downloads, but also provide a deterministic global export that
    is useful even with zero jobs.
    """
    jobs = db.list_jobs(max(1, min(int(limit or 500), 5000)))
    lines = [
        "GameSourceHub jobs/logs export",
        f"generated_at={utc_now()}",
        f"jobs={len(jobs)}",
        "",
    ]
    if not jobs:
        lines.append("Aucun job présent dans la base courante.")
        return "\n".join(lines) + "\n"
    for job in reversed(jobs):
        jid = int(job.get("id") or 0)
        lines.extend([
            "=" * 78,
            f"JOB #{jid} source={job.get('source_slug')} mode={job.get('mode')} status={job.get('status')}",
            f"started_at={job.get('started_at')} finished_at={job.get('finished_at') or ''}",
        ])
        summary = job.get("summary") or {}
        if summary:
            lines.append("summary=" + json.dumps(_safe_value(summary), ensure_ascii=False, separators=(",", ":")))
        for row in _job_full_logs(jid):
            lines.append(f"[{row.get('created_at')}] {row.get('message')}")
        lines.append("")
    return "\n".join(lines) + "\n"


def build_global_diagnostic_zip(*, job_limit: int = 100, diag_job_limit: int = 10) -> Path:
    """Build a redacted support bundle independent from job selection.

    This intentionally avoids copying the full unified catalogue or source manifests,
    which may contain large/direct URLs. Structured diagnostics were already sanitized
    by DiagnosticCollector and source secrets are redacted through plugin field metadata.
    """
    DIAG_ROOT.mkdir(parents=True, exist_ok=True)
    out_dir = DIAG_ROOT / "downloads"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "gamesourcehub-diagnostics-global.zip"
    tmp = _unique_temp_path(out)

    jobs = db.list_jobs(max(1, min(int(job_limit or 100), 1000)))
    safe_jobs = []
    for job in jobs:
        row = {k: v for k, v in dict(job).items() if k != "logs"}
        row["summary"] = _safe_value(row.get("summary") or {})
        safe_jobs.append(_safe_value(row))

    configs = {}
    for slug in sorted(PLUGINS):
        try:
            configs[slug] = _safe_config_for_job(slug)
        except Exception as exc:
            configs[slug] = {"error": f"{type(exc).__name__}: {exc}"}

    readme = (
        "GameSourceHub global diagnostic bundle\n"
        "=====================================\n\n"
        "jobs.json          Recent job metadata/summaries.\n"
        "logs-all.txt       Complete logs for the included jobs.\n"
        "source-configs.json Redacted source configuration (secret fields removed).\n"
        "runtime-overview.json Process RSS, cgroup OOM, SQLite WAL, disk and API aggregates.\n"
        "client-activity-sample.json Limited activity evidence, without IPs, URLs or tokens.\n"
        "jobs/*             Structured diagnostics (raw manifests excluded) for recent jobs.\n"
        "identity/*         Latest identity diagnostic when available.\n\n"
        "Raw manifests and the full unified catalogue are excluded.\n"
        "Review logs manually before sharing: unusual scraper messages may contain sensitive data.\n"
    )

    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            zf.writestr("README.txt", readme)
            zf.writestr("jobs.json", json.dumps(safe_jobs, indent=2, ensure_ascii=False))
            # Stream directly into the ZIP instead of holding every log in RAM.
            # A long-running scraper can generate millions of rows.
            with zf.open("logs-all.txt", "w", force_zip64=True) as raw:
                with io.TextIOWrapper(raw, encoding="utf-8", write_through=True) as sink:
                    for line in _iter_global_job_log_lines(jobs):
                        sink.write(line)
            zf.writestr("source-configs.json", json.dumps(_safe_value(configs), indent=2, ensure_ascii=False))
            zf.writestr("runtime-overview.json", json.dumps(ops_observability.snapshot(), indent=2, ensure_ascii=False))
            zf.writestr("client-activity-sample.json", json.dumps(ops_observability.recent_activity_sample(), indent=2, ensure_ascii=False))

            for job in jobs[: max(0, int(diag_job_limit or 0))]:
                jid = int(job.get("id") or 0)
                source = str(job.get("source_slug") or "unknown")
                diag_dir = diagnostic_dir_for_job(jid, source)
                if not diag_dir:
                    continue
                prefix = f"jobs/job-{jid:06d}-{source}/"
                for name in ("events.jsonl", "diagnostic-summary.json"):
                    p = diag_dir / name
                    if p.is_file() and p.stat().st_size <= 50 * 1024 * 1024:
                        zf.write(p, prefix + name)

            identity_root = DATA_DIR / "identity-diagnostics"
            latest = identity_root / "LATEST"
            if latest.is_file():
                try:
                    run_name = latest.read_text(encoding="utf-8").strip()
                    run_dir = identity_root / run_name
                    if run_name and run_dir.is_dir():
                        zf.writestr("identity/LATEST", run_name + "\n")
                        for name in ("summary.json", "events.jsonl"):
                            p = run_dir / name
                            if p.is_file() and p.stat().st_size <= 50 * 1024 * 1024:
                                zf.write(p, "identity/" + name)
                except Exception:
                    pass
        os.replace(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)
    return out


def build_job_diagnostic_zip(job_id: int) -> Path:
    job = db.get_job(job_id, after_log_id=0, log_limit=50)
    if not job:
        raise KeyError(job_id)
    source_slug = str(job.get("source_slug") or "unknown")
    diag_dir = diagnostic_dir_for_job(job_id, source_slug)
    out_dir = DIAG_ROOT / "downloads"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"gamesourcehub-job-{int(job_id):06d}-{source_slug}-diagnostics.zip"
    tmp = _unique_temp_path(out)

    job_payload = {k: v for k, v in job.items() if k != "logs"}
    job_payload["config"] = _safe_config_for_job(source_slug)

    readme = (
        "GameSourceHub diagnostic bundle\n"
        "===============================\n\n"
        "logs.txt                  Complete human-readable job logs.\n"
        "job.json                  Job metadata, export summary and redacted source config.\n"
        "events.jsonl              Structured per-page/per-parser events when supported.\n"
        "diagnostic-summary.json   Counts grouped by status/reason/event.\n"
        "source-manifest.json      Source manifest generated by the job when available.\n"
        "filtered_non_games.json   Torrminatorr quarantine when available.\n\n"
        "Secrets from plugin password fields and obvious token-like query parameters are redacted.\n"
    )

    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            zf.writestr("README.txt", readme)
            zf.writestr("logs.txt", render_job_logs_text(job_id))
            zf.writestr("job.json", json.dumps(_safe_value(job_payload), indent=2, ensure_ascii=False))
            manifest_added = False
            if diag_dir:
                for name in ("events.jsonl", "diagnostic-summary.json"):
                    p = diag_dir / name
                    if p.is_file():
                        zf.write(p, name)
                        if name == "source-manifest.json":
                            manifest_added = True
            if not manifest_added:
                # Legacy jobs (pre-v0.1.22) have no frozen snapshot. Include the current
                # source manifest as a best-effort fallback and label that in job.json.
                manifest = EXPORTS / "manifest" / f"{source_slug}.json"
                if manifest.is_file():
                    zf.write(manifest, "source-manifest-current-fallback.json")
            if source_slug == "torrminatorr":
                quarantine = DATA_DIR / "torrminatorr" / "filtered_non_games.json"
                if quarantine.is_file():
                    zf.write(quarantine, "filtered_non_games.json")
                state = DATA_DIR / "torrminatorr" / "scraper_state.json"
                if state.is_file():
                    zf.write(state, "scraper_state.json")
        os.replace(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)
    return out


def purge_job_diagnostics(job_ids: list[int]) -> dict[str, int]:
    """Remove on-disk diagnostics belonging to explicitly purged jobs."""
    wanted = {int(x) for x in job_ids if int(x) > 0}
    if not wanted:
        return {"diagnostic_dirs": 0, "diagnostic_files": 0}
    DIAG_ROOT.mkdir(parents=True, exist_ok=True)
    removed_dirs = 0
    removed_files = 0
    for p in list(DIAG_ROOT.iterdir()):
        if p.name == "downloads":
            continue
        m = re.match(r"job-(\d+)-", p.name)
        if not m or int(m.group(1)) not in wanted:
            continue
        if p.is_dir():
            removed_files += sum(1 for x in p.rglob("*") if x.is_file())
            shutil.rmtree(p, ignore_errors=True)
            removed_dirs += 1
        elif p.is_file():
            p.unlink(missing_ok=True)
            removed_files += 1
    downloads = DIAG_ROOT / "downloads"
    if downloads.exists():
        for p in list(downloads.glob("gamesourcehub-job-*-diagnostics.zip")):
            m = re.match(r"gamesourcehub-job-(\d+)-", p.name)
            if m and int(m.group(1)) in wanted:
                p.unlink(missing_ok=True)
                removed_files += 1
    return {"diagnostic_dirs": removed_dirs, "diagnostic_files": removed_files}


def cleanup_diagnostics(retention_days: int) -> dict[str, int]:
    DIAG_ROOT.mkdir(parents=True, exist_ok=True)
    cutoff = datetime.now(timezone.utc).timestamp() - max(1, int(retention_days)) * 86400
    removed_dirs = 0
    removed_files = 0
    for p in list(DIAG_ROOT.iterdir()):
        if p.name == "downloads":
            continue
        try:
            old = p.stat().st_mtime < cutoff
        except FileNotFoundError:
            continue
        if not old:
            continue
        if p.is_dir():
            removed_files += sum(1 for x in p.rglob("*") if x.is_file())
            shutil.rmtree(p, ignore_errors=True)
            removed_dirs += 1
        elif p.is_file():
            p.unlink(missing_ok=True)
            removed_files += 1
    downloads = DIAG_ROOT / "downloads"
    if downloads.exists():
        for p in downloads.glob("*.zip"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink(missing_ok=True)
                    removed_files += 1
            except FileNotFoundError:
                pass
    return {"diagnostic_dirs": removed_dirs, "diagnostic_files": removed_files}
