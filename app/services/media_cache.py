from __future__ import annotations

import functools
import hashlib
import io
import json
import mimetypes
import os
import platform
import sqlite3
import struct
import tempfile
import threading
import time
import zlib
from collections import OrderedDict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urljoin, urlsplit

import requests
from requests.adapters import HTTPAdapter

try:
    from PIL import Image, ImageOps
except Exception:  # pragma: no cover - Docker installs Pillow; source-only installs degrade safely.
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]

from app import db
from app.paths import state_root
from app.services.download_resolution import _safe_public_http_url, _resolves_to_public

SCHEMA = "gamesourcehub-media-service-v1"
CONTRACT_VERSION = 1
CONFIG_KEY = "media_service"
CAPABILITIES_ENDPOINT = "/api/media/capabilities"
GAME_ENDPOINT_TEMPLATE = "/api/media/games/{canonical_game_id}"
ASSET_ENDPOINT_TEMPLATE = "/api/media/assets/{asset_key}"
_TRUTHY = {"1", "true", "yes", "on"}
_MAX_IMAGE_BYTES = 25 * 1024 * 1024
_REDIRECT_CODES = {301, 302, 303, 307, 308}
_CONTENT_EXT = {
    "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png",
    "image/webp": ".webp", "image/gif": ".gif", "image/avif": ".avif",
}
# v0.1.186: only raster formats are cached and served. ``image/svg+xml`` used to be
# accepted: a scraped "cover" pointing at an SVG with a script, opened in a tab from
# the admin UI, ran on GameSourceHub's own origin, where the browser sends the Basic
# credentials (and GET /api/config-backup/full returns every secret).
_RASTER_TYPES = frozenset(_CONTENT_EXT) | {"image/pjpeg", "image/bmp", "image/x-ms-bmp"}


def servable_content_type(value: Any) -> bool:
    return str(value or "").split(";", 1)[0].strip().lower() in _RASTER_TYPES

# Serializes in-process *writers*. Reads use their own WAL snapshot and never wait for
# a catalogue registry rebuild (v0.1.182: game/asset lookups used to queue behind the
# whole rebuild, 8 s on a 40k-game catalogue, close to GameDeck's 10 s media timeout).
_DB_LOCK = threading.RLock()
_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY: set[str] = set()
_PREFETCH_LOCK = threading.RLock()
_HTTP_LOCAL = threading.local()
# v0.1.195: lightweight adaptive origin health. A CDN that repeatedly times out or
# takes several seconds should stop being selected as the primary cover for the next
# games when IGDB/Steam alternatives exist. State is deliberately in-memory and short
# lived: a restart clears it and a recovered host automatically returns to service.
_HOST_HEALTH_LOCK = threading.Lock()
_HOST_HEALTH: "OrderedDict[str, dict[str, float]]" = OrderedDict()
_HOST_HEALTH_MAX = 512
_HOST_HEALTH_WINDOW_SECONDS = 180.0
_HOST_DEGRADED_SECONDS = 120.0
_HOST_SLOW_SECONDS = 2.0
# v0.1.182 single-flight + negative cache for upstream image fetches.
_FLIGHT_GUARD = threading.Lock()
_FLIGHTS: dict[str, list[Any]] = {}
_FLIGHT_WAIT_SECONDS = 45.0
_FAILURE_LOCK = threading.Lock()
_FAILURES: "OrderedDict[str, tuple[float, str, bool, int]]" = OrderedDict()
_FAILURE_BACKOFF_SECONDS = 300.0
_FAILURE_BACKOFF_MAX_SECONDS = 3600.0
_FAILURE_MAX_ENTRIES = 4096
# 0.1.378: an image the source answers 404/410 for is missing, not a temporary failure.
# One libretro cover missing upstream was asked 289 times in a week and answered 502
# each time; it is now a 404 to the client and the source is asked again after 6 h.
_MISSING_BACKOFF_SECONDS = 6 * 3600.0


class UpstreamMissing(RuntimeError):
    """The source answered 404/410 for this image."""
_FETCH_TOTAL_SECONDS = 60.0
_INTERACTIVE_FETCH_SECONDS = 8.0
_ACCESS_TOUCH_SECONDS = 6 * 3600
_QUOTA_CHECK_SECONDS = 2.0
_QUOTA_LOCK = threading.Lock()
_QUOTA_STATE: dict[str, Any] = {"at": 0.0, "runs": 0, "evicted_files": 0, "evicted_bytes": 0}
# v0.1.186: physical usage estimate. The exact recount groups every cached asset by
# file (~0.7 s on 320k assets, under the writer lock) and ran every 2 s during a
# prefetch; it now runs when the estimate nears the quota or every few minutes.
_USAGE: dict[str, Any] = {"bytes": None, "at": 0.0}
_USAGE_LOCK = threading.Lock()
_USAGE_RECOUNT_SECONDS = 300.0
_IMAGE_BOXES: dict[str, tuple[int, int]] = {
    "cover": (600, 900),
    "background": (1280, 720),
    "artwork": (1280, 720),
    "screenshot": (1280, 720),
}
_MAX_DECODE_PIXELS = 40_000_000  # > 8K UHD; a 40 MP RGBA decode is ~160 MiB
_DEFAULT_DESKTOP_CACHE_GIB = 20.0
_DEFAULT_ARM_CACHE_GIB = 8.0
# Assets that left the catalogue stay reusable for a while (a source can come back
# after a temporary outage), then their rows and cached bytes are reclaimed.
_ORPHAN_RETENTION_SECONDS = 30 * 86400
_ORPHAN_PRUNE_BATCH = 20000
# A rebuild only rewrites ``last_seen_at`` when it is older than this, so rebuilding an
# unchanged catalogue several times a day writes (almost) nothing.
_SEEN_REFRESH_SECONDS = 12 * 3600
_STATS_LOCK = threading.Lock()
_STATS_TTL_SECONDS = 15.0
_STATS_CACHE: dict[str, Any] = {"db": None, "at": 0.0, "value": None}
_STATS_CACHE_GUARD = threading.Lock()  # protects the dict; _STATS_LOCK = one computation at a time
_STATS_GENERATION = [0]  # bumped by every invalidation: a pass started before it is discarded
# v0.1.195: media metadata is requested repeatedly while a user scrolls back/forth in
# GameDeck. Keep a tiny short-lived process cache so those repeated reads do not all
# reopen/query media.sqlite while a registry writer is active. Keys include the media
# DB path so test sandboxes / relocated state roots never cross-contaminate each other.
_LOOKUP_CACHE_LOCK = threading.Lock()
_GAME_MEDIA_CACHE: "OrderedDict[tuple[str, str], tuple[float, tuple[str, str, list[dict[str, Any]]]]]" = OrderedDict()
_ASSET_CONTEXT_CACHE: "OrderedDict[tuple[str, str], tuple[float, dict[str, Any]]]" = OrderedDict()
_GAME_MEDIA_CACHE_TTL = 10.0
_GAME_MISSING_CACHE: "OrderedDict[tuple[str, str], float]" = OrderedDict()
_GAME_MISSING_TTL = 45.0
_GAME_MISSING_MAX = 4096
_GAME_MEDIA_CACHE_MAX = 4096
_ASSET_CONTEXT_CACHE_TTL = 60.0
_ASSET_CONTEXT_CACHE_MAX = 8192
_PREFETCH_STATE: dict[str, Any] = {
    "running": False, "cancel_requested": False, "mode": None, "total": 0,
    "completed": 0, "cached": 0, "failed": 0, "started_at": None, "finished_at": None,
}


def _env_true(name: str) -> bool:
    return str(os.getenv(name) or "").strip().casefold() in _TRUTHY


def _root() -> Path:
    return state_root() / "data" / "media-cache"


def _db_path() -> Path:
    return _root() / "media.sqlite"


def _files_dir() -> Path:
    return _root() / "files"


_SCHEMA_SQL = """
        CREATE TABLE IF NOT EXISTS assets (
            asset_key TEXT PRIMARY KEY,
            source_url TEXT NOT NULL,
            content_type TEXT,
            size_bytes INTEGER,
            cached_at REAL,
            file_name TEXT,
            last_error TEXT,
            last_seen_at REAL NOT NULL,
            last_accessed_at REAL,
            content_sha256 TEXT,
            optimized INTEGER NOT NULL DEFAULT 0,
            width INTEGER,
            height INTEGER
        );
        CREATE TABLE IF NOT EXISTS catalogue_asset_refs (
            domain TEXT NOT NULL, asset_key TEXT NOT NULL, PRIMARY KEY(domain,asset_key)
        );
        CREATE INDEX IF NOT EXISTS idx_catalogue_asset_refs_asset ON catalogue_asset_refs(asset_key);
        CREATE TABLE IF NOT EXISTS game_assets (
            game_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            ordinal INTEGER NOT NULL,
            asset_key TEXT NOT NULL,
            PRIMARY KEY(game_id, kind, ordinal),
            FOREIGN KEY(asset_key) REFERENCES assets(asset_key)
        );
        CREATE TABLE IF NOT EXISTS media_games (
            game_id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS media_aliases (
            alias_id TEXT PRIMARY KEY,
            game_id TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_media_aliases_game ON media_aliases(game_id);
        CREATE INDEX IF NOT EXISTS idx_game_assets_game ON game_assets(game_id, kind, ordinal);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_game_assets_unique_asset ON game_assets(game_id, kind, asset_key);
        CREATE INDEX IF NOT EXISTS idx_assets_seen ON assets(last_seen_at);
        CREATE INDEX IF NOT EXISTS idx_game_assets_asset ON game_assets(asset_key);
        -- Covers keyset-paginated prefetch: filtering by kind no longer requires
        -- visiting the game_assets table for each asset-key candidate.
        CREATE INDEX IF NOT EXISTS idx_game_assets_prefetch ON game_assets(asset_key, kind);
        """


def _ensure_asset_columns(con: sqlite3.Connection) -> None:
    """Migrate old media.sqlite files in place without rebuilding the registry."""
    columns = {str(row[1]) for row in con.execute("PRAGMA table_info(assets)").fetchall()}
    additions = {
        "last_accessed_at": "REAL",
        "content_sha256": "TEXT",
        "optimized": "INTEGER NOT NULL DEFAULT 0",
        "width": "INTEGER",
        "height": "INTEGER",
    }
    for name, sql_type in additions.items():
        if name not in columns:
            con.execute(f"ALTER TABLE assets ADD COLUMN {name} {sql_type}")
    con.execute("CREATE INDEX IF NOT EXISTS idx_assets_file_name ON assets(file_name)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_assets_file_size ON assets(file_name, size_bytes)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_assets_accessed ON assets(last_accessed_at)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_assets_content_sha ON assets(content_sha256)")
    con.commit()


def _connect() -> sqlite3.Connection:
    root = _root()
    root.mkdir(parents=True, exist_ok=True)
    path = _db_path()
    marker = str(path)
    needs_schema = marker not in _SCHEMA_READY or not path.exists()
    con = sqlite3.connect(path, timeout=30.0)
    con.row_factory = sqlite3.Row
    if needs_schema:
        # v0.1.182: DDL once per database file instead of on every lookup; WAL mode is
        # persistent in the file itself.
        with _SCHEMA_LOCK:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript(_SCHEMA_SQL)
            _ensure_asset_columns(con)
            _SCHEMA_READY.add(marker)
    con.execute("PRAGMA synchronous=NORMAL")
    return con


def _read_connect() -> sqlite3.Connection:
    """Short-lived query-only connection for hot media API reads.

    Writers use NORMAL synchronous durability; read endpoints do not need to execute a
    write-oriented PRAGMA on every request. This also gives reads a short busy budget
    instead of letting a UI metadata lookup sit behind an unrelated maintenance lock.
    """
    path = _db_path()
    marker = str(path)
    if marker not in _SCHEMA_READY or not path.exists():
        con = _connect()
        con.close()
    con = sqlite3.connect(path, timeout=2.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=2000")
    con.execute("PRAGMA query_only=ON")
    return con


def normalize_base_url(value: Any) -> str:
    raw = str(value or "").strip().rstrip("/")
    if not raw:
        return ""
    parsed = urlsplit(raw)
    if parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("L'URL publique du service média doit être une URL http(s) absolue")
    if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise ValueError("URL publique média invalide (identifiants/query/fragment interdits)")
    return raw


def _is_arm() -> bool:
    machine = platform.machine().strip().casefold()
    return machine in {"aarch64", "arm64", "armv8", "armv8l"} or machine.startswith("arm")


def runtime_profile() -> dict[str, Any]:
    arm = _is_arm()
    return {
        "architecture": platform.machine() or "unknown",
        "arm": arm,
        "default_cache_gib": _DEFAULT_ARM_CACHE_GIB if arm else _DEFAULT_DESKTOP_CACHE_GIB,
        "default_prefetch_workers": 2 if arm else 4,
    }


def _with_env_override(settings: dict[str, Any] | None) -> dict[str, Any]:
    out = dict(settings or {})
    env_url = str(os.getenv("GSH_MEDIA_PUBLIC_URL") or "").strip()
    if env_url:
        out["base_url"] = env_url
        out["enabled"] = True
    env_quota = str(os.getenv("GSH_MEDIA_CACHE_MAX_GIB") or "").strip()
    if env_quota:
        out["max_cache_gib"] = env_quota
    env_opt = str(os.getenv("GSH_MEDIA_OPTIMIZE") or "").strip()
    if env_opt:
        out["optimize_images"] = env_opt.casefold() in _TRUTHY
    env_quality = str(os.getenv("GSH_MEDIA_WEBP_QUALITY") or "").strip()
    if env_quality:
        out["webp_quality"] = env_quality
    return out


def normalize_settings(payload: dict[str, Any] | None, *, current: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = dict(payload or {})
    cur = dict(current or {})
    enabled = bool(payload.get("enabled", cur.get("enabled", False)))
    base_url = normalize_base_url(payload.get("base_url", cur.get("base_url", "")))
    max_age_days = int(payload.get("max_age_days", cur.get("max_age_days", 30)) or 30)
    max_age_days = max(1, min(max_age_days, 3650))
    profile = runtime_profile()
    try:
        max_cache_gib = float(payload.get("max_cache_gib", cur.get("max_cache_gib", profile["default_cache_gib"])))
    except (TypeError, ValueError):
        max_cache_gib = float(profile["default_cache_gib"])
    max_cache_gib = max(0.25, min(max_cache_gib, 4096.0))
    optimize_images = bool(payload.get("optimize_images", cur.get("optimize_images", True)))
    try:
        webp_quality = int(payload.get("webp_quality", cur.get("webp_quality", 82)) or 82)
    except (TypeError, ValueError):
        webp_quality = 82
    webp_quality = max(50, min(webp_quality, 95))
    if enabled and not base_url:
        raise ValueError("Renseigne l'URL publique de GameSourceHub avant d'activer le service média")
    return {
        "enabled": enabled, "base_url": base_url, "max_age_days": max_age_days,
        "max_cache_gib": round(max_cache_gib, 3), "optimize_images": optimize_images,
        "webp_quality": webp_quality,
    }


def effective_settings(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    source = (db.get_app_config(CONFIG_KEY, {}) or {}) if settings is None else settings
    try:
        return normalize_settings(_with_env_override(source))
    except ValueError:
        profile = runtime_profile()
        return {"enabled": False, "base_url": "", "max_age_days": 30, "max_cache_gib": profile["default_cache_gib"], "optimize_images": True, "webp_quality": 82}


def get_settings() -> dict[str, Any]:
    return effective_settings(None)


def save_settings(payload: dict[str, Any]) -> dict[str, Any]:
    cur = db.get_app_config(CONFIG_KEY, {}) or {}
    settings = normalize_settings(payload, current=cur)
    db.set_app_config(CONFIG_KEY, settings)
    return settings


def _auth_mode() -> str:
    if not str(os.getenv("GSH_AUTH_TOKEN") or "").strip() or _env_true("GSH_PUBLIC_MEDIA"):
        return "none"
    return "bearer"


def settings_warnings(settings: dict[str, Any] | None = None) -> list[str]:
    cfg = effective_settings(settings)
    if not cfg.get("enabled"):
        return []
    out: list[str] = []
    if str(cfg.get("base_url") or "").casefold().startswith("http://"):
        out.append("GameDeck rc415 refuse les URL média http:// : utilise une URL publique HTTPS pour rendre les jaquettes accessibles.")
    if _auth_mode() == "bearer":
        out.append("GSH_AUTH_TOKEN est actif sans GSH_PUBLIC_MEDIA=1 : GameDeck devra fournir un token pour charger les images.")
    return out


def seed_registry_from_index(path: Path | None = None) -> dict[str, Any]:
    """Seed covers/background/artworks from the compact index after an upgrade.

    A full unified rebuild later replaces this registry and adds screenshots too.
    This keeps enabling media service cheap on an existing 400+ MiB catalogue.
    """
    index = path or (state_root() / "exports" / "unified" / "catalog.index.json")
    if not index.is_file():
        return {"seeded": False, "reason": "index_missing"}
    try:
        raw = json.loads(index.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"seeded": False, "reason": type(exc).__name__}
    games = raw.get("games") if isinstance(raw, dict) else None
    if not isinstance(games, list):
        return {"seeded": False, "reason": "games_missing"}
    result = register_catalog_items(x for x in games if isinstance(x, dict))
    return {"seeded": True, **result, "source": str(index)}


def advertisement(settings: dict[str, Any] | None = None) -> dict[str, Any] | None:
    cfg = effective_settings(settings)
    if not cfg.get("enabled"):
        return None
    base = normalize_base_url(cfg.get("base_url"))
    if not base:
        return None
    return {
        "schema": SCHEMA,
        "contractVersion": CONTRACT_VERSION,
        "baseUrl": base,
        "capabilitiesUrl": base + CAPABILITIES_ENDPOINT,
        "gameEndpointTemplate": base + GAME_ENDPOINT_TEMPLATE,
        "assetEndpointTemplate": base + ASSET_ENDPOINT_TEMPLATE,
        "cache": {
            "persistent": True, "serverSide": True, "maxAgeDays": int(cfg.get("max_age_days") or 30),
            "maxBytes": int(float(cfg.get("max_cache_gib") or runtime_profile()["default_cache_gib"]) * 1024**3),
            "contentDedup": True, "eviction": "priority-lru",
            "imageOptimization": bool(cfg.get("optimize_images", True)),
        },
        "kinds": ["cover", "background", "artwork", "screenshot"],
        "auth": {"mode": _auth_mode(), "credentialsInCatalog": False},
    }


def apply_to_catalog_object(raw: dict[str, Any], settings: dict[str, Any] | None = None) -> bool:
    before = raw.get("mediaService")
    adv = advertisement(settings)
    if adv is None:
        raw.pop("mediaService", None)
    else:
        raw["mediaService"] = adv
    return before != raw.get("mediaService")


def _asset_key(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def local_asset_urls(urls: Iterable[str]) -> dict[str, str]:
    """Return same-origin cache URLs only for URLs already registered by the catalogue.

    This lets the Identity/admin UI reuse the exact GameDeck cache without exposing an
    arbitrary URL proxy and without causing one SQLite query per image.
    """
    clean = [str(u or "").strip() for u in urls if str(u or "").strip()]
    if not clean:
        return {}
    by_key = {_asset_key(url): url for url in dict.fromkeys(clean)}
    found: set[str] = set()
    con = _read_connect()
    try:
        keys = list(by_key)
        for start in range(0, len(keys), 500):
            chunk = keys[start:start + 500]
            qs = ",".join("?" for _ in chunk)
            rows = con.execute(f"SELECT asset_key FROM assets WHERE asset_key IN ({qs})", chunk).fetchall()
            found.update(str(row["asset_key"]) for row in rows)
    finally:
        con.close()
    return {by_key[key]: ASSET_ENDPOINT_TEMPLATE.replace("{asset_key}", key) for key in found}


def _identity_game_id(item: dict[str, Any]) -> str:
    gid = str(item.get("canonical_game_id") or "").strip()
    if gid:
        return gid
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    ident = extra.get("identity") if isinstance(extra.get("identity"), dict) else {}
    gid = str(ident.get("canonical_game_id") or "").strip()
    if gid:
        return gid
    steam = item.get("steam_appid") or (item.get("external_ids") or {}).get("steam_appid")
    if steam:
        return f"pc:steam:{steam}"
    igdb = item.get("igdb_id") or (item.get("external_ids") or {}).get("igdb_id")
    if igdb:
        return f"pc:igdb:{igdb}"
    return ""


@functools.lru_cache(maxsize=4096)
def _origin_is_public(origin: str) -> bool:
    try:
        parts = urlsplit(origin + "/")
    except ValueError:
        return False
    return _safe_public_http_url(f"{parts.scheme}://{parts.netloc}/")


def _media_url_ok(url: str) -> bool:
    """``_safe_public_http_url`` memoised per origin.

    Its verdict depends only on the scheme and the host, which ``urlsplit`` reads from
    the characters before the first ``/`` that follows ``scheme://``. A catalogue holds
    a few hundred image hosts for 300k+ URLs: a registry rebuild spent ~3 s re-parsing
    the same CDN names. The fetch path still runs the full check plus the DNS check.
    """
    if any(ord(c) < 33 or ord(c) == 127 for c in url):
        return False
    cut = url.find("/", 8)
    return _origin_is_public(url if cut < 0 else url[:cut])


def _identity_aliases(item: dict[str, Any], canonical_id: str) -> list[str]:
    """Stable alternate IDs that may be used by an older/different GameDeck index."""
    out: list[str] = []
    if canonical_id:
        out.append(canonical_id)
    ext = item.get("external_ids") if isinstance(item.get("external_ids"), dict) else {}
    values = (
        ("steam", item.get("steam_appid") or ext.get("steam_appid")),
        ("igdb", item.get("igdb_id") or ext.get("igdb_id")),
        ("gog", item.get("gog_id") or item.get("gog_product_id") or ext.get("gog_id") or ext.get("gog_product_id")),
        ("epic", item.get("epic_id") or ext.get("epic_id")),
        ("pcgw", item.get("pcgw_page_id") or ext.get("pcgw_page_id")),
        ("vndb", item.get("vndb_id") or ext.get("vndb_id")),
        ("itchio", item.get("itchio_project") or ext.get("itchio_project")),
    )
    for prefix, value in values:
        text = str(value or "").strip()
        if text and text.casefold() not in {"none", "null"}:
            out.append(f"pc:{prefix}:{text}")
    # A game can gain Steam/IGDB identity after GameDeck cached an older title-based
    # canonical id. Recreate the historical title hash for the main title variants so
    # those stale-but-valid clients resolve without forcing a full local cache reset.
    try:
        from app.services.identity import normalized_title as _normalized_title
        titles = [item.get("title"), item.get("canonical_title"), item.get("display_title")]
        ident = ((item.get("extra") or {}).get("identity") or {}) if isinstance(item.get("extra"), dict) else {}
        titles.extend((ident.get("canonical_title"), ident.get("display_title")))
        for title in titles:
            norm = str(_normalized_title(str(title or "")) or "").strip()
            if norm:
                out.append("pc:title:" + hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16])
    except Exception:
        pass
    return list(dict.fromkeys(out))


def _display_game_title(item: dict[str, Any]) -> str:
    ident = ((item.get("extra") or {}).get("identity") or {}) if isinstance(item.get("extra"), dict) else {}
    return str(
        item.get("display_title") or ident.get("display_title") or
        item.get("canonical_title") or ident.get("canonical_title") or item.get("title") or ""
    ).strip()


def _iter_media(item: dict[str, Any]) -> Iterable[tuple[str, str]]:
    seen: set[str] = set()
    artwork = item.get("artwork") if isinstance(item.get("artwork"), dict) else {}
    for key, kind in (("cover", "cover"), ("igdb_cover", "cover"), ("background", "background"), ("hero", "background")):
        url = str(artwork.get(key) or "").strip()
        if url and url not in seen and _media_url_ok(url):
            seen.add(url); yield kind, url
    for url in item.get("artworks") or []:
        url = str(url or "").strip()
        if url and url not in seen and _media_url_ok(url):
            seen.add(url); yield "artwork", url
    for url in item.get("screenshots") or []:
        url = str(url or "").strip()
        if url and url not in seen and _media_url_ok(url):
            seen.add(url); yield "screenshot", url


_STAGE_TABLE = "media_registry_stage"
_STAGE_GAME_TABLE = "media_game_stage"
_STAGE_ALIAS_TABLE = "media_alias_stage"


class MediaStager:
    """``register_catalog_items`` in three steps (0.1.454): ``start()``, ``add(row)`` for each
    catalogue row as an export produces it, then ``finish(prune)``. The PC export registers
    the rows of its index pass instead of building every release's manifest once more.

    Nothing reaches ``media.sqlite`` before ``finish``: the rows wait in the connection's
    TEMP tables (outside every lock). ``discard()`` drops them; the registry is unchanged."""

    _BATCH_SIZE = 5000

    def __init__(self):
        self._con = None
        self._ordinals: dict[tuple[str, str], int] = {}
        self._batch: list[tuple[str, str, int, str, str]] = []
        self._game_batch: list[tuple[str, str]] = []
        self._alias_batch: list[tuple[str, str]] = []

    def start(self) -> "MediaStager":
        con = _connect()
        try:
            con.execute(
                f"CREATE TEMP TABLE IF NOT EXISTS {_STAGE_TABLE} ("
                "game_id TEXT NOT NULL, kind TEXT NOT NULL, ordinal INTEGER NOT NULL,"
                " asset_key TEXT NOT NULL, source_url TEXT NOT NULL,"
                " PRIMARY KEY(game_id, kind, ordinal), UNIQUE(game_id, kind, asset_key)) WITHOUT ROWID"
            )
            con.execute(
                f"CREATE TEMP TABLE IF NOT EXISTS {_STAGE_GAME_TABLE} ("
                "game_id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '') WITHOUT ROWID"
            )
            con.execute(
                f"CREATE TEMP TABLE IF NOT EXISTS {_STAGE_ALIAS_TABLE} ("
                "alias_id TEXT NOT NULL, game_id TEXT NOT NULL, PRIMARY KEY(alias_id,game_id)) WITHOUT ROWID"
            )
            con.execute(f"DELETE FROM temp.{_STAGE_TABLE}")
            con.execute(f"DELETE FROM temp.{_STAGE_GAME_TABLE}")
            con.execute(f"DELETE FROM temp.{_STAGE_ALIAS_TABLE}")
        except BaseException:
            con.close()
            raise
        self._con = con
        return self

    def _flush(self) -> None:
        con = self._con
        if self._batch:
            # Same de-duplication as the persistent unique index: the first
            # ordinal of an asset for a game/kind wins.
            con.executemany(f"INSERT OR IGNORE INTO temp.{_STAGE_TABLE} VALUES(?,?,?,?,?)", self._batch)
            self._batch.clear()
        if self._game_batch:
            con.executemany(f"INSERT OR REPLACE INTO temp.{_STAGE_GAME_TABLE} VALUES(?,?)", self._game_batch)
            self._game_batch.clear()
        if self._alias_batch:
            con.executemany(f"INSERT OR IGNORE INTO temp.{_STAGE_ALIAS_TABLE} VALUES(?,?)", self._alias_batch)
            self._alias_batch.clear()

    def add(self, item: Any) -> None:
        if self._con is None:
            raise RuntimeError("media stager not started")
        if not isinstance(item, dict):
            return
        gid = _identity_game_id(item)
        if not gid:
            return
        title = _display_game_title(item)
        self._game_batch.append((gid, title[:512]))
        self._alias_batch.extend((alias_id[:192], gid[:192]) for alias_id in _identity_aliases(item, gid))
        if len(self._game_batch) + len(self._alias_batch) >= self._BATCH_SIZE:
            self._flush()
        for kind, url in _iter_media(item):
            k = (gid, kind)
            ordinal = self._ordinals.get(k, 0)
            self._ordinals[k] = ordinal + 1
            self._batch.append((gid, kind, ordinal, _asset_key(url), url))
            if len(self._batch) >= self._BATCH_SIZE:
                self._flush()

    def discard(self) -> None:
        con, self._con = self._con, None
        self._ordinals.clear()
        self._batch.clear()
        self._game_batch.clear()
        self._alias_batch.clear()
        if con is not None:
            try:
                con.close()
            except Exception:
                pass

    def finish(self, *, prune: bool = False) -> dict[str, int]:
        """Apply the staged rows to ``media.sqlite`` as a difference (one short transaction)."""
        con = self._con
        if con is None:
            raise RuntimeError("media stager not started")
        now = time.time()
        pruned_files: list[str] = []
        pruned = 0
        try:
            self._flush()
            con.commit()  # temp database only: no lock on media.sqlite so far
            self._ordinals.clear()
            with _DB_LOCK:
                con.execute("BEGIN IMMEDIATE")
                try:
                    con.execute(
                        f"INSERT INTO media_games(game_id,title) SELECT game_id,title FROM temp.{_STAGE_GAME_TABLE} WHERE 1 "
                        "ON CONFLICT(game_id) DO UPDATE SET title=excluded.title WHERE media_games.title<>excluded.title"
                    )
                    con.execute(
                        f"DELETE FROM media_games WHERE NOT EXISTS (SELECT 1 FROM temp.{_STAGE_GAME_TABLE} s "
                        "WHERE s.game_id=media_games.game_id)"
                    )
                    # Only publish aliases that map to exactly one canonical game. Conflicting
                    # provider IDs are safer as a 404 than as a wrong game.
                    con.execute(
                        f"DELETE FROM media_aliases WHERE NOT EXISTS ("
                        f"SELECT 1 FROM temp.{_STAGE_ALIAS_TABLE} s WHERE s.alias_id=media_aliases.alias_id "
                        "GROUP BY s.alias_id HAVING COUNT(*)=1 AND MIN(s.game_id)=media_aliases.game_id)"
                    )
                    con.execute(
                        f"INSERT INTO media_aliases(alias_id,game_id) "
                        f"SELECT alias_id,MIN(game_id) FROM temp.{_STAGE_ALIAS_TABLE} GROUP BY alias_id HAVING COUNT(*)=1 "
                        "ON CONFLICT(alias_id) DO UPDATE SET game_id=excluded.game_id "
                        "WHERE media_aliases.game_id<>excluded.game_id"
                    )
                    con.execute(
                        f"INSERT INTO assets(asset_key,source_url,last_seen_at) "
                        f"SELECT asset_key,source_url,? FROM temp.{_STAGE_TABLE} WHERE 1 "
                        "ON CONFLICT(asset_key) DO UPDATE SET last_seen_at=excluded.last_seen_at "
                        "WHERE assets.last_seen_at < excluded.last_seen_at - ?",
                        (now, _SEEN_REFRESH_SECONDS),
                    )
                    con.execute(
                        f"DELETE FROM game_assets WHERE NOT EXISTS (SELECT 1 FROM temp.{_STAGE_TABLE} s "
                        "WHERE s.game_id=game_assets.game_id AND s.kind=game_assets.kind "
                        "AND s.ordinal=game_assets.ordinal AND s.asset_key=game_assets.asset_key)"
                    )
                    con.execute(
                        f"INSERT INTO game_assets(game_id,kind,ordinal,asset_key) "
                        f"SELECT s.game_id,s.kind,s.ordinal,s.asset_key FROM temp.{_STAGE_TABLE} s "
                        "WHERE NOT EXISTS (SELECT 1 FROM game_assets g WHERE g.game_id=s.game_id "
                        "AND g.kind=s.kind AND g.ordinal=s.ordinal)"
                    )
                    if prune:
                        # Every asset of the registry just applied has last_seen_at within
                        # _SEEN_REFRESH_SECONDS, far newer than the cutoff; the NOT EXISTS
                        # guard is only a belt-and-braces check on the indexed key.
                        stale = con.execute(
                            "SELECT asset_key,file_name FROM assets WHERE last_seen_at < ? "
                            "AND NOT EXISTS (SELECT 1 FROM game_assets g WHERE g.asset_key=assets.asset_key) "
                            "AND NOT EXISTS (SELECT 1 FROM catalogue_asset_refs r WHERE r.asset_key=assets.asset_key) "
                            "LIMIT ?",
                            (now - _ORPHAN_RETENTION_SECONDS, _ORPHAN_PRUNE_BATCH),
                        ).fetchall()
                        if stale:
                            con.executemany("DELETE FROM assets WHERE asset_key=?", [(r["asset_key"],) for r in stale])
                            pruned = len(stale)
                            candidate_files = [str(r["file_name"]) for r in stale if r["file_name"]]
                            pruned_files = [
                                name for name in dict.fromkeys(candidate_files)
                                if con.execute("SELECT 1 FROM assets WHERE file_name=? LIMIT 1", (name,)).fetchone() is None
                            ]
                    con.commit()
                except BaseException:
                    con.rollback()
                    raise
            counts = con.execute(
                f"SELECT COUNT(DISTINCT asset_key) assets, COUNT(*) associations, COUNT(DISTINCT game_id) games "
                f"FROM temp.{_STAGE_TABLE}"
            ).fetchone()
            con.execute(f"DROP TABLE IF EXISTS temp.{_STAGE_TABLE}")
            con.execute(f"DROP TABLE IF EXISTS temp.{_STAGE_GAME_TABLE}")
        finally:
            self.discard()
        _invalidate_stats()
        _clear_lookup_caches()
        if pruned_files:
            files = _files_dir()
            for name in pruned_files:
                if "/" in name or "\\" in name or name in {"", ".", ".."}:
                    continue
                try:
                    (files / name).unlink(missing_ok=True)
                except OSError:
                    pass
        out = {
            "assets": int(counts["assets"] or 0),
            "associations": int(counts["associations"] or 0),
            "games": int(counts["games"] or 0),
        }
        if prune:
            out["pruned_assets"] = pruned
        return out


def register_catalog_items(items: Iterable[dict[str, Any]], *, prune: bool = False) -> dict[str, int]:
    """Replace game->asset relations without retaining the whole media graph in RAM.

    v0.1.182: the new relations are staged in a connection-private TEMP table first
    (URL validation and hashing happen there, outside every lock), then applied to
    ``media.sqlite`` as a *difference* in one short write transaction. Rebuilding an
    unchanged 40k-game catalogue used to delete and rewrite every relation and every
    asset row while holding the media lock for ~8 s; it now writes almost nothing and
    readers keep serving their WAL snapshot meanwhile. 0.1.454: ``MediaStager`` does the
    same in steps (rows staged in ``_STAGE_TABLE`` and its two siblings).
    """
    stager = MediaStager().start()
    try:
        for item in items:
            stager.add(item)
    except BaseException:
        stager.discard()
        raise
    return stager.finish(prune=prune)


def apply_artwork_override(game_ids: Iterable[Any], artwork: dict[str, Any]) -> dict[str, int]:
    """Make an Identity-UI artwork override visible through the media service at once.

    v0.1.186: the registry is rebuilt from the catalogue on every unified build (now
    with the overrides applied); this patches the games already registered so
    GameDeck does not keep the replaced cover until the next build.
    """
    ids = [g for g in dict.fromkeys(str(x or "").strip() for x in game_ids) if g]
    if not ids or not isinstance(artwork, dict):
        return {"games": 0}
    plan: list[tuple[str, list[Any]]] = []
    if "cover" in artwork:
        plan.append(("cover", [artwork.get("cover")] if artwork.get("cover") else []))
    if "background" in artwork:
        plan.append(("background", [artwork.get("background")] if artwork.get("background") else []))
    if "screenshots" in artwork:
        plan.append(("screenshot", list(artwork.get("screenshots") or [])[:24]))
    if not plan:
        return {"games": 0}
    now = time.time()
    updated = 0
    with _DB_LOCK:
        con = _connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            for gid in ids:
                if con.execute("SELECT 1 FROM game_assets WHERE game_id=? LIMIT 1", (gid,)).fetchone() is None:
                    continue
                for kind, urls in plan:
                    con.execute("DELETE FROM game_assets WHERE game_id=? AND kind=?", (gid, kind))
                    ordinal = 0
                    for url in urls:
                        url = str(url or "").strip()
                        if not url or not _media_url_ok(url):
                            continue
                        key = _asset_key(url)
                        con.execute(
                            "INSERT INTO assets(asset_key,source_url,last_seen_at) VALUES(?,?,?) "
                            "ON CONFLICT(asset_key) DO UPDATE SET last_seen_at=excluded.last_seen_at",
                            (key, url, now),
                        )
                        con.execute(
                            "INSERT OR IGNORE INTO game_assets(game_id,kind,ordinal,asset_key) VALUES(?,?,?,?)",
                            (gid, kind, ordinal, key),
                        )
                        ordinal += 1
                updated += 1
            con.commit()
        except BaseException:
            con.rollback()
            raise
        finally:
            con.close()
    if updated:
        _invalidate_stats()
        _clear_lookup_caches()
    return {"games": updated}


def _public_asset_url(base: str, key: str) -> str:
    return f"{base}{ASSET_ENDPOINT_TEMPLATE.replace('{asset_key}', key)}"


def _clear_lookup_caches() -> None:
    with _LOOKUP_CACHE_LOCK:
        _GAME_MEDIA_CACHE.clear()
        _ASSET_CONTEXT_CACHE.clear()
        _GAME_MISSING_CACHE.clear()


def _cache_get(store: OrderedDict, key: tuple[str, str], ttl: float):
    now = time.monotonic()
    with _LOOKUP_CACHE_LOCK:
        row = store.get(key)
        if row is None:
            return None
        if now - float(row[0]) > ttl:
            store.pop(key, None)
            return None
        store.move_to_end(key)
        return row[1]


def _cache_put(store: OrderedDict, key: tuple[str, str], value: Any, maximum: int) -> None:
    with _LOOKUP_CACHE_LOCK:
        store[key] = (time.monotonic(), value)
        store.move_to_end(key)
        while len(store) > maximum:
            store.popitem(last=False)


def _orientation_quality(kind: str, width: Any, height: Any) -> tuple[int, str]:
    try:
        w, h = int(width or 0), int(height or 0)
    except (TypeError, ValueError):
        w = h = 0
    if w <= 0 or h <= 0:
        return 2, "unknown"
    ratio = w / h
    if kind == "cover":
        # Only *measured* portraits count as suitable covers. Extremely narrow
        # strips and tiny thumbnails are not 2:3 Steam/IGDB covers.
        if 0.52 <= ratio <= 0.88 and h >= 240 and w >= 120:
            return 4, "portrait"
        if 0.88 < ratio <= 1.10:
            return 3, "square"
        return 0, "landscape" if ratio > 1.10 else "narrow"
    if kind == "background":
        if ratio >= 1.35:
            return 4, "landscape"
        if ratio >= 1.10:
            return 3, "wide"
        return 0, "portrait"
    return 2, "unknown"


def game_media(game_id: str, *, request_base_url: str | None = None) -> dict[str, Any] | None:
    cfg = effective_settings()
    base = str(cfg.get("base_url") or request_base_url or "").rstrip("/")
    requested_id = str(game_id or "").strip()
    cache_key = (str(_db_path()), requested_id)
    with _LOOKUP_CACHE_LOCK:
        negative_until = _GAME_MISSING_CACHE.get(cache_key)
        if negative_until is not None:
            if time.monotonic() < negative_until:
                return None
            _GAME_MISSING_CACHE.pop(cache_key, None)
    cached = _cache_get(_GAME_MEDIA_CACHE, cache_key, _GAME_MEDIA_CACHE_TTL)
    if cached is None:
        resolved_id = requested_id
        con = _read_connect()
        try:
            def load(gid: str):
                return con.execute(
                    "SELECT ga.kind,ga.ordinal,a.asset_key,a.cached_at,a.size_bytes,a.last_error,"
                    "a.width,a.height,a.source_url,a.content_sha256,mg.title "
                    "FROM game_assets ga JOIN assets a ON a.asset_key=ga.asset_key "
                    "LEFT JOIN media_games mg ON mg.game_id=ga.game_id "
                    "WHERE ga.game_id=? ORDER BY ga.kind,ga.ordinal", (gid,),
                ).fetchall()
            rows = load(resolved_id)
            if not rows:
                alias = con.execute("SELECT game_id FROM media_aliases WHERE alias_id=?", (requested_id,)).fetchone()
                if alias is not None and str(alias["game_id"] or "") != requested_id:
                    resolved_id = str(alias["game_id"] or "")
                    rows = load(resolved_id)
        finally:
            con.close()
        if not rows:
            with _LOOKUP_CACHE_LOCK:
                _GAME_MISSING_CACHE[cache_key] = time.monotonic() + _GAME_MISSING_TTL
                _GAME_MISSING_CACHE.move_to_end(cache_key)
                while len(_GAME_MISSING_CACHE) > _GAME_MISSING_MAX:
                    _GAME_MISSING_CACHE.popitem(last=False)
            return None
        packed = [dict(row) for row in rows]
        title = str(rows[0]["title"] or "") if rows else ""
        cached = (resolved_id, title, packed)
        _cache_put(_GAME_MEDIA_CACHE, cache_key, cached, _GAME_MEDIA_CACHE_MAX)
    resolved_id, title, rows = cached
    out: dict[str, Any] = {
        "schema": SCHEMA, "canonical_game_id": resolved_id, "title": title,
        "cover": None, "background": None, "artworks": [], "screenshots": [],
        "cover_portrait": None, "banner": None,
    }
    if requested_id != resolved_id:
        out["requested_game_id"] = requested_id
        out["alias_resolved"] = True

    def row_score(row: dict[str, Any]) -> tuple[str, int, int, int, int, int]:
        kind = str(row.get("kind") or "")
        orientation, _label = _orientation_quality(kind, row.get("width"), row.get("height"))
        # v0.1.196: only *proven* problems demote the catalogue's own order.
        #  - geometry: proven wrong (0) loses; unknown (not cached yet) and good are
        #    equal.  0.1.195 ranked a cached portrait alternative above the uncached
        #    first cover, so the cover chosen in Identity (or the scraper's main cover)
        #    was replaced until it got cached, then came back: covers flipped in
        #    GameDeck/Steam.
        #  - health: a cached file is served locally, so neither a recent upstream
        #    failure nor a slow CDN is a reason to demote it.
        cached = bool(row.get("cached_at"))
        healthy = 1 if cached or _recent_failure(str(row.get("asset_key") or "")) is None else 0
        origin_healthy = 1 if cached or not _url_origin_degraded(row.get("source_url")) else 0
        geometry_ok = 0 if orientation == 0 else 1
        manual = overrides.get(kind) == row.get("source_url")
        return (kind, -int(manual), -healthy, -origin_healthy, -geometry_ok, int(row.get("ordinal") or 0))

    overrides = {}
    try:
        override_path = state_root() / "data/catalog-admin-overrides.json"
        if override_path.stat().st_size <= 2 * 1024 * 1024:
            overrides = json.loads(override_path.read_text()).get("games", {}).get("canonical:" + resolved_id, {}).get("artwork", {})
    except (OSError, ValueError, AttributeError):
        pass
    if not isinstance(overrides, dict): overrides = {}
    ordered = sorted(rows, key=row_score)
    for row in ordered:
        orientation_score, orientation = _orientation_quality(str(row.get("kind") or ""), row.get("width"), row.get("height"))
        payload = {
            "key": row["asset_key"],
            "url": _public_asset_url(base, row["asset_key"]) if base else ASSET_ENDPOINT_TEMPLATE.replace("{asset_key}", row["asset_key"]),
            "cached": bool(row.get("cached_at")),
            "size_bytes": row.get("size_bytes"),
            "role": "header" if row["kind"] == "cover" and orientation == "landscape" and overrides.get("cover") != row.get("source_url") else row["kind"],
            "catalogRole": row["kind"],
            "provider": "IGDB" if (urlsplit(str(row.get("source_url") or "")).hostname or "").casefold() == "images.igdb.com" else "source",
            "manual": True if overrides.get(str(row["kind"])) == row.get("source_url") else None,
            "revision": row.get("content_sha256") or row["asset_key"],
        }
        if row.get("width") and row.get("height"):
            payload["width"] = int(row["width"]); payload["height"] = int(row["height"])
            payload["orientation"] = orientation
            if str(row.get("kind") or "") in {"cover", "background"} and orientation_score == 0:
                payload["role_quality"] = "fallback"
        kind = row["kind"]
        if kind == "cover":
            if out["cover"] is None:
                out["cover"] = payload  # old consumers must keep their fallback
            if orientation == "portrait" and out["cover_portrait"] is None:
                out["cover_portrait"] = payload
            if orientation == "landscape" and out["banner"] is None:
                out["banner"] = payload
        elif kind == "background" and out["background"] is None:
            out["background"] = payload
        elif kind == "artwork":
            out["artworks"].append(payload)
        elif kind == "screenshot":
            out["screenshots"].append(payload)
    first_artwork = out["artworks"][0] if out["artworks"] else None
    first_screenshot = out["screenshots"][0] if out["screenshots"] else None
    # When a scraper has no background field, reuse a *measured* landscape artwork
    # already in its canonical media registry. This does not trigger IGDB refetches
    # and never invents a remote URL or overwrite the source catalogue.
    if out["background"] is None:
        for candidate in out["artworks"] + out["screenshots"]:
            try:
                w, h = int(candidate.get("width") or 0), int(candidate.get("height") or 0)
            except (ValueError, TypeError):
                continue
            if w >= 480 and h >= 270 and w / h >= 1.35:
                out["background"] = {**candidate, "derived_from": "artwork_or_screenshot"}
                out["background_quality"] = "derived_landscape"
                break
    # An artwork/screenshot can be used as a cover only if its *cached, measured*
    # dimensions prove a normal portrait. Do not use an unverified upstream banner.
    if out["cover_portrait"] is None and out["cover"] is not None and out["cover"].get("orientation") in {"landscape", "square", "narrow"}:
        for candidate in out["artworks"] + out["screenshots"]:
            try:
                ratio = float(candidate.get("width") or 0) / float(candidate.get("height") or 1)
            except (ValueError, TypeError, ZeroDivisionError):
                continue
            if 0.52 <= ratio <= 0.88 and int(candidate.get("height") or 0) >= 240 and int(candidate.get("width") or 0) >= 120:
                out["cover_portrait"] = candidate
                break
    if out["cover_portrait"] is not None:
        # A verified portrait ALTERNATIVE must not replace an unmeasured,
        # authoritative first cover. Otherwise a game's artwork visibly flips
        # while its primary image is warming, then flips back after caching.
        # Only proven non-portrait geometry is enough to override the primary.
        primary = out["cover"]
        if primary is None or (not primary.get("manual") and primary.get("orientation") in {"landscape", "square", "narrow"}):
            out["cover"] = out["cover_portrait"]
            out["cover_quality"] = "portrait"
        elif primary.get("orientation") == "portrait":
            out["cover_quality"] = "portrait"
        else:
            out["cover_quality"] = "unverified_or_square"
    elif out["cover"] is None:
        out["cover_quality"] = "missing"
    elif out["cover"].get("role_quality") == "fallback":
        out["cover_quality"] = "non_portrait_fallback"
    else:
        out["cover_quality"] = "unverified_or_square"
    roles: dict[str, Any] = {}
    if out["cover"] is not None:
        roles["cover"] = out["cover"]
    if out["banner"] is not None:
        roles["banner"] = out["banner"]
    background = out["background"]
    # A cached portrait mistakenly labelled as a background is visibly worse than a
    # normal artwork/screenshot. Keep the legacy background field, but choose a better
    # hero when one is available. Unknown geometry preserves historical ordering.
    bad_background = bool(background and background.get("role_quality") == "fallback")
    hero = (first_artwork or first_screenshot or background) if bad_background else (background or first_artwork or first_screenshot)
    if hero is not None:
        roles["hero"] = hero
    header = first_artwork or (None if bad_background else background) or first_screenshot or background
    if header is not None:
        roles["header"] = header
    # Role-specific copies avoid mutating one shared payload used for both cover
    # and banner/hero. Dimensions remain measured values, never guessed by role.
    out["artwork"] = {role: {**payload, "role": payload.get("role", role) if role == "cover" else "header" if role == "banner" else role,
                              "slot": role} for role, payload in roles.items()}
    out["roleContractVersion"] = 1
    out["rolesExplicit"] = True
    return out


def asset_activity_context(asset_key: str) -> dict[str, Any]:
    """Small observability lookup for /api/media/assets without exposing source URLs."""
    cache_key = (str(_db_path()), str(asset_key))
    cached = _cache_get(_ASSET_CONTEXT_CACHE, cache_key, _ASSET_CONTEXT_CACHE_TTL)
    if cached is not None:
        return dict(cached)
    con = _read_connect()
    try:
        asset = con.execute(
            "SELECT source_url,size_bytes,cached_at,file_name FROM assets WHERE asset_key=?",
            (asset_key,),
        ).fetchone()
        if asset is None:
            return {}
        rows = con.execute(
            "SELECT ga.game_id,ga.kind,COALESCE(mg.title,'') title "
            "FROM game_assets ga LEFT JOIN media_games mg ON mg.game_id=ga.game_id "
            "WHERE ga.asset_key=? ORDER BY CASE ga.kind WHEN 'cover' THEN 0 WHEN 'background' THEN 1 "
            "WHEN 'artwork' THEN 2 ELSE 3 END,ga.game_id LIMIT 5",
            (asset_key,),
        ).fetchall()
        total = con.execute("SELECT COUNT(*) FROM game_assets WHERE asset_key=?", (asset_key,)).fetchone()[0]
    finally:
        con.close()
    source_host = ""
    try:
        source_host = str(urlsplit(str(asset["source_url"] or "")).hostname or "")
    except ValueError:
        pass
    kinds = list(dict.fromkeys(str(row["kind"] or "") for row in rows if row["kind"]))
    first = rows[0] if rows else None
    result = {
        "source_host": source_host[:255],
        "media_kind": ",".join(kinds)[:64],
        "game_id": str(first["game_id"] or "")[:192] if first else "",
        "game_title": str(first["title"] or "")[:256] if first else "",
        "associations": int(total or 0),
        "size_bytes": int(asset["size_bytes"] or 0),
    }
    _cache_put(_ASSET_CONTEXT_CACHE, cache_key, result, _ASSET_CONTEXT_CACHE_MAX)
    return dict(result)


def interactive_fetch_timeout() -> float:
    try:
        value = float(str(os.getenv("GSH_MEDIA_INTERACTIVE_FETCH_SECONDS") or _INTERACTIVE_FETCH_SECONDS).strip())
    except (TypeError, ValueError):
        value = _INTERACTIVE_FETCH_SECONDS
    return max(3.0, min(value, 30.0))


def fallback_asset_keys(asset_key: str, *, limit: int = 4) -> list[str]:
    """Alternatives from the same game, cached + suitable images first.

    A failed cover commonly comes from Fastpic while the game's IGDB alternative
    is registered as another cover. For games with just one cover, a *cached and
    verified portrait* artwork/screenshot may also be used. Never turn a known
    landscape header into a cover or trigger new network downloads for an unknown
    cross-kind image.
    """
    con = _read_connect()
    try:
        rows = con.execute(
            "SELECT DISTINCT a.asset_key,a.cached_at,a.last_error,a.source_url,a.width,a.height,"
            "alt.ordinal,alt.kind,src.kind AS source_kind "
            "FROM game_assets src JOIN game_assets alt ON alt.game_id=src.game_id "
            "JOIN assets a ON a.asset_key=alt.asset_key "
            "WHERE src.asset_key=? AND alt.asset_key<>? "
            "AND src.kind IN ('cover','background') AND "
            "(alt.kind=src.kind OR "
            " (src.kind='cover' AND alt.kind IN ('artwork','screenshot') "
            " AND a.cached_at IS NOT NULL AND a.width>0 AND a.height>0 "
            " AND CAST(a.width AS REAL)/a.height<=0.88)) "
            "ORDER BY (a.cached_at IS NOT NULL) DESC,alt.ordinal LIMIT 96",
            (asset_key, asset_key),
        ).fetchall()
    finally:
        con.close()

    def score(row: sqlite3.Row) -> tuple[int, int, int, int, int, int]:
        host = str(urlsplit(str(row["source_url"] or "")).hostname or "").casefold()
        trusted = 0
        if host == "images.igdb.com": trusted = 100
        elif "steamstatic.com" in host or "steamcdn" in host: trusted = 95
        elif host.endswith("glitchify.net"): trusted = 85
        elif host == "api.bonker.dev": trusted = 75
        elif host.endswith("imageban.ru") or host.endswith("fastpic.ru") or host == "img.youtube.com": trusted = 20
        else: trusted = 50
        return (
            1 if row["cached_at"] else 0,
            _orientation_quality(str(row["source_kind"] or ""), row["width"], row["height"])[0],
            1 if row["kind"] == row["source_kind"] else 0,
            1 if _recent_failure(str(row["asset_key"] or "")) is None else 0,
            1 if not _url_origin_degraded(row["source_url"]) else 0,
            trusted - int(row["ordinal"] or 0),
        )
    # A cover fallback must not silently serve a measured banner or a known
    # screenshot URL under the original cover's cache key.
    from app.services.cover_selection import is_known_non_cover
    rows = [row for row in rows if row["source_kind"] != "cover" or
            not is_known_non_cover(str(row["source_url"] or ""), row["width"], row["height"])]
    # One asset may belong to multiple releases/roles: only try it once.
    unique: list[str] = []
    seen: set[str] = set()
    for row in sorted(rows, key=score, reverse=True):
        key = str(row["asset_key"])
        if key not in seen:
            seen.add(key)
            unique.append(key)
        if len(unique) >= max(1, min(int(limit), 8)):
            break
    return unique


def _host_health_key(host: str) -> str:
    host = str(host or "").strip().casefold().rstrip(".")
    # These providers shard images over i1/i2/i3...; health should follow the provider,
    # not one arbitrary shard. Keep every other hostname exact to avoid unsafe eTLD
    # guessing without a public-suffix dependency.
    for suffix in ("imageban.ru", "fastpic.ru", "fastpic.org"):
        if host == suffix or host.endswith("." + suffix):
            return suffix
    return host


def _record_host_health(url: str, elapsed: float, *, failed: bool) -> None:
    try:
        host = _host_health_key(str(urlsplit(url).hostname or ""))
    except ValueError:
        return
    if not host:
        return
    now = time.monotonic()
    with _HOST_HEALTH_LOCK:
        state = dict(_HOST_HEALTH.get(host) or {})
        last = float(state.get("last") or 0.0)
        if not last or now - last > _HOST_HEALTH_WINDOW_SECONDS:
            state = {"slow": 0.0, "fail": 0.0, "ewma_ms": 0.0, "degraded_until": 0.0}
        slow = float(state.get("slow") or 0.0)
        fail = float(state.get("fail") or 0.0)
        if failed:
            fail += 1.0
        elif elapsed >= _HOST_SLOW_SECONDS:
            slow += 1.0
        else:
            # Healthy responses slowly rehabilitate an origin even before the timer
            # expires, avoiding sticky degradation after a transient network wobble.
            slow = max(0.0, slow - 0.5)
            fail = max(0.0, fail - 0.5)
        ms = max(0.0, elapsed * 1000.0)
        previous = float(state.get("ewma_ms") or 0.0)
        state["ewma_ms"] = ms if previous <= 0 else previous * 0.75 + ms * 0.25
        state.update({"slow": slow, "fail": fail, "last": now})
        if fail >= 2.0 or slow >= 3.0 or fail + slow >= 3.0:
            state["degraded_until"] = max(float(state.get("degraded_until") or 0.0), now + _HOST_DEGRADED_SECONDS)
        _HOST_HEALTH[host] = state
        _HOST_HEALTH.move_to_end(host)
        while len(_HOST_HEALTH) > _HOST_HEALTH_MAX:
            _HOST_HEALTH.popitem(last=False)


def host_health(host: str) -> dict[str, Any]:
    key = _host_health_key(host)
    now = time.monotonic()
    with _HOST_HEALTH_LOCK:
        state = dict(_HOST_HEALTH.get(key) or {})
    degraded_until = float(state.get("degraded_until") or 0.0)
    return {
        "key": key,
        "degraded": bool(degraded_until > now),
        "retry_in_seconds": max(0, round(degraded_until - now)),
        "ewma_ms": round(float(state.get("ewma_ms") or 0.0), 1),
        "slow_samples": round(float(state.get("slow") or 0.0), 1),
        "fail_samples": round(float(state.get("fail") or 0.0), 1),
    }


def _url_origin_degraded(url: Any) -> bool:
    try:
        return bool(host_health(str(urlsplit(str(url or "")).hostname or ""))["degraded"])
    except ValueError:
        return False


def _reset_host_health_for_tests() -> None:
    with _HOST_HEALTH_LOCK:
        _HOST_HEALTH.clear()


def _media_http_session() -> requests.Session:
    session = getattr(_HTTP_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        # Burst-friendly pools. Sessions stay thread-local (requests.Session itself is
        # not guaranteed thread-safe), while each worker can reuse DNS/TCP/TLS state
        # efficiently when GameDeck requests a wall of covers from the same CDN.
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32, max_retries=0, pool_block=False)
        session.mount("https://", adapter); session.mount("http://", adapter)
        _HTTP_LOCAL.session = session
    return session


def _safe_fetch(url: str, *, total_seconds: float | None = None) -> tuple[bytes, str]:
    if not _safe_public_http_url(url):
        raise ValueError("URL média non publique")
    # Reuse TLS/TCP connections inside each FastAPI/prefetch worker instead of doing a
    # fresh handshake for every cover. requests.Session is not shared across threads.
    started = time.monotonic()
    try:
        result = _safe_fetch_with(_media_http_session(), url, total_seconds=total_seconds)
    except BaseException as exc:
        # A bad individual asset (HTML/SVG/unsafe redirect) is not evidence that the
        # whole CDN is unhealthy. Network/HTTP failures are.
        if not isinstance(exc, ValueError):
            _record_host_health(url, time.monotonic() - started, failed=True)
        raise
    _record_host_health(url, time.monotonic() - started, failed=False)
    return result


def _sniff_raster_type(payload: bytes) -> str | None:
    """Recognize the actual image container, not only a CDN-supplied MIME header.

    A failing host occasionally replies with an HTML anti-bot/error page labelled as
    image/jpeg.  Caching that response produces a permanently broken cover.  This
    lightweight signature check runs before Pillow, so AVIF is still accepted on
    installations where Pillow has no AVIF decoder.
    """
    if payload.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if payload.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(payload) >= 12 and payload[:4] == b"RIFF" and payload[8:12] == b"WEBP":
        return "image/webp"
    if payload.startswith(b"BM") and len(payload) >= 26:
        return "image/bmp"
    if len(payload) >= 16 and payload[4:8] == b"ftyp":
        brands = payload[8:32]
        if any(brand in brands for brand in (b"avif", b"avis", b"mif1", b"msf1")):
            return "image/avif"
    return None


def _safe_fetch_with(session: requests.Session, url: str, *, total_seconds: float | None = None) -> tuple[bytes, str]:
    headers = {"User-Agent": "GameSourceHub/MediaCache", "Accept": "image/avif,image/webp,image/*,*/*;q=0.5"}
    # Bound the whole transfer, not only the per-chunk read timeout.
    deadline = time.monotonic() + max(0.01, float(_FETCH_TOTAL_SECONDS if total_seconds is None else total_seconds))
    current = url
    for _ in range(5):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Transfert média trop lent")
        parsed = urlsplit(current)
        if not parsed.hostname or not _resolves_to_public(parsed.hostname.strip("[]")):
            raise ValueError("Hôte média non public")
        io_timeout = max(0.1, remaining)
        response = session.get(
            current, headers=headers,
            timeout=(min(8.0, io_timeout), min(25.0, io_timeout)),
            allow_redirects=False, stream=True,
        )
        # Previously, an exception from iter_content() (ReadTimeout/ChunkedEncodingError)
        # leaked an open streamed response into the thread-local connection pool.  This
        # can starve a worker under repeated slow-CDN failures.
        try:
            if time.monotonic() > deadline:
                raise TimeoutError("Transfert média trop lent")
            if response.status_code in _REDIRECT_CODES:
                target = urljoin(current, str(response.headers.get("Location") or ""))
                if not target or not _safe_public_http_url(target):
                    raise ValueError("Redirection média non sûre")
                current = target
                continue
            if response.status_code in (404, 410):
                raise UpstreamMissing(f"HTTP {response.status_code}")
            if response.status_code != 200:
                raise RuntimeError(f"HTTP {response.status_code}")
            content_type = str(response.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if not content_type.startswith("image/"):
                raise ValueError("La ressource distante n'est pas une image")
            if content_type not in _RASTER_TYPES:
                raise ValueError(f"Format d'image non accepté ({content_type})")
            try:
                expected = int(response.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                expected = 0
            if expected > _MAX_IMAGE_BYTES:
                raise ValueError("Image trop volumineuse")
            buf = bytearray()
            for chunk in response.iter_content(chunk_size=128 * 1024):
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) > _MAX_IMAGE_BYTES:
                    raise ValueError("Image trop volumineuse")
                if time.monotonic() > deadline:
                    raise TimeoutError("Transfert média trop lent")
            if not buf:
                raise ValueError("Image vide")
            detected = _sniff_raster_type(buf)
            if detected is None:
                raise ValueError("Contenu distant non décodable comme image raster")
            # Mislabeled CDNs can send a valid WebP while claiming image/jpeg.  Store
            # the actual format so SteamWebView receives the correct Content-Type.
            return bytes(buf), detected
        finally:
            response.close()
    raise RuntimeError("Trop de redirections média")


def _asset_target_box(asset_key: str) -> tuple[int, int]:
    con = _read_connect()
    try:
        rows = con.execute("SELECT DISTINCT kind FROM game_assets WHERE asset_key=?", (asset_key,)).fetchall()
    finally:
        con.close()
    boxes = [_IMAGE_BOXES.get(str(row["kind"]), (1280, 720)) for row in rows]
    if not boxes:
        return (1280, 720)
    return max(x[0] for x in boxes), max(x[1] for x in boxes)


def _strip_corrupt_png_profiles(payload: bytes) -> bytes:
    """Some imported PNG logos have a corrupt optional ICC profile."""
    offset = 8
    kept = 0
    parts = []
    while offset + 12 <= len(payload):
        size, kind = struct.unpack_from(">I4s", payload, offset)
        end = offset + size + 12
        if end > len(payload):
            return payload
        if kind == b"iCCP":
            checksum = struct.unpack_from(">I", payload, end - 4)[0]
            if zlib.crc32(payload[offset + 4:end - 4]) != checksum:
                parts.append(payload[kept:offset])
                kept = end
        if kind == b"IEND":
            return b"".join([*parts, payload[kept:]]) if parts else payload
        offset = end
    return payload


def _optimize_image(payload: bytes, content_type: str, asset_key: str) -> tuple[bytes, str, dict[str, Any]]:
    cfg = effective_settings()
    meta: dict[str, Any] = {"optimized": False, "width": None, "height": None}
    if Image is None:
        return payload, content_type, meta
    if content_type == "image/png" and payload.startswith(b"\x89PNG\r\n\x1a\n"):
        payload = _strip_corrupt_png_profiles(payload)
    try:
        with Image.open(io.BytesIO(payload)) as raw:
            width, height = raw.size
            if width <= 0 or height <= 0 or width * height > _MAX_DECODE_PIXELS:
                # Security/availability guard, independent of the optional WebP
                # optimisation. 0.1.192 raised here and then swallowed the same
                # ValueError in the generic fallback, so a tiny compressed 100 MP
                # image could still be cached and handed to SteamWebView.
                raise ValueError("dimensions image excessives")
            meta.update(width=int(width), height=int(height))
            if not cfg.get("optimize_images", True) or ImageOps is None:
                return payload, content_type, meta
            max_w, max_h = _asset_target_box(asset_key)
            try:
                orientation = int(raw.getexif().get(0x0112) or 1)
            except Exception:
                orientation = 1
            # Shrink *before* applying the EXIF rotation. exif_transpose() returns a
            # full-size decoded copy, which otherwise defeats thumbnail()'s JPEG draft
            # mode and can transiently allocate hundreds of MiB per worker.
            box = (max_h, max_w) if orientation in {5, 6, 7, 8} else (max_w, max_h)
            before = (width, height)
            raw.thumbnail(box, Image.Resampling.LANCZOS)
            image = ImageOps.exif_transpose(raw)
            resized = raw.size != before
            before = (height, width) if orientation in {5, 6, 7, 8} else before
            if image.mode != "RGBA" and ("A" in image.getbands() or "transparency" in image.info):
                image = image.convert("RGBA")
            elif image.mode not in {"RGB", "RGBA"}:
                image = image.convert("RGB")
            out = io.BytesIO()
            image.save(out, format="WEBP", quality=int(cfg.get("webp_quality") or 82), method=4)
            webp = out.getvalue()
            meta.update(width=int(image.width), height=int(image.height))
            # Storage optimization is the goal. Keep an already-tiny original when a
            # WebP rewrite would consume more space and no resize was needed.
            if webp and (resized or len(webp) < len(payload)):
                meta["optimized"] = True
                return webp, "image/webp", meta
            meta.update(width=int(before[0]), height=int(before[1]))
            return payload, content_type, meta
    except ValueError as exc:
        if str(exc) == "dimensions image excessives":
            raise
        # Preserve historical compatibility for odd but browser-decodable raster
        # files when only the optional optimizer fails.
        return payload, content_type, meta
    except Image.DecompressionBombError as exc:
        raise ValueError("dimensions image excessives") from exc
    except Exception:
        # Pillow may not have the codec for every advertised raster type (notably
        # AVIF on some source-only installs). MIME/byte limits still apply upstream.
        return payload, content_type, meta


def _touch_asset(asset_key: str, row: sqlite3.Row | None = None) -> None:
    """Record an access for the LRU quota, at most every _ACCESS_TOUCH_SECONDS.

    v0.1.186: 0.1.185 opened a connection and ran an UPDATE under the process-wide
    writer lock on *every* cache hit, so image hits queued behind a registry rebuild
    again (up to 2.4 s on 40k games) and each hit cost a write attempt. The row the
    caller already read says whether a touch is due; the write itself uses a short
    busy timeout (50 ms) and is skipped when the database is busy (LRU order does not
    need second precision).
    """
    now = time.time()
    if row is not None:
        try:
            last = float(row["last_accessed_at"] or 0.0)
        except (IndexError, KeyError, TypeError, ValueError):
            last = 0.0
        if now - last < _ACCESS_TOUCH_SECONDS:
            return
    try:
        con = sqlite3.connect(_db_path(), timeout=0.05)
        try:
            con.execute(
                "UPDATE assets SET last_accessed_at=? WHERE asset_key=? "
                "AND COALESCE(last_accessed_at,0) < ?",
                (now, asset_key, now - _ACCESS_TOUCH_SECONDS),
            )
            con.commit()
        finally:
            con.close()
    except sqlite3.Error:
        pass


def _physical_usage(con: sqlite3.Connection) -> tuple[int, int]:
    # file_name is set and cleared together with cached_at by every writer, so the
    # covering index idx_assets_file_size answers this without touching the table.
    row = con.execute(
        "SELECT COUNT(*) files,COALESCE(SUM(size_bytes),0) bytes FROM ("
        "SELECT file_name,MAX(COALESCE(size_bytes,0)) size_bytes FROM assets "
        "WHERE file_name IS NOT NULL GROUP BY file_name)"
    ).fetchone()
    return int(row["files"] or 0), int(row["bytes"] or 0)


def enforce_quota(*, force: bool = False) -> dict[str, Any]:
    """Apply a role-aware LRU quota to physical cache files.

    Screenshots are evicted first, then generic artwork/backgrounds; files used by a
    cover are kept last. Several URL assets sharing one content-hash file are evicted
    as one physical object, so deduplication and quota accounting agree.
    """
    now_mono = time.monotonic()
    if not force and now_mono - float(_QUOTA_STATE.get("at") or 0.0) < _QUOTA_CHECK_SECONDS:
        return dict(_QUOTA_STATE)
    if not force:
        estimate = _USAGE.get("bytes")
        if estimate is not None and now_mono - float(_USAGE.get("at") or 0.0) < _USAGE_RECOUNT_SECONDS:
            cfg = effective_settings()
            quota = int(float(cfg.get("max_cache_gib") or runtime_profile()["default_cache_gib"]) * 1024**3)
            if int(estimate) <= int(quota * 0.98):
                return dict(_QUOTA_STATE)
    if not _QUOTA_LOCK.acquire(blocking=force):
        return dict(_QUOTA_STATE)
    removed: list[str] = []
    evicted_bytes = 0
    try:
        cfg = effective_settings()
        quota = int(float(cfg.get("max_cache_gib") or runtime_profile()["default_cache_gib"]) * 1024**3)
        target = int(quota * 0.95)
        with _DB_LOCK:
            con = _connect()
            try:
                physical_files, total = _physical_usage(con)
                before = total
                evicted_files = 0
                if total > quota:
                    rows = con.execute(
                        "SELECT a.file_name,MAX(COALESCE(a.size_bytes,0)) size_bytes,"
                        "MAX(COALESCE(a.last_accessed_at,a.cached_at,0)) last_accessed,"
                        "COALESCE(MIN(CASE ga.kind WHEN 'cover' THEN 0 WHEN 'background' THEN 1 "
                        "WHEN 'artwork' THEN 2 WHEN 'screenshot' THEN 3 ELSE 4 END),4) priority "
                        "FROM assets a LEFT JOIN game_assets ga ON ga.asset_key=a.asset_key "
                        "WHERE a.cached_at IS NOT NULL AND a.file_name IS NOT NULL "
                        "GROUP BY a.file_name ORDER BY priority DESC,last_accessed ASC"
                    ).fetchall()
                    for row in rows:
                        if total <= target:
                            break
                        name = str(row["file_name"] or "")
                        if not name:
                            continue
                        size = int(row["size_bytes"] or 0)
                        con.execute(
                            "UPDATE assets SET content_type=NULL,size_bytes=NULL,cached_at=NULL,"
                            "file_name=NULL,last_error=NULL,last_accessed_at=NULL,content_sha256=NULL,"
                            "optimized=0,width=NULL,height=NULL WHERE file_name=?",
                            (name,),
                        )
                        total = max(0, total - size)
                        evicted_bytes += size
                        evicted_files += 1
                        removed.append(name)
                    con.commit()
                else:
                    evicted_files = 0
            finally:
                con.close()
        files = _files_dir()
        for name in removed:
            if "/" in name or "\\" in name or name in {"", ".", ".."}:
                continue
            try:
                (files / name).unlink(missing_ok=True)
            except OSError:
                pass
        with _USAGE_LOCK:
            _USAGE.update({"bytes": max(0, before - evicted_bytes), "at": time.monotonic()})
        _QUOTA_STATE.update({
            "at": time.monotonic(), "runs": int(_QUOTA_STATE.get("runs") or 0) + 1,
            "quota_bytes": quota, "before_bytes": before, "after_bytes": max(0, before - evicted_bytes),
            "evicted_files": evicted_files, "evicted_bytes": evicted_bytes,
            "physical_files_before": physical_files,
        })
        if evicted_files:
            _invalidate_stats()
        return dict(_QUOTA_STATE)
    finally:
        _QUOTA_LOCK.release()


def _asset_row(asset_key: str) -> sqlite3.Row | None:
    con = _read_connect()
    try:
        return con.execute("SELECT * FROM assets WHERE asset_key=?", (asset_key,)).fetchone()
    finally:
        con.close()


class _Flight:
    """Per-asset single flight: concurrent misses of one key fetch upstream once."""

    def __init__(self, key: str) -> None:
        self.key = key
        self.entry: list[Any] | None = None
        self.contended = False
        self.wait_ms = 0

    def __enter__(self) -> "_Flight":
        with _FLIGHT_GUARD:
            entry = _FLIGHTS.get(self.key)
            self.contended = entry is not None
            if entry is None:
                entry = [threading.Lock(), 0]
                _FLIGHTS[self.key] = entry
            entry[1] += 1
        self.entry = entry
        wait_started = time.perf_counter()
        if not entry[0].acquire(timeout=_FLIGHT_WAIT_SECONDS):
            self._release_ref()
            raise TimeoutError("Récupération média déjà en cours")
        self.wait_ms = max(0, round((time.perf_counter() - wait_started) * 1000))
        self.contended = self.contended or self.wait_ms > 1
        return self

    def _release_ref(self) -> None:
        entry = self.entry
        with _FLIGHT_GUARD:
            entry[1] -= 1
            if entry[1] <= 0 and _FLIGHTS.get(self.key) is entry:
                del _FLIGHTS[self.key]
        self.entry = None

    def __exit__(self, *exc: Any) -> None:
        entry = self.entry
        if entry is not None:
            entry[0].release()
            self._release_ref()


def _recent_failure(asset_key: str) -> tuple[str, bool] | None:
    now = time.monotonic()
    with _FAILURE_LOCK:
        row = _FAILURES.get(asset_key)
        if row is None:
            return None
        if row[0] <= now:
            # Keep the expired row's strike count for the next failed attempt.
            # Removing it here would silently reset exponential backoff to 5 min
            # every time the dead host is retried after its cooldown.
            return None
        return row[1], row[2]


def _remember_failure(asset_key: str, exc: BaseException) -> None:
    with _FAILURE_LOCK:
        last = _FAILURES.get(asset_key)
        strikes = min(8, (last[3] if last and len(last) > 3 else 0) + 1)
        seconds = min(_FAILURE_BACKOFF_MAX_SECONDS, _FAILURE_BACKOFF_SECONDS * (2 ** (strikes - 1)))
        if isinstance(exc, UpstreamMissing):
            seconds = max(seconds, _MISSING_BACKOFF_SECONDS)
        _FAILURES[asset_key] = (time.monotonic() + seconds, type(exc).__name__, isinstance(exc, ValueError), strikes)
        _FAILURES.move_to_end(asset_key)
        while len(_FAILURES) > _FAILURE_MAX_ENTRIES:
            _FAILURES.popitem(last=False)


def _forget_failure(asset_key: str) -> None:
    with _FAILURE_LOCK:
        _FAILURES.pop(asset_key, None)


def _fresh_cached(row: sqlite3.Row, files: Path, max_age: int) -> dict[str, Any] | None:
    cached_at = float(row["cached_at"] or 0.0)
    file_name = str(row["file_name"] or "")
    path = files / file_name if file_name else None
    if not servable_content_type(row["content_type"]):
        return None  # e.g. an SVG cached by <= 0.1.185: refetch (and refuse) it
    if path and path.is_file() and cached_at and time.time() - cached_at <= max_age:
        return {
            "path": path, "content_type": row["content_type"] or "application/octet-stream",
            "size_bytes": row["size_bytes"], "cached": True, "stale": False, "cache_status": "hit",
            "optimized": bool(row["optimized"]), "width": row["width"], "height": row["height"],
        }
    return None


def cached_asset_only(asset_key: str) -> dict[str, Any] | None:
    """Return a safe locally cached image without initiating an upstream request.

    The GameDeck fallback path can still use a pre-cached alternative when the
    interactive request's time budget is exhausted by a dead primary CDN.  A stale
    local image is preferable to leaving a game card blank; it gets short HTTP cache
    headers from the fallback endpoint.
    """
    row = _asset_row(asset_key)
    if row is None or not servable_content_type(row["content_type"]):
        return None
    name = str(row["file_name"] or "")
    if not name or "/" in name or "\\" in name or name in {".", ".."}:
        return None
    path = _files_dir() / name
    if not path.is_file():
        return None
    now = time.time()
    age = int(effective_settings().get("max_age_days") or 30) * 86400
    stale = not row["cached_at"] or now - float(row["cached_at"]) > age
    _touch_asset(asset_key, row)
    return {
        "path": path, "content_type": row["content_type"],
        "size_bytes": row["size_bytes"], "cached": True, "stale": stale,
        "cache_status": "stale" if stale else "hit",
        "optimized": bool(row["optimized"]), "width": row["width"], "height": row["height"],
    }


def ensure_cached(asset_key: str, *, force: bool = False, fetch_timeout: float | None = None) -> dict[str, Any]:
    read_started = time.perf_counter()
    row = _asset_row(asset_key)
    db_lookup_ms = (time.perf_counter() - read_started) * 1000
    if row is None:
        raise KeyError("asset inconnu")
    files = _files_dir(); files.mkdir(parents=True, exist_ok=True)
    max_age = int(effective_settings().get("max_age_days") or 30) * 86400
    if not force:
        hit_started = time.perf_counter()
        hit = _fresh_cached(row, files, max_age)
        file_hit_ms = (time.perf_counter() - hit_started) * 1000
        if hit is not None:
            touch_started = time.perf_counter()
            _touch_asset(asset_key, row)
            hit["_gsh_timings_ms"] = {"db_lookup": db_lookup_ms, "file_hit": file_hit_ms,
                                       "touch": (time.perf_counter() - touch_started) * 1000}
            return hit
    file_name = str(row["file_name"] or "")
    path = files / file_name if file_name else None
    if not force:
        failure = _recent_failure(asset_key)
        if failure is not None:
            if path and path.is_file() and servable_content_type(row["content_type"]):
                _touch_asset(asset_key, row)
                return {"path": path, "content_type": row["content_type"] or "application/octet-stream", "size_bytes": row["size_bytes"], "cached": True, "stale": True, "refresh_error": failure[0], "cache_status": "stale", "optimized": bool(row["optimized"]), "width": row["width"], "height": row["height"]}
            if failure[1]:
                raise ValueError(f"Image distante inutilisable ({failure[0]}), nouvel essai plus tard")
            if failure[0] == "UpstreamMissing":
                raise UpstreamMissing(failure[0])
            raise RuntimeError(failure[0])
    with _Flight(asset_key) as flight:
        if not force:
            current = _asset_row(asset_key)
            if current is not None:
                hit = _fresh_cached(current, files, max_age)
                if hit is not None:
                    _touch_asset(asset_key, current)
                    if flight.contended:
                        hit = dict(hit)
                        hit["cache_status"] = "coalesced"
                        hit["coalesced_wait_ms"] = flight.wait_ms
                    return hit
                row = current
                file_name = str(row["file_name"] or "")
                path = files / file_name if file_name else None
            # Critical: if the request in front of us failed, it populated the negative
            # cache while we were waiting. Do not immediately dogpile the same dead host.
            failure = _recent_failure(asset_key)
            if failure is not None:
                if path and path.is_file() and servable_content_type(row["content_type"]):
                    _touch_asset(asset_key, row)
                    return {"path": path, "content_type": row["content_type"] or "application/octet-stream", "size_bytes": row["size_bytes"], "cached": True, "stale": True, "refresh_error": failure[0], "cache_status": "stale", "coalesced_wait_ms": flight.wait_ms, "optimized": bool(row["optimized"]), "width": row["width"], "height": row["height"]}
                if failure[1]:
                    raise ValueError(f"Image distante inutilisable ({failure[0]}), nouvel essai plus tard")
                if failure[0] == "UpstreamMissing":
                    raise UpstreamMissing(failure[0])
                raise RuntimeError(failure[0])
        fetch_started = time.perf_counter()
        fetched = _fetch_into_cache(asset_key, row, files, path, fetch_timeout=fetch_timeout)
        fetched["_gsh_timings_ms"] = {"db_lookup": db_lookup_ms,
                                       "fetch_store": (time.perf_counter() - fetch_started) * 1000}
        return fetched


def _fetch_into_cache(asset_key: str, row: sqlite3.Row, files: Path, path: Path | None, *, fetch_timeout: float | None = None) -> dict[str, Any]:
    try:
        
        if fetch_timeout is None:
            payload, content_type = _safe_fetch(str(row["source_url"]))
        else:
            try:
                payload, content_type = _safe_fetch(str(row["source_url"]), total_seconds=fetch_timeout)
            except TypeError as exc:
                # Compatibility with wrappers/tests written against <=0.1.193.
                if "total_seconds" not in str(exc) or "unexpected keyword" not in str(exc):
                    raise
                payload, content_type = _safe_fetch(str(row["source_url"]))
        payload, content_type, image_meta = _optimize_image(payload, content_type, asset_key)
        digest = hashlib.sha256(payload).hexdigest()
        ext = _CONTENT_EXT.get(content_type) or mimetypes.guess_extension(content_type) or ".img"
        name = digest + ext
        target = files / name
        # Asset-level single-flight does not serialize *different URLs* with identical
        # bytes. Publish content atomically without replacing a shared file, and
        # count usage only for the one worker that created the physical blob.
        wrote_new = False
        if not target.is_file():
            wrote_new = _write_cache_file(files, digest, target, payload)
        now = time.time()
        with _DB_LOCK:
            con = _connect()
            try:
                old = str(row["file_name"] or "")
                con.execute(
                    "UPDATE assets SET content_type=?,size_bytes=?,cached_at=?,last_accessed_at=?,"
                    "file_name=?,content_sha256=?,optimized=?,width=?,height=?,last_error=NULL "
                    "WHERE asset_key=?",
                    (
                        content_type, len(payload), now, now, name, digest,
                        1 if image_meta.get("optimized") else 0,
                        image_meta.get("width"), image_meta.get("height"), asset_key,
                    ),
                )
                old_still_used = False
                if old and old != name:
                    old_still_used = con.execute("SELECT 1 FROM assets WHERE file_name=? LIMIT 1", (old,)).fetchone() is not None
                con.commit()
            finally: con.close()
        _forget_failure(asset_key)
        if not target.is_file():
            # The same content file was evicted or replaced between the existence
            # check and the commit: put it back rather than answer with a dead path.
            wrote_new = _write_cache_file(files, digest, target, payload) or wrote_new
        if wrote_new:
            _usage_add(len(payload))
        if old and old != name and not old_still_used:
            try:
                (files / old).unlink(missing_ok=True)
                _usage_add(-int(row["size_bytes"] or 0))
            except OSError: pass
        # Counters follow within _STATS_TTL_SECONDS; invalidating on every fetch let any
        # caller of the public capabilities route force a full recount per image.
        enforce_quota(force=False)
        return {
            "path": target, "content_type": content_type, "size_bytes": len(payload),
            "cached": True, "stale": False, "cache_status": "refresh" if path and path.is_file() else "miss",
            "optimized": bool(image_meta.get("optimized")),
            "width": image_meta.get("width"), "height": image_meta.get("height"),
        }
    except Exception as exc:
        _remember_failure(asset_key, exc)
        try:
            with _DB_LOCK:
                con = _connect()
                try:
                    con.execute("UPDATE assets SET last_error=? WHERE asset_key=?", (type(exc).__name__, asset_key)); con.commit()
                finally: con.close()
        except sqlite3.Error:
            pass  # the fetch error is the one worth reporting
        if path and path.is_file() and servable_content_type(row["content_type"]):
            _touch_asset(asset_key, row)
            return {"path": path, "content_type": row["content_type"] or "application/octet-stream", "size_bytes": row["size_bytes"], "cached": True, "stale": True, "refresh_error": type(exc).__name__, "cache_status": "stale", "optimized": bool(row["optimized"]), "width": row["width"], "height": row["height"]}
        raise


def _write_cache_file(files: Path, digest: str, target: Path, payload: bytes) -> bool:
    """Publish a content-addressed blob once across concurrent distinct asset keys.

    A temporary file is fully flushed first.  The hard link is an atomic no-clobber
    publication on the same filesystem: one writer wins and the rest reuse its bytes.
    Unlike ``os.replace`` this cannot race to inflate the in-memory physical quota
    estimate or truncate a blob that another FileResponse is already serving.
    Returns True only when this call added a new physical cache entry.
    """
    fd, tmp = tempfile.mkstemp(prefix=digest + ".", suffix=".tmp", dir=str(files))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(tmp, target)
        except FileExistsError:
            return False
        return True
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def _usage_add(delta: int) -> None:
    with _USAGE_LOCK:
        if _USAGE.get("bytes") is not None:
            _USAGE["bytes"] = max(0, int(_USAGE["bytes"]) + int(delta))


def _invalidate_stats() -> None:
    # Never waits for a counters pass in progress; that pass is discarded (generation).
    with _STATS_CACHE_GUARD:
        _STATS_GENERATION[0] += 1
        _STATS_CACHE["value"] = None


def _registry_stats() -> dict[str, Any]:
    con = _connect()
    try:
        registered = con.execute(
            "SELECT COUNT(*) assets,"
            " SUM(CASE WHEN a.cached_at IS NOT NULL THEN 1 ELSE 0 END) cached,"
            " COALESCE(SUM(CASE WHEN a.cached_at IS NOT NULL THEN a.size_bytes ELSE 0 END),0) bytes "
            "FROM assets a WHERE EXISTS (SELECT 1 FROM game_assets ga WHERE ga.asset_key=a.asset_key)"
        ).fetchone()
        stored = con.execute(
            "SELECT COUNT(*) assets,SUM(CASE WHEN cached_at IS NOT NULL THEN 1 ELSE 0 END) cached,"
            " COALESCE(SUM(CASE WHEN cached_at IS NOT NULL THEN size_bytes ELSE 0 END),0) bytes FROM assets"
        ).fetchone()
        physical_files, physical_bytes = _physical_usage(con)
        games = con.execute("SELECT COUNT(DISTINCT game_id) n FROM game_assets").fetchone()["n"]
        assoc = con.execute("SELECT COUNT(*) n FROM game_assets").fetchone()["n"]
        kind_rows = con.execute(
            "SELECT ga.kind,COUNT(*) associations,COUNT(DISTINCT ga.asset_key) assets,"
            "SUM(CASE WHEN ga.kind='cover' AND a.width>0 AND a.height>=240 "
            "AND CAST(a.width AS REAL)/a.height BETWEEN 0.52 AND 0.88 THEN 1 ELSE 0 END) portrait_covers,"
            "SUM(CASE WHEN ga.kind='cover' AND a.width>0 AND a.height>0 "
            "AND CAST(a.width AS REAL)/a.height>1.10 THEN 1 ELSE 0 END) horizontal_covers,"
            "SUM(CASE WHEN ga.kind='cover' AND (a.width IS NULL OR a.height IS NULL) "
            "THEN 1 ELSE 0 END) unmeasured_covers "
            "FROM game_assets ga JOIN assets a ON a.asset_key=ga.asset_key GROUP BY ga.kind"
        ).fetchall()
        optimized = con.execute("SELECT COUNT(*) n FROM assets WHERE cached_at IS NOT NULL AND optimized=1").fetchone()["n"]
    finally:
        con.close()
    cfg = effective_settings()
    quota_bytes = int(float(cfg.get("max_cache_gib") or runtime_profile()["default_cache_gib"]) * 1024**3)
    return {
        "assets": int(registered["assets"] or 0), "cached": int(registered["cached"] or 0),
        "bytes": int(registered["bytes"] or 0), "games": int(games or 0), "associations": int(assoc or 0),
        "stored_assets": int(stored["assets"] or 0), "stored_cached": int(stored["cached"] or 0),
        "stored_bytes": int(stored["bytes"] or 0),
        "physical_files": physical_files, "physical_bytes": physical_bytes,
        "deduplicated_bytes": max(0, int(stored["bytes"] or 0) - physical_bytes),
        "optimized_assets": int(optimized or 0), "quota_bytes": quota_bytes,
        "quota_percent": round((physical_bytes / quota_bytes * 100.0), 1) if quota_bytes else 0.0,
        "by_kind": {str(r["kind"]): {"associations": int(r["associations"] or 0), "assets": int(r["assets"] or 0)} for r in kind_rows},
        "cover_quality": {
            "portrait_associations": sum(int(r["portrait_covers"] or 0) for r in kind_rows),
            "horizontal_associations": sum(int(r["horizontal_covers"] or 0) for r in kind_rows),
            "unmeasured_associations": sum(int(r["unmeasured_covers"] or 0) for r in kind_rows),
        },
        "runtime": runtime_profile(),
    }


def stats() -> dict[str, Any]:
    """Registry/storage counters plus live prefetch progress.

    v0.1.182: the counters scan the whole registry (≈2 s on 300k assets) and used to
    run under the media lock on every ``/api/media/capabilities`` call, which is a
    public route with ``GSH_PUBLIC_MEDIA=1``. They are now computed by one caller at a
    time, without blocking lookups, and reused for _STATS_TTL_SECONDS; registry
    rebuilds, cache clears and prefetch completion invalidate them at once.
    """
    marker = str(_db_path())
    # 0.1.394: counters older than the TTL are still served, and one background pass
    # recomputes them. The scan takes 4 s on the production registry and the Publication
    # page waited for it on every visit. An invalidated cache (registry rebuild, cache
    # clear, end of a prefetch, another database) is still recomputed before answering.
    with _STATS_CACHE_GUARD:
        cached = _STATS_CACHE.get("value") if _STATS_CACHE.get("db") == marker else None
        expired = cached is not None and time.monotonic() - float(_STATS_CACHE.get("at") or 0.0) >= _STATS_TTL_SECONDS
    if cached is None:
        with _STATS_LOCK:
            with _STATS_CACHE_GUARD:
                cached = _STATS_CACHE.get("value") if _STATS_CACHE.get("db") == marker else None
            if cached is None:
                generation = _STATS_GENERATION[0]
                cached = _registry_stats()
                with _STATS_CACHE_GUARD:
                    if generation == _STATS_GENERATION[0]:
                        _STATS_CACHE.update({"db": marker, "at": time.monotonic(), "value": cached})
    elif expired:
        _refresh_stats_in_background(marker)
    counters = dict(cached)
    with _PREFETCH_LOCK:
        prefetch = dict(_PREFETCH_STATE)
    return {**counters, "prefetch": prefetch}


def stats_held() -> bool:
    """0.1.445: whether counters of the current registry are held, even past their TTL."""
    marker = str(_db_path())
    with _STATS_CACHE_GUARD:
        return _STATS_CACHE.get("db") == marker and _STATS_CACHE.get("value") is not None


def _refresh_stats_in_background(marker: str) -> None:
    if not _STATS_LOCK.acquire(blocking=False):
        return  # a pass is already running

    def run() -> None:
        try:
            generation = _STATS_GENERATION[0]
            value = _registry_stats()
            with _STATS_CACHE_GUARD:
                if generation == _STATS_GENERATION[0] and str(_db_path()) == marker:
                    _STATS_CACHE.update({"db": marker, "at": time.monotonic(), "value": value})
        except Exception:
            pass  # the next reader starts another pass
        finally:
            _STATS_LOCK.release()

    try:
        threading.Thread(target=run, name="gsh-media-stats", daemon=True).start()
    except Exception:
        _STATS_LOCK.release()


def _prefetch_kinds(mode: str) -> tuple[str, ...]:
    if mode == "covers":
        return ("cover",)
    if mode == "essential":
        return ("cover", "background", "artwork")  # legacy API mode
    return ("cover", "background", "artwork", "screenshot")


def _prefetch_count(mode: str) -> int:
    """Count the plan without materializing every asset key in Python."""
    kinds = _prefetch_kinds(mode)
    qs = ",".join("?" for _ in kinds)
    con = _connect()
    try:
        row = con.execute(
            f"SELECT COUNT(DISTINCT asset_key) n FROM game_assets WHERE kind IN ({qs})",
            kinds,
        ).fetchone()
        return int(row["n"] or 0)
    finally:
        con.close()


def _iter_prefetch_keys(mode: str, *, batch_size: int = 1024):
    """Yield asset keys in bounded pages.

    v0.1.187: 0.1.185/0.1.186 bounded the number of Future objects but still loaded
    the complete DISTINCT key set before starting. On a 100k-300k media registry that
    needlessly retained tens of MiB on small ARM systems for the whole prefetch. A
    keyset-paginated cursor keeps memory essentially constant and avoids holding a
    long-lived SQLite read transaction while downloads run.
    """
    kinds = _prefetch_kinds(mode)
    qs = ",".join("?" for _ in kinds)
    batch_size = max(64, min(int(batch_size or 1024), 8192))
    after = ""
    while True:
        con = _connect()
        try:
            rows = con.execute(
                f"SELECT DISTINCT asset_key FROM game_assets "
                f"WHERE kind IN ({qs}) AND asset_key>? ORDER BY asset_key LIMIT ?",
                (*kinds, after, batch_size),
            ).fetchall()
        finally:
            con.close()
        if not rows:
            return
        for row in rows:
            key = str(row["asset_key"] or "")
            if key:
                yield key
        after = str(rows[-1]["asset_key"] or "")
        if not after:
            return


def prefetch_status() -> dict[str, Any]:
    with _PREFETCH_LOCK:
        return dict(_PREFETCH_STATE)


def _default_prefetch_workers() -> int:
    raw = str(os.getenv("GSH_MEDIA_PREFETCH_WORKERS") or "").strip()
    if raw:
        try:
            return max(1, min(int(raw), 12))
        except ValueError:
            pass
    return int(runtime_profile()["default_prefetch_workers"])


def start_prefetch(mode: str = "covers", workers: int = 0) -> dict[str, Any]:
    mode = str(mode or "covers").strip().lower()
    if mode not in {"covers", "essential", "all"}:
        raise ValueError("mode média inconnu")
    workers = _default_prefetch_workers() if int(workers or 0) <= 0 else max(1, min(int(workers), 12))
    with _PREFETCH_LOCK:
        if _PREFETCH_STATE["running"]:
            return {"accepted": False, **dict(_PREFETCH_STATE)}
        total = _prefetch_count(mode)
        _PREFETCH_STATE.update({"running": True, "cancel_requested": False, "mode": mode, "total": total, "completed": 0, "cached": 0, "failed": 0, "started_at": time.time(), "finished_at": None, "error": None})

    def run() -> None:
        def one(key: str) -> bool:
            with _PREFETCH_LOCK:
                if _PREFETCH_STATE["cancel_requested"]:
                    return False
            try:
                ensure_cached(key)
                return True
            except Exception:
                return False

        # v0.1.182: keep a bounded window of futures in flight (one Future per asset
        # for a 300k-asset catalogue cost tens of MiB), and always clear ``running``:
        # an unexpected error used to leave the prefetch "running" until a restart.
        window = workers * 4
        pending = _iter_prefetch_keys(mode)
        try:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="gsh-media") as pool:
                inflight: set[Any] = set()
                exhausted = False
                while True:
                    while not exhausted and len(inflight) < window:
                        key = next(pending, None)
                        if key is None:
                            exhausted = True
                            break
                        inflight.add(pool.submit(one, key))
                    if not inflight:
                        break
                    done, inflight = wait(inflight, return_when=FIRST_COMPLETED)
                    cancel = False
                    for fut in done:
                        try: ok = bool(fut.result())
                        except Exception: ok = False
                        with _PREFETCH_LOCK:
                            _PREFETCH_STATE["completed"] += 1
                            _PREFETCH_STATE["cached" if ok else "failed"] += 1
                            cancel = cancel or bool(_PREFETCH_STATE["cancel_requested"])
                    if cancel:
                        for other in inflight:
                            other.cancel()
                        break
        except Exception as exc:
            with _PREFETCH_LOCK:
                _PREFETCH_STATE["error"] = type(exc).__name__
        finally:
            with _PREFETCH_LOCK:
                _PREFETCH_STATE["running"] = False
                _PREFETCH_STATE["finished_at"] = time.time()
            _invalidate_stats()

    threading.Thread(target=run, daemon=True, name="gsh-media-prefetch").start()
    return {"accepted": True, **prefetch_status()}


def cancel_prefetch() -> dict[str, Any]:
    with _PREFETCH_LOCK:
        if not _PREFETCH_STATE["running"]:
            return {"accepted": False, **dict(_PREFETCH_STATE)}
        _PREFETCH_STATE["cancel_requested"] = True
        return {"accepted": True, **dict(_PREFETCH_STATE)}


def clear_cache() -> dict[str, int]:
    files = _files_dir()
    removed = 0
    if files.exists():
        for p in files.iterdir():
            if p.is_file():
                try: p.unlink(); removed += 1
                except OSError: pass
    with _DB_LOCK:
        con = _connect()
        try:
            con.execute("UPDATE assets SET content_type=NULL,size_bytes=NULL,cached_at=NULL,file_name=NULL,last_error=NULL,last_accessed_at=NULL,content_sha256=NULL,optimized=0,width=NULL,height=NULL")
            con.commit()
        finally: con.close()
    with _FAILURE_LOCK:
        _FAILURES.clear()  # an explicit clear retries every upstream at once
    _invalidate_stats()
    _clear_lookup_caches()
    with _QUOTA_LOCK:
        _QUOTA_STATE.update({"at": 0.0, "evicted_files": 0, "evicted_bytes": 0})
        with _USAGE_LOCK:
            _USAGE.update({"bytes": None, "at": 0.0})
    return {"removed_files": removed}


def register_additional_assets(urls: Iterable[str]) -> int:
    """Register catalogue-owned ROM assets without replacing PC associations.

    Existing hashes, content files, single-flight locks and negative caching are
    shared with the PC storefront. No remote requests are made here.
    """
    now = time.time()
    # Hashed before taking the registry lock.
    rows = [(_asset_key(url), url) for url in set(urls) if _media_url_ok(url)]
    con = _connect()
    try:
        with _DB_LOCK:
            # 0.1.445: only the difference is written, like the PC registry. Every snapshot
            # build deleted and inserted all the ROM references (about 500,000) and rewrote
            # ``last_seen_at`` of every asset: 10 s under this lock for an unchanged set,
            # 3 s now. ``last_seen_at`` is refreshed after _SEEN_REFRESH_SECONDS, far inside
            # the orphan retention (and referenced assets are never orphans).
            con.execute("CREATE TEMP TABLE IF NOT EXISTS rom_asset_stage(asset_key TEXT PRIMARY KEY,source_url TEXT)")
            con.execute("DELETE FROM temp.rom_asset_stage")
            con.executemany("INSERT OR IGNORE INTO temp.rom_asset_stage VALUES(?,?)", rows)
            con.execute("DELETE FROM catalogue_asset_refs WHERE domain='rom' AND NOT EXISTS "
                        "(SELECT 1 FROM temp.rom_asset_stage s WHERE s.asset_key=catalogue_asset_refs.asset_key)")
            con.execute("INSERT OR IGNORE INTO catalogue_asset_refs(domain,asset_key) SELECT 'rom',asset_key FROM temp.rom_asset_stage")
            con.execute("INSERT INTO assets(asset_key,source_url,last_seen_at) SELECT asset_key,source_url,? FROM temp.rom_asset_stage WHERE 1 "
                        "ON CONFLICT(asset_key) DO UPDATE SET last_seen_at=excluded.last_seen_at "
                        "WHERE assets.last_seen_at < excluded.last_seen_at - ?", (now, _SEEN_REFRESH_SECONDS))
            con.commit()
            con.execute("DROP TABLE IF EXISTS temp.rom_asset_stage")
    finally:
        con.close()
    return len(rows)


def local_rom_logo(url: str) -> str | None:
    """Expose an indexed logo through the usual bounded artwork cache."""
    if not url.startswith("https://") or not _media_url_ok(url):
        return None
    key = _asset_key(url)
    with closing(_read_connect()) as con:
        known = con.execute(
            "SELECT 1 FROM catalogue_asset_refs WHERE domain='rom-logo' AND asset_key=?", (key,)
        ).fetchone()
    if not known:
        with closing(_connect()) as con, _DB_LOCK:
            con.execute(
                "INSERT OR IGNORE INTO assets(asset_key,source_url,last_seen_at) VALUES(?,?,?)",
                (key, url, time.time()),
            )
            con.execute("INSERT OR IGNORE INTO catalogue_asset_refs(domain,asset_key) VALUES('rom-logo',?)", (key,))
            con.commit()
    return ASSET_ENDPOINT_TEMPLATE.replace("{asset_key}", key)
