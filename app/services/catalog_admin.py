from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qs, unquote, urlparse
from app.catalog import aria2_static_contract, container_resolver_type, download_hoster_page_type, infer_uri_kind, sanitize_store_ids
from app.paths import state_root
from app.services import media_cache

ROOT = state_root()
EXPORT_CATALOG = ROOT / "exports" / "unified" / "catalog.json"
DATA_CATALOG = ROOT / "data" / "unified" / "catalog.json"
EXPORT_INDEX = ROOT / "exports" / "unified" / "catalog.index.json"
OVERRIDES = ROOT / "data" / "catalog-admin-overrides.json"
IDENTITY_DIAG_ROOT = ROOT / "data" / "identity-diagnostics"
OVERRIDE_SCHEMA = "gamesourcehub-catalog-admin-overrides-v1"

_LOCK = threading.RLock()
_BUILD_LOCK = threading.Lock()
_CACHE: dict[str, Any] = {"sig": None, "groups": None, "loaded_at": 0.0, "hay": None}
# Catalogue-only half of the view (see ``_catalog_base``), keyed on the two files.
_BASE_CACHE: dict[str, Any] = {"sig": None, "base": None}


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _catalog_path() -> Path:
    if EXPORT_CATALOG.is_file():
        return EXPORT_CATALOG
    if DATA_CATALOG.is_file():
        return DATA_CATALOG
    return EXPORT_CATALOG


def _read_json(path: Path, default: Any) -> Any:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw
    except Exception:
        return default


def _atomic_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        # mkstemp files are 0600: keep the replaced file's mode (exports must stay
        # readable by whatever serves them), defaulting to 0644 for new files.
        try:
            mode = path.stat().st_mode & 0o777
        except OSError:
            mode = 0o644
        os.fchmod(fd, mode)
        from app.services.exporter import _render_export
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            # 0.1.311: same canonical export layout as the exporter (one row per line).
            fh.write(_render_export(payload))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except Exception:
            pass


def _write_sha256(path: Path) -> None:
    if not path.is_file():
        return
    digest = hashlib.sha256()
    with path.open("rb") as fh:  # v0.1.186: streamed, catalogues reach 400 MiB
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    path.with_name(path.name + ".sha256").write_text(f"{digest.hexdigest()}  {path.name}\n", encoding="utf-8")


def _norm_title(value: Any) -> str:
    text = str(value or "").strip().casefold()
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"[^\w]+", " ", text, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()


def _title(item: dict[str, Any]) -> str:
    return str(item.get("canonical_title") or item.get("title") or item.get("name") or "").strip()


def _external_ids(item: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    raw = item.get("external_ids") or {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if v not in (None, ""):
                out[str(k)] = str(v)
    for src, dst in (("steam_appid", "steam_appid"), ("igdb_id", "igdb_id"), ("gog_id", "gog_id"), ("epic_id", "epic_id")):
        value = item.get(src)
        if value not in (None, ""):
            out.setdefault(dst, str(value))
    return out


def _group_key(item: dict[str, Any]) -> str:
    canonical_id = str(item.get("canonical_game_id") or "").strip()
    if canonical_id:
        return f"canonical:{canonical_id}"
    # GameSourceHub's identity layer is intentionally title-canonical when no canonical id is
    # already available. This also keeps releases with only partially propagated IDs together.
    title = _norm_title(_title(item))
    if title:
        return f"title:{title}"
    ids = _external_ids(item)
    for k in ("igdb_id", "steam_appid", "gog_id", "epic_id"):
        if ids.get(k):
            return f"{k}:{ids[k]}"
    raw = json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
    return "anon:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]


def _public_id(group_key: str) -> str:
    return hashlib.sha1(group_key.encode("utf-8")).hexdigest()[:20]


def _release_kind(item: dict[str, Any]) -> str:
    kinds: set[str] = set()
    for uri in item.get("uris") or item.get("downloads") or []:
        if isinstance(uri, str):
            url = uri
            contract = aria2_static_contract(url)
            kind = infer_uri_kind(str((contract or {}).get("url") or url))
            if (download_hoster_page_type(url) and not contract) or container_resolver_type(url):
                kind = "resolver"
        elif isinstance(uri, dict):
            url = str(uri.get("url") or uri.get("uri") or "")
            contract = aria2_static_contract(url)
            kind = str(uri.get("kind") or "").lower()
            if contract and contract.get("url") != url:
                kind = infer_uri_kind(str(contract.get("url")))
            elif not kind:
                kind = infer_uri_kind(url)
                if download_hoster_page_type(url):
                    kind = "resolver"
            if kind in {"", "direct", "archive"} and container_resolver_type(url):
                kind = "resolver"
        else:
            continue
        kinds.add(kind)
        if url.startswith("magnet:"):
            kinds.add("magnet")
    if "resolver" in kinds:
        return "Resolver"
    if kinds.intersection({"magnet", "torrent", "bt"}):
        return "Torrent"
    if kinds:
        return "Direct"
    return "—"


def _date(item: dict[str, Any]) -> str | None:
    for key in ("published_at", "source_added_at", "updated_at", "release_date", "date"):
        value = item.get(key)
        if value:
            return str(value)
    return None


def _size(item: dict[str, Any]) -> str | None:
    value = item.get("size_text") or item.get("size")
    if value:
        return str(value)
    value = item.get("size_bytes")
    try:
        n = int(value)
    except Exception:
        return None
    for suffix in ("o", "Ko", "Mo", "Go", "To"):
        if n < 1024 or suffix == "To":
            return f"{n:.1f} {suffix}" if suffix != "o" else f"{n} {suffix}"
        n /= 1024
    return None


def _artwork(item: dict[str, Any]) -> dict[str, Any]:
    art = item.get("artwork") or {}
    if not isinstance(art, dict):
        art = {}
    cover = art.get("cover") or item.get("cover") or item.get("image")
    background = art.get("background") or art.get("hero") or item.get("background") or item.get("banner")
    shots = item.get("screenshots") or art.get("screenshots") or []
    if not isinstance(shots, list):
        shots = [shots] if shots else []
    return {
        "cover": str(cover) if cover else None,
        "background": str(background) if background else None,
        "screenshots": [str(x) for x in shots if x][:24],
    }


def _media_urls(artwork: dict[str, Any] | None) -> list[str]:
    art = artwork if isinstance(artwork, dict) else {}
    urls: list[str] = []
    for key in ("cover", "background"):
        value = str(art.get(key) or "").strip()
        if value:
            urls.append(value)
    for value in art.get("screenshots") or []:
        value = str(value or "").strip()
        if value:
            urls.append(value)
    return urls


def _media_artwork(artwork: dict[str, Any] | None, mapping: dict[str, str] | None = None) -> dict[str, Any]:
    """Resolve catalogue artwork through the same media cache used by GameDeck.

    The original remote URLs stay in ``artwork`` for editing/export.  ``media_artwork``
    is display-only and only contains URLs that were registered from the catalogue, so
    this never turns the admin UI into an arbitrary image proxy. ``mapping`` lets a
    list page resolve all its rows with one registry query (v0.1.186: one SQLite
    connection per row, up to 200 per page, before).
    """
    art = artwork if isinstance(artwork, dict) else {}
    if mapping is None:
        mapping = media_cache.local_asset_urls(_media_urls(art))
    return {
        "cover": mapping.get(str(art.get("cover") or "").strip()) or None,
        "background": mapping.get(str(art.get("background") or "").strip()) or None,
        "screenshots": [mapping[u] for u in [str(x or "").strip() for x in art.get("screenshots") or []] if u in mapping],
    }


def _load_overrides() -> dict[str, Any]:
    raw = _read_json(OVERRIDES, {})
    if not isinstance(raw, dict) or raw.get("schema") != OVERRIDE_SCHEMA:
        return {"schema": OVERRIDE_SCHEMA, "updated_at": None, "games": {}}
    if not isinstance(raw.get("games"), dict):
        raw["games"] = {}
    return raw


def _save_overrides(raw: dict[str, Any]) -> None:
    raw["schema"] = OVERRIDE_SCHEMA
    raw["updated_at"] = _now_iso()
    _atomic_json(OVERRIDES, raw)
    _invalidate_cache()


# 0.1.394: the view of the whole PC catalogue (one to two GiB of objects in production)
# stayed in memory until the next restart once the Identités page had been opened, and was
# rebuilt after every catalogue update. It is now dropped after a period without any
# request for it; the next visit rebuilds it, as the first one does.
_LAST_USE = [0.0]


def idle_limit_seconds() -> float:
    """Minutes without use after which the view is dropped (GSH_CATALOG_ADMIN_IDLE_MINUTES, 0 = never)."""
    try:
        return max(0.0, float(os.environ.get("GSH_CATALOG_ADMIN_IDLE_MINUTES", "20"))) * 60.0
    except ValueError:
        return 1200.0


def evict_if_idle(*, now: float | None = None) -> bool:
    """Drop the cached view when nobody has asked for it for the idle limit. True when dropped."""
    limit = idle_limit_seconds()
    if not limit:
        return False
    now = time.monotonic() if now is None else now
    if not _BUILD_LOCK.acquire(blocking=False):
        return False  # being built: in use
    try:
        with _LOCK:
            warm = _CACHE.get("groups") is not None or _BASE_CACHE.get("base") is not None
            thread = _PREWARM.get("thread")
            if not warm or now - _LAST_USE[0] < limit or (thread is not None and thread.is_alive()):
                return False
            _CACHE.update({"sig": None, "groups": None, "loaded_at": 0.0, "hay": None})
            _BASE_CACHE.update({"sig": None, "base": None})
        return True
    finally:
        _BUILD_LOCK.release()


def _invalidate_cache() -> None:
    with _LOCK:
        was_warm = _CACHE.get("groups") is not None or _BASE_CACHE.get("base") is not None
        _CACHE.update({"sig": None, "groups": None, "loaded_at": 0.0, "hay": None})
        _BASE_CACHE.update({"sig": None, "base": None})
    if was_warm:
        _schedule_prewarm()


# v0.1.196: once the library tab has been used in this process, rebuild its view in the
# background after each unified build (debounced, lowest thread priority) instead of
# making the next click wait for a full catalogue parse. ``GSH_CATALOG_ADMIN_PREWARM=0``
# disables it.
PREWARM_DELAY_SECONDS = 5.0
_PREWARM: dict[str, Any] = {"thread": None, "due": 0.0, "gen": 0}


def _prewarm_enabled() -> bool:
    return str(os.environ.get("GSH_CATALOG_ADMIN_PREWARM", "1")).strip().lower() not in {"0", "false", "no", "off"}


def _schedule_prewarm(delay: float | None = None) -> bool:
    if not _prewarm_enabled():
        return False
    with _LOCK:
        _PREWARM["due"] = time.monotonic() + (PREWARM_DELAY_SECONDS if delay is None else max(0.0, float(delay)))
        _PREWARM["gen"] = int(_PREWARM.get("gen") or 0) + 1
        thread = _PREWARM.get("thread")
        if thread is not None and thread.is_alive():
            return True
        thread = threading.Thread(target=_prewarm_loop, name="gsh-catalog-admin-prewarm", daemon=True)
        _PREWARM["thread"] = thread
    thread.start()
    return True


def _prewarm_loop() -> None:
    try:  # Linux: per-thread nice; never slows the request threads
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 19)
    except Exception:
        pass
    while True:
        with _LOCK:
            wait = float(_PREWARM.get("due") or 0.0) - time.monotonic()
            gen = _PREWARM.get("gen")
        if wait > 0:
            time.sleep(min(wait, 1.0))
            continue
        try:
            all_groups(_touch=False)  # a background rebuild is not a use
        except Exception:
            pass  # the next request rebuilds and reports the error itself
        with _LOCK:
            if _PREWARM.get("gen") == gen:
                _PREWARM["thread"] = None
                return


def _stat_sig(x: Path) -> tuple[int, int, int]:
    try:
        st = x.stat()
        return int(st.st_mtime_ns), int(st.st_size), int(st.st_ino)
    except Exception:
        return 0, 0, 0


def _sig() -> tuple[Any, ...]:
    p = _catalog_path()
    stat_sig = _stat_sig

    # Identity bindings/reviews live in SQLite. v0.1.78-v0.1.119 keyed the cache on the
    # app.db/-wal file stats, but every job log line also lands in the WAL, so the
    # whole library was regrouped on *every* request while any scan was running.
    # The db module now exposes an exact change token for identity writes only.
    try:
        from app import db  # type: ignore
        identity_token = db.identity_state_version()
    except Exception:
        db_path = ROOT / "data" / "app.db"
        identity_token = stat_sig(db_path) + stat_sig(db_path.with_name(db_path.name + "-wal"))
    return stat_sig(p) + stat_sig(EXPORT_INDEX) + stat_sig(OVERRIDES) + (identity_token,)


def _db_snapshot() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    bindings: dict[str, dict[str, Any]] = {}
    reviews: dict[str, dict[str, Any]] = {}
    try:
        from app import db  # type: ignore
        try:
            db.init_db()
        except Exception:
            pass
        for row in db.list_identity_bindings():
            r = dict(row)
            key = str(r.get("binding_key") or "")
            if key:
                bindings[key] = r
        for row in db.list_identity_reviews():
            r = dict(row)
            key = str(r.get("binding_key") or "")
            if key:
                reviews[key] = r
    except Exception:
        pass
    return bindings, reviews


def _binding_title_index(bindings: dict[str, dict[str, Any]]) -> dict[str, tuple[str, dict[str, Any]]]:
    """Index persisted bindings by normalized canonical title in O(n).

    v0.1.77 fell back to scanning every persisted binding for every canonical game. On a
    15k-game/25k-binding catalogue that could mean hundreds of millions of comparisons
    per request. Prefer locked/manual and stronger rows when duplicate canonical titles
    exist, then perform O(1) lookups while building the library.
    """
    out: dict[str, tuple[str, dict[str, Any]]] = {}

    def score(row: dict[str, Any]) -> tuple[int, int, float, str]:
        ids = _parse_binding_ids(row)
        return (
            1 if bool(row.get("locked")) else 0,
            sum(1 for k in ("igdb_id", "steam_appid", "gog_product_id", "epic_id") if ids.get(k)),
            float(row.get("confidence") or 0.0),
            str(row.get("updated_at") or ""),
        )

    for key, row in bindings.items():
        norm = _norm_title(row.get("canonical_title"))
        if not norm:
            continue
        previous = out.get(norm)
        if previous is None or score(row) > score(previous[1]):
            out[norm] = (key, row)
    return out


def _binding_for(
    title: str,
    bindings: dict[str, dict[str, Any]],
    by_title: dict[str, tuple[str, dict[str, Any]]] | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
    norm = _norm_title(title)
    # Most GSH builds use either plain normalized title or a pc:title prefix.
    candidates = (norm, f"pc:title:{norm}", f"title:{norm}")
    for key in candidates:
        if key in bindings:
            return key, bindings[key]
    indexed = by_title if by_title is not None else _binding_title_index(bindings)
    return indexed.get(norm, (None, None))


def _parse_binding_ids(row: dict[str, Any] | None) -> dict[str, str]:
    if not row:
        return {}
    raw = row.get("external_ids_json") or row.get("external_ids") or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = {}
    if not isinstance(raw, dict):
        return {}
    return sanitize_store_ids({str(k): str(v) for k, v in raw.items() if v not in (None, "")})


def _parse_binding_meta(row: dict[str, Any] | None) -> dict[str, Any]:
    if not row:
        return {}
    raw = row.get("metadata_json") or row.get("metadata") or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = {}
    return raw if isinstance(raw, dict) else {}


def _status_for(group: dict[str, Any], binding: dict[str, Any] | None, review: dict[str, Any] | None) -> str:
    review_status = str((review or {}).get("status") or "").strip().lower()
    if review_status in {"rejected", "reject", "rejet", "denied"}:
        return "rejected"
    if review_status in {"validated", "valid", "approved", "accept", "accepted"}:
        return "validated"
    if review_status in {"pending", "review", "needs_review", "check", "verify"}:
        return "review"
    has_identity = bool(group.get("igdb_id") or group.get("steam_appid"))
    if binding and bool(binding.get("locked")) and has_identity:
        return "manual"
    if group.get("ambiguous"):
        # v0.1.132: an old provider ambiguity flag must not keep a title in the
        # review queue forever after a later exact/verified binding has converged on
        # one non-conflicting identity.  The helper is deliberately fail-closed.
        try:
            from app.services.identity_review import deterministic_binding_resolves_ambiguity
            if deterministic_binding_resolves_ambiguity(
                binding, id_candidates=group.get("id_candidates") or {}
            ):
                return "auto"
        except Exception:
            pass
        return "review"
    # v0.1.94/v0.1.118: explicit multi-game composites, auxiliary packages and
    # community mods/ports remain catalogued but are not failed single-game identities.
    # A mod may now carry a real base-game relation/identity, so keep it in the Mods
    # bucket instead of relabelling it as a normal auto match merely because the base
    # game's Steam/IGDB IDs are known.
    identity_class = str(group.get("identity_class") or "").strip().lower()
    # v0.1.141: complete modded packages are ordinary installable game releases with
    # mod provenance, not standalone mods.  Keep this guard here as a compatibility
    # net for stale pre-v55 indexes even though _make_release now normalizes them.
    if (identity_class == "mod"
            and str(group.get("content_role") or "").strip().lower() == "modded_full_game"
            and group.get("includes_base_game") is True):
        try:
            from app.services.identity import _modded_full_game_hint
            if _modded_full_game_hint(str(group.get("title") or "")):
                identity_class = ""
        except Exception:
            pass
    # v0.1.134: semantic content classes take precedence over the presence of a core
    # Steam/IGDB id. Official DLC/media and multi-product composites can legitimately
    # have their own store identity; relabelling them as ordinary ``auto`` games loses
    # the relationship GameDeck needs for grouping/install behaviour.
    if identity_class in {"mod", "composite", "auxiliary"}:
        return identity_class
    external_ids = group.get("external_ids") if isinstance(group.get("external_ids"), dict) else {}
    if not has_identity and any(str(external_ids.get(k) or "").strip() for k in ("gog_product_id", "epic_id", "pcgw_page_id", "vndb_id", "itchio_project")):
        return "external"
    # v0.1.81: Steam-only is a real match.  Earlier UI labelled a title “Sans match”
    # until IGDB was also present, even when a valid Steam AppID had already been
    # discovered (visible in real diagnostics/screenshots).
    if has_identity:
        return "auto"
    return "unmatched"


def _review_reason_for(group: dict[str, Any], binding: dict[str, Any] | None, review: dict[str, Any] | None) -> str | None:
    if str(group.get("status") or "") != "review":
        return None
    explicit = str((review or {}).get("status") or "").strip().lower()
    if explicit in {"pending", "review", "needs_review", "check", "verify"}:
        return "explicit_review"
    candidates = group.get("id_candidates") if isinstance(group.get("id_candidates"), dict) else {}
    if any(len(values or []) > 1 for values in candidates.values()):
        return "conflicting_source_ids"
    if group.get("ambiguous"):
        return "provider_ambiguity"
    try:
        confidence = float((binding or {}).get("confidence") or 0)
    except (TypeError, ValueError):
        confidence = 0.0
    if binding and confidence < 0.99:
        return "low_confidence_binding"
    return "needs_manual_verification"


def _uri_filename(raw: dict[str, Any] | None, url: str) -> str | None:
    raw = raw or {}
    explicit = str(raw.get("filename") or "").strip()
    if explicit:
        return explicit
    try:
        parsed = urlparse(url)
        if parsed.scheme.casefold() == "magnet":
            dn = parse_qs(parsed.query).get("dn") or []
            if dn and str(dn[0]).strip():
                return str(dn[0]).strip()
        name = unquote(Path(parsed.path).name)
        return name or None
    except Exception:
        return None

def _project_uris(raw_uris: Iterable[Any] | None) -> list[dict[str, Any]]:
    """Admin projection of a release's URIs (contracts, resolver kinds, filenames)."""
    uris = []
    for raw in raw_uris or ():
        if isinstance(raw, str):
            original = raw
            contract = aria2_static_contract(original)
            url = str((contract or {}).get("url") or original)
            kind = infer_uri_kind(url)
            resolver_type = None
            if container_resolver_type(original):
                kind, resolver_type = "resolver", container_resolver_type(original)
            elif download_hoster_page_type(original) and not contract:
                kind, resolver_type = "resolver", "hoster"
            uris.append({
                "url": url, "source_url": original if url != original else None, "kind": kind,
                "host": urlparse(url).hostname if url.startswith("http") else None,
                "filename": _uri_filename(None, url),
                "uri_id": None,
                "package_type": None,
                "download_engine": (contract or {}).get("download_engine"),
                "aria2c_ready": (contract or {}).get("aria2c_ready"),
                "resolver_type": resolver_type,
                "resolver_endpoint": "/api/download-resolver/resolve" if resolver_type else None,
            })
        elif isinstance(raw, dict):
            original = str(raw.get("source_url") or raw.get("url") or raw.get("uri") or "")
            current = str(raw.get("url") or raw.get("uri") or "")
            contract = aria2_static_contract(current)
            url = str((contract or {}).get("url") or current)
            kind = str(raw.get("kind") or "").lower() or infer_uri_kind(url)
            resolver_type = raw.get("resolver_type")
            resolver_endpoint = raw.get("resolver_endpoint")
            if container_resolver_type(current) and kind in {"direct", "archive", "resolver"}:
                kind = "resolver"
                resolver_type = resolver_type or container_resolver_type(current)
                resolver_endpoint = resolver_endpoint or "/api/download-resolver/resolve"
            elif contract and contract.get("url") != current:
                kind, resolver_type, resolver_endpoint = infer_uri_kind(url), None, None
            elif kind == "direct" and download_hoster_page_type(url):
                kind, resolver_type, resolver_endpoint = "resolver", "hoster", "/api/download-resolver/resolve"
            uris.append({
                "url": url,
                "source_url": raw.get("source_url") or (current if url != current else None),
                "kind": kind,
                "host": raw.get("host") or (urlparse(url).hostname if url.startswith("http") else None),
                "label": raw.get("label"),
                "filename": _uri_filename(raw, url),
                "uri_id": raw.get("uri_id") or raw.get("id"),
                "package_type": raw.get("package_type"),
                "download_engine": raw.get("download_engine") or (contract or {}).get("download_engine"),
                "aria2c_ready": raw.get("aria2c_ready") if raw.get("aria2c_ready") is not None else (contract or {}).get("aria2c_ready"),
                "resolver_type": resolver_type,
                "resolver_endpoint": resolver_endpoint,
                "resolution_reason": raw.get("resolution_reason") or (contract or {}).get("reason"),
            })
    return uris


# Raw URI keys ``_project_uris`` reads. The cached admin view keeps only these
# (non-None) and projects them when a game detail is opened: 0.1.195 kept the full
# projection of every URI of every release in memory (57 of 67 MiB for 4 000 games).
_URI_SOURCE_KEYS = ("url", "uri", "source_url", "kind", "resolver_type", "resolver_endpoint", "host", "label",
                    "filename", "uri_id", "id", "package_type", "download_engine", "aria2c_ready", "resolution_reason")


# Low-cardinality values ("magnet", "Torrent", "unknown", hoster names…): the JSON
# decoder allocates one string per occurrence, interning shares them across releases.
_URI_INTERNED_KEYS = frozenset({"kind", "resolver_type", "resolver_endpoint", "host", "label", "package_type",
                                "download_engine", "resolution_reason"})


def _uri_source(raw_uris: Iterable[Any] | None) -> tuple[Any, ...]:
    out: list[Any] = []
    for raw in raw_uris or ():
        if isinstance(raw, str):
            out.append(raw)
        elif isinstance(raw, dict):
            row = {}
            for k in _URI_SOURCE_KEYS:
                value = raw.get(k)
                if value is None:
                    continue
                if k in _URI_INTERNED_KEYS and type(value) is str and len(value) <= 64:
                    value = sys.intern(value)
                row[k] = value
            out.append(row)
    return tuple(out)


def _make_release(item: dict[str, Any]) -> dict[str, Any]:
    release = _release_fields(item)
    release["uris"] = _project_uris(item.get("uris") or item.get("downloads") or [])
    return release


def _make_release_light(item: dict[str, Any]) -> dict[str, Any]:
    """Same row as ``_make_release`` with the URI projection deferred (see ``_public_release``)."""
    release = _release_fields(item)
    source = _uri_source(item.get("uris") or item.get("downloads") or [])
    release["uri_count"] = len(source)
    release["_uri_src"] = source
    return release


def _public_release(release: dict[str, Any]) -> dict[str, Any]:
    if "_uri_src" not in release:
        return dict(release)
    out = {k: v for k, v in release.items() if k not in {"_uri_src", "uri_count"}}
    out["uris"] = _project_uris(release["_uri_src"])
    return out


def _release_fields(item: dict[str, Any]) -> dict[str, Any]:
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    identity_class = item.get("identity_class") or extra.get("identity_class")
    identity_class_reason = item.get("identity_class_reason") or extra.get("identity_class_reason")
    content_role = item.get("content_role") or extra.get("content_role")
    includes_base_game = item.get("includes_base_game") if item.get("includes_base_game") is not None else extra.get("includes_base_game")
    requires_base_game = item.get("requires_base_game") if item.get("requires_base_game") is not None else extra.get("requires_base_game")

    # v0.1.141 / v55: the full catalogue stores the internal provenance class while
    # the compact canonical index stores the publication-semantic class.  Admin/identity
    # exports used to re-read the raw ``mod`` provenance and put complete modded games
    # back into the Mods sidecar even though the exporter had correctly published them
    # as installable games.  Normalize the raw row to the same semantic contract.
    is_complete_modded_game = False
    if (str(identity_class or "").strip().lower() == "mod"
            and str(content_role or "").strip().lower() == "modded_full_game"
            and includes_base_game is True):
        try:
            from app.services.identity import _modded_full_game_hint
            is_complete_modded_game = bool(_modded_full_game_hint(str(item.get("title") or "")))
        except Exception:
            is_complete_modded_game = False
    if is_complete_modded_game:
        identity_class = None
        identity_class_reason = None
    elif (str(identity_class or "").strip().lower() == "composite"
          and str(content_role or "").strip().lower() == "official_collection"):
        identity_class = None
        identity_class_reason = None
    elif (str(identity_class or "").strip().lower() == "auxiliary"
          and str(content_role or "").strip().lower() in {"update", "full_game_bundle"}):
        identity_class = None
        identity_class_reason = None

    return {
        "release_id": item.get("release_id") or item.get("id"),
        "title": item.get("title"),
        "version": item.get("version") or "Version inconnue",
        "source": item.get("source") or item.get("origin_source") or "—",
        "type": _release_kind(item),
        "size": _size(item),
        "date": _date(item),
        "page_url": item.get("page_url") or item.get("source_url"),
        "content_type": item.get("content_type") or extra.get("content_type"),
        "identity_class": identity_class,
        "identity_class_reason": identity_class_reason,
        "content_role": content_role,
        "base_game_identity": item.get("base_game_identity") or extra.get("base_game_identity"),
        "mod_identity": item.get("mod_identity") or extra.get("mod_identity"),
        "auxiliary_identity": item.get("auxiliary_identity") or extra.get("auxiliary_identity"),
        "composite_components": item.get("composite_components") or extra.get("composite_components"),
        "includes_base_game": includes_base_game,
        "requires_base_game": requires_base_game,
    }


def _index_games() -> list[dict[str, Any]]:
    # 0.1.356: stream the ``games`` array of the 280 MB index instead of decoding the
    # whole document (its ``items`` array alone peaked above 1 GiB on the 6 GiB VM).
    if EXPORT_INDEX.is_file():
        try:
            from app.services.storefront import _iter_games_from_index
            return [x for x in _iter_games_from_index(EXPORT_INDEX) if isinstance(x, dict)]
        except Exception:
            pass  # minified or older layout: small files only, read them whole
    raw = _read_json(EXPORT_INDEX, {})
    rows = raw.get("games") if isinstance(raw, dict) else None
    return [x for x in (rows or []) if isinstance(x, dict)] if isinstance(rows, list) else []


# Release fields ``_base_record`` reads from a catalogue row. 0.1.356 keeps only these
# (plus the light release) per row while streaming ``catalog.json``: 0.1.355 decoded
# the whole 550 MB document and kept every full row, about 3 GiB, which got the
# container killed by the kernel on the 6 GiB VM.
_ROW_KEYS = ("canonical_title", "title", "name", "external_ids", "steam_appid", "igdb_id", "gog_id", "epic_id",
             "identity_ambiguous", "identity_conflict", "needs_review", "source", "origin_source", "platforms",
             "version", "artwork", "cover", "image", "background", "banner", "screenshots", "canonical_game_id")


def _light_row(item: dict[str, Any]) -> dict[str, Any]:
    row = {k: item[k] for k in _ROW_KEYS if item.get(k) not in (None, "", [], {})}
    art = row.get("artwork")
    if isinstance(art, dict):
        row["artwork"] = {k: art[k] for k in ("cover", "background", "hero", "screenshots") if art.get(k)}
    row["_release"] = _make_release_light(item)
    return row


def _iter_catalog_rows() -> Iterable[dict[str, Any]]:
    path = _catalog_path()
    if not path.is_file():
        return
    try:
        from app.services.catalog_audit import iter_catalog_items
        _header, items = iter_catalog_items(path)
    except Exception:
        raw = _read_json(path, {})
        items = raw.get("items") if isinstance(raw, dict) and isinstance(raw.get("items"), list) else []
    for item in items:
        if isinstance(item, dict):
            yield item


_STORE_ID_NAMES = frozenset({"steam_appid", "igdb_id", "gog_product_id", "epic_id", "pcgw_page_id", "vndb_id", "itchio_project"})
# v0.1.196: the admin view is built in two layers. The *catalogue base* (parse of
# catalog.json + catalog.index.json, release projection, semantic classes) depends on
# the two files only; the *identity overlay* (bindings, reviews, overrides, statuses)
# is cheap. Any identity write bumps the DB token: 0.1.195 then re-parsed the whole
# catalogue (~7 s for 4 000 games, per click while an IGDB pass was running).


def _base_sig() -> tuple[Any, ...]:
    p = _catalog_path()
    return (str(p),) + _stat_sig(p) + (str(EXPORT_INDEX),) + _stat_sig(EXPORT_INDEX)


def _catalog_base() -> dict[str, Any]:
    sig = _base_sig()
    with _LOCK:
        cached = _BASE_CACHE.get("base")
        if cached is not None and _BASE_CACHE.get("sig") == sig:
            return cached
    base = _build_catalog_base()
    with _LOCK:
        _BASE_CACHE.update({"sig": sig, "base": base})
    return base


def _build_catalog_base() -> dict[str, Any]:
    """Catalogue-derived half of every admin group (no identity DB, no overrides).

    The existing identity UI already treats ``catalog.index.json -> games[]`` as the
    canonical game list. Using the same source here is what fixes the historical
    24k/25k-vs-15k mismatch: release rows are never re-counted as games.
    """
    item_groups: dict[str, list[dict[str, Any]]] = {}
    by_title: dict[str, list[dict[str, Any]]] = {}
    for item in _iter_catalog_rows():
        key = _group_key(item)
        row = _light_row(item)
        item_groups.setdefault(key, []).append(row)
        title_norm = _norm_title(_title(item))
        if title_norm:
            by_title.setdefault(title_norm, []).append(row)

    canonical = _index_games()
    seeds: list[tuple[str, dict[str, Any] | None, list[dict[str, Any]]]] = []
    if canonical:
        for game in canonical:
            key = _group_key(game)
            rows = list(item_groups.get(key) or [])
            if not rows:
                rows = list(by_title.get(_norm_title(_title(game))) or [])
            seeds.append((key, game, rows))
    else:
        # Compatibility/fallback for first boot before an index is generated.
        for key, rows in item_groups.items():
            seeds.append((key, None, rows))

    try:
        from app.services.identity import display_title_for as _display_title_for
    except Exception:  # pragma: no cover - identity import problems must not hide the library
        _display_title_for = None
    records = [_base_record(key, index_game, rows, _display_title_for) for key, index_game, rows in seeds]
    return {"canonical": bool(canonical), "records": records}


def _base_record(key: str, index_game: dict[str, Any] | None, rows: list[dict[str, Any]], display_title_for: Any) -> dict[str, Any]:
    index_game = index_game or {}
    titles = [_title(index_game)] + [_title(x) for x in rows]
    titles = [x for x in titles if x]
    title = _title(index_game) or (min(titles, key=lambda x: (len(x), x.casefold())) if titles else "Sans titre")
    ids: dict[str, str] = {}
    candidate_ids: dict[str, set[str]] = {}

    def add_candidate_ids(payload: dict[str, Any]) -> None:
        for id_name, value in _external_ids(payload).items():
            if id_name not in _STORE_ID_NAMES:
                continue
            text = str(value or "").strip()
            if text:
                candidate_ids.setdefault(id_name, set()).add(text)

    add_candidate_ids(index_game)
    ids.update(_external_ids(index_game))
    ambiguous = bool(index_game.get("identity_ambiguous") or index_game.get("identity_conflict") or index_game.get("needs_review"))
    all_sources: set[str] = set()
    platforms: set[str] = set()
    versions: list[str] = []
    art = _artwork(index_game)
    if not isinstance(art.get("screenshots"), list):
        art["screenshots"] = []

    for row in rows:
        add_candidate_ids(row)
        for k, v in _external_ids(row).items():
            ids.setdefault(k, v)
        if row.get("identity_ambiguous") or row.get("identity_conflict") or row.get("needs_review"):
            ambiguous = True
        source = row.get("source") or row.get("origin_source")
        if source:
            all_sources.add(str(source))
        for platform in row.get("platforms") or []:
            if platform:
                platforms.add(str(platform))
        if row.get("version") and str(row.get("version")) not in versions:
            versions.append(str(row.get("version")))
        a = _artwork(row)
        if not art.get("cover") and a["cover"]:
            art["cover"] = a["cover"]
        if not art.get("background") and a["background"]:
            art["background"] = a["background"]
        for shot in a["screenshots"]:
            if shot not in art["screenshots"]:
                art["screenshots"].append(shot)

    for source in index_game.get("sources") or []:
        if isinstance(source, dict):
            source = source.get("source") or source.get("name")
        if source:
            all_sources.add(str(source))
    for platform in index_game.get("platforms") or []:
        if platform:
            platforms.add(str(platform))
    if index_game.get("latest_version"):
        versions.insert(0, str(index_game.get("latest_version")))

    releases = [x.get("_release") or _make_release_light(x) for x in rows]
    if not releases:
        # The compact canonical index may be the only available source during restore.
        for rel in index_game.get("releases") or []:
            if isinstance(rel, dict):
                releases.append(_make_release_light(rel))
    release_count = int(index_game.get("release_count") or len(releases) or len(rows) or 1)
    semantic_classes = [str(r.get("identity_class") or "").strip().lower() for r in releases]
    semantic_set = {x for x in semantic_classes if x in {"mod", "auxiliary", "composite"}}
    semantic_group_class = str(index_game.get("identity_class") or "").strip().lower() or None
    if releases:
        if len(semantic_set) == 1 and all(x in semantic_set for x in semantic_classes):
            semantic_group_class = next(iter(semantic_set))
        elif semantic_set:
            semantic_group_class = None

    semantic_roles = {
        str(r.get("content_role") or "").strip().lower()
        for r in releases if str(r.get("content_role") or "").strip()
    }
    semantic_full_game_role = (
        next(iter(semantic_roles))
        if releases and not semantic_set and len(semantic_roles) == 1
        and semantic_roles <= {"modded_full_game", "official_collection"}
        and all(str(r.get("content_role") or "").strip().lower() == next(iter(semantic_roles)) for r in releases)
        else None
    )
    semantic_first = next((r for r in releases if r.get("identity_class") == semantic_group_class), {}) if semantic_group_class else {}
    semantic_role_first = next((r for r in releases if str(r.get("content_role") or "").strip().lower() == semantic_full_game_role), {}) if semantic_full_game_role else {}

    # Same key order as the published group; overlay-owned keys are filled per build.
    template = {
        "id": _public_id(key),
        "group_key": key,
        "title": title,
        # ``title`` stays the key-bearing canonical title (corrections post it back);
        # ``display_title`` is the clean name published by the exporter.
        "display_title": str(index_game.get("display_title") or "").strip() or (
            display_title_for(title, identity_class=semantic_group_class) if display_title_for else title
        ) or title,
        "canonical_game_id": index_game.get("canonical_game_id") or next((x.get("canonical_game_id") for x in rows if x.get("canonical_game_id")), None),
        "release_count": release_count,
        "releases": releases,
        "sources": sorted(all_sources, key=str.casefold),
        "platforms": sorted(platforms, key=str.casefold),
        "versions": list(dict.fromkeys(versions))[:32],
        "metadata": {field: index_game.get(field) for field in ('description','summary','genres','developers','publishers','release_date','rating','metadata_source')},
        "external_ids": None,
        "steam_appid": None,
        "igdb_id": None,
        "artwork": None,
        "ambiguous": ambiguous,
        "id_candidates": None,
        "identity_class": semantic_group_class,
        "identity_class_reason": (semantic_first.get("identity_class_reason") or index_game.get("identity_class_reason")) if semantic_group_class else None,
        "content_role": (
            semantic_first.get("content_role") or index_game.get("content_role")
            if semantic_group_class else semantic_full_game_role
        ),
        "base_game_identity": (
            semantic_first.get("base_game_identity") or index_game.get("base_game_identity")
            if semantic_group_class in {"mod", "auxiliary"}
            else (semantic_role_first.get("base_game_identity") or index_game.get("base_game_identity") if semantic_full_game_role == "modded_full_game" else None)
        ),
        "mod_identity": (
            semantic_first.get("mod_identity") or index_game.get("mod_identity")
            if semantic_group_class == "mod"
            else (semantic_role_first.get("mod_identity") or index_game.get("mod_identity") if semantic_full_game_role == "modded_full_game" else None)
        ),
        "auxiliary_identity": (semantic_first.get("auxiliary_identity") or index_game.get("auxiliary_identity")) if semantic_group_class == "auxiliary" else None,
        "composite_components": (semantic_first.get("composite_components") or index_game.get("composite_components")) if semantic_group_class == "composite" else None,
        "includes_base_game": (
            semantic_first.get("includes_base_game") if semantic_first.get("includes_base_game") is not None else index_game.get("includes_base_game")
            if semantic_group_class else (True if semantic_full_game_role == "modded_full_game" else None)
        ),
        "requires_base_game": (
            semantic_first.get("requires_base_game") if semantic_first.get("requires_base_game") is not None else index_game.get("requires_base_game")
            if semantic_group_class else (False if semantic_full_game_role == "modded_full_game" else None)
        ),
        "binding": None,
    }
    return {"key": key, "title": title, "ids": ids, "candidate_ids": candidate_ids, "art": art, "template": template}


def _overlay_group(
    rec: dict[str, Any], *, canonical: bool, overrides: Any, bindings: dict[str, dict[str, Any]],
    bindings_by_title: dict[str, tuple[str, dict[str, Any]]], reviews: dict[str, dict[str, Any]],
    reviews_by_title: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    key, title = rec["key"], rec["title"]
    ids = dict(rec["ids"])
    candidate_ids = {k: set(v) for k, v in rec["candidate_ids"].items()}
    art = dict(rec["art"])
    art["screenshots"] = list(rec["art"].get("screenshots") or [])

    binding_key, binding = _binding_for(title, bindings, bindings_by_title)
    binding_ids = _parse_binding_ids(binding)
    # The binding row is keyed by *title*, while index groups are already split by
    # identity (Dead Space 2008 vs 2023, GTA SA original vs Definitive…).  An
    # automatic title binding must therefore never overwrite the ids the exporter
    # published for this group — it only fills missing ones.  A locked (manual)
    # binding is authoritative and is applied as-is, exactly like the exporter does.
    # When a canonical index exists it already reflects every automatic binding the
    # exporter accepted (and the ones it deliberately rejected: conflicts, review-
    # sensitive homonyms, detached DLC IGDB ids), so unlocked rows add nothing.
    binding_locked = bool(binding and binding.get("locked"))
    apply_unlocked = not canonical
    for id_name, value in binding_ids.items():
        if not value or not (binding_locked or apply_unlocked):
            continue
        if not binding_locked and ids.get(id_name) and str(ids.get(id_name)) != str(value):
            continue
        if id_name in _STORE_ID_NAMES:
            candidate_ids.setdefault(id_name, set()).add(str(value))
        ids[id_name] = value
    binding_meta = _parse_binding_meta(binding)
    if not art.get("cover"):
        art["cover"] = binding_meta.get("cover") or binding_meta.get("cover_url")
    if not art.get("background"):
        art["background"] = binding_meta.get("background") or binding_meta.get("hero")

    override = overrides.get(key) if isinstance(overrides, dict) else None
    if not isinstance(override, dict):
        # Allow old title-keyed overrides to survive a later canonical-id propagation.
        override = overrides.get(f"title:{_norm_title(title)}") if isinstance(overrides, dict) else None
    if isinstance(override, dict):
        ov_art = override.get("artwork") or {}
        if isinstance(ov_art, dict):
            if "cover" in ov_art:
                art["cover"] = ov_art.get("cover") or None
            if "background" in ov_art:
                art["background"] = ov_art.get("background") or None
            if "screenshots" in ov_art and isinstance(ov_art.get("screenshots"), list):
                art["screenshots"] = [str(x) for x in ov_art.get("screenshots") if x][:24]

    review = None
    if binding_key and binding_key in reviews:
        review = reviews[binding_key]
    else:
        norm = _norm_title(title)
        for candidate in (norm, f"pc:title:{norm}", f"title:{norm}"):
            if candidate in reviews:
                review = reviews[candidate]
                break
        if review is None:
            review = reviews_by_title.get(norm)

    group = dict(rec["template"])
    # Lists the residual merge below may extend: never share them with the base layer.
    for field in ("releases", "sources", "platforms", "versions"):
        group[field] = list(group[field])
    group["external_ids"] = ids
    group["steam_appid"] = ids.get("steam_appid")
    group["igdb_id"] = ids.get("igdb_id")
    group["artwork"] = art
    group["id_candidates"] = {k: sorted(v) for k, v in candidate_ids.items() if v}
    group["binding"] = {
        "locked": bool(binding.get("locked")) if binding else False,
        "confidence": binding.get("confidence") if binding else None,
        "match_method": binding.get("match_method") if binding else None,
    }
    group["status"] = _status_for(group, binding, review)
    group["review_reason"] = _review_reason_for(group, binding, review)
    return group


def _raw_groups() -> list[dict[str, Any]]:
    """Build the admin view: cached catalogue base + current identity overlay."""
    base = _catalog_base()
    overrides = _load_overrides().get("games") or {}
    bindings, reviews = _db_snapshot()
    bindings_by_title = _binding_title_index(bindings)
    reviews_by_title: dict[str, dict[str, Any]] = {}
    for binding_key, review_row in reviews.items():
        binding_row = bindings.get(binding_key)
        if not binding_row:
            continue
        title_norm = _norm_title(binding_row.get("canonical_title"))
        if title_norm:
            reviews_by_title[title_norm] = review_row

    out: list[dict[str, Any]] = [
        _overlay_group(
            rec, canonical=base["canonical"], overrides=overrides, bindings=bindings,
            bindings_by_title=bindings_by_title, reviews=reviews, reviews_by_title=reviews_by_title,
        )
        for rec in base["records"]
    ]
    # v0.1.103 / v27: mirror the exporter's narrow publication-boundary guard in
    # the admin/identity-export view.  The compact index should already be canonical,
    # but older/stale per-release IDs can still surface several unresolved groups for
    # one single-word title (the observed case is Return (2023)).  Merge only when at
    # least three unresolved groups have no provider IDs and every release carries the
    # same explicit year. This never joins ordinary multi-word homonyms.
    try:
        from app.services.identity import lookup_title, _provider_equivalent_title_key
        buckets: dict[tuple[str, int], list[dict[str, Any]]] = {}
        for group in out:
            if group.get("status") != "unmatched" or _external_ids(group):
                continue
            clean = lookup_title(str(group.get("title") or ""))
            key_norm = _provider_equivalent_title_key(clean) if clean else ""
            if not key_norm or len(key_norm.split()) != 1 or len(key_norm) < 4:
                continue
            years: set[int] = set()
            rels = group.get("releases") or []
            candidates = [str(group.get("title") or "")] + [str(r.get("title") or "") for r in rels if isinstance(r, dict)]
            for raw_title in candidates:
                m = re.search(r"\(((?:19|20)\d{2})\)", raw_title)
                if m:
                    years.add(int(m.group(1)))
            if len(years) == 1:
                buckets.setdefault((key_norm, next(iter(years))), []).append(group)

        remove_ids: set[int] = set()
        for (key_norm, year), groups in buckets.items():
            if len(groups) < 3:
                continue
            winner = max(groups, key=lambda g: (int(g.get("release_count") or 0), -len(str(g.get("title") or ""))))
            forced_gid = "pc:title:" + hashlib.sha1(f"admin-single-word-v27|{key_norm}|{year}".encode("utf-8")).hexdigest()[:16]
            winner["canonical_game_id"] = forced_gid
            winner["group_key"] = f"canonical:{forced_gid}"
            winner["id"] = _public_id(winner["group_key"])
            winner["title"] = lookup_title(str(winner.get("title") or "")) or str(winner.get("title") or "")
            winner["display_title"] = winner["title"]
            for other in groups:
                if other is winner:
                    continue
                remove_ids.add(id(other))
                winner["release_count"] = int(winner.get("release_count") or 0) + int(other.get("release_count") or 0)
                for field in ("releases", "sources", "platforms", "versions"):
                    dst = winner.setdefault(field, [])
                    for value in other.get(field) or []:
                        if value not in dst:
                            dst.append(value)
                art = winner.setdefault("artwork", {})
                other_art = other.get("artwork") or {}
                if not art.get("cover") and other_art.get("cover"):
                    art["cover"] = other_art.get("cover")
                if not art.get("background") and other_art.get("background"):
                    art["background"] = other_art.get("background")
                shots = art.setdefault("screenshots", [])
                for shot in other_art.get("screenshots") or []:
                    if shot not in shots:
                        shots.append(shot)
        if remove_ids:
            out = [group for group in out if id(group) not in remove_ids]
    except Exception:
        # Admin rendering must remain available even if a defensive consolidation
        # helper fails; the exporter's canonical index is still authoritative.
        pass

    out.sort(key=lambda x: (str(x.get("display_title") or x["title"]).casefold(), x["title"].casefold()))
    return out


def all_groups(*, _touch: bool = True) -> list[dict[str, Any]]:
    if _touch:
        _LAST_USE[0] = time.monotonic()
    sig = _sig()
    with _LOCK:
        if _CACHE.get("sig") == sig and isinstance(_CACHE.get("groups"), list):
            return _CACHE["groups"]

    # ``/summary`` and ``/games`` used to enter _raw_groups() simultaneously on the
    # first page load. Serialize cold builds and double-check after waiting so one request
    # does the work and all others reuse the completed cache.
    with _BUILD_LOCK:
        sig = _sig()
        with _LOCK:
            if _CACHE.get("sig") == sig and isinstance(_CACHE.get("groups"), list):
                return _CACHE["groups"]
        build_sig = sig
        groups = _raw_groups()
        # Cache against the state used to start the build. If the identity DB changes
        # while we are reading it, the next request will observe a different signature
        # and rebuild instead of treating an older snapshot as current.
        with _LOCK:
            _CACHE.update({"sig": build_sig, "groups": groups, "loaded_at": time.time(), "hay": None})
        return groups


def _group_hay(g: dict[str, Any]) -> str:
    return " ".join([
        _norm_title(g.get("title")),
        _norm_title(g.get("display_title")),
        " ".join(_norm_title(x) for x in g.get("sources") or []),
        " ".join(str(v) for v in (g.get("external_ids") or {}).values()),
    ])


def _search_hay(groups: list[dict[str, Any]]) -> list[str]:
    """Normalised search text per group, computed once per cached view (not per keystroke)."""
    with _LOCK:
        if _CACHE.get("groups") is groups and isinstance(_CACHE.get("hay"), list):
            return _CACHE["hay"]
    hay = [_group_hay(g) for g in groups]
    with _LOCK:
        if _CACHE.get("groups") is groups:
            _CACHE["hay"] = hay
    return hay


def _summary_from_groups(groups: list[dict[str, Any]]) -> dict[str, Any]:
    counts = {"auto": 0, "validated": 0, "manual": 0, "external": 0, "review": 0, "unmatched": 0, "composite": 0, "auxiliary": 0, "mod": 0, "rejected": 0}
    linked_igdb = linked_steam = releases = 0
    for g in groups:
        releases += int(g.get("release_count") or 0)
        if g.get("igdb_id"):
            linked_igdb += 1
        if g.get("steam_appid"):
            linked_steam += 1
        status = str(g.get("status") or "unmatched")
        counts[status] = counts.get(status, 0) + 1
    total = len(groups)
    return {
        "total": total,
        "releases": releases,
        "linked_igdb": linked_igdb,
        "linked_steam": linked_steam,
        "unlinked_igdb": max(0, total - linked_igdb),
        "coverage_igdb": round((linked_igdb / total * 100.0), 1) if total else 0.0,
        "statuses": counts,
        "generated_at": _now_iso(),
        "catalog": str(_catalog_path().relative_to(ROOT)) if _catalog_path().exists() else str(_catalog_path()),
    }


def summary() -> dict[str, Any]:
    return _summary_from_groups(all_groups())


def list_games(*, q: str = "", status: str = "all", offset: int = 0, limit: int = 50) -> dict[str, Any]:
    groups = all_groups()
    needle = _norm_title(q)
    status = str(status or "all").strip().lower()
    filtered = []
    hay = _search_hay(groups) if needle else None
    for pos, g in enumerate(groups):
        if status not in {"", "all"} and g.get("status") != status:
            continue
        if hay is not None and needle not in hay[pos]:
            continue
        filtered.append(g)
    total = len(filtered)
    offset = max(0, int(offset or 0))
    limit = max(1, min(200, int(limit or 50)))
    rows = filtered[offset: offset + limit]
    compact = []
    page_urls = [u for g in rows for u in _media_urls(g.get("artwork"))]
    try:
        mapping = media_cache.local_asset_urls(page_urls)
    except Exception:
        mapping = {}
    for g in rows:
        row = {k: g.get(k) for k in (
            "id", "title", "display_title", "release_count", "sources", "platforms", "versions", "external_ids",
            "steam_appid", "igdb_id", "artwork", "status", "identity_class",
            "identity_class_reason", "content_role", "binding", "id_candidates", "review_reason"
        )}
        row["media_artwork"] = _media_artwork(row.get("artwork"), mapping)
        compact.append(row)
    return {
        "items": compact,
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": offset + limit < total,
        "summary": _summary_from_groups(groups),
    }


def get_game(game_id: str) -> dict[str, Any] | None:
    for g in all_groups():
        if g.get("id") == game_id:
            row = dict(g)
            row["releases"] = [_public_release(r) for r in g.get("releases") or [] if isinstance(r, dict)]
            row["media_artwork"] = _media_artwork(row.get("artwork"))
            return row
    return None


def _validate_image_url(value: Any) -> str | None:
    if value in (None, ""):
        return None
    value = str(value).strip()
    if len(value) > 4096:
        raise ValueError("URL d'image trop longue")
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("L'image doit être une URL http(s)")
    return value


def set_artwork(game_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    game = get_game(game_id)
    if not game:
        raise KeyError("Jeu introuvable")
    group_key = str(game["group_key"])
    raw = _load_overrides()
    games = raw.setdefault("games", {})
    entry = games.setdefault(group_key, {})
    art = entry.setdefault("artwork", {})
    changed = False
    for key in ("cover", "background"):
        if key in payload:
            art[key] = _validate_image_url(payload.get(key))
            changed = True
    if "screenshots" in payload:
        value = payload.get("screenshots")
        if value is None:
            art["screenshots"] = []
        elif not isinstance(value, list):
            raise ValueError("screenshots doit être une liste")
        else:
            art["screenshots"] = [_validate_image_url(x) for x in value if x not in (None, "")][:24]
        changed = True
    if not changed:
        raise ValueError("Aucune modification d'image fournie")
    entry["updated_at"] = _now_iso()
    _save_overrides(raw)
    # Serialize with unified rebuilds: an override written while a rebuild is
    # replacing catalog.json must not resurrect the pre-rebuild catalogue.
    with _unified_build_lock():
        apply_overrides_to_exports(None)
    media_synced = 0
    try:
        ids = [game.get("canonical_game_id")]
        if game.get("steam_appid"):
            ids.append(f"pc:steam:{game.get('steam_appid')}")
        if game.get("igdb_id"):
            ids.append(f"pc:igdb:{game.get('igdb_id')}")
        media_synced = int(media_cache.apply_artwork_override(ids, art).get("games") or 0)
    except Exception:
        media_synced = 0  # the next unified build re-registers the overridden artwork
    updated = get_game(game_id)
    return {"ok": True, "game": updated, "catalog_synced": True, "media_synced": media_synced}


def _unified_build_lock():
    """Lock catalogue override writes against both builds and header patching."""
    import contextlib

    @contextlib.contextmanager
    def _guard():
        try:
            from app.services.exporter import _unified_lock, _unified_generation_lock  # type: ignore
        except Exception:
            yield
            return
        # Keep the global order used by exporter.build_unified(): unified -> generation.
        with _unified_lock:
            with _unified_generation_lock:
                yield

    return _guard()


def restore_artwork(game_id: str, kind: str | None = None) -> dict[str, Any]:
    game = get_game(game_id)
    if not game:
        raise KeyError("Jeu introuvable")
    group_key = str(game["group_key"])
    raw = _load_overrides()
    games = raw.setdefault("games", {})
    entry = games.get(group_key)
    if isinstance(entry, dict):
        if kind:
            art = entry.get("artwork") or {}
            if isinstance(art, dict):
                art.pop(kind, None)
            if not art:
                entry.pop("artwork", None)
        else:
            entry.pop("artwork", None)
        if not entry.get("artwork"):
            games.pop(group_key, None)
    _save_overrides(raw)
    # A rebuild restores the pristine source/IGDB artwork, then our wrapper re-applies all
    # remaining overrides. If the exporter isn't importable (unit tests), simply resync files.
    rebuilt = False
    try:
        from app.services import exporter  # type: ignore
        exporter.build_unified()
        rebuilt = True
    except Exception:
        apply_overrides_to_exports(None)
    _invalidate_cache()
    return {"ok": True, "rebuilt": rebuilt, "catalog_synced": True}


def _merge_artwork(item: dict[str, Any], art: dict[str, Any]) -> None:
    current = item.get("artwork")
    if not isinstance(current, dict):
        current = {}
        item["artwork"] = current
    if "cover" in art:
        if art.get("cover"):
            current["cover"] = art["cover"]
        else:
            current.pop("cover", None)
    if "background" in art:
        if art.get("background"):
            current["background"] = art["background"]
        else:
            current.pop("background", None)
    if "screenshots" in art:
        item["screenshots"] = list(art.get("screenshots") or [])[:24]
    extra = item.get("extra")
    if not isinstance(extra, dict):
        extra = {}
        item["extra"] = extra
    extra["catalog_admin_override"] = True


def _apply_to_payload(payload: dict[str, Any], overrides: dict[str, Any]) -> int:
    games = overrides.get("games") or {}
    items = payload.get("items")
    if not isinstance(items, list):
        return 0
    changed = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        entry = games.get(_group_key(item))
        if not isinstance(entry, dict):
            continue
        art = entry.get("artwork") or {}
        if isinstance(art, dict) and art:
            _merge_artwork(item, art)
            changed += 1
    if changed:
        payload["catalogAdminOverridesApplied"] = changed
        payload["catalogAdminOverridesUpdatedAt"] = overrides.get("updated_at")
    return changed


def _patch_index(overrides: dict[str, Any]) -> int:
    if not EXPORT_INDEX.is_file():
        return 0
    raw = _read_json(EXPORT_INDEX, {})
    if not isinstance(raw, dict):
        return 0
    # Patch both the release rows and the canonical ``games`` list: consumers that
    # render one card per game (GameDeck library, identity UI) read ``games[]``, which
    # v0.1.76-v0.1.119 never received the override for.
    row_lists = [raw.get(key) for key in ("items", "games") if isinstance(raw.get(key), list)]
    if not row_lists:
        return 0
    changed = 0
    games = overrides.get("games") or {}
    for rows in row_lists:
        for row in rows:
            if not isinstance(row, dict):
                continue
            entry = games.get(_group_key(row))
            if not isinstance(entry, dict):
                continue
            art = entry.get("artwork") or {}
            if not isinstance(art, dict) or not art:
                continue
            _merge_artwork(row, art)
            changed += 1
    if changed:
        _atomic_json(EXPORT_INDEX, raw)
        _write_sha256(EXPORT_INDEX)
    return changed


def finalize_build_overrides(result: dict[str, Any]) -> dict[str, Any]:
    """Book-keeping after a unified build that applied the overrides itself."""
    applied = dict(result.get("catalog_admin_applied") or {})
    with _LOCK:
        for path in (EXPORT_CATALOG, DATA_CATALOG, EXPORT_INDEX):
            if path.with_name(path.name + ".sha256").is_file():
                _write_sha256(path)
        _invalidate_cache()
    out = dict(result)
    out.pop("catalog_admin_applied", None)
    catalog_rows = int(applied.get("catalog") or 0)
    files = [str(p.relative_to(ROOT)) for p in (EXPORT_CATALOG, DATA_CATALOG) if catalog_rows and p.is_file()]
    if int(applied.get("index") or 0) and EXPORT_INDEX.is_file():
        files.append(str(EXPORT_INDEX.relative_to(ROOT)))
    out["catalog_admin"] = {
        # Same meaning as apply_overrides_to_exports(): rows patched across the
        # exported and durable catalogues.
        "overridden_releases": catalog_rows * len([p for p in (EXPORT_CATALOG, DATA_CATALOG) if p.is_file()]),
        "overridden_index_rows": int(applied.get("index") or 0),
        "override_games": int(applied.get("games") or 0),
        "files": files,
        "applied_during_build": True,
    }
    return out


def apply_overrides_to_exports(result: Any = None) -> Any:
    """Re-apply durable visual overrides after every unified rebuild.

    This is deliberately idempotent and only touches artwork/screenshot fields. Source
    releases, IDs, versions, URIs and all scraper-produced metadata stay authoritative.
    """
    with _LOCK:
        overrides = _load_overrides()
        applied = 0
        touched = []
        if not overrides.get("games"):
            # Nothing to re-apply: a fresh unified build is already pristine. Skipping
            # avoids re-parsing two full catalogues + the index on every rebuild. Keep
            # any checksum sidecar written by an earlier override pass truthful.
            for path in (EXPORT_CATALOG, DATA_CATALOG, EXPORT_INDEX):
                if path.with_name(path.name + ".sha256").is_file():
                    _write_sha256(path)
            _invalidate_cache()
            if isinstance(result, dict):
                result = dict(result)
                result["catalog_admin"] = {
                    "overridden_releases": 0, "overridden_index_rows": 0, "files": [], "override_games": 0,
                }
            return result
        # Keep both common locations synchronized when present.
        seen: set[Path] = set()
        for path in (EXPORT_CATALOG, DATA_CATALOG):
            if path in seen or not path.is_file():
                continue
            seen.add(path)
            raw = _read_json(path, {})
            if not isinstance(raw, dict):
                continue
            count = _apply_to_payload(raw, overrides)
            if count:
                _atomic_json(path, raw)
                _write_sha256(path)
                applied += count
                touched.append(str(path.relative_to(ROOT)))
        index_applied = _patch_index(overrides)
        _invalidate_cache()
    if isinstance(result, dict):
        result = dict(result)
        result["catalog_admin"] = {
            "overridden_releases": applied,
            "overridden_index_rows": index_applied,
            "files": touched,
            "override_games": len(overrides.get("games") or {}),
        }
    return result


def _identity_export_record(group: dict[str, Any]) -> dict[str, Any]:
    """Rich, secret-free identity row meant for iterative matcher diagnostics."""
    try:
        from app.services.identity import (
            lookup_title, lookup_title_variants, lookup_normalized_title, normalized_title, _binding_row_key,
            _provider_equivalent_title_key, _lookup_parent_prefixes, _LOOKUP_ANY_DLC_BUNDLE_MARKER,
            _LOOKUP_NORMALIZER_VERSION,
        )
        display = str(group.get("title") or "")
        stable_norm = normalized_title(display)
        lookup = lookup_title(display)
        source_hint = " | ".join(str(x) for x in (group.get("sources") or []) if x)
        variants = lookup_title_variants(display, source=source_hint)[:16]
        lookup_norm = lookup_normalized_title(display)
        provider_equivalent_key = _provider_equivalent_title_key(lookup)
        parent_prefixes = _lookup_parent_prefixes(lookup)[:12]
        full_game_bundle_hint = bool(_LOOKUP_ANY_DLC_BUNDLE_MARKER.search(display))
        normalizer_version = int(_LOOKUP_NORMALIZER_VERSION)
        binding_key = _binding_row_key(stable_norm) if stable_norm else None
    except Exception:
        display = str(group.get("title") or "")
        lookup = display
        variants = [display] if display else []
        lookup_norm = _norm_title(display)
        provider_equivalent_key = lookup_norm
        parent_prefixes = []
        full_game_bundle_hint = False
        normalizer_version = None
        binding_key = None

    releases = []
    raw_titles = []
    for row in group.get("releases") or []:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or "").strip()
        if title and title not in raw_titles:
            raw_titles.append(title)
        releases.append({
            "release_id": row.get("release_id"),
            "title": row.get("title"),
            "version": row.get("version"),
            "source": row.get("source"),
            "type": row.get("type"),
            "size": row.get("size"),
            "date": row.get("date"),
            "content_type": row.get("content_type"),
            "page_url": row.get("page_url"),
            "uri_count": int(row["uri_count"]) if "uri_count" in row else len(row.get("uris") or []),
            "identity_class": row.get("identity_class"),
            "identity_class_reason": row.get("identity_class_reason"),
            "content_role": row.get("content_role"),
            "base_game_identity": row.get("base_game_identity"),
            "mod_identity": row.get("mod_identity"),
            "auxiliary_identity": row.get("auxiliary_identity"),
            "composite_components": row.get("composite_components"),
            "includes_base_game": row.get("includes_base_game"),
            "requires_base_game": row.get("requires_base_game"),
        })
    ids = dict(group.get("external_ids") or {})
    return {
        "id": group.get("id"),
        "group_key": group.get("group_key"),
        "canonical_game_id": group.get("canonical_game_id"),
        "title": display,
        "display_title": group.get("display_title") or display,
        "lookup_title": lookup,
        "lookup_normalized_title": lookup_norm,
        "lookup_variants": variants,
        "provider_equivalent_key": provider_equivalent_key,
        "parent_prefixes": parent_prefixes,
        "full_game_bundle_hint": full_game_bundle_hint,
        "normalizer_version": normalizer_version,
        "binding_key": binding_key,
        "status": group.get("status"),
        "review_reason": group.get("review_reason"),
        "ambiguous": bool(group.get("ambiguous")),
        "id_candidates": dict(group.get("id_candidates") or {}),
        "identity_class": group.get("identity_class"),
        "identity_class_reason": group.get("identity_class_reason"),
        "content_role": group.get("content_role"),
        "base_game_identity": group.get("base_game_identity"),
        "mod_identity": group.get("mod_identity"),
        "auxiliary_identity": group.get("auxiliary_identity"),
        "composite_components": group.get("composite_components"),
        "includes_base_game": group.get("includes_base_game"),
        "requires_base_game": group.get("requires_base_game"),
        "release_count": group.get("release_count"),
        "sources": list(group.get("sources") or []),
        "platforms": list(group.get("platforms") or []),
        "versions": list(group.get("versions") or []),
        "external_ids": ids,
        "steam_appid": group.get("steam_appid") or ids.get("steam_appid"),
        "igdb_id": group.get("igdb_id") or ids.get("igdb_id"),
        "binding": dict(group.get("binding") or {}),
        "raw_release_titles": raw_titles[:40],
        "releases": releases[:80],
        "has_cover": bool((group.get("artwork") or {}).get("cover")),
    }


def _index_header() -> dict[str, Any]:
    """Top-level index fields written before its ``items`` array (identityScan, dedupe…)."""
    if not EXPORT_INDEX.is_file():
        return {}
    try:
        from app.services.catalog_audit import iter_catalog_items
        header, _items = iter_catalog_items(EXPORT_INDEX)
        return header if isinstance(header, dict) else {}
    except Exception:
        return _read_json(EXPORT_INDEX, {})


def _identity_export_runtime_snapshot(records: list[dict[str, Any]], *, include_events: bool) -> tuple[dict[str, Any], dict[str, Any] | None, str]:
    """Return secret-free runtime identity stats and selected per-title diagnostics.

    v34 makes the normal matched/unmatched bundle self-sufficient for matcher debugging:
    previous releases wrote provider counters to the background diagnostic collector but
    omitted them from the export users naturally share for residual analysis.
    """
    index_payload = _index_header()
    identity_scan = dict(index_payload.get("identityScan") or {}) if isinstance(index_payload, dict) else {}
    if isinstance(index_payload, dict) and isinstance(index_payload.get("dedupe"), dict):
        identity_scan.setdefault("catalog_dedupe", dict(index_payload.get("dedupe") or {}))

    latest_summary = None
    events_text = ""
    try:
        run_id = (IDENTITY_DIAG_ROOT / "LATEST").read_text(encoding="utf-8").strip()
    except Exception:
        run_id = ""
    run_dir = IDENTITY_DIAG_ROOT / run_id if run_id else None
    if run_dir and run_dir.is_dir():
        summary_path = run_dir / "summary.json"
        if summary_path.is_file():
            raw_summary = _read_json(summary_path, None)
            if isinstance(raw_summary, dict):
                latest_summary = raw_summary
                # Prefer the completed run's exact build stats when available.
                run_scan = ((raw_summary.get("result") or {}).get("identity_scan") if isinstance(raw_summary.get("result"), dict) else None)
                if isinstance(run_scan, dict):
                    identity_scan = dict(run_scan)
                    if isinstance(index_payload, dict) and isinstance(index_payload.get("dedupe"), dict):
                        identity_scan.setdefault("catalog_dedupe", dict(index_payload.get("dedupe") or {}))
        if include_events:
            events_path = run_dir / "events.jsonl"
            if events_path.is_file():
                lookup_norms = {str(r.get("lookup_normalized_title") or "") for r in records if r.get("lookup_normalized_title")}
                binding_keys = {str(r.get("binding_key") or "") for r in records if r.get("binding_key")}
                title_keys = {_norm_title(r.get("title")) for r in records if r.get("title")}
                kept: list[str] = []
                try:
                    with events_path.open("r", encoding="utf-8") as fh:
                        for line in fh:
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                event = json.loads(line)
                            except Exception:
                                continue
                            event_name = str(event.get("event") or "")
                            if event_name in {"identity_run_started", "identity_run_finished"}:
                                kept.append(line)
                                continue
                            lookup_norm = str(event.get("lookup_norm") or "")
                            binding_key = str(event.get("binding_key") or "")
                            title_key = _norm_title(event.get("title") or event.get("canonical_title") or "")
                            if (lookup_norm and lookup_norm in lookup_norms) or (binding_key and binding_key in binding_keys) or (title_key and title_key in title_keys):
                                kept.append(line)
                    events_text = "\n".join(kept) + ("\n" if kept else "")
                except Exception:
                    events_text = ""
    return identity_scan, latest_summary, events_text


def _identity_csv_fields() -> list[str]:
    return [
        "title", "display_title", "lookup_title", "provider_equivalent_key", "parent_prefixes",
        "full_game_bundle_hint", "normalizer_version", "status", "review_reason",
        "ambiguous", "id_candidates", "identity_class", "identity_class_reason",
        "content_role", "base_game_identity", "mod_identity", "auxiliary_identity",
        "includes_base_game", "requires_base_game",
        "steam_appid", "igdb_id", "external_ids", "release_count",
        "sources", "versions", "match_method", "confidence", "lookup_variants",
        "raw_release_titles",
    ]


def _identity_csv_row(row: dict[str, Any]) -> dict[str, Any]:
    binding = row.get("binding") or {}
    return {
        "title": row.get("title"),
        "display_title": row.get("display_title"),
        "lookup_title": row.get("lookup_title"),
        "provider_equivalent_key": row.get("provider_equivalent_key"),
        "parent_prefixes": " | ".join(row.get("parent_prefixes") or []),
        "full_game_bundle_hint": row.get("full_game_bundle_hint"),
        "normalizer_version": row.get("normalizer_version"),
        "status": row.get("status"),
        "review_reason": row.get("review_reason"),
        "ambiguous": row.get("ambiguous"),
        "id_candidates": json.dumps(row.get("id_candidates") or {}, ensure_ascii=False, separators=(",", ":")),
        "identity_class": row.get("identity_class"),
        "identity_class_reason": row.get("identity_class_reason"),
        "content_role": row.get("content_role"),
        "base_game_identity": json.dumps(row.get("base_game_identity") or {}, ensure_ascii=False, separators=(",", ":")),
        "mod_identity": json.dumps(row.get("mod_identity") or {}, ensure_ascii=False, separators=(",", ":")),
        "auxiliary_identity": json.dumps(row.get("auxiliary_identity") or {}, ensure_ascii=False, separators=(",", ":")),
        "includes_base_game": row.get("includes_base_game"),
        "requires_base_game": row.get("requires_base_game"),
        "steam_appid": row.get("steam_appid"),
        "igdb_id": row.get("igdb_id"),
        "external_ids": json.dumps(row.get("external_ids") or {}, ensure_ascii=False, separators=(",", ":")),
        "release_count": row.get("release_count"),
        "sources": " | ".join(row.get("sources") or []),
        "versions": " | ".join(row.get("versions") or []),
        "match_method": binding.get("match_method"),
        "confidence": binding.get("confidence"),
        "lookup_variants": " | ".join(row.get("lookup_variants") or []),
        "raw_release_titles": " | ".join(row.get("raw_release_titles") or []),
    }


def _zip_write_jsonl(zf: zipfile.ZipFile, name: str, records: Iterable[dict[str, Any]]) -> None:
    """Stream JSONL into one ZIP member with a small bounded write buffer."""
    with zf.open(name, "w") as fh:
        pending = bytearray()
        for row in records:
            pending.extend((json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
            if len(pending) >= 256 * 1024:
                fh.write(pending)
                pending.clear()
        if pending:
            fh.write(pending)


def _zip_write_csv(zf: zipfile.ZipFile, name: str, records: Iterable[dict[str, Any]]) -> None:
    """Stream CSV in bounded chunks; avoid one compressed write per individual row."""
    fields = _identity_csv_fields()
    with zf.open(name, "w") as raw:
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=fields)
        writer.writeheader()
        row_count = 0
        for row in records:
            writer.writerow(_identity_csv_row(row))
            row_count += 1
            if row_count % 256 == 0 or buf.tell() >= 256 * 1024:
                raw.write(buf.getvalue().encode("utf-8"))
                buf.seek(0)
                buf.truncate(0)
        if buf.tell():
            raw.write(buf.getvalue().encode("utf-8"))


def identity_export_zip(kind: str) -> tuple[str, bytes]:
    """Build a portable identity diagnostic export without secrets/URIs.

    v0.1.134 exports every semantic identity queue. Matched/unmatched/review bundles
    also carry category sidecars so composite/external/auxiliary/mod classifications
    can be audited without needing the full runtime catalog.
    """
    kind = str(kind or "").strip().lower()
    category_statuses = ("external", "composite", "auxiliary", "mod")
    if kind not in {"matched", "unmatched", "review", "external", "composite", "auxiliary", "mod", "classified", "all"}:
        raise ValueError("Export identité inconnu")
    groups = all_groups()
    review_groups = [g for g in groups if str(g.get("status") or "") == "review"]
    category_groups = {status: [g for g in groups if str(g.get("status") or "") == status] for status in category_statuses}
    if kind == "unmatched":
        selected = [g for g in groups if str(g.get("status") or "") == "unmatched"]
    elif kind == "matched":
        selected = [g for g in groups if str(g.get("status") or "") in {"auto", "validated", "manual", "external"}]
    elif kind == "review":
        selected = review_groups
    elif kind in category_statuses:
        selected = category_groups[kind]
    elif kind == "classified":
        selected = [g for status in category_statuses for g in category_groups[status]]
    else:
        selected = list(groups)
    # v0.1.147: one group can appear both in the primary selection and in review /
    # semantic sidecars.  Build its portable record once and reuse it instead of
    # repeating title normalisation + release projection several times per export.
    record_cache: dict[int, dict[str, Any]] = {}
    def record_for(group: dict[str, Any]) -> dict[str, Any]:
        key = id(group)
        row = record_cache.get(key)
        if row is None:
            row = _identity_export_record(group)
            record_cache[key] = row
        return row

    records = [record_for(g) for g in selected]
    review_records = [record_for(g) for g in review_groups]
    category_records = {status: [record_for(g) for g in category_groups[status]] for status in category_statuses}
    identity_scan, latest_diag_summary, selected_diag_events = _identity_export_runtime_snapshot(
        records, include_events=(kind in {"unmatched", "review", "classified", "all"})
    )
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    filename = f"gamesourcehub-identity-{kind}-{stamp}.zip"
    summary_payload = {
        "schema": "gamesourcehub-identity-export-v4",
        "generated_at": _now_iso(),
        "kind": kind,
        "selected": len(records),
        "review_sidecar": len(review_records),
        "category_sidecars": {status: len(category_records[status]) for status in category_statuses},
        "catalog_summary": _summary_from_groups(groups),
        "identity_scan": identity_scan,
        "identity_diagnostic_run": ({
            "run_id": latest_diag_summary.get("run_id"),
            "reason": latest_diag_summary.get("reason"),
            "force_refresh": latest_diag_summary.get("force_refresh"),
            "started_at": latest_diag_summary.get("started_at"),
            "finished_at": latest_diag_summary.get("finished_at"),
            "success": latest_diag_summary.get("success"),
            "events": latest_diag_summary.get("events"),
        } if isinstance(latest_diag_summary, dict) else None),
        "notes": [
            "Aucun secret, cookie ou URI de téléchargement n'est inclus.",
            "lookup_title/lookup_variants montrent exactement les titres envoyés ou proposés aux fournisseurs.",
            "provider_equivalent_key/parent_prefixes rendent les prochains faux négatifs comparables aux matchs déjà fiables.",
            "review_reason/id_candidates expliquent pourquoi une ligne reste À vérifier et exposent les IDs contradictoires.",
            "Les exports embarquent review.jsonl/review.csv et les quatre catégories external/composite/auxiliary/mod comme sidecars auditables.",
            "base_game_identity/mod_identity/auxiliary_identity et les flags includes/requires_base_game documentent les relations de contenu.",
        ],
    }
    bio = io.BytesIO()
    with zipfile.ZipFile(bio, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.writestr("summary.json", json.dumps(summary_payload, ensure_ascii=False, indent=2) + "\n")
        if isinstance(latest_diag_summary, dict):
            zf.writestr("identity-diagnostics-summary.json", json.dumps(latest_diag_summary, ensure_ascii=False, indent=2) + "\n")
        if selected_diag_events:
            zf.writestr("identity-diagnostics-selected.jsonl", selected_diag_events)
        _zip_write_jsonl(zf, f"{kind}.jsonl", records)
        _zip_write_csv(zf, f"{kind}.csv", records)

        # matched/unmatched/all always carry the review queue as a sidecar. For the
        # dedicated review export the primary files already use these names.
        if kind != "review":
            _zip_write_jsonl(zf, "review.jsonl", review_records)
            _zip_write_csv(zf, "review.csv", review_records)
        for status in category_statuses:
            # A dedicated category export already uses <status>.jsonl/csv as primary
            # files; avoid duplicate ZIP members while keeping sidecars everywhere else.
            if kind == status:
                continue
            rows = category_records[status]
            _zip_write_jsonl(zf, f"{status}.jsonl", rows)
            _zip_write_csv(zf, f"{status}.csv", rows)
        zf.writestr("classification-summary.json", json.dumps({
            "schema": "gamesourcehub-identity-classification-export-v1",
            "generated_at": _now_iso(),
            "counts": {status: len(category_records[status]) for status in category_statuses},
            "reasons": {status: dict(sorted(__import__("collections").Counter(str(r.get("identity_class_reason") or "unknown") for r in category_records[status]).items())) for status in category_statuses},
        }, ensure_ascii=False, indent=2) + "\n")
        zf.writestr("review-summary.json", json.dumps({
            "schema": "gamesourcehub-identity-review-export-v1",
            "generated_at": _now_iso(),
            "count": len(review_records),
            "reasons": dict(sorted(__import__("collections").Counter(str(r.get("review_reason") or "unknown") for r in review_records).items())),
        }, ensure_ascii=False, indent=2) + "\n")
        zf.writestr("README.txt", (
            "GameSourceHub identity export\n"
            "============================\n"
            "Ce bundle est prévu pour diagnostiquer/améliorer le matching Steam/IGDB.\n"
            "Le JSONL conserve le maximum de contexte; le CSV est une vue rapide.\n"
            "Les liens de téléchargement, secrets et cookies sont volontairement exclus.\n"
            "review.csv / review.jsonl contiennent toujours la file À vérifier courante.\n"
            "external/composite/auxiliary/mod .csv/.jsonl sont inclus pour auditer toutes les classifications.\n"
            "Les champs base_game_identity/mod_identity/auxiliary_identity décrivent les relations parent/contenu.\n"
            "review_reason et id_candidates permettent de distinguer conflit d'IDs, ambiguïté provider et revue explicite.\n"
            "summary.json inclut identity_scan et le run diagnostic associé.\n"
        ))
    return filename, bio.getvalue()

def force_sync() -> dict[str, Any]:
    try:
        from app.services import exporter  # type: ignore
        result = exporter.build_unified()
        _invalidate_cache()
        return {"ok": True, "result": result, "summary": summary()}
    except Exception as exc:
        raise RuntimeError(f"Reconstruction du catalogue impossible: {exc}") from exc
