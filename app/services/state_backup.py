from __future__ import annotations

import io
import json
import os
import re
import shutil
import stat
import tempfile
import threading
import time
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from app import db
from app.catalog import utc_now
from app.services.exporter import build_unified  # compatibility hook for older tests/extensions
from app.paths import state_root

ROOT = state_root()
DATA = ROOT / "data"
SCHEMA = "gamesourcehub-state-backup-v1"
META_NAME = "gamesourcehub-state-backup.json"
IDENTITY_STATE_NAME = "gamesourcehub-identity-bindings.json"
IDENTITY_STATE_SCHEMA = "gamesourcehub-identity-bindings-v1"
def _env_mib(name: str, default_mib: int, *, minimum_mib: int = 1) -> int:
    raw = str(os.getenv(name, "") or "").strip()
    try:
        mib = int(raw) if raw else int(default_mib)
    except (TypeError, ValueError):
        mib = int(default_mib)
    return max(int(minimum_mib), mib) * 1024 * 1024


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = str(os.getenv(name, "") or "").strip()
    try:
        value = int(raw) if raw else int(default)
    except (TypeError, ValueError):
        value = int(default)
    return max(int(minimum), value)


# v0.1.179: result backups can legitimately contain multi-gigabyte manifests/caches.
# Keep hard anti-zip-bomb limits, but make them suitable for server-to-server migration
# and configurable for unusually large installations.
MAX_ARCHIVE_BYTES = _env_mib("GSH_STATE_BACKUP_MAX_ARCHIVE_MIB", 8192, minimum_mib=64)
MAX_UNCOMPRESSED_BYTES = _env_mib("GSH_STATE_BACKUP_MAX_UNCOMPRESSED_MIB", 32768, minimum_mib=256)
MAX_ARCHIVE_MEMBERS = _env_int("GSH_STATE_BACKUP_MAX_MEMBERS", 250_000, minimum=1_000)
MAX_TOTAL_COMPRESSION_RATIO = _env_int("GSH_STATE_BACKUP_MAX_RATIO", 1000, minimum=10)
MIN_FREE_BYTES = _env_mib("GSH_STATE_BACKUP_MIN_FREE_MIB", 1024, minimum_mib=128)
_LOCK = threading.RLock()
_POST_IMPORT_LOCK = threading.Lock()
_POST_IMPORT_STATE: dict[str, Any] = {
    "running": False,
    "phase": "idle",
    "started_at": None,
    "finished_at": None,
    "last_error": None,
    "pc_derivatives": None,
    "romdeck": None,
    "identity_reindex": None,
}

# Durable scraper/catalog state only. app.db/configuration is intentionally handled
# by the separate configuration backup so restoring results cannot overwrite secrets,
# schedules, or application settings by surprise.
_ALLOWED_FILES = {
    "data/unified/catalog.json",
    "data/torrminatorr/scraper_state.json",
    "data/torrminatorr/hydra_source.json",
    "data/torrminatorr/filtered_non_games.json",
}
_ALLOWED_PREFIXES = (
    "data/source-manifests/",
    "data/source-manifests-complete/",
    "data/hydra_sources/snapshots/",
    "data/hydra_sources/cache/",
    "data/identity-cache/",
    "data/quarantine/",
    "data/checkpoints/",
    "data/source-runtime/",
    "data/romdeck-source-manifests/",
)


def _allowed(rel: str) -> bool:
    rel = rel.replace("\\", "/")
    return rel in _ALLOWED_FILES or any(rel.startswith(prefix) for prefix in _ALLOWED_PREFIXES)


def _iter_state_files() -> list[Path]:
    paths: list[Path] = []
    for rel in sorted(_ALLOWED_FILES):
        p = ROOT / rel
        if p.is_file():
            paths.append(p)
    for prefix in _ALLOWED_PREFIXES:
        base = ROOT / prefix
        if base.exists():
            paths.extend(sorted(p for p in base.rglob("*") if p.is_file()))
    # Never back up temporary files left by an interrupted atomic write.
    return [p for p in paths if not p.name.endswith(".tmp") and not p.name.endswith(".restore-tmp")]


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except Exception:
        return None


_OVERVIEW_HEAD_LIMIT = 32 * 1024 * 1024
_OVERVIEW_CHUNK = 1024 * 1024
_OVERVIEW_CACHE_MAX = 512
_OVERVIEW_LOCK = threading.Lock()
_OVERVIEW_CACHE: dict[tuple[str, str], tuple[tuple[int, int, int], dict[str, Any] | None]] = {}
# In ``json.dumps(..., indent=2)`` output every raw newline is formatting (newlines in
# strings are escaped): an element of a top-level list starts a line indented by
# exactly four spaces, and the list closes on a line indented by exactly two.
_ELEMENT_OR_END = re.compile(rb"\n(?:    [^ \]}]|  \])")


def _scan_indented_document(path: Path, list_key: str) -> dict[str, Any] | None:
    marker = b'\n  "' + list_key.encode() + b'": '
    with path.open("rb") as fh:
        buf = bytearray()
        while True:
            chunk = fh.read(_OVERVIEW_CHUNK)
            if not chunk:
                return None
            previous = len(buf)
            buf.extend(chunk)
            at = buf.find(marker, max(0, previous - len(marker)))
            if at >= 0:
                break
            if len(buf) > _OVERVIEW_HEAD_LIMIT:
                return None
        try:
            head = json.loads(bytes(buf[:at]).rstrip().rstrip(b",") + b"}")
        except ValueError:
            return None
        if not isinstance(head, dict):
            return None
        window = bytes(buf[at + len(marker):])
        del buf
        while len(window) < 2:
            more = fh.read(_OVERVIEW_CHUNK)
            if not more:
                return None
            window += more
        if window.startswith(b"[]"):
            return {"head": head, "count": 0, "present": True}
        if not window.startswith(b"["):
            return None
        window = window[1:]
        count = 0
        while True:
            more = fh.read(_OVERVIEW_CHUNK)
            final = not more
            limit = len(window) if final else max(0, len(window) - 5)
            for match in _ELEMENT_OR_END.finditer(window):
                if match.start() >= limit:
                    break
                if match.group().endswith(b"]") and match.group().startswith(b"\n  ]"):
                    return {"head": head, "count": count, "present": True}
                count += 1
            if final:
                return None  # truncated document: let the full parser decide
            window = window[limit:] + more


def _document_overview(path: Path, list_key: str = "items") -> dict[str, Any] | None:
    """Header keys plus the length of one top-level list, without materialising it.

    v0.1.182: the results summary (Santé tab, every backup download) used to
    ``json.loads`` every source manifest twice and the whole unified catalogue just to
    count items: ~4 s and ~600 MiB of RAM on a 200 MiB catalogue, per click. Files
    written by GameSourceHub (``indent=2``) are now counted while streaming and the
    result is memoised per file version; any other layout falls back to the parser.
    """
    try:
        st = path.stat()
    except OSError:
        return None
    version = (int(st.st_size), int(st.st_mtime_ns), int(st.st_ino))
    cache_key = (str(path), list_key)
    with _OVERVIEW_LOCK:
        cached = _OVERVIEW_CACHE.get(cache_key)
        if cached is not None and cached[0] == version:
            return cached[1]
    try:
        result = _scan_indented_document(path, list_key)
    except OSError:
        result = None
    if result is None:
        raw = _read_json(path)
        if raw is None:
            result = None
        else:
            rows = raw.get(list_key)
            result = {
                "head": {k: v for k, v in raw.items() if k != list_key},
                "count": len(rows) if isinstance(rows, list) else len(rows or []),
                "present": bool(raw),
            }
    with _OVERVIEW_LOCK:
        if len(_OVERVIEW_CACHE) >= _OVERVIEW_CACHE_MAX:
            _OVERVIEW_CACHE.clear()
        _OVERVIEW_CACHE[cache_key] = (version, result)
    return result


def state_summary() -> dict[str, Any]:
    sources: dict[str, Any] = {}
    current = DATA / "source-manifests"
    complete = DATA / "source-manifests-complete"
    slugs = set()
    if current.exists():
        slugs.update(p.stem for p in current.glob("*.json"))
    if complete.exists():
        slugs.update(p.stem for p in complete.glob("*.json"))
    for slug in sorted(slugs):
        cur = _document_overview(current / f"{slug}.json") or {}
        comp = _document_overview(complete / f"{slug}.json") or {}
        cur_head = cur.get("head") or {}
        sources[slug] = {
            "current_items": int(cur.get("count") or 0),
            "current_complete": ((cur_head.get("scan") or {}) if isinstance(cur_head.get("scan"), dict) else {}).get("baseline_complete") is True,
            "complete_items": int(comp.get("count") or 0),
            "has_complete": bool(comp.get("present")),
        }
    rom_sources: dict[str, Any] = {}
    rom_current = DATA / "romdeck-source-manifests"
    if rom_current.exists():
        for path in sorted(rom_current.glob("*.json")):
            raw = _document_overview(path, "games") or {}
            head = raw.get("head") or {}
            rom_sources[path.stem] = {
                "items": int(raw.get("count") or 0),
                "domain": head.get("domain"),
                "scan_mode": ((head.get("scan") or {}) if isinstance(head.get("scan"), dict) else {}).get("mode"),
            }
    unified = _document_overview(DATA / "unified" / "catalog.json") or {}
    try:
        from app import db
        db.init_db()
        # Only counts are needed here. Materialising/sorting tens of thousands of
        # identity rows made the otherwise-streaming summary unnecessarily expensive.
        with db.connect() as dbh:
            identity_bindings = int(dbh.execute("SELECT COUNT(*) FROM identity_bindings").fetchone()[0] or 0)
            identity_reviews = int(dbh.execute("SELECT COUNT(*) FROM identity_reviews").fetchone()[0] or 0)
    except Exception:
        identity_bindings = 0
        identity_reviews = 0
    return {
        "sources": sources,
        "rom_sources": rom_sources,
        "unified_items": int(unified.get("count") or 0),
        "files": len(_iter_state_files()),
        "identity_bindings": identity_bindings,
        "identity_reviews": identity_reviews,
        "backup_limits": {
            "archive_bytes": MAX_ARCHIVE_BYTES,
            "uncompressed_bytes": MAX_UNCOMPRESSED_BYTES,
            "members": MAX_ARCHIVE_MEMBERS,
            "max_ratio": MAX_TOTAL_COMPRESSION_RATIO,
            "min_free_bytes": MIN_FREE_BYTES,
        },
    }


def _identity_state_snapshot() -> dict[str, Any]:
    """Portable identity result state (bindings/reviews), excluding credentials.

    Bindings live in app.db, unlike provider caches.  Older result backups therefore
    restored the catalog/cache but not the already-reviewed identity decisions.  Keep
    this as a synthetic JSON member so result backups remain portable without copying
    the whole database or application secrets.
    """
    from app import db
    db.init_db()

    bindings = []
    for row in db.list_identity_bindings():
        try:
            external_ids = json.loads(row.get("external_ids_json") or "{}")
        except Exception:
            external_ids = {}
        if not isinstance(external_ids, dict):
            external_ids = {}
        if row.get("steam_appid") and not external_ids.get("steam_appid"):
            external_ids["steam_appid"] = str(row.get("steam_appid"))
        if row.get("igdb_id") and not external_ids.get("igdb_id"):
            external_ids["igdb_id"] = str(row.get("igdb_id"))
        bindings.append({
            "binding_key": str(row.get("binding_key") or ""),
            "canonical_title": str(row.get("canonical_title") or ""),
            "external_ids": {str(k): str(v) for k, v in external_ids.items() if str(k).strip() and str(v).strip()},
            "confidence": float(row.get("confidence") or 0.0),
            "match_method": str(row.get("match_method") or ""),
            "locked": bool(row.get("locked")),
        })
    bindings.sort(key=lambda x: x["binding_key"])

    reviews = []
    for row in db.list_identity_reviews():
        reviews.append({
            "binding_key": str(row.get("binding_key") or ""),
            "status": str(row.get("status") or ""),
            "note": str(row.get("note") or "")[:2000],
        })
    reviews.sort(key=lambda x: x["binding_key"])
    return {
        "schema": IDENTITY_STATE_SCHEMA,
        "exported_at": utc_now(),
        "bindings": bindings,
        "reviews": reviews,
    }


def _identity_state_comparable(raw: dict[str, Any] | None) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    return {
        "bindings": sorted(list(raw.get("bindings") or []), key=lambda x: str((x or {}).get("binding_key") or "")),
        "reviews": sorted(list(raw.get("reviews") or []), key=lambda x: str((x or {}).get("binding_key") or "")),
    }


def _validate_identity_state(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict) or raw.get("schema") != IDENTITY_STATE_SCHEMA:
        raise ValueError("État des bindings identité invalide")
    bindings = raw.get("bindings")
    reviews = raw.get("reviews")
    if not isinstance(bindings, list) or len(bindings) > 200_000:
        raise ValueError("Liste des bindings identité invalide")
    if not isinstance(reviews, list) or len(reviews) > 200_000:
        raise ValueError("Liste des revues identité invalide")
    for row in bindings:
        if not isinstance(row, dict) or not str(row.get("binding_key") or "").strip():
            raise ValueError("Binding identité invalide dans la sauvegarde")
        if not isinstance(row.get("external_ids") or {}, dict):
            raise ValueError("external_ids invalide dans un binding")
    for row in reviews:
        if not isinstance(row, dict) or not str(row.get("binding_key") or "").strip():
            raise ValueError("Revue identité invalide dans la sauvegarde")
    return raw


def _restore_identity_state(raw: dict[str, Any]) -> dict[str, int]:
    """Merge portable identity state without deleting local locked/manual decisions."""
    from app import db

    raw = _validate_identity_state(raw)
    bindings = 0
    reviews = 0
    for row in raw.get("bindings") or []:
        db.upsert_identity_binding(
            str(row.get("binding_key") or ""),
            str(row.get("canonical_title") or ""),
            dict(row.get("external_ids") or {}),
            confidence=float(row.get("confidence") or 0.0),
            match_method=str(row.get("match_method") or "restored_binding"),
            locked=bool(row.get("locked")),
        )
        bindings += 1
    for row in raw.get("reviews") or []:
        db.upsert_identity_review(
            str(row.get("binding_key") or ""),
            str(row.get("status") or "pending"),
            note=str(row.get("note") or "")[:2000],
        )
        reviews += 1
    return {"bindings": bindings, "reviews": reviews}


def _backup_meta(
    files: list[Path], *, summary: dict[str, Any] | None = None,
    identity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    identity = identity if identity is not None else _identity_state_snapshot()
    return {
        "schema": SCHEMA,
        "exported_at": utc_now(),
        "summary": summary if summary is not None else state_summary(),
        "files": [str(p.relative_to(ROOT)).replace("\\", "/") for p in files],
        "identity": {"bindings": len(identity.get("bindings") or []), "reviews": len(identity.get("reviews") or [])},
    }


def _write_backup_members(
    zf: zipfile.ZipFile, files: list[Path], meta: dict[str, Any], identity: dict[str, Any],
) -> None:
    zf.writestr(META_NAME, json.dumps(meta, indent=2, ensure_ascii=False) + "\n")
    zf.writestr(IDENTITY_STATE_NAME, json.dumps(identity, indent=2, ensure_ascii=False) + "\n")
    for p in files:
        rel = str(p.relative_to(ROOT)).replace("\\", "/")
        zf.write(p, rel)


def build_state_backup() -> tuple[bytes, dict[str, Any]]:
    """Build the downloadable results backup in memory.

    Kept for callers that need the bytes. The HTTP download streams through
    :func:`write_state_backup` instead (v0.1.182), so a large archive is never held
    twice in process RAM (``BytesIO`` plus its ``getvalue()`` copy).
    """
    with _LOCK:
        files = _iter_state_files()
        identity = _identity_state_snapshot()
        meta = _backup_meta(files, identity=identity)
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=4) as zf:
            _write_backup_members(zf, files, meta, identity)
        payload = out.getvalue()
        if len(payload) > MAX_ARCHIVE_BYTES:
            raise ValueError(f"Sauvegarde de résultats trop volumineuse (> {MAX_ARCHIVE_BYTES // (1024 * 1024)} MiB)")
        return payload, meta


def write_state_backup(path: Path) -> dict[str, Any]:
    """Write the same archive as :func:`build_state_backup` straight to ``path``."""
    with _LOCK:
        files = _iter_state_files()
        identity = _identity_state_snapshot()
        meta = _backup_meta(files, identity=identity)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=4) as zf:
                _write_backup_members(zf, files, meta, identity)
            if path.stat().st_size > MAX_ARCHIVE_BYTES:
                raise ValueError(f"Sauvegarde de résultats trop volumineuse (> {MAX_ARCHIVE_BYTES // (1024 * 1024)} MiB)")
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return meta


def _write_safety_backup(path: Path) -> dict[str, Any]:
    """Stream a pre-restore safety backup directly to disk at a fast compression level."""
    files = _iter_state_files()
    # Counting/parsing every large manifest just to describe the local rollback file
    # used to add noticeable latency. The rollback only needs a trustworthy file list.
    summary = {"files": len(files), "fast_safety_backup": True}
    identity = _identity_state_snapshot()
    meta = _backup_meta(files, summary=summary, identity=identity)
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        _write_backup_members(zf, files, meta, identity)
    if path.stat().st_size > MAX_ARCHIVE_BYTES:
        path.unlink(missing_ok=True)
        raise ValueError(f"Sauvegarde de sécurité trop volumineuse (> {MAX_ARCHIVE_BYTES // (1024 * 1024)} MiB)")
    return meta


def _safe_member(info: zipfile.ZipInfo) -> str:
    name = str(info.filename or "").replace("\\", "/")
    path = PurePosixPath(name)
    if not name or path.is_absolute() or ".." in path.parts:
        raise ValueError(f"Chemin ZIP non sûr: {name!r}")
    mode = (info.external_attr >> 16) & 0xFFFF
    file_type = stat.S_IFMT(mode)
    if file_type and file_type not in {stat.S_IFREG, stat.S_IFDIR}:
        raise ValueError(f"Type de fichier ZIP interdit: {name}")
    return name


def _validate_manifest(name: str, raw: Any, *, require_complete: bool = False) -> None:
    if not isinstance(raw, dict) or raw.get("schema") != "gamesourcehub-manifest-v1":
        raise ValueError(f"Manifest GameSourceHub invalide: {name}")
    stem = Path(name).stem
    if str(raw.get("source") or "") != stem:
        raise ValueError(f"Source incohérente dans {name}: {raw.get('source')!r} != {stem!r}")
    if not isinstance(raw.get("items"), list):
        raise ValueError(f"Liste items invalide dans {name}")
    if require_complete and ((raw.get("scan") or {}).get("baseline_complete") is not True):
        raise ValueError(f"Snapshot déclaré complet mais baseline_complete != true: {name}")


def _validate_json_member(name: str, raw: Any) -> None:
    if name.startswith("data/source-manifests/") and name.endswith(".json"):
        _validate_manifest(name, raw)
    elif name.startswith("data/source-manifests-complete/") and name.endswith(".json"):
        _validate_manifest(name, raw, require_complete=True)
    elif name == "data/unified/catalog.json":
        if not isinstance(raw, dict) or raw.get("schema") != "gamesourcehub-manifest-v1" or not isinstance(raw.get("items"), list):
            raise ValueError("Catalogue unified invalide dans la sauvegarde")
    elif name.startswith("data/romdeck-source-manifests/") and name.endswith(".json"):
        if (
            not isinstance(raw, dict)
            or raw.get("schema") != "romdeck-source-v1"
            or raw.get("domain") != "rom"
            or not isinstance(raw.get("games"), list)
        ):
            raise ValueError(f"Manifest ROMDeck invalide dans {name}")
        if str(raw.get("source") or "") != Path(name).stem:
            raise ValueError(f"Source ROM incohérente dans {name}")
    elif name.startswith("data/quarantine/") and name.endswith(".json"):
        rows = raw.get("urls") if isinstance(raw, dict) else raw
        if not isinstance(rows, list):
            raise ValueError(f"Quarantaine invalide dans {name}")
        for row in rows:
            url = row if isinstance(row, str) else (row.get("url") if isinstance(row, dict) else None)
            if not isinstance(url, str) or not url.strip():
                raise ValueError(f"Entrée de quarantaine invalide dans {name}")
    elif name.startswith("data/checkpoints/") and name.endswith(".json"):
        # Checkpoints are disposable acceleration/resume state, not authoritative
        # catalog data. Keep known schemas strict when validating a restored member,
        # but the archive importer can safely skip an unknown/legacy checkpoint
        # instead of rejecting an otherwise healthy multi-GiB migration.
        allowed_checkpoint_schemas = {
            "gamesourcehub-onlinefix-full-checkpoint-v1",
            "gamesourcehub-romspedia-full-checkpoint-v1",
            "gamesourcehub-ankergames-full-cache-v1",
        }
        if not isinstance(raw, dict) or raw.get("schema") not in allowed_checkpoint_schemas:
            raise ValueError(f"Checkpoint scraper invalide dans {name}")
        if not isinstance(raw.get("items"), list):
            raise ValueError(f"Checkpoint sans liste items dans {name}")
    elif name.startswith("data/source-runtime/") and name.endswith(".json"):
        if not isinstance(raw, dict) or raw.get("schema") != "gamesourcehub-source-runtime-v1":
            raise ValueError(f"État runtime source invalide dans {name}")


ArchiveInput = bytes | bytearray | str | Path


def _archive_size(source: ArchiveInput) -> int:
    if isinstance(source, (bytes, bytearray)):
        return len(source)
    try:
        return Path(source).stat().st_size
    except OSError as exc:
        raise ValueError(f"Archive de sauvegarde inaccessible: {exc}") from exc


def _open_archive(source: ArchiveInput) -> zipfile.ZipFile:
    try:
        if isinstance(source, (bytes, bytearray)):
            return zipfile.ZipFile(io.BytesIO(bytes(source)), "r")
        return zipfile.ZipFile(Path(source), "r")
    except zipfile.BadZipFile as exc:
        raise ValueError("Fichier de sauvegarde ZIP invalide") from exc


def _archive_layout(source: ArchiveInput) -> tuple[zipfile.ZipFile, list[zipfile.ZipInfo], dict[str, zipfile.ZipInfo], int]:
    archive_bytes = _archive_size(source)
    if archive_bytes <= 0:
        raise ValueError("Archive ZIP vide")
    if archive_bytes > MAX_ARCHIVE_BYTES:
        raise ValueError(f"Archive trop volumineuse (> {MAX_ARCHIVE_BYTES // (1024 * 1024)} MiB)")
    zf = _open_archive(source)
    infos = zf.infolist()
    if len(infos) > MAX_ARCHIVE_MEMBERS:
        zf.close()
        raise ValueError(f"Archive contenant trop de fichiers (> {MAX_ARCHIVE_MEMBERS})")
    total = sum(max(0, int(i.file_size or 0)) for i in infos)
    if total > MAX_UNCOMPRESSED_BYTES:
        zf.close()
        raise ValueError(
            f"Archive décompressée trop volumineuse (> {MAX_UNCOMPRESSED_BYTES // (1024 * 1024)} MiB)"
        )
    compressed_total = sum(max(0, int(i.compress_size or 0)) for i in infos if not i.is_dir())
    # A very high aggregate ratio is a strong zip-bomb signal. Keep this secondary
    # guard deliberately permissive because large JSON manifests compress very well.
    if total >= 64 * 1024 * 1024 and compressed_total > 0:
        ratio = total / compressed_total
        if ratio > MAX_TOTAL_COMPRESSION_RATIO:
            zf.close()
            raise ValueError(
                f"Archive suspecte: ratio de compression trop élevé ({ratio:.0f}x > {MAX_TOTAL_COMPRESSION_RATIO}x)"
            )
    by_name: dict[str, zipfile.ZipInfo] = {}
    for info in infos:
        if info.is_dir():
            continue
        safe_name = _safe_member(info)
        if safe_name in by_name:
            zf.close()
            raise ValueError(f"Archive contenant un chemin ZIP dupliqué: {safe_name}")
        by_name[safe_name] = info
    if META_NAME not in by_name:
        zf.close()
        raise ValueError("Métadonnées de sauvegarde GameSourceHub absentes")
    return zf, infos, by_name, total


def _decode_meta(zf: zipfile.ZipFile) -> dict[str, Any]:
    try:
        meta = json.loads(zf.read(META_NAME).decode("utf-8"))
    except Exception as exc:
        raise ValueError("Métadonnées de sauvegarde illisibles") from exc
    if not isinstance(meta, dict) or meta.get("schema") != SCHEMA:
        raise ValueError("Format de sauvegarde des résultats inconnu")
    return meta



def _checkpoint_member_status(name: str, content: bytes) -> tuple[bool, str | None]:
    """Return whether a checkpoint/cache should be restored.

    Scraper checkpoints are explicitly non-authoritative and each plugin already
    validates its own schema before reuse.  A stale checkpoint from an older
    GameSourceHub release must therefore never make a full results migration fail.
    Known schemas are restored; unknown or malformed checkpoint files are skipped
    and reported to the caller.
    """
    if not (name.startswith("data/checkpoints/") and name.endswith(".json")):
        return True, None
    try:
        raw = json.loads(content.decode("utf-8"))
    except Exception:
        return False, "JSON illisible"
    if not isinstance(raw, dict):
        return False, "structure JSON non objet"
    schema = str(raw.get("schema") or "").strip()
    allowed = {
        "gamesourcehub-onlinefix-full-checkpoint-v1",
        "gamesourcehub-romspedia-full-checkpoint-v1",
        "gamesourcehub-ankergames-full-cache-v1",
    }
    if schema not in allowed:
        return False, f"schéma legacy/inconnu: {schema or 'absent'}"
    if not isinstance(raw.get("items"), list):
        return False, "liste items absente/invalide"
    return True, None

def _validate_member_bytes(name: str, content: bytes) -> None:
    if not name.endswith(".json"):
        return
    if name == IDENTITY_STATE_NAME:
        try:
            raw = json.loads(content.decode("utf-8"))
        except Exception as exc:
            raise ValueError("JSON des bindings identité illisible") from exc
        _validate_identity_state(raw)
        return
    # Only the structured state classes below need semantic validation. Hydra cache
    # payloads/snapshots can have provider-specific schemas and were historically
    # accepted as opaque files after the path allow-list check.
    needs_json_validation = (
        name.startswith("data/source-manifests/")
        or name.startswith("data/source-manifests-complete/")
        or name == "data/unified/catalog.json"
        or name.startswith("data/romdeck-source-manifests/")
        or name.startswith("data/quarantine/")
        or name.startswith("data/checkpoints/")
        or name.startswith("data/source-runtime/")
    )
    if not needs_json_validation:
        return
    try:
        raw = json.loads(content.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"JSON illisible dans {name}") from exc
    _validate_json_member(name, raw)


def inspect_state_backup(payload: ArchiveInput) -> dict[str, Any]:
    zf, _infos, by_name, total = _archive_layout(payload)
    with zf:
        meta = _decode_meta(zf)
        allowed_files = [n for n in by_name if n != META_NAME]
        unknown = [n for n in allowed_files if n != IDENTITY_STATE_NAME and not _allowed(n)]
        if unknown:
            raise ValueError(f"Archive contenant des chemins non autorisés: {unknown[0]}")
        restored_files: list[str] = []
        skipped_files: list[dict[str, str]] = []
        warnings: list[str] = []
        for name in allowed_files:
            if name.endswith(".json"):
                content = zf.read(name)
                ok, reason = _checkpoint_member_status(name, content)
                if not ok:
                    skipped_files.append({"path": name, "reason": str(reason or "checkpoint non compatible")})
                    warnings.append(f"Checkpoint ignoré: {name} ({reason or 'non compatible'})")
                    continue
                _validate_member_bytes(name, content)
            restored_files.append(name)
        return {
            "meta": meta,
            "files": restored_files,
            "skipped_files": skipped_files,
            "warnings": warnings,
            "compressed_bytes": _archive_size(payload),
            "uncompressed_bytes": total,
            "members": {
                n: {"size": int(by_name[n].file_size or 0), "crc": int(by_name[n].CRC or 0)}
                for n in restored_files
            },
        }


def _inspect_and_stage_state_backup(payload: ArchiveInput, staging: Path) -> dict[str, Any]:
    """Validate and extract in one decompression pass.

    v0.1.63 validated every large JSON member and then decompressed it a second time to
    stage the restore. A 30+ MiB compressed archive can represent hundreds of MiB of
    JSON, so avoiding that second pass materially reduces import time and memory churn.
    """
    zf, _infos, by_name, total = _archive_layout(payload)
    try:
        free_bytes = shutil.disk_usage(staging.parent).free
    except OSError:
        free_bytes = 0
    if free_bytes and free_bytes < total + MIN_FREE_BYTES:
        zf.close()
        need_gib = (total + MIN_FREE_BYTES) / (1024 ** 3)
        free_gib = free_bytes / (1024 ** 3)
        raise ValueError(
            f"Espace disque insuffisant pour restaurer l’archive: {free_gib:.1f} GiB libres, {need_gib:.1f} GiB requis"
        )
    with zf:
        meta = _decode_meta(zf)
        allowed_files = [n for n in by_name if n != META_NAME]
        unknown = [n for n in allowed_files if n != IDENTITY_STATE_NAME and not _allowed(n)]
        if unknown:
            raise ValueError(f"Archive contenant des chemins non autorisés: {unknown[0]}")
        members: dict[str, dict[str, int]] = {}
        restored_files: list[str] = []
        skipped_files: list[dict[str, str]] = []
        warnings: list[str] = []
        for name in allowed_files:
            info = by_name[name]
            target = staging / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if name.endswith(".json"):
                content = zf.read(info)
                ok, reason = _checkpoint_member_status(name, content)
                if not ok:
                    skipped_files.append({"path": name, "reason": str(reason or "checkpoint non compatible")})
                    warnings.append(f"Checkpoint ignoré: {name} ({reason or 'non compatible'})")
                    continue
                _validate_member_bytes(name, content)
                target.write_bytes(content)
            else:
                with zf.open(info, "r") as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst, length=1024 * 1024)
            restored_files.append(name)
            members[name] = {"size": int(info.file_size or 0), "crc": int(info.CRC or 0)}
        return {
            "meta": meta,
            "files": restored_files,
            "skipped_files": skipped_files,
            "warnings": warnings,
            "compressed_bytes": _archive_size(payload),
            "uncompressed_bytes": total,
            "members": members,
        }


def _crc32_file(path: Path) -> int:
    crc = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            crc = zlib.crc32(chunk, crc)
    return crc & 0xFFFFFFFF


def _same_as_member(path: Path, member: dict[str, int]) -> bool:
    try:
        if not path.is_file() or path.stat().st_size != int(member.get("size") or 0):
            return False
        return _crc32_file(path) == int(member.get("crc") or 0)
    except OSError:
        return False


def _existing_allowed_relpaths() -> set[str]:
    return {str(p.relative_to(ROOT)).replace("\\", "/") for p in _iter_state_files()}


def _atomic_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".restore-tmp")
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)


def _expose_restored_unified_catalog() -> bool:
    """Make the imported durable unified catalog immediately downloadable/usable.

    Heavy derivative reconstruction and identity refresh happen in the background.
    """
    src = DATA / "unified" / "catalog.json"
    if not src.is_file():
        return False
    dst = ROOT / "exports" / "unified" / "catalog.json"
    _atomic_copy(src, dst)
    return True


def post_import_status() -> dict[str, Any]:
    with _POST_IMPORT_LOCK:
        return dict(_POST_IMPORT_STATE)


def _queue_post_import_rebuild() -> dict[str, Any]:
    # Unit tests monkeypatch ROOT/DATA. Never let a daemon thread escape that sandbox
    # and touch the package's real exports while the temporary root is under test.
    if os.getenv("PYTEST_CURRENT_TEST"):
        return {"queued": False, "test_mode": True, **post_import_status()}
    with _POST_IMPORT_LOCK:
        if _POST_IMPORT_STATE.get("running"):
            return {"queued": False, "already_running": True, **dict(_POST_IMPORT_STATE)}
        _POST_IMPORT_STATE.update({
            "running": True,
            "phase": "queued",
            "started_at": datetime.now(timezone.utc).isoformat(),
            "finished_at": None,
            "last_error": None,
            "pc_derivatives": None,
            "romdeck": None,
            "identity_reindex": None,
        })

    def worker() -> None:
        try:
            from app.services.exporter import rehydrate_unified_derivatives_from_durable
            from app.services.rom_exporter import build_rom_unified
            from app.services.identity_reindex import request_reindex

            with _POST_IMPORT_LOCK:
                _POST_IMPORT_STATE["phase"] = "pc_derivatives"
            pc = rehydrate_unified_derivatives_from_durable()
            with _POST_IMPORT_LOCK:
                _POST_IMPORT_STATE["pc_derivatives"] = pc
                _POST_IMPORT_STATE["phase"] = "romdeck"

            rom = build_rom_unified()
            with _POST_IMPORT_LOCK:
                _POST_IMPORT_STATE["romdeck"] = rom
                _POST_IMPORT_STATE["phase"] = "identity_queue"

            identity = request_reindex(reason="state_import", force_refresh=False, queue_if_running=True)
            with _POST_IMPORT_LOCK:
                _POST_IMPORT_STATE["identity_reindex"] = {
                    "accepted": bool(identity.get("accepted")),
                    "already_running": bool(identity.get("already_running")),
                    "queued_after_current": bool(identity.get("queued_after_current")),
                    "phase": identity.get("phase"),
                }
                _POST_IMPORT_STATE["phase"] = "done"
                _POST_IMPORT_STATE["finished_at"] = datetime.now(timezone.utc).isoformat()
        except Exception as exc:
            with _POST_IMPORT_LOCK:
                _POST_IMPORT_STATE["phase"] = "error"
                _POST_IMPORT_STATE["last_error"] = f"{type(exc).__name__}: {exc}"
                _POST_IMPORT_STATE["finished_at"] = datetime.now(timezone.utc).isoformat()
        finally:
            with _POST_IMPORT_LOCK:
                _POST_IMPORT_STATE["running"] = False
            db.close_thread_connections()

    threading.Thread(target=worker, name="gsh-state-import-rebuild", daemon=True).start()
    return {"queued": True, **post_import_status()}


def import_state_backup(payload: ArchiveInput, *, replace: bool = True) -> dict[str, Any]:
    """Restore durable results with a fast, differential commit.

    Key v0.1.64 properties:
    - validate + stage in one ZIP decompression pass;
    - unchanged members are not rewritten;
    - an identical re-import becomes a no-op and creates no redundant safety ZIP;
    - the imported unified catalog is exposed immediately;
    - expensive Hydra/index/ROM rebuild + identity refresh are deferred to background;
    - an in-flight pre-restore unified build is invalidated so it cannot overwrite the
      freshly restored catalog after spending minutes in Steam/IGDB network calls.
    """
    started = time.monotonic()
    with _LOCK:
        staging_root = DATA / "state-import-staging"
        staging_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="gsh-state-restore-", dir=staging_root) as td:
            staging = Path(td)
            inspection = _inspect_and_stage_state_backup(payload, staging)
            restore_files = [name for name in inspection["files"] if name != IDENTITY_STATE_NAME]
            skipped_checkpoint_paths = {str(row.get("path") or "") for row in (inspection.get("skipped_files") or []) if isinstance(row, dict)}
            # Do not delete a valid local checkpoint merely because the imported
            # archive contains an older incompatible variant of the same disposable
            # cache. Authoritative manifests are still handled with replace semantics.
            wanted = set(restore_files) | skipped_checkpoint_paths
            existing = _existing_allowed_relpaths()
            changed = [
                name for name in restore_files
                if not _same_as_member(ROOT / name, inspection["members"].get(name) or {})
            ]
            stale = sorted(existing - wanted) if replace else []
            unchanged = len(restore_files) - len(changed)
            imported_identity = None
            if IDENTITY_STATE_NAME in inspection["files"]:
                imported_identity = _validate_identity_state(
                    json.loads((staging / IDENTITY_STATE_NAME).read_text(encoding="utf-8"))
                )
            identity_changed = bool(
                imported_identity is not None
                and _identity_state_comparable(imported_identity) != _identity_state_comparable(_identity_state_snapshot())
            )

            if not changed and not stale and not identity_changed:
                elapsed_ms = int((time.monotonic() - started) * 1000)
                imported_summary = dict((inspection.get("meta") or {}).get("summary") or {})
                return {
                    "restored_files": len(restore_files),
                    "changed_files": 0,
                    "unchanged_files": unchanged,
                    "removed_files": 0,
                    "no_op": True,
                    "backup": inspection["meta"],
                    "safety_backup": None,
                    "safety_backup_summary": {},
                    "unified": {"items": int(imported_summary.get("unified_items") or 0), "restored": True},
                    "romdeck": {"deferred": False, "unchanged": True},
                    "identity_state": {"included": imported_identity is not None, "changed": False, "bindings": len((imported_identity or {}).get("bindings") or []), "reviews": len((imported_identity or {}).get("reviews") or [])},
                    "state": imported_summary,
                    "post_import": post_import_status(),
                    "skipped_files": inspection.get("skipped_files") or [],
                    "warnings": inspection.get("warnings") or [],
                    "elapsed_ms": elapsed_ms,
                }

            # Do not wait for an identity scan that may be in the middle of tens of
            # thousands of IGDB requests. Invalidate its final write before changing
            # durable state, then queue a fresh pass after the fast local restore.
            from app.services.exporter import invalidate_unified_builds
            generation = invalidate_unified_builds("state_import")

            backup_dir = DATA / "state-import-backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            safety_path = backup_dir / f"pre-restore-{stamp}.zip"
            safety_meta = _write_safety_backup(safety_path)

            for name in stale:
                try:
                    (ROOT / name).unlink()
                except FileNotFoundError:
                    pass
            for name in changed:
                _atomic_copy(staging / name, ROOT / name)

            identity_restore = {"bindings": 0, "reviews": 0}
            if imported_identity is not None and identity_changed:
                identity_restore = _restore_identity_state(imported_identity)

            exposed = _expose_restored_unified_catalog()
            post = _queue_post_import_rebuild()
            imported_summary = dict((inspection.get("meta") or {}).get("summary") or {})
            elapsed_ms = int((time.monotonic() - started) * 1000)
            return {
                "restored_files": len(restore_files),
                "changed_files": len(changed),
                "unchanged_files": unchanged,
                "removed_files": len(stale),
                "no_op": False,
                "backup": inspection["meta"],
                "safety_backup": str(safety_path.relative_to(ROOT)),
                "safety_backup_summary": safety_meta.get("summary") or {},
                "unified": {
                    "items": int(imported_summary.get("unified_items") or 0),
                    "restored": bool(exposed),
                    "derivatives_deferred": True,
                    "generation": generation,
                },
                "romdeck": {"deferred": True},
                "identity_state": {"included": imported_identity is not None, "changed": identity_changed, **identity_restore},
                "state": imported_summary,
                "post_import": post,
                "skipped_files": inspection.get("skipped_files") or [],
                "warnings": inspection.get("warnings") or [],
                "elapsed_ms": elapsed_ms,
            }
