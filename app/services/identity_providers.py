"""Steam / IGDB / PCGW / Wikidata identity providers (v0.1.204 extract).

Low-level caches, HTTP, exact matching and ``enrich_items_from_igdb``.
Re-exported from ``app.services.identity`` for a stable public API.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests


def _cfg(name: str, default=None):
    """Read a module attribute, preferring identity.* so test monkeypatches apply."""
    import sys
    ident = sys.modules.get("app.services.identity")
    if ident is not None and hasattr(ident, name):
        return getattr(ident, name)
    return globals().get(name, default)

def _http():
    """Return the requests module, preferring identity.requests for test patches.

    0.1.445: the real module is served through a per-thread session (http_pool), so the
    IGDB, PCGamingWiki, Wikidata and Steam calls of a pass reuse their connections."""
    import sys
    from app.services import http_pool
    ident = sys.modules.get("app.services.identity")
    if ident is not None and getattr(ident, "requests", None) is not None:
        module = ident.requests
    else:
        module = requests
    if module is requests and http_pool.genuine("get", "post"):
        return http_pool.POOLED
    return module


def _time():
    import sys
    ident = sys.modules.get("app.services.identity")
    if ident is not None and getattr(ident, "time", None) is not None:
        return ident.time
    return time


from app import db
from app.catalog import shared_row, CatalogItem, sanitize_store_ids, valid_gog_product_id, valid_steam_appid
from app.paths import state_root
from app.services.identity_titles import (
    _IGDB_METADATA_SCHEMA_VERSION,
    _LOCAL_DOWNLOAD_SIZE_TAIL,
    _LOCAL_EMULATOR_TAIL,
    _LOCAL_LATEST_TAIL,
    _LOCAL_MONKEY_REPACK_TAIL,
    _LOCAL_REPACK_TAIL,
    _LOCAL_SMP_TECH_PAREN_TAIL,
    _LOCAL_TECH_PAREN_TAIL,
    _LOOKUP_DIAGNOSTIC_PARENT_RULES,
    _LOOKUP_NORMALIZER_VERSION,
    _LOOKUP_TRAILING_YEAR,
    _SPACE,
    _connector_equivalent_norm,
    _item_source_title,
    _numeric_equivalent_norm,
    _provider_equivalent_title_key,
    _release_year_hint,
    _v50_semantic_numeric_title,
    lookup_normalized_title,
    lookup_title,
    lookup_title_variants,
    normalized_title,
)

# Helpers that live on the identity module (bindings / strong ids).
import app.services.identity as _ident


def strong_ids(item):
    return _ident.strong_ids(item)


def has_trusted_external_identity(ids):
    return _ident.has_trusted_external_identity(ids)


def _binding_row_key(norm):
    return _ident._binding_row_key(norm)


def canonical_game_id(item, ids=None):
    return _ident.canonical_game_id(item, ids)


def _strict_title_match_keys(title):
    return _ident._strict_title_match_keys(title)


def _title_match_keys(title):
    return _ident._title_match_keys(title)


def _title_similarity(left, right):
    return _ident._title_similarity(left, right)


def _historical_identity_evidence():
    return _ident._historical_identity_evidence()


def _near_exact_reuse_candidate(*args, **kwargs):
    return _ident._near_exact_reuse_candidate(*args, **kwargs)


def _build_near_exact_reuse_index(*args, **kwargs):
    return _ident._build_near_exact_reuse_index(*args, **kwargs)


def _singular_equivalent_norm(*args, **kwargs):
    return _ident._singular_equivalent_norm(*args, **kwargs)


def _igdb_search_title(*args, **kwargs):
    return _ident._igdb_search_title(*args, **kwargs)


def release_id(*args, **kwargs):
    return _ident.release_id(*args, **kwargs)


def _bind_ident_helpers() -> None:
    """Copy pure matching helpers still defined on identity into this module."""
    names = (
        "_singular_equivalent_norm",
        "_strict_title_match_keys",
        "_title_match_keys",
        "_title_similarity",
        "_historical_identity_evidence",
        "_near_exact_reuse_candidate",
        "_build_near_exact_reuse_index",
        "_lookup_parent_prefixes",
        "_eligible_local_parent_prefix",
        "_eligible_post_provider_parent",
        "_igdb_search_title",
        "_safe_id",
        "_binding_ids",
        "_unsafe_cached_series_collection_binding",
        "_numeric_equivalent_norm",
        "_connector_equivalent_norm",
        "_compact_equivalent_norm",
    )
    g = globals()
    for name in names:
        if name not in g or g[name] is None:
            try:
                g[name] = getattr(_ident, name)
            except AttributeError:
                pass


_bind_ident_helpers()



# --- automatic identity enrichment ---------------------------------------
_ROOT_DIR = state_root()
_CACHE_DIR = _ROOT_DIR / "data" / "identity-cache"
_LEGACY_CACHE_DIR = Path(__file__).resolve().parents[1] / "data" / "identity-cache"
_STEAM_APPS_CACHE = _CACHE_DIR / "steam-apps.json"
_STEAM_STORE_SEARCH_CACHE = _CACHE_DIR / "steam-store-search-exact.json"
_STEAM_APPS_URL = "https://api.steampowered.com/ISteamApps/GetAppList/v2/"
_STEAM_STORE_APPS_URL = "https://api.steampowered.com/IStoreService/GetAppList/v1/"
_STEAM_STORE_SEARCH_URL = "https://store.steampowered.com/api/storesearch/"
_STEAM_CACHE_TTL = 24 * 3600
_STEAM_STORE_SEARCH_TTL = 14 * 24 * 3600
_STEAM_STORE_SEARCH_MISS_TTL = 12 * 3600
_IGDB_TOKEN: dict[str, Any] = {"token": None, "expires_at": 0.0}
_IGDB_EXTERNAL_SOURCE_IDS: dict[str, int] = {}
_IGDB_SOURCE_LOCK = threading.Lock()
_IGDB_RATE_LOCK = threading.Lock()
_IGDB_RATE_NEXT_AT = 0.0
_IGDB_TITLE_CACHE = _CACHE_DIR / "igdb-title-exact.json"
_IGDB_GAME_CACHE = _CACHE_DIR / "igdb-games.json"
_PCGW_TITLE_CACHE = _CACHE_DIR / "pcgw-title-exact.json"
# v2 (0.1.137): infobox fields no longer spill onto the next line.
_PCGW_PARSER_VERSION = 2
_WIKIDATA_TITLE_CACHE = _CACHE_DIR / "wikidata-title-exact.json"
_WIKIDATA_SEARCH_CACHE = _CACHE_DIR / "wikidata-search-exact.json"
_WIKIDATA_SEARCH_STATE = _CACHE_DIR / "wikidata-search-state.json"
_WIKIDATA_SEARCH_COOLDOWN_SECONDS = 30 * 60


def _wikidata_search_state_path() -> Path:
    """Return the throttle state next to the active search cache by default.

    Tests, imports and alternate state roots can redirect only the search cache. Before
    0.1.193 the separately captured default cooldown path could leak a real/previous
    429 circuit into that isolated runtime. An explicit state override still wins.
    """
    default = _CACHE_DIR / "wikidata-search-state.json"
    state = Path(_cfg("_WIKIDATA_SEARCH_STATE", _WIKIDATA_SEARCH_STATE))
    cache = Path(_cfg("_WIKIDATA_SEARCH_CACHE", _WIKIDATA_SEARCH_CACHE))
    if state == default:
        return cache.with_name("wikidata-search-state.json")
    return state
_VNDB_TITLE_CACHE = _CACHE_DIR / "vndb-title-exact.json"
_PCGW_API_URL = "https://www.pcgamingwiki.com/w/api.php"
_WIKIPEDIA_API_URL = "https://en.wikipedia.org/w/api.php"
_WIKIDATA_API_URL = "https://www.wikidata.org/w/api.php"
_VNDB_API_URL = "https://api.vndb.org/kana/vn"
_PCGW_TITLE_CACHE_TTL = 30 * 24 * 3600
_WIKIDATA_TITLE_CACHE_TTL = 30 * 24 * 3600
_VNDB_TITLE_CACHE_TTL = 30 * 24 * 3600
_PCGW_MISS_CACHE_TTL = 24 * 3600
_IGDB_TITLE_CACHE_TTL = 30 * 24 * 3600
_IGDB_MISS_CACHE_TTL = 6 * 3600
_IGDB_AMBIGUOUS_CACHE_TTL = 24 * 3600
# 0.1.430: a title that keeps finding nothing is asked less and less often. After the
# RuTracker import about 9 000 titles missed at IGDB and Steam; with a fixed 6 h (IGDB) or
# 12 h (Steam) retention, every rebuild more than 6 h after the last one asked them all
# again: 2 h of network in ``identity_provider_lookup`` (19 317 IGDB requests, 2 507 Steam
# titles) and a memory peak of 3.8 GiB on 2 December. The base duration doubles at each
# consecutive negative answer, up to 7 days; a found title starts again from scratch and a
# forced pass (« Re-tester les sans match ») still rechecks every negative row.
_NEGATIVE_CACHE_MAX_TTL = 7 * 24 * 3600
_NEGATIVE_STATUSES = frozenset({"miss", "ambiguous"})


def _negative_ttl(base: float, row: dict[str, Any] | None) -> float:
    """Retention of a miss/ambiguous row: ``base`` doubled per consecutive negative answer."""
    try:
        checks = int((row or {}).get("negative_checks") or 1)
    except (TypeError, ValueError):
        checks = 1
    checks = max(1, min(checks, 16))
    return min(float(_NEGATIVE_CACHE_MAX_TTL), float(base) * (2 ** (checks - 1)))


def _next_negative_checks(previous: Any) -> int:
    """Consecutive negative answers including the one being written."""
    if not isinstance(previous, dict) or str(previous.get("status") or "") not in _NEGATIVE_STATUSES:
        return 1
    if previous.get("igdb_id") or previous.get("steam_appid"):
        return 1
    try:
        return min(16, int(previous.get("negative_checks") or 1) + 1)
    except (TypeError, ValueError):
        return 2


def _next_bridge_negative_checks(previous: Any) -> int:
    """0.1.445: consecutive answers without ids of an exact bridge (PCGamingWiki, VNDB,
    Wikipedia/Wikidata, Wikidata search), including the one being written.

    0.1.430 doubled the retention of IGDB and Steam misses only; these bridges kept a
    flat 24 h, so the ~9,000 titles that find nothing went back to the network at almost
    every rebuild. Their rows carry ``ids`` (empty for a miss) instead of a status."""
    if not isinstance(previous, dict) or previous.get("ids"):
        return 1
    try:
        return min(16, int(previous.get("negative_checks") or 1) + 1)
    except (TypeError, ValueError):
        return 2
_PC_PLATFORM_IDS = {3, 6, 14}  # Linux, Windows, macOS
_IGDB_GAME_CACHE_TTL = 30 * 24 * 3600


def _migrate_legacy_identity_cache() -> dict[str, int]:
    """Move pre-0.1.66 caches from app/data to durable root data/.

    v0.1.50-v0.1.66 accidentally resolved ``parents[1]`` from
    ``app/services/identity.py``, so provider caches lived under ``app/data`` while
    diagnostics/state-backup looked under root ``data``. Upgrade in place without
    discarding the expensive Steam/IGDB caches.
    """
    stats = {"migrated": 0, "kept": 0, "failed": 0}
    cache_dir = Path(_cfg("_CACHE_DIR", _CACHE_DIR))
    legacy_dir = Path(_cfg("_LEGACY_CACHE_DIR", _LEGACY_CACHE_DIR))
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        return stats
    for name in ("steam-apps.json", "steam-store-search-exact.json", "igdb-title-exact.json", "igdb-games.json", "pcgw-title-exact.json", "wikidata-title-exact.json", "vndb-title-exact.json"):
        src = legacy_dir / name
        dst = cache_dir / name
        if dst.is_file():
            stats["kept"] += 1
            continue
        if not src.is_file():
            continue
        try:
            shutil.copy2(src, dst)
            stats["migrated"] += 1
        except Exception:
            stats["failed"] += 1
    return stats


_CACHE_MIGRATION = _migrate_legacy_identity_cache()


def _identity_auto_enabled() -> bool:
    explicit = os.getenv("GSH_IDENTITY_AUTO_SCAN")
    # The production default is ON. Tests stay offline unless they explicitly opt in,
    # which prevents a unit test that rebuilds unified exports from touching Steam.
    if explicit is None and os.getenv("PYTEST_CURRENT_TEST"):
        return False
    raw = (explicit if explicit is not None else "1").strip().casefold()
    return raw not in {"0", "false", "off", "no"}

def _external_exact_bridges_enabled() -> bool:
    explicit = os.getenv("GSH_IDENTITY_EXTERNAL_EXACT")
    # Production defaults ON, while tests remain deterministic/offline unless a
    # dedicated bridge test explicitly opts in.
    if explicit is None and os.getenv("PYTEST_CURRENT_TEST"):
        return False
    raw = (explicit if explicit is not None else "1").strip().casefold()
    return raw not in {"0", "false", "off", "no"}


def _steam_store_exact_enabled() -> bool:
    explicit = os.getenv("GSH_STEAM_STORE_EXACT")
    # Residual Store search is network-heavy compared with the one-shot app index.
    # Keep generic unit tests offline, but enable it by default in production.
    if explicit is None and os.getenv("PYTEST_CURRENT_TEST"):
        return False
    raw = (explicit if explicit is not None else "1").strip().casefold()
    return raw not in {"0", "false", "off", "no"}



def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _write_json_pieces(handle, data: Any, *, ensure_ascii: bool) -> None:
    """Same text as ``json.dumps(data, separators=(",", ":"))``, one top-level entry at a time.

    0.1.423: the IGDB game cache is 110 MB of JSON; ``json.dumps`` built it as one string, and
    one character outside Latin-1 (an emoji in a description) makes Python store the whole
    string with 4 bytes per character: 440 MB at every write. Each entry is still encoded by
    the C encoder, so the text and the speed are those of ``json.dumps``.
    """
    if isinstance(data, dict) and all(type(k) is str for k in data):
        handle.write("{")
        first = True
        for key, value in data.items():
            if not first:
                handle.write(",")
            first = False
            handle.write(json.dumps(key, ensure_ascii=ensure_ascii))
            handle.write(":")
            handle.write(json.dumps(value, ensure_ascii=ensure_ascii, separators=(",", ":")))
        handle.write("}")
    else:
        handle.write(json.dumps(data, ensure_ascii=ensure_ascii, separators=(",", ":")))


from app.services.json_stream import ObjectStream as _ObjectStream  # noqa: E402  (0.1.425: own module)


def _read_json_object_subset(path: Path, wanted: set[str]) -> tuple[dict[str, Any], bool, bool]:
    """(entries of ``wanted``, file read completely, file text ASCII); an unreadable file is empty."""
    stream = _ObjectStream(path)
    out: dict[str, Any] = {}
    try:
        for key, value in stream:
            if key in wanted:
                out[key] = value
    except (OSError, ValueError):
        return {}, False, True
    return out, True, stream.ascii


def _merge_json_object_atomic(path: Path, updates: dict[str, Any], *, keep_existing: bool, ensure_ascii: bool) -> None:
    """Rewrite a top-level JSON object with ``updates`` applied, one entry at a time.

    Same text as loading the object, assigning ``updates`` in order and ``json.dumps``: existing
    keys keep their place, new keys follow in assignment order. ``keep_existing=False`` writes
    ``updates`` alone (the file could not be read).
    """
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        try:
            os.fchmod(fd, (path.stat().st_mode & 0o777) if path.exists() else 0o644)
        except OSError:
            pass
        pending = dict(updates)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("{")
            first = True

            def put(key: str, value: Any) -> None:
                nonlocal first
                if not first:
                    handle.write(",")
                first = False
                handle.write(json.dumps(key, ensure_ascii=ensure_ascii))
                handle.write(":")
                handle.write(json.dumps(value, ensure_ascii=ensure_ascii, separators=(",", ":")))

            if keep_existing and path.exists():
                for key, value in _ObjectStream(path):
                    put(key, pending.pop(key) if key in pending else value)
            for key, value in pending.items():
                put(key, value)
            handle.write("}")
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _write_json_atomic(path: Path, data: Any, *, ensure_ascii: bool = False) -> None:
    # Unique temporary name: a fixed ``<name>.tmp`` let two concurrent writers of
    # the same provider cache (reindex + manual retry) interleave and publish a
    # truncated file, or fail with FileNotFoundError on the second replace().
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        try:  # mkstemp creates 0600; keep the previous (or a readable) mode for backups
            os.fchmod(fd, (path.stat().st_mode & 0o777) if path.exists() else 0o644)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            _write_json_pieces(handle, data, ensure_ascii=ensure_ascii)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _steam_web_api_key() -> str | None:
    value = str(os.getenv("GSH_STEAM_WEB_API_KEY") or db.get_app_config("identity.steam_web_api_key", "") or "").strip()
    return value or None


def invalidate_steam_identity_cache() -> None:
    """Invalidate only Valve's app-list cache after a Steam credential change.

    Provider credentials do not make IGDB title/metadata answers stale. Keeping those
    caches is the difference between a seconds/minutes incremental pass and replaying
    tens of thousands of IGDB searches.
    """
    cache_path = Path(_cfg("_STEAM_APPS_CACHE", _STEAM_APPS_CACHE))
    try:
        if cache_path.exists():
            # Keep the bytes as last-good fallback, only make them stale so the next
            # pass tries the newly configured authenticated source first.
            os.utime(cache_path, (1, 1))
    except Exception:
        pass



def _pcgw_cache_key(title: str) -> str:
    return lookup_normalized_title(title)


def _pcgw_exact_title_candidates(title: str, source: str | None = None) -> list[str]:
    """Very conservative PCGamingWiki page-title candidates.

    PCGW is used as an *exact-page* fallback, never as fuzzy search.  Keep the
    candidate set deliberately narrower than provider variants: the primary cleaned
    title, a harmless trailing-year removal, and slash aliases only when one side is
    clearly an acronym.  Edition/remake/sequel markers are never stripped here.
    """
    primary = lookup_title(title)
    out: list[str] = []

    def add(value: str) -> None:
        value = _SPACE.sub(" ", str(value or "")).strip(" -–—_|[],;/")
        if value and value not in out:
            out.append(value)

    add(primary)
    # PCGW exact-page lookup can safely try technical-only release cleanups.  Unlike
    # the broader local variants these never strip edition/remake/VR semantics.
    for _ in range(3):
        before = len(out)
        for seed in list(out):
            for pattern in (
                _LOCAL_DOWNLOAD_SIZE_TAIL, _LOCAL_TECH_PAREN_TAIL, _LOCAL_SMP_TECH_PAREN_TAIL,
                _LOCAL_REPACK_TAIL, _LOCAL_MONKEY_REPACK_TAIL, _LOCAL_LATEST_TAIL,
                _LOCAL_EMULATOR_TAIL,
            ):
                add(pattern.sub("", seed))
        if len(out) == before:
            break
    # v25: PCGW remains exact-page/redirect only, but may now try the same vetted
    # diagnostic aliases used by local/provider exact matching. This helps delisted
    # legacy games whose wiki page uses the official spelling while the release feed
    # uses a known alias. Arbitrary edition/subtitle stripping is still forbidden.
    for seed in list(out):
        for pattern, alias in _LOOKUP_DIAGNOSTIC_PARENT_RULES:
            if pattern.fullmatch(seed):
                add(alias)

    without_year = _LOOKUP_TRAILING_YEAR.sub("", primary).strip(" -–—_|[],;/")
    # 0.1.456: a year after a number tells a remake from its original (« Resident Evil 2
    # 2019 », « Resident Evil 4 2023 »): never drop it, the page without it is the original.
    if without_year and without_year != primary and not re.search(r"\d$", without_year):
        add(without_year)
    parts = [x.strip() for x in re.split(r"\s+/\s+", primary) if x.strip()]
    if len(parts) == 2:
        def acronymish(value: str) -> bool:
            compact = re.sub(r"[^A-Za-z0-9]", "", value)
            # A slash alias must actually look like an acronym (GTA/PES/etc.).
            # A generic one-word branch treated language labels such as "Chinese"
            # as aliases and could create unrelated exact-page lookups.
            return 2 <= len(compact) <= 6 and value.upper() == value
        if acronymish(parts[0]) or acronymish(parts[1]):
            add(parts[0]); add(parts[1])
    return out


def _pcgw_infobox_kind(wikitext: str) -> str | None:
    text = str(wikitext or "")
    if re.search(r"\{\{\s*Infobox\s+game\b", text, re.I):
        return "game"
    if re.search(r"\{\{\s*Infobox\s+software\b", text, re.I):
        return "software"
    return None


def _pcgw_parse_infobox(wikitext: str) -> dict[str, Any]:
    """Extract only stable identity fields from a PCGamingWiki infobox."""
    text = str(wikitext or "")

    def field(name: str) -> str:
        # Horizontal whitespace only: with ``\s*`` an empty ``|steam appid =`` line
        # captured the *next* infobox line (``|gogcom id = 1207…``, ``|hltb = …``,
        # ``|official site = …/fifa-14``), turning GOG/HLTB/URL numbers into Steam or
        # GOG ids (v0.1.136 exports: 61 games with steam_appid == gog_product_id).
        m = re.search(rf"(?im)^[ \t]*\|[ \t]*{name}[ \t]*=[ \t]*([^\n\r|}}]*)", text)
        return str(m.group(1) or "").strip() if m else ""

    def one_numeric(raw: str) -> str | None:
        values = list(dict.fromkeys(re.findall(r"(?<!\d)(\d{2,12})(?!\d)", str(raw or ""))))
        values = [x for x in values if x != "0"]
        return values[0] if len(values) == 1 else None

    steam = one_numeric(field(r"steam[ \t]+appid"))
    gog = one_numeric(field(r"gogcom[ \t]+id"))
    if steam and not valid_steam_appid(steam):
        steam = None
    if gog and not valid_gog_product_id(gog):
        gog = None
    igdb_slug = field(r"igdb") or None
    out: dict[str, Any] = {}
    if steam:
        out["steam_appid"] = steam
    if gog:
        out["gog_product_id"] = gog
    if igdb_slug:
        out["igdb_slug"] = igdb_slug
    return out


def _pcgw_exact_title_bindings(
    titles: list[str], *, force_refresh: bool = False, progress_cb=None, diagnostics=None,
) -> tuple[dict[str, dict[str, str]], dict[str, Any]]:
    """Resolve exact/redirect-exact PCGamingWiki pages in bounded batches.

    This never invokes MediaWiki search.  A title must exist as an exact page name or
    an explicit wiki redirect.  Only unambiguous primary Steam/GOG ids are accepted.
    The general MediaWiki query endpoint is used instead of Cargo, so no PCGW bot
    credentials are required.
    """
    stats = {
        "requested": 0, "cache_hits": 0, "network_titles": 0, "resolved": 0,
        "steam": 0, "gog": 0, "external_page": 0, "misses": 0, "requests": 0, "errors": 0,
    }
    cache = _read_json(_cfg("_PCGW_TITLE_CACHE", _PCGW_TITLE_CACHE)) or {}
    if not isinstance(cache, dict):
        cache = {}
    now = _time().time()
    out: dict[str, dict[str, str]] = {}
    pending: list[str] = []
    seen: set[str] = set()
    for raw in titles:
        title = str(raw or "").strip()
        key = _pcgw_cache_key(title)
        if not key or key in seen:
            continue
        seen.add(key)
        stats["requested"] += 1
        row = cache.get(key) if isinstance(cache.get(key), dict) else None
        has_cached_ids = bool((row or {}).get("ids"))
        ttl = _PCGW_TITLE_CACHE_TTL if has_cached_ids else _negative_ttl(_PCGW_MISS_CACHE_TTL, row)
        # Positive rows parsed before v0.1.137 may carry Steam/GOG ids read from the
        # wrong infobox line; they are re-fetched once.  Page-id-only rows and misses
        # were never affected by that parser bug.
        cached_store_ids = has_cached_ids and any(
            str(((row or {}).get("ids") or {}).get(name) or "").strip() for name in ("steam_appid", "gog_product_id")
        ) if isinstance((row or {}).get("ids"), dict) else False
        if cached_store_ids:
            cache_version_ok = int((row or {}).get("parser_version") or 0) >= _PCGW_PARSER_VERSION
        else:
            cache_version_ok = has_cached_ids or int((row or {}).get("normalizer_version") or 0) == _LOOKUP_NORMALIZER_VERSION
        fresh = bool(row and not force_refresh and cache_version_ok and now - float(row.get("checked_at") or 0) < ttl)
        if fresh:
            stats["cache_hits"] += 1
            ids = row.get("ids") if isinstance(row.get("ids"), dict) else {}
            ids = {str(k): str(v) for k, v in ids.items() if k in {"steam_appid", "gog_product_id", "pcgw_page_id"} and v}
            ids = sanitize_store_ids(ids)
            if ids:
                out[key] = ids
                stats["resolved"] += 1
                stats["steam"] += int(bool(ids.get("steam_appid")))
                stats["gog"] += int(bool(ids.get("gog_product_id")))
                stats["external_page"] += int(bool(ids.get("pcgw_page_id")))
            else:
                stats["misses"] += 1
            continue
        pending.append(title)

    stats["network_titles"] = len(pending)
    # Exact page queries can be sent in one MediaWiki `titles` batch.  20 keeps POST
    # bodies/response wikitext bounded even for long LinuxRuleZ titles.
    for base in range(0, len(pending), 20):
        batch = pending[base:base + 20]
        params = {
            "action": "query", "format": "json", "formatversion": "2", "redirects": "1",
            "titles": "|".join(batch), "prop": "revisions", "rvprop": "content", "rvslots": "main",
        }
        stats["requests"] += 1
        try:
            r = _http().post(
                _PCGW_API_URL, data=params, timeout=(8, 45),
                headers={"User-Agent": "GameSourceHub/0.1.95 identity-exact/1.0"},
            )
            r.raise_for_status()
            payload = r.json() or {}
        except Exception as exc:
            stats["errors"] += 1
            if diagnostics is not None:
                try:
                    diagnostics.emit("pcgw_exact_lookup", status="provider_error", error=str(exc)[:240], batch=len(batch))
                except Exception:
                    pass
            continue

        query = payload.get("query") if isinstance(payload, dict) else {}
        query = query if isinstance(query, dict) else {}
        aliases: dict[str, str] = {}
        for row in list(query.get("normalized") or []) + list(query.get("redirects") or []):
            if isinstance(row, dict) and row.get("from") and row.get("to"):
                aliases[str(row["from"])]=str(row["to"])
        pages = query.get("pages") or []
        page_by_title: dict[str, dict[str, Any]] = {}
        for page in pages if isinstance(pages, list) else []:
            if isinstance(page, dict) and not page.get("missing") and page.get("title"):
                page_by_title[str(page["title"])]=page

        def resolve_title(title: str) -> str:
            current = title
            visited = set()
            while current in aliases and current not in visited:
                visited.add(current); current = aliases[current]
            # MediaWiki may normalize capitalization without returning every hop.
            if current in page_by_title:
                return current
            folded = current.casefold()
            for candidate in page_by_title:
                if candidate.casefold() == folded:
                    return candidate
            return current

        for requested in batch:
            key = _pcgw_cache_key(requested)
            final_title = resolve_title(requested)
            page = page_by_title.get(final_title)
            wikitext = ""
            if page:
                revisions = page.get("revisions") or []
                if revisions and isinstance(revisions[0], dict):
                    slots = revisions[0].get("slots") or {}
                    main = slots.get("main") if isinstance(slots, dict) else None
                    if isinstance(main, dict):
                        wikitext = str(main.get("content") or "")
                    elif revisions[0].get("content") is not None:
                        wikitext = str(revisions[0].get("content") or "")
            parsed = _pcgw_parse_infobox(wikitext) if wikitext else {}
            ids = {k: str(v) for k, v in parsed.items() if k in {"steam_appid", "gog_product_id"} and v}
            # An exact PCGamingWiki *game* page is itself a reliable external identity,
            # even when its infobox does not expose Steam/GOG. Do not do this for the
            # software infobox: tools belong to residual classification, not game IDs.
            page_id = str((page or {}).get("pageid") or "").strip()
            if page_id and _pcgw_infobox_kind(wikitext) == "game":
                ids["pcgw_page_id"] = page_id
            previous = cache.get(key)
            cache[key] = {
                "checked_at": now, "page_title": final_title if page else None,
                "ids": ids, "normalizer_version": _LOOKUP_NORMALIZER_VERSION,
                "parser_version": _PCGW_PARSER_VERSION,
            }
            if not ids:
                cache[key]["negative_checks"] = _next_bridge_negative_checks(previous)
            if ids:
                out[key] = ids
                stats["resolved"] += 1
                stats["steam"] += int(bool(ids.get("steam_appid")))
                stats["gog"] += int(bool(ids.get("gog_product_id")))
                stats["external_page"] += int(bool(ids.get("pcgw_page_id")))
                status = "exact_redirect" if final_title.casefold() != requested.casefold() else "exact"
            else:
                stats["misses"] += 1
                status = "miss"
            if diagnostics is not None:
                try:
                    diagnostics.emit(
                        "pcgw_exact_lookup", status=status, title=requested,
                        page_title=final_title if page else None, ids=ids,
                    )
                except Exception:
                    pass
        if progress_cb is not None:
            try:
                progress_cb({
                    "phase": "pcgw_exact", "current": min(base + len(batch), len(pending)),
                    "total": len(pending), "matches": stats["resolved"],
                    "detail": f"PCGamingWiki exact: {min(base + len(batch), len(pending))}/{len(pending)}",
                })
            except Exception:
                pass

    try:
        _write_json_atomic(_cfg("_PCGW_TITLE_CACHE", _PCGW_TITLE_CACHE), cache)
    except Exception:
        pass
    return out, stats



_VNDB_LIKELY = re.compile(
    r"\b(?:renpy|ren'py|rpgm(?:aker)?|visual\s+novel|uncensored|adult\s+only|18\+|hentai|"
    r"otome|kinetic\s+novel|nukige|eroge)\b", re.I,
)


def _likely_vndb_title_group(rows: list[CatalogItem]) -> bool:
    """Limit VNDB traffic to groups with explicit visual-novel/engine evidence."""
    for item in rows or []:
        text = " ".join([
            str(item.title or ""), str(item.source or ""),
            str((item.extra or {}).get("engine") or ""),
            str((item.extra or {}).get("tags") or ""),
        ])
        if _VNDB_LIKELY.search(text):
            return True
    return False


def _vndb_exact_names(row: dict[str, Any]) -> list[str]:
    names: list[str] = []
    def add(value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in names:
            names.append(text)
    add(row.get("title")); add(row.get("alttitle"))
    for value in row.get("aliases") or []:
        add(value)
    for title in row.get("titles") or []:
        if isinstance(title, dict):
            add(title.get("title")); add(title.get("latin"))
    return names


_VNDB_PACKAGE_TAIL = re.compile(
    r"\s*\(\s*(?:all\s+chapters?\s+\d+(?:\s*[-–—]\s*\d+)?|all\s+\d+\s+seasons?|episodes?\s+\d+(?:\s*[-–—]\s*\d+)?|all\s+episodes?)\s*\)\s*$",
    re.I,
)


def _vndb_query_candidates(title: str) -> list[str]:
    clean = lookup_title(title)
    out = [clean] if clean else []
    stripped = _VNDB_PACKAGE_TAIL.sub("", clean).strip(" -–—_|[],;/") if clean else ""
    if stripped and stripped not in out:
        out.append(stripped)
    return out


def _vndb_exact_title_bindings(
    titles: list[str], *, force_refresh: bool = False, progress_cb=None, diagnostics=None,
) -> tuple[dict[str, dict[str, str]], dict[str, Any]]:
    """Use VNDB search only as candidate generation; accept unique exact names only.

    VNDB's ``search`` filter is intentionally *not* trusted as fuzzy evidence. A result
    becomes an identity only when the requested title equals one of the returned main,
    alternate, alias or localized titles after the same punctuation/case fold used by
    GameSourceHub, and all exact candidates converge to one VNDB id.
    """
    stats = {"requested": 0, "cache_hits": 0, "network_titles": 0, "resolved": 0,
             "ambiguous": 0, "misses": 0, "requests": 0, "errors": 0}
    cache = _read_json(_cfg("_VNDB_TITLE_CACHE", _VNDB_TITLE_CACHE)) or {}
    if not isinstance(cache, dict): cache = {}
    now = _time().time(); out: dict[str, dict[str, str]] = {}; pending: list[str] = []; seen=set()
    for raw in titles:
        title=str(raw or "").strip(); key=_pcgw_cache_key(title)
        if not key or key in seen: continue
        seen.add(key); stats["requested"] += 1
        row=cache.get(key) if isinstance(cache.get(key),dict) else None
        has_cached_ids=bool((row or {}).get("ids"))
        ttl=_VNDB_TITLE_CACHE_TTL if has_cached_ids else _negative_ttl(_PCGW_MISS_CACHE_TTL, row)
        cache_version_ok=has_cached_ids or int((row or {}).get("normalizer_version") or 0)==_LOOKUP_NORMALIZER_VERSION
        if row and not force_refresh and cache_version_ok and now-float(row.get("checked_at") or 0)<ttl:
            stats["cache_hits"] += 1
            ids={str(k):str(v) for k,v in (row.get("ids") or {}).items() if k=="vndb_id" and v}
            if ids: out[key]=ids; stats["resolved"] += 1
            else: stats["misses"] += 1
            continue
        pending.append(title)
    stats["network_titles"] = len(pending)
    for idx,title in enumerate(pending,1):
        stats["requests"] += 1; key=_pcgw_cache_key(title)
        body={
            "filters":["search","=",title],
            "fields":"title,alttitle,aliases,titles{lang,title,latin,official,main}",
            "sort":"searchrank","results":10,
        }
        try:
            response=_http().post(_VNDB_API_URL,json=body,timeout=(8,30),headers={"User-Agent":"GameSourceHub/0.1.95 identity-exact/1.0"})
            response.raise_for_status(); payload=response.json() or {}
        except Exception as exc:
            stats["errors"] += 1
            if diagnostics is not None:
                try: diagnostics.emit("vndb_exact_lookup",status="provider_error",title=title,error=str(exc)[:240])
                except Exception: pass
            continue
        exact_ids=[]; requested_key=_provider_equivalent_title_key(lookup_title(title))
        for row in payload.get("results") or []:
            if not isinstance(row,dict) or not row.get("id"): continue
            exact=any(_provider_equivalent_title_key(lookup_title(name))==requested_key for name in _vndb_exact_names(row))
            if exact and str(row.get("id")) not in exact_ids: exact_ids.append(str(row.get("id")))
        ids={"vndb_id":exact_ids[0]} if len(exact_ids)==1 else {}
        previous=cache.get(key)
        cache[key]={"checked_at":now,"ids":ids,"status":"exact" if ids else ("ambiguous" if len(exact_ids)>1 else "miss"),"normalizer_version":_LOOKUP_NORMALIZER_VERSION}
        if not ids: cache[key]["negative_checks"]=_next_bridge_negative_checks(previous)
        if ids: out[key]=ids; stats["resolved"] += 1; status="exact"
        elif len(exact_ids)>1: stats["ambiguous"] += 1; status="ambiguous"
        else: stats["misses"] += 1; status="miss"
        if diagnostics is not None:
            try: diagnostics.emit("vndb_exact_lookup",status=status,title=title,candidates=exact_ids[:5])
            except Exception: pass
        if progress_cb is not None and (idx % 10 == 0 or idx == len(pending)):
            try: progress_cb({"phase":"vndb_exact","current":idx,"total":len(pending),"matches":stats["resolved"],"detail":f"VNDB exact: {idx}/{len(pending)}"})
            except Exception: pass
    try: _write_json_atomic(_cfg("_VNDB_TITLE_CACHE", _VNDB_TITLE_CACHE),cache)
    except Exception: pass
    return out,stats


def _wikidata_claim_values(entity: dict[str, Any], prop: str) -> list[str]:
    values: list[str] = []
    claims = entity.get("claims") if isinstance(entity, dict) else {}
    for claim in (claims or {}).get(prop) or []:
        if not isinstance(claim, dict):
            continue
        mainsnak = claim.get("mainsnak") or {}
        datavalue = mainsnak.get("datavalue") or {}
        value = datavalue.get("value")
        if isinstance(value, (str, int)):
            text = str(value).strip()
            if text and text not in values:
                values.append(text)
    return values


def _wikidata_exact_title_bindings(
    titles: list[str], *, force_refresh: bool = False, progress_cb=None, diagnostics=None,
) -> tuple[dict[str, dict[str, str]], dict[str, Any]]:
    """Bridge exact English-Wikipedia page titles to Wikidata game identifiers.

    This is intentionally *not* a Wikidata/Wikipedia search.  Only an exact page name
    (or an explicit MediaWiki redirect) is accepted.  Wikidata identifiers are kept
    only when a namespace has one unique value.  P1733 supplies Steam AppID and P9043
    supplies IGDB's numeric game ID.  Missing/ambiguous pages remain unresolved.
    """
    stats = {
        "requested": 0, "cache_hits": 0, "network_titles": 0, "resolved": 0,
        "steam": 0, "igdb": 0, "misses": 0, "wikipedia_requests": 0,
        "wikidata_requests": 0, "errors": 0,
    }
    cache = _read_json(_cfg("_WIKIDATA_TITLE_CACHE", _WIKIDATA_TITLE_CACHE)) or {}
    if not isinstance(cache, dict):
        cache = {}
    now = _time().time()
    out: dict[str, dict[str, str]] = {}
    pending: list[str] = []
    seen: set[str] = set()
    for raw in titles:
        title = str(raw or "").strip()
        key = _pcgw_cache_key(title)
        if not key or key in seen:
            continue
        seen.add(key)
        stats["requested"] += 1
        row = cache.get(key) if isinstance(cache.get(key), dict) else None
        has_cached_ids = bool((row or {}).get("ids"))
        ttl = _WIKIDATA_TITLE_CACHE_TTL if has_cached_ids else _negative_ttl(_PCGW_MISS_CACHE_TTL, row)
        cache_version_ok = has_cached_ids or int((row or {}).get("normalizer_version") or 0) == _LOOKUP_NORMALIZER_VERSION
        fresh = bool(row and not force_refresh and cache_version_ok and now - float(row.get("checked_at") or 0) < ttl)
        if fresh:
            stats["cache_hits"] += 1
            ids = row.get("ids") if isinstance(row.get("ids"), dict) else {}
            ids = {str(k): str(v) for k, v in ids.items() if k in {"steam_appid", "igdb_id"} and v}
            if ids:
                out[key] = ids
                stats["resolved"] += 1
                stats["steam"] += int(bool(ids.get("steam_appid")))
                stats["igdb"] += int(bool(ids.get("igdb_id")))
            else:
                stats["misses"] += 1
            continue
        pending.append(title)

    stats["network_titles"] = len(pending)
    for base in range(0, len(pending), 25):
        batch = pending[base:base + 25]
        params = {
            "action": "query", "format": "json", "formatversion": "2", "redirects": "1",
            "titles": "|".join(batch), "prop": "pageprops", "ppprop": "wikibase_item",
        }
        stats["wikipedia_requests"] += 1
        try:
            response = _http().post(
                _WIKIPEDIA_API_URL, data=params, timeout=(8, 35),
                headers={"User-Agent": "GameSourceHub/0.1.95 identity-exact/1.0"},
            )
            response.raise_for_status()
            payload = response.json() or {}
        except Exception as exc:
            stats["errors"] += 1
            if diagnostics is not None:
                try:
                    diagnostics.emit("wikidata_exact_lookup", status="wikipedia_error", error=str(exc)[:240], batch=len(batch))
                except Exception:
                    pass
            continue

        query = payload.get("query") if isinstance(payload, dict) else {}
        query = query if isinstance(query, dict) else {}
        aliases: dict[str, str] = {}
        for row in list(query.get("normalized") or []) + list(query.get("redirects") or []):
            if isinstance(row, dict) and row.get("from") and row.get("to"):
                aliases[str(row["from"])] = str(row["to"])
        pages = query.get("pages") or []
        page_by_title: dict[str, dict[str, Any]] = {}
        for page in pages if isinstance(pages, list) else []:
            if isinstance(page, dict) and not page.get("missing") and page.get("title"):
                page_by_title[str(page["title"])] = page

        def resolve_title(title: str) -> str:
            current = title
            visited: set[str] = set()
            while current in aliases and current not in visited:
                visited.add(current)
                current = aliases[current]
            if current in page_by_title:
                return current
            folded = current.casefold()
            for candidate in page_by_title:
                if candidate.casefold() == folded:
                    return candidate
            return current

        requested_qids: dict[str, tuple[str | None, str | None]] = {}
        qids: list[str] = []
        for requested in batch:
            final_title = resolve_title(requested)
            page = page_by_title.get(final_title)
            pageprops = page.get("pageprops") if isinstance(page, dict) else {}
            qid = str((pageprops or {}).get("wikibase_item") or "").strip() or None
            requested_qids[requested] = (final_title if page else None, qid)
            if qid and qid not in qids:
                qids.append(qid)

        entities: dict[str, Any] = {}
        if qids:
            stats["wikidata_requests"] += 1
            try:
                response = _http().post(
                    _WIKIDATA_API_URL,
                    data={"action": "wbgetentities", "format": "json", "ids": "|".join(qids), "props": "claims"},
                    timeout=(8, 35), headers={"User-Agent": "GameSourceHub/0.1.95 identity-exact/1.0"},
                )
                response.raise_for_status()
                entities = (response.json() or {}).get("entities") or {}
            except Exception as exc:
                stats["errors"] += 1
                if diagnostics is not None:
                    try:
                        diagnostics.emit("wikidata_exact_lookup", status="wikidata_error", error=str(exc)[:240], batch=len(qids))
                    except Exception:
                        pass

        for requested in batch:
            key = _pcgw_cache_key(requested)
            page_title, qid = requested_qids.get(requested, (None, None))
            entity = entities.get(qid) if qid and isinstance(entities, dict) else None
            ids: dict[str, str] = {}
            if isinstance(entity, dict) and not entity.get("missing"):
                steam_values = _wikidata_claim_values(entity, "P1733")
                igdb_values = _wikidata_claim_values(entity, "P9043")
                if len(steam_values) == 1 and steam_values[0].isdigit():
                    ids["steam_appid"] = steam_values[0]
                if len(igdb_values) == 1 and igdb_values[0].isdigit():
                    ids["igdb_id"] = igdb_values[0]
            previous = cache.get(key)
            cache[key] = {
                "checked_at": now, "page_title": page_title, "qid": qid, "ids": ids,
                "normalizer_version": _LOOKUP_NORMALIZER_VERSION,
            }
            if not ids:
                cache[key]["negative_checks"] = _next_bridge_negative_checks(previous)
            if ids:
                out[key] = ids
                stats["resolved"] += 1
                stats["steam"] += int(bool(ids.get("steam_appid")))
                stats["igdb"] += int(bool(ids.get("igdb_id")))
                status = "exact_redirect" if page_title and page_title.casefold() != requested.casefold() else "exact"
            else:
                stats["misses"] += 1
                status = "miss"
            if diagnostics is not None:
                try:
                    diagnostics.emit(
                        "wikidata_exact_lookup", status=status, title=requested,
                        page_title=page_title, qid=qid, ids=ids,
                    )
                except Exception:
                    pass
        if progress_cb is not None:
            try:
                progress_cb({
                    "phase": "wikidata_exact", "current": min(base + len(batch), len(pending)),
                    "total": len(pending), "matches": stats["resolved"],
                    "detail": f"Wikidata exact: {min(base + len(batch), len(pending))}/{len(pending)}",
                })
            except Exception:
                pass

    try:
        _write_json_atomic(_cfg("_WIKIDATA_TITLE_CACHE", _WIKIDATA_TITLE_CACHE), cache)
    except Exception:
        pass
    return out, stats

def _provider_exact_anchor_key(value: str) -> str:
    """Provider-query key that preserves punctuation significant to exact-name lookup.

    The normal identity key intentionally folds punctuation/connectors so release spellings
    coalesce.  Deterministic provider discovery must not do that: ``Hood Outlaws Legends``
    and ``Hood: Outlaws & Legends`` are the same identity key but different exact IGDB
    query anchors.  Keep Unicode punctuation and connectors, normalising only compatibility
    forms/case/whitespace.
    """
    text = unicodedata.normalize("NFKC", str(value or ""))
    return _SPACE.sub(" ", text).strip().casefold()


def _wikidata_search_exact_title_bindings(
    titles: list[str], *, force_refresh: bool = False, progress_cb=None, diagnostics=None,
) -> tuple[dict[str, dict[str, str]], dict[str, Any]]:
    """Use Wikidata search for candidate generation, accepting exact labels/aliases only.

    Unlike ``_wikidata_exact_title_bindings`` this can discover an entity whose English
    Wikipedia page uses a disambiguated/different title. The search result itself is
    never trusted fuzzily: one and only one QID must expose a label or matched alias
    whose provider-equivalence key is exactly the requested title key. Claims are then
    accepted with the same unique-value P1733/P9043 rules as the exact-page bridge.
    """
    stats = {
        "requested": 0, "cache_hits": 0, "network_titles": 0, "resolved": 0,
        "steam": 0, "igdb": 0, "misses": 0, "ambiguous": 0,
        "search_requests": 0, "entity_requests": 0, "errors": 0,
        "rate_limited": 0, "circuit_open": 0, "skipped_due_throttle": 0,
        "cooldown_active": 0, "cooldown_seconds_remaining": 0,
        "cooldown_started": 0,
    }
    cache = _read_json(_cfg("_WIKIDATA_SEARCH_CACHE", _WIKIDATA_SEARCH_CACHE)) or {}
    if not isinstance(cache, dict):
        cache = {}
    now = _time().time()
    out: dict[str, dict[str, str]] = {}
    pending: list[str] = []
    seen: set[str] = set()
    for raw in titles:
        title = str(raw or "").strip()
        key = _pcgw_cache_key(title)
        if not key or key in seen:
            continue
        seen.add(key)
        stats["requested"] += 1
        row = cache.get(key) if isinstance(cache.get(key), dict) else None
        ttl = _WIKIDATA_TITLE_CACHE_TTL if (row or {}).get("ids") else _negative_ttl(_PCGW_MISS_CACHE_TTL, row)
        fresh = bool(row and not force_refresh and now - float(row.get("checked_at") or 0) < ttl)
        if fresh and int(row.get("normalizer_version") or 0) == _LOOKUP_NORMALIZER_VERSION:
            stats["cache_hits"] += 1
            ids = row.get("ids") if isinstance(row.get("ids"), dict) else {}
            ids = {str(k): str(v) for k, v in ids.items() if k in {"steam_appid", "igdb_id"} and v}
            if ids:
                out[key] = ids
                stats["resolved"] += 1
                stats["steam"] += int(bool(ids.get("steam_appid")))
                stats["igdb"] += int(bool(ids.get("igdb_id")))
            else:
                stats["ambiguous"] += int(str(row.get("status") or "") == "ambiguous")
                stats["misses"] += int(str(row.get("status") or "") != "ambiguous")
            continue
        pending.append(title)

    # v58: Wikidata throttling is global, not title-specific.  Persist a short
    # provider cooldown so every incremental source rebuild does not immediately
    # launch another doomed 429 wave.  A cooldown is never a negative title cache:
    # pending titles remain eligible automatically once it expires.
    provider_state = _read_json(_wikidata_search_state_path()) or {}
    if not isinstance(provider_state, dict):
        provider_state = {}
    try:
        cooldown_until = float(provider_state.get("cooldown_until") or 0)
    except (TypeError, ValueError):
        cooldown_until = 0.0
    if pending and cooldown_until > now:
        stats["network_titles"] = 0
        stats["circuit_open"] = 1
        stats["cooldown_active"] = 1
        stats["skipped_due_throttle"] = len(pending)
        stats["cooldown_seconds_remaining"] = max(1, int(cooldown_until - now))
        if diagnostics is not None:
            try:
                diagnostics.emit(
                    "wikidata_search_exact_lookup", status="cooldown_active",
                    skipped=len(pending), remaining_seconds=stats["cooldown_seconds_remaining"],
                )
            except Exception:
                pass
        return out, stats

    stats["network_titles"] = len(pending)
    exact_qids: dict[str, str] = {}

    def search_one(title: str) -> tuple[str, str | None, str, str | None]:
        query_key = _provider_equivalent_title_key(title)
        if not query_key:
            return title, None, "miss", None
        try:
            response = _http().post(
                _WIKIDATA_API_URL,
                data={
                    "action": "wbsearchentities", "format": "json", "language": "en",
                    "uselang": "en", "type": "item", "limit": "12", "search": title,
                },
                timeout=(8, 35), headers={"User-Agent": "GameSourceHub/0.1.95 identity-exact-search/1.0"},
            )
            status_code = int(getattr(response, "status_code", 0) or 0)
            if status_code == 429:
                retry_after = str((getattr(response, "headers", {}) or {}).get("Retry-After") or "").strip()
                detail = "HTTP 429" + (f"; Retry-After={retry_after}" if retry_after else "")
                return title, None, "rate_limited", detail
            response.raise_for_status()
            payload = response.json() or {}
        except Exception as exc:
            return title, None, "error", str(exc)[:240]
        qids: set[str] = set()
        for row in payload.get("search") or []:
            if not isinstance(row, dict):
                continue
            candidate_texts = [str(row.get("label") or "").strip()]
            match = row.get("match") if isinstance(row.get("match"), dict) else {}
            match_text = str((match or {}).get("text") or "").strip()
            if match_text:
                candidate_texts.append(match_text)
            # Some Wikibase versions expose aliases in a dedicated list.
            candidate_texts.extend(str(x).strip() for x in (row.get("aliases") or []) if str(x).strip())
            if not any(_provider_equivalent_title_key(value) == query_key for value in candidate_texts if value):
                continue
            qid = str(row.get("id") or "").strip()
            if qid.startswith("Q") and qid[1:].isdigit():
                qids.add(qid)
        if len(qids) == 1:
            return title, next(iter(qids)), "exact_search", None
        if len(qids) > 1:
            return title, None, "ambiguous", None
        return title, None, "miss", None

    workers = max(1, min(6, len(pending)))
    searched = 0
    results: list[tuple[str, str | None, str, str | None]] = []
    # Wikidata can globally throttle this endpoint.  The previous implementation
    # queued the complete residual set before seeing the first 429, turning one
    # provider outage into hundreds of doomed requests.  Work in bounded waves and
    # open a per-run circuit as soon as a wave demonstrates provider throttling.
    if pending:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="gsh-wikidata-exact") as pool:
            for base in range(0, len(pending), workers):
                batch = pending[base:base + workers]
                futures = {pool.submit(search_one, title): title for title in batch}
                batch_results: list[tuple[str, str | None, str, str | None]] = []
                for future in as_completed(futures):
                    try:
                        batch_results.append(future.result())
                    except Exception as exc:
                        batch_results.append((futures[future], None, "error", str(exc)[:240]))
                results.extend(batch_results)
                stats["search_requests"] += len(batch)
                throttled = sum(1 for _title, _qid, status, _error in batch_results if status == "rate_limited")
                threshold = 1 if len(batch) == 1 else max(2, (len(batch) + 1) // 2)
                if throttled >= threshold:
                    stats["circuit_open"] = 1
                    stats["skipped_due_throttle"] = max(0, len(pending) - (base + len(batch)))
                    # Respect a numeric Retry-After when it is longer than the safe
                    # default.  The server sometimes omits it, hence the 30 min floor.
                    retry_seconds = 0
                    for _title, _qid, status, error in batch_results:
                        if status != "rate_limited":
                            continue
                        match = re.search(r"Retry-After=(\d+)", str(error or ""), re.I)
                        if match:
                            retry_seconds = max(retry_seconds, int(match.group(1)))
                    cooldown_seconds = max(_cfg("_WIKIDATA_SEARCH_COOLDOWN_SECONDS", _WIKIDATA_SEARCH_COOLDOWN_SECONDS), retry_seconds)
                    stats["cooldown_started"] = 1
                    stats["cooldown_seconds_remaining"] = cooldown_seconds
                    try:
                        _write_json_atomic(_wikidata_search_state_path(), {
                            "cooldown_until": _time().time() + cooldown_seconds,
                            "started_at": _time().time(),
                            "reason": "http_429",
                            "retry_after_seconds": retry_seconds or None,
                        })
                    except Exception:
                        pass
                    if diagnostics is not None:
                        try:
                            diagnostics.emit(
                                "wikidata_search_exact_lookup", status="circuit_open",
                                attempted=int(stats["search_requests"]), throttled=throttled,
                                skipped=int(stats["skipped_due_throttle"]),
                            )
                        except Exception:
                            pass
                    break
    for title, qid, status, error in results:
        searched += 1
        key = _pcgw_cache_key(title)
        if qid:
            exact_qids[title] = qid
        elif status == "ambiguous":
            stats["ambiguous"] += 1
            cache[key] = {
                "checked_at": now, "status": "ambiguous", "ids": {},
                "normalizer_version": _LOOKUP_NORMALIZER_VERSION,
                "negative_checks": _next_bridge_negative_checks(cache.get(key)),
            }
        elif status == "rate_limited":
            stats["rate_limited"] += 1
            stats["errors"] += 1
            # Never negative-cache throttling: a later pass must be able to retry.
            if diagnostics is not None:
                try:
                    diagnostics.emit("wikidata_search_exact_lookup", status="rate_limited", title=title, error=error)
                except Exception:
                    pass
        elif status == "error":
            stats["errors"] += 1
            # Do not negative-cache transport/server errors.
            if diagnostics is not None:
                try:
                    diagnostics.emit("wikidata_search_exact_lookup", status="error", title=title, error=error)
                except Exception:
                    pass
        else:
            stats["misses"] += 1
            cache[key] = {
                "checked_at": now, "status": "miss", "ids": {},
                "normalizer_version": _LOOKUP_NORMALIZER_VERSION,
                "negative_checks": _next_bridge_negative_checks(cache.get(key)),
            }
        if progress_cb is not None:
            try:
                progress_cb({
                    "phase": "wikidata_exact_search", "current": searched,
                    "total": len(pending), "matches": len(exact_qids),
                    "detail": f"Wikidata label exact: {searched}/{len(pending)}",
                })
            except Exception:
                pass

    entities: dict[str, Any] = {}
    unique_qids = list(dict.fromkeys(exact_qids.values()))
    for base in range(0, len(unique_qids), 50):
        batch = unique_qids[base:base + 50]
        stats["entity_requests"] += 1
        try:
            response = _http().post(
                _WIKIDATA_API_URL,
                data={"action": "wbgetentities", "format": "json", "ids": "|".join(batch), "props": "claims"},
                timeout=(8, 35), headers={"User-Agent": "GameSourceHub/0.1.95 identity-exact-search/1.0"},
            )
            response.raise_for_status()
            payload = response.json() or {}
            chunk = payload.get("entities") if isinstance(payload, dict) else {}
            if isinstance(chunk, dict):
                entities.update(chunk)
        except Exception as exc:
            stats["errors"] += 1
            if diagnostics is not None:
                try:
                    diagnostics.emit("wikidata_search_exact_lookup", status="entity_error", error=str(exc)[:240], batch=len(batch))
                except Exception:
                    pass

    for title, qid in exact_qids.items():
        key = _pcgw_cache_key(title)
        entity = entities.get(qid) if isinstance(entities, dict) else None
        ids: dict[str, str] = {}
        if isinstance(entity, dict) and not entity.get("missing"):
            steam_values = _wikidata_claim_values(entity, "P1733")
            igdb_values = _wikidata_claim_values(entity, "P9043")
            if len(steam_values) == 1 and steam_values[0].isdigit():
                ids["steam_appid"] = steam_values[0]
            if len(igdb_values) == 1 and igdb_values[0].isdigit():
                ids["igdb_id"] = igdb_values[0]
        previous = cache.get(key)
        cache[key] = {
            "checked_at": now, "status": "exact_search" if ids else "exact_without_supported_ids",
            "qid": qid, "ids": ids, "normalizer_version": _LOOKUP_NORMALIZER_VERSION,
        }
        if not ids:
            cache[key]["negative_checks"] = _next_bridge_negative_checks(previous)
        if ids:
            out[key] = ids
            stats["resolved"] += 1
            stats["steam"] += int(bool(ids.get("steam_appid")))
            stats["igdb"] += int(bool(ids.get("igdb_id")))
        else:
            stats["misses"] += 1
        if diagnostics is not None:
            try:
                diagnostics.emit("wikidata_search_exact_lookup", status="exact" if ids else "no_supported_ids", title=title, qid=qid, ids=ids)
            except Exception:
                pass

    try:
        _write_json_atomic(_cfg("_WIKIDATA_SEARCH_CACHE", _WIKIDATA_SEARCH_CACHE), cache)
    except Exception:
        pass
    return out, stats


def _steam_modern_app_rows(api_key: str) -> list[dict[str, Any]]:
    """Fetch the current Valve games-only app list through IStoreService.

    Steam deprecated the old no-key ISteamApps/GetAppList endpoint because it no
    longer scales to the catalogue. The replacement is paginated and requires any
    Steam Web API key. We request games only, which also avoids demo/tool/DLC title
    collisions that make exact matching unnecessarily ambiguous.
    """
    rows: list[dict[str, Any]] = []
    last_appid = 0
    pages = 0
    while pages < 20:
        request_data = {
            "max_results": 50000,
            "include_games": True,
            "include_dlc": False,
            "include_software": False,
            "include_videos": False,
            "include_hardware": False,
        }
        if last_appid:
            request_data["last_appid"] = last_appid
        params = {"key": api_key, "input_json": json.dumps(request_data, separators=(",", ":"))}
        r = _http().get(
            _STEAM_STORE_APPS_URL, params=params, timeout=(8, 45),
            headers={"User-Agent": "GameSourceHub/0.1.104 identity-index"},
        )
        r.raise_for_status()
        payload = r.json() or {}
        response = payload.get("response") or {}
        page = list(response.get("apps") or [])
        for item in page:
            if not isinstance(item, dict):
                continue
            appid = item.get("appid")
            name = str(item.get("name") or "").strip()
            if appid and name:
                rows.append({"appid": appid, "name": name})
        pages += 1
        if not response.get("have_more_results"):
            break
        next_last = int(response.get("last_appid") or (page[-1].get("appid") if page else 0) or 0)
        if not next_last or next_last == last_appid:
            break
        last_appid = next_last
    return rows


def _steam_app_rows(*, force_refresh: bool = False) -> tuple[list[dict[str, Any]], str]:
    """Return the global Steam application list, using a durable 24h cache.

    A stale cache is deliberately kept as last-good data when Steam is unavailable.
    This turns a 20k-game identity pass into one bulk HTTP request rather than one
    request per title and avoids hammering the Store API.
    """
    cache_path = Path(_cfg("_STEAM_APPS_CACHE", _STEAM_APPS_CACHE))
    cached = _read_json(cache_path)
    cache_age = None
    try:
        cache_age = max(0.0, _time().time() - cache_path.stat().st_mtime)
    except Exception:
        pass
    if cached and not force_refresh and cache_age is not None and cache_age < _STEAM_CACHE_TTL:
        return list(cached.get("apps") or []), str(cached.get("source") or "cache") + ":cache"
    api_key = _steam_web_api_key()
    if api_key:
        try:
            apps = _steam_modern_app_rows(api_key)
            if apps:
                _write_json_atomic(cache_path, {"fetched_at": _time().time(), "source": "istoreservice", "apps": apps})
                return apps, "istoreservice"
        except Exception:
            # Keep the old/stale cache as last-good data and still allow IGDB to fill
            # identity. A Steam outage must not make the whole reindex fail.
            pass
    try:
        response = _http().get(_STEAM_APPS_URL, timeout=(8, 75), headers={"User-Agent": "GameSourceHub/0.1.72 identity-index"})
        response.raise_for_status()
        payload = response.json()
        apps = list(((payload or {}).get("applist") or {}).get("apps") or [])
        if apps:
            _write_json_atomic(cache_path, {"fetched_at": _time().time(), "source": "legacy-public", "apps": apps})
            return apps, "legacy-public"
    except Exception:
        pass
    if cached:
        return list(cached.get("apps") or []), str(cached.get("source") or "unknown") + ":stale-cache"
    return [], "unavailable"


def _steam_exact_index(rows: list[dict[str, Any]]) -> dict[str, int]:
    candidates: dict[str, set[int]] = defaultdict(set)
    for row in rows:
        try:
            appid = int(row.get("appid") or 0)
        except (TypeError, ValueError):
            continue
        name = str(row.get("name") or "").strip()
        if not appid or not name:
            continue
        keys = set(_strict_title_match_keys(name))
        norm = lookup_normalized_title(name)
        if norm:
            keys.add(norm)
        # Comparison-only plural/roman folding lets e.g. “20 Minute Till Dawn” find
        # Steam's “20 Minutes Till Dawn” without making broad edition aliases part of
        # the global exact index.
        for key in list(keys):
            connector = _connector_equivalent_norm(key)
            if connector:
                keys.add(connector)
                keys.add(_numeric_equivalent_norm(connector))
            singular = _singular_equivalent_norm(key)
            if singular:
                keys.add(singular)
                keys.add(_numeric_equivalent_norm(singular))
                singular_connector = _connector_equivalent_norm(singular)
                if singular_connector:
                    keys.add(singular_connector)
                    keys.add(_numeric_equivalent_norm(singular_connector))
        for key in keys:
            if key:
                candidates[key].add(appid)
    return {name: next(iter(ids)) for name, ids in candidates.items() if len(ids) == 1}



def _steam_store_search_exact_bindings(
    titles: list[str], *, force_refresh: bool = False, progress_cb=None, diagnostics=None,
) -> tuple[dict[str, dict[str, str]], dict[str, Any]]:
    """Resolve residual titles through Steam Store search with exact acceptance only.

    Valve's bulk app lists are fast, but renamed/delisted/recent products can be absent
    from a stale or legacy snapshot. Store search is therefore used only as a residual
    fallback. Search ranking is *not* trusted: a result must share one of the strict
    normalized title keys with the requested candidate, and all exact hits must converge
    on one AppID. Misses are cached briefly; transport errors are never negative-cached.
    """
    stats = {
        "requested": 0, "cache_hits": 0, "network_titles": 0, "resolved": 0,
        "misses": 0, "ambiguous": 0, "errors": 0,
    }
    cache = _read_json(_cfg("_STEAM_STORE_SEARCH_CACHE", _STEAM_STORE_SEARCH_CACHE)) or {}
    if not isinstance(cache, dict):
        cache = {}
    now = _time().time()
    out: dict[str, dict[str, str]] = {}
    pending: list[str] = []
    seen: set[str] = set()

    for raw in titles:
        title = str(raw or "").strip()
        key = _pcgw_cache_key(title)
        if not key or key in seen:
            continue
        seen.add(key)
        stats["requested"] += 1
        row = cache.get(key) if isinstance(cache.get(key), dict) else None
        has_id = bool((row or {}).get("steam_appid"))
        ttl = _STEAM_STORE_SEARCH_TTL if has_id else _negative_ttl(_STEAM_STORE_SEARCH_MISS_TTL, row)
        fresh = bool(
            row and not force_refresh
            and int(row.get("normalizer_version") or 0) == _LOOKUP_NORMALIZER_VERSION
            and now - float(row.get("checked_at") or 0) < ttl
        )
        if fresh:
            stats["cache_hits"] += 1
            appid = str(row.get("steam_appid") or "").strip()
            if appid.isdigit():
                out[key] = {"steam_appid": appid}
                stats["resolved"] += 1
            else:
                stats["ambiguous"] += int(str(row.get("status") or "") == "ambiguous")
                stats["misses"] += int(str(row.get("status") or "") != "ambiguous")
            continue
        pending.append(title)

    stats["network_titles"] = len(pending)

    def exact_keys(value: str) -> set[str]:
        keys = set(_strict_title_match_keys(value))
        norm = lookup_normalized_title(value)
        if norm:
            keys.add(norm)
        equiv = _provider_equivalent_title_key(value)
        if equiv:
            keys.add(equiv)
        return {x for x in keys if x}

    def search_one(title: str) -> tuple[str, str | None, str, str | None]:
        requested_keys = exact_keys(title)
        if not requested_keys:
            return title, None, "miss", None
        try:
            response = _http().get(
                _STEAM_STORE_SEARCH_URL,
                params={"term": title, "l": "english", "cc": "US"},
                timeout=(6, 20),
                headers={"User-Agent": "GameSourceHub/0.1.101 steam-store-exact/1.0"},
            )
            response.raise_for_status()
            payload = response.json() or {}
        except Exception as exc:
            return title, None, "error", str(exc)[:240]

        appids: set[str] = set()
        for item in payload.get("items") or []:
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("type") or "app").casefold()
            if item_type not in {"app", "game"}:
                continue
            name = str(item.get("name") or "").strip()
            try:
                appid = str(int(item.get("id") or item.get("appid") or 0))
            except (TypeError, ValueError):
                continue
            if appid == "0" or not name:
                continue
            if requested_keys.intersection(exact_keys(name)):
                appids.add(appid)
        if len(appids) == 1:
            return title, next(iter(appids)), "exact", None
        if len(appids) > 1:
            return title, None, "ambiguous", None
        return title, None, "miss", None

    workers = max(1, min(6, len(pending)))
    if workers == 1:
        results = [search_one(title) for title in pending]
    else:
        results = []
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="gsh-steam-store-exact") as pool:
            futures = {pool.submit(search_one, title): title for title in pending}
            for future in as_completed(futures):
                try:
                    results.append(future.result())
                except Exception as exc:
                    results.append((futures[future], None, "error", str(exc)[:240]))

    done = 0
    for title, appid, status, error in results:
        done += 1
        key = _pcgw_cache_key(title)
        if appid:
            out[key] = {"steam_appid": appid}
            stats["resolved"] += 1
            cache[key] = {
                "checked_at": now, "status": "exact", "steam_appid": appid,
                "normalizer_version": _LOOKUP_NORMALIZER_VERSION,
            }
        elif status == "ambiguous":
            stats["ambiguous"] += 1
            cache[key] = {
                "checked_at": now, "status": "ambiguous", "steam_appid": "",
                "normalizer_version": _LOOKUP_NORMALIZER_VERSION,
                "negative_checks": _next_negative_checks(cache.get(key)),
            }
        elif status == "error":
            stats["errors"] += 1
            if diagnostics is not None:
                try:
                    diagnostics.emit("steam_store_exact_lookup", status="error", title=title, error=error)
                except Exception:
                    pass
        else:
            stats["misses"] += 1
            cache[key] = {
                "checked_at": now, "status": "miss", "steam_appid": "",
                "normalizer_version": _LOOKUP_NORMALIZER_VERSION,
                "negative_checks": _next_negative_checks(cache.get(key)),
            }

        if progress_cb is not None:
            try:
                progress_cb({
                    "phase": "steam_store_exact", "current": done, "total": len(pending),
                    "matches": stats["resolved"],
                    "detail": f"Steam Store exact: {done}/{len(pending)}",
                })
            except Exception:
                pass

    try:
        _write_json_atomic(_cfg("_STEAM_STORE_SEARCH_CACHE", _STEAM_STORE_SEARCH_CACHE), cache)
    except Exception:
        pass
    return out, stats


def _igdb_credentials() -> tuple[str | None, str | None]:
    # Environment variables are preferred for secrets; app_config allows a local-only
    # deployment to configure them without rebuilding the container.
    client_id = str(os.getenv("GSH_IGDB_CLIENT_ID") or db.get_app_config("identity.igdb_client_id", "") or "").strip()
    client_secret = str(os.getenv("GSH_IGDB_CLIENT_SECRET") or db.get_app_config("identity.igdb_client_secret", "") or "").strip()
    return (client_id or None, client_secret or None)


def _igdb_access_token(client_id: str, client_secret: str) -> str | None:
    if _IGDB_TOKEN.get("token") and float(_IGDB_TOKEN.get("expires_at") or 0) > _time().time() + 60:
        return str(_IGDB_TOKEN["token"])
    try:
        r = _http().post(
            "https://id.twitch.tv/oauth2/token",
            params={"client_id": client_id, "client_secret": client_secret, "grant_type": "client_credentials"},
            timeout=(8, 20),
            headers={"User-Agent": "GameSourceHub/0.1.72"},
        )
        r.raise_for_status()
        data = r.json()
        token = str(data.get("access_token") or "").strip()
        if token:
            _IGDB_TOKEN["token"] = token
            _IGDB_TOKEN["expires_at"] = _time().time() + max(300, int(data.get("expires_in") or 3600))
            return token
    except Exception:
        return None
    return None


def _igdb_rate_wait() -> None:
    """Globally pace IGDB requests while still allowing concurrent network waits.

    IGDB's normal application limit is four requests/second.  A 3.2 rps default leaves
    headroom for retries/provider probes while three title-search workers overlap TLS
    and response latency.  This turns the old strictly-serial 10-title multiquery loop
    into a bounded pipeline without hammering the provider.
    """
    global _IGDB_RATE_NEXT_AT
    if os.getenv("PYTEST_CURRENT_TEST") and "GSH_IGDB_MAX_RPS" not in os.environ:
        return
    try:
        rps = max(0.5, min(float(os.getenv("GSH_IGDB_MAX_RPS", "3.2") or 3.2), 3.8))
    except Exception:
        rps = 3.2
    interval = 1.0 / rps
    with _IGDB_RATE_LOCK:
        now = time.monotonic()
        slot = _igdb_shared_slot(now, interval, _IGDB_RATE_NEXT_AT)
        if slot is None:
            wait = max(0.0, _IGDB_RATE_NEXT_AT - now)
            if wait:
                _time().sleep(wait)
            _IGDB_RATE_NEXT_AT = max(_IGDB_RATE_NEXT_AT, time.monotonic()) + interval
            return
        wait = max(0.0, slot - now)
        if wait:
            _time().sleep(wait)
        _IGDB_RATE_NEXT_AT = slot + interval


# 0.1.445: the PC rebuild runs in a child process while console enrichment, rankings and
# manual lookups stay in the server. Each process paced itself at 3.2 requests/s, about
# 6.4 together against IGDB's 4/s: the next free slot is shared through a small file.
_IGDB_RATE_FILE = ".igdb-rate"
# CLOCK_MONOTONIC is the same for every process of the machine but restarts at boot: a
# slot further ahead than this comes from an earlier boot and is ignored.
_IGDB_RATE_MAX_AHEAD = 10.0


def _igdb_shared_slot(now: float, interval: float, local_next: float) -> float | None:
    """Reserve the next IGDB request slot shared by every process of this installation.

    Returns the monotonic time this request may start at, or ``None`` when the shared
    file cannot be used (unwritable folder, no ``flock``, ``GSH_IGDB_SHARED_RATE=0``): the
    caller then paces this process alone, as before 0.1.445."""
    if os.getenv("GSH_IGDB_SHARED_RATE", "1").strip().casefold() in {"0", "false", "no", "off"}:
        return None
    try:
        import fcntl
        folder = Path(_CACHE_DIR)
        folder.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(folder / _IGDB_RATE_FILE), os.O_RDWR | os.O_CREAT, 0o600)
    except Exception:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            shared = float(os.pread(fd, 64, 0).decode("ascii", "replace").strip() or 0)
        except ValueError:
            shared = 0.0
        if not (shared <= now + _IGDB_RATE_MAX_AHEAD):  # also NaN
            shared = 0.0
        slot = max(now, float(local_next), shared)
        text = f"{slot + interval:.6f}".encode("ascii")
        os.ftruncate(fd, 0)
        os.pwrite(fd, text, 0)
        return slot
    except Exception:
        return None
    finally:
        os.close(fd)  # closing the descriptor releases the flock


def _igdb_post_with_retry(url: str, *, data: bytes, headers: dict[str, str], timeout: tuple[int, int], stats: dict[str, Any] | None = None):
    """POST to IGDB with bounded retries for transient throttling/network errors.

    401/403 remain terminal credential errors. 429 and 5xx use Retry-After when
    present, otherwise exponential backoff. A failed request is never converted to a
    cached title miss.
    """
    retries = max(0, min(int(os.getenv("GSH_IGDB_HTTP_RETRIES", "4") or 4), 8))
    base_delay = max(0.15, min(float(os.getenv("GSH_IGDB_RETRY_BACKOFF", "0.8") or 0.8), 10.0))
    last_exc = None
    for attempt in range(retries + 1):
        try:
            _igdb_rate_wait()
            response = _http().post(url, data=data, headers=headers, timeout=timeout)
            if stats is not None:
                stats["requests"] = int(stats.get("requests") or 0) + 1
            if response.status_code in {401, 403}:
                if stats is not None:
                    stats["auth_errors"] = int(stats.get("auth_errors") or 0) + 1
                return response
            if response.status_code == 429 or 500 <= response.status_code < 600:
                if stats is not None:
                    stats["retries"] = int(stats.get("retries") or 0) + (1 if attempt < retries else 0)
                    if response.status_code == 429:
                        stats["rate_limited"] = int(stats.get("rate_limited") or 0) + 1
                if attempt >= retries:
                    return response
                retry_after = 0.0
                try:
                    retry_after = float(response.headers.get("Retry-After") or 0)
                except Exception:
                    retry_after = 0.0
                _time().sleep(max(retry_after, min(12.0, base_delay * (2 ** attempt))))
                continue
            return response
        except requests.RequestException as exc:
            last_exc = exc
            if stats is not None:
                stats["network_errors"] = int(stats.get("network_errors") or 0) + 1
                stats["retries"] = int(stats.get("retries") or 0) + (1 if attempt < retries else 0)
            if attempt >= retries:
                break
            _time().sleep(min(12.0, base_delay * (2 ** attempt)))
    if last_exc is not None:
        raise last_exc
    return None


def _igdb_external_source_id(source_name: str, *, client_id: str, token: str) -> int | None:
    """Resolve the modern IGDB ``external_game_source`` id by name.

    IGDB deprecated ``external_games.category`` in favour of the
    ``external_game_source`` reference.  The numeric ids of the new endpoint are not
    guaranteed to mirror the legacy enum, so discover them once per process instead
    of hard-coding a fragile value.
    """
    key = str(source_name or "").strip().casefold()
    if not key:
        return None
    with _IGDB_SOURCE_LOCK:
        if key in _IGDB_EXTERNAL_SOURCE_IDS:
            return _IGDB_EXTERNAL_SOURCE_IDS[key]
    headers = {"Client-ID": client_id, "Authorization": f"Bearer {token}", "Accept": "application/json"}
    stats: dict[str, Any] = {}
    try:
        r = _cfg("_igdb_post_with_retry", _igdb_post_with_retry)(
            "https://api.igdb.com/v4/external_game_sources",
            data=b"fields id,name; limit 500;", headers=headers, timeout=(8, 30), stats=stats,
        )
        if r is None or r.status_code >= 400:
            return None
        rows = [x for x in (r.json() or []) if isinstance(x, dict)]
    except Exception:
        return None
    aliases = {
        "steam": {"steam"},
        "gog": {"gog", "gog.com"},
        "epic": {"epic", "epic games", "epic games store", "epic game store"},
    }
    accepted = aliases.get(key, {key})
    found = None
    for row in rows:
        name = str(row.get("name") or "").strip().casefold()
        if name in accepted:
            try:
                found = int(row.get("id") or 0)
            except (TypeError, ValueError):
                found = None
            if found:
                break
    if found:
        with _IGDB_SOURCE_LOCK:
            _IGDB_EXTERNAL_SOURCE_IDS[key] = found
    return found


def _igdb_from_external_uids(values: list[str], *, category: int, source_name: str) -> dict[str, str]:
    """Resolve external store ids to IGDB game ids in bounded batches.

    Prefer IGDB's current ``external_game_source`` relation and fall back to the
    deprecated ``category`` enum only when source discovery is unavailable. Using
    source ids avoids title guessing whenever a scraper already provides a store id.
    """

    client_id, secret = _cfg("_igdb_credentials", _igdb_credentials)()
    if not client_id or not secret or not values:
        return {}
    token = _cfg("_igdb_access_token", _igdb_access_token)(client_id, secret)
    if not token:
        return {}
    modern_source_id = _igdb_external_source_id(source_name, client_id=client_id, token=token)
    out: dict[str, str] = {}
    headers = {"Client-ID": client_id, "Authorization": f"Bearer {token}", "Accept": "application/json"}
    unique = list(dict.fromkeys(str(x).strip() for x in values if str(x).strip()))
    request_stats: dict[str, Any] = {}
    for offset in range(0, len(unique), 100):
        chunk = unique[offset:offset + 100]
        quoted = ",".join(json.dumps(x) for x in chunk)
        filters = []
        if modern_source_id:
            filters.append(("external_game_source", modern_source_id))
        filters.append(("category", int(category)))
        batch_ok = False
        for field, source_id in filters:
            query = f"fields uid,game,{field}; where {field} = {int(source_id)} & uid = ({quoted}); limit 500;"
            try:
                r = _cfg("_igdb_post_with_retry", _igdb_post_with_retry)(
                    "https://api.igdb.com/v4/external_games",
                    data=query.encode("utf-8"), headers=headers, timeout=(8, 30), stats=request_stats,
                )
                if r is None or r.status_code in {401, 403} or r.status_code == 429 or r.status_code >= 500:
                    continue
                if r.status_code >= 400:
                    continue
                rows = r.json() or []
                for row in rows:
                    uid = str(row.get("uid") or "").strip()
                    game = str(row.get("game") or "").strip()
                    if uid and game.isdigit():
                        out.setdefault(uid, game)
                batch_ok = True
                break
            except Exception:
                continue
        if not batch_ok:
            break
    return out


def _igdb_from_steam(appids: list[str]) -> dict[str, str]:
    return _igdb_from_external_uids([str(x) for x in appids if str(x).isdigit()], category=1, source_name="steam")


def _igdb_from_gog(product_ids: list[str]) -> dict[str, str]:
    return _igdb_from_external_uids(product_ids, category=5, source_name="gog")


def _igdb_from_epic(epic_ids: list[str]) -> dict[str, str]:
    return _igdb_from_external_uids(epic_ids, category=26, source_name="epic")

def _igdb_steam_ids_for_games(game_ids: list[str]) -> dict[str, str]:
    """Return IGDB game id -> Steam AppID for already matched games.

    This lets IGDB repair Steam identity even when Valve's deprecated public bulk
    list is unavailable or ambiguous because of demos/tools with the same name.
    """
    return {gid: uids[0] for gid, uids in _igdb_steam_id_lists_for_games(game_ids).items() if uids}


def _igdb_release_years_for_games(game_ids: list[str]) -> dict[str, int]:
    """Return IGDB game id -> year of first release, for the games that have a date."""
    client_id, secret = _cfg("_igdb_credentials", _igdb_credentials)()
    unique = list(dict.fromkeys(str(x) for x in game_ids if str(x).isdigit()))
    if not client_id or not secret or not unique:
        return {}
    token = _cfg("_igdb_access_token", _igdb_access_token)(client_id, secret)
    if not token:
        return {}
    headers = {"Client-ID": client_id, "Authorization": f"Bearer {token}", "Accept": "application/json"}
    out: dict[str, int] = {}
    for offset in range(0, len(unique), 250):
        chunk = unique[offset:offset + 250]
        query = f"fields id,first_release_date; where id = ({','.join(chunk)}); limit 500;"
        try:
            r = _cfg("_igdb_post_with_retry", _igdb_post_with_retry)(
                "https://api.igdb.com/v4/games", data=query.encode("utf-8"), headers=headers, timeout=(8, 30), stats={},
            )
            if r is None or r.status_code != 200:
                break
            for row in r.json() or []:
                year = _igdb_row_year(row) if isinstance(row, dict) else None
                if year and str(row.get("id") or "").isdigit():
                    out[str(row["id"])] = year
        except Exception:
            break
    return out


def _igdb_steam_id_lists_for_games(game_ids: list[str]) -> dict[str, list[str]]:
    """Return IGDB game id -> every Steam AppID its record links to, in IGDB's order."""
    client_id, secret = _cfg("_igdb_credentials", _igdb_credentials)()
    unique = list(dict.fromkeys(str(x) for x in game_ids if str(x).isdigit()))
    if not client_id or not secret or not unique:
        return {}
    token = _cfg("_igdb_access_token", _igdb_access_token)(client_id, secret)
    if not token:
        return {}
    modern_source_id = _igdb_external_source_id("steam", client_id=client_id, token=token)
    headers = {"Client-ID": client_id, "Authorization": f"Bearer {token}", "Accept": "application/json"}
    out: dict[str, list[str]] = {}
    request_stats: dict[str, Any] = {}
    for offset in range(0, len(unique), 250):
        chunk = unique[offset:offset + 250]
        filters = []
        if modern_source_id:
            filters.append(("external_game_source", modern_source_id))
        filters.append(("category", 1))
        batch_ok = False
        for field, source_id in filters:
            query = f"fields uid,game,{field}; where {field} = {int(source_id)} & game = ({','.join(chunk)}); limit 500;"
            try:
                r = _cfg("_igdb_post_with_retry", _igdb_post_with_retry)(
                    "https://api.igdb.com/v4/external_games",
                    data=query.encode("utf-8"), headers=headers, timeout=(8, 30), stats=request_stats,
                )
                if r is None or r.status_code in {401, 403} or r.status_code == 429 or r.status_code >= 500:
                    continue
                if r.status_code >= 400:
                    continue
                for row in r.json() or []:
                    gid, uid = str(row.get("game") or ""), str(row.get("uid") or "")
                    if gid.isdigit() and uid.isdigit() and uid not in out.setdefault(gid, []):
                        out[gid].append(uid)
                batch_ok = True
                break
            except Exception:
                continue
        if not batch_ok:
            break
    return out


def _igdb_image_url(image_id: str | None, size: str) -> str | None:
    image = str(image_id or "").strip()
    if not image:
        return None
    return f"https://images.igdb.com/igdb/image/upload/t_{size}/{image}.jpg"


def _igdb_metadata_from_row(row: dict[str, Any]) -> dict[str, Any]:
    def names(field: str, *, limit: int = 24) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for value in row.get(field) or []:
            if isinstance(value, dict):
                value = value.get("name") or value.get("title") or value.get("type") or value.get("status")
            text = str(value or "").strip()
            key = text.casefold()
            if text and key not in seen:
                seen.add(key)
                out.append(text[:160])
            if len(out) >= limit:
                break
        return out

    def scalar_nested(field: str, *keys: str) -> str | None:
        value = row.get(field)
        if isinstance(value, dict):
            for key in keys:
                text = str(value.get(key) or "").strip()
                if text:
                    return text[:160]
            return None
        text = str(value or "").strip()
        return text[:160] or None

    def score(field: str) -> float | None:
        try:
            value = float(row.get(field))
        except (TypeError, ValueError):
            return None
        return round(max(0.0, min(100.0, value)), 3)

    def count(field: str) -> int | None:
        try:
            value = int(row.get(field))
        except (TypeError, ValueError):
            return None
        return value if value >= 0 else None

    cover = row.get("cover") if isinstance(row.get("cover"), dict) else {}
    screenshots = []
    for shot in row.get("screenshots") or []:
        if isinstance(shot, dict):
            url = _igdb_image_url(shot.get("image_id"), "screenshot_big")
            if url and url not in screenshots:
                screenshots.append(url)
        if len(screenshots) >= 8:
            break
    artworks = []
    for art in row.get("artworks") or []:
        if isinstance(art, dict):
            url = _igdb_image_url(art.get("image_id"), "1080p")
            if url and url not in artworks:
                artworks.append(url)
        if len(artworks) >= 8:
            break
    genres = names("genres", limit=12)
    platforms = names("platforms", limit=16)
    developers, publishers = [], []
    for involved in row.get("involved_companies") or []:
        if not isinstance(involved, dict):
            continue
        company = involved.get("company") if isinstance(involved.get("company"), dict) else {}
        name = str(company.get("name") or "").strip()
        if not name:
            continue
        if involved.get("developer") and name not in developers:
            developers.append(name)
        if involved.get("publisher") and name not in publishers:
            publishers.append(name)

    release_date = None
    try:
        ts = int(row.get("first_release_date") or 0)
        if ts > 0:
            release_date = datetime.fromtimestamp(ts, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    except Exception:
        release_date = None

    language_supports: list[dict[str, str]] = []
    seen_language_supports: set[tuple[str, str]] = set()
    for support in row.get("language_supports") or []:
        if not isinstance(support, dict):
            continue
        language = support.get("language") if isinstance(support.get("language"), dict) else {}
        support_type = support.get("language_support_type") if isinstance(support.get("language_support_type"), dict) else {}
        language_name = str(language.get("name") or "").strip()
        locale = str(language.get("locale") or "").strip()
        support_name = str(support_type.get("name") or "").strip()
        key = (language_name.casefold(), support_name.casefold())
        if not language_name or key in seen_language_supports:
            continue
        seen_language_supports.add(key)
        language_supports.append({"language": language_name[:80], "support_type": support_name[:80], "locale": locale[:32]})
        if len(language_supports) >= 96:
            break

    websites: list[dict[str, Any]] = []
    seen_websites: set[str] = set()
    for website in row.get("websites") or []:
        if not isinstance(website, dict):
            continue
        url = str(website.get("url") or "").strip()
        if not url or url in seen_websites:
            continue
        seen_websites.add(url)
        kind = website.get("type")
        if isinstance(kind, dict):
            kind = kind.get("type") or kind.get("name") or kind.get("id")
        websites.append({
            "url": url[:1000],
            "type": str(kind or "").strip()[:80] or None,
            "trusted": bool(website.get("trusted")) if website.get("trusted") is not None else None,
        })
        if len(websites) >= 24:
            break

    videos: list[dict[str, str]] = []
    seen_videos: set[str] = set()
    for video in row.get("videos") or []:
        if not isinstance(video, dict):
            continue
        video_id = str(video.get("video_id") or "").strip()
        if not video_id or video_id in seen_videos:
            continue
        seen_videos.add(video_id)
        videos.append({"video_id": video_id[:128], "name": str(video.get("name") or "").strip()[:160]})
        if len(videos) >= 12:
            break

    # IGDB can return one multiplayer_modes row per platform.  Aggregate booleans
    # with OR and player limits with MAX so GameDeck receives one conservative summary.
    mp: dict[str, Any] = {}
    boolean_fields = (
        "campaigncoop", "dropin", "lancoop", "offlinecoop", "onlinecoop",
        "splitscreen", "splitscreenonline",
    )
    max_fields = ("offlinecoopmax", "offlinemax", "onlinecoopmax", "onlinemax")
    per_platform: list[dict[str, Any]] = []
    for mode in row.get("multiplayer_modes") or []:
        if not isinstance(mode, dict):
            continue
        compact: dict[str, Any] = {}
        platform = mode.get("platform")
        if isinstance(platform, dict):
            platform = platform.get("name") or platform.get("id")
        if platform is not None:
            compact["platform"] = str(platform)[:128]
        for key in boolean_fields:
            if mode.get(key) is not None:
                value = bool(mode.get(key))
                compact[key] = value
                mp[key] = bool(mp.get(key)) or value
        for key in max_fields:
            try:
                value = int(mode.get(key))
            except (TypeError, ValueError):
                continue
            if value >= 0:
                compact[key] = value
                mp[key] = max(int(mp.get(key) or 0), value)
        if compact:
            per_platform.append(compact)
    if per_platform:
        mp["platforms"] = per_platform[:16]

    parent = row.get("parent_game")
    if isinstance(parent, dict):
        parent = parent.get("id")
    parent_game_id = str(parent or "").strip() or None

    return {
        "metadata_schema_version": _IGDB_METADATA_SCHEMA_VERSION,
        "igdb_id": str(row.get("id") or ""),
        "name": str(row.get("name") or "").strip() or None,
        "description": str(row.get("summary") or row.get("storyline") or "").strip()[:2000] or None,
        "cover": _igdb_image_url(cover.get("image_id"), "cover_big_2x"),
        "artworks": artworks,
        "screenshots": screenshots,
        "genres": genres,
        "developers": developers[:8],
        "publishers": publishers[:8],
        "platforms": platforms,
        "game_modes": names("game_modes", limit=16),
        "themes": names("themes", limit=24),
        "franchises": names("franchises", limit=16),
        "collections": names("collections", limit=16),
        "player_perspectives": names("player_perspectives", limit=16),
        "alternative_names": names("alternative_names", limit=32),
        "language_supports": language_supports,
        "websites": websites,
        "videos": videos,
        "multiplayer_details": mp,
        "rating": score("rating"),
        "rating_count": count("rating_count"),
        "aggregated_rating": score("aggregated_rating"),
        "aggregated_rating_count": count("aggregated_rating_count"),
        "total_rating": score("total_rating"),
        "total_rating_count": count("total_rating_count"),
        "game_type": scalar_nested("game_type", "type", "name"),
        "game_status": scalar_nested("game_status", "status", "name"),
        "igdb_url": str(row.get("url") or "").strip()[:1000] or None,
        "parent_game_id": parent_game_id,
        "release_date": release_date,
    }


def _igdb_game_metadata(game_ids: list[str], *, force_refresh: bool = False, progress_cb=None, diagnostics=None) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Fetch/cache rich metadata for already-bound IGDB ids in bulk.

    This is deliberately ID-based, not title-based: once identity is known, metadata
    enrichment no longer guesses. The cache is durable and included in result backups.
    """
    unique = list(dict.fromkeys(str(x) for x in game_ids if str(x).isdigit()))
    stats = {"requested": len(unique), "cache_hits": 0, "network_ids": 0, "found": 0,
             "missing": 0, "requests": 0, "retries": 0, "rate_limited": 0,
             "network_errors": 0, "auth_errors": 0, "query_errors": 0}
    if not unique:
        return {}, stats
    client_id, secret = _cfg("_igdb_credentials", _igdb_credentials)()
    if not client_id or not secret:
        return {}, stats
    token = _cfg("_igdb_access_token", _igdb_access_token)(client_id, secret)
    if not token:
        stats["auth_errors"] = 1
        return {}, stats

    # 0.1.424: only the requested games are read from the 110 MB cache, one entry at a time;
    # each rebuild asks it three times. A cache written as UTF-8 by an older version is
    # rewritten once as ASCII (below).
    if _IGDB_GAME_CACHE.exists():
        cache, cache_readable, cache_ascii = _read_json_object_subset(_IGDB_GAME_CACHE, set(unique))
    else:
        cache, cache_readable, cache_ascii = {}, False, True
    updates: dict[str, Any] = {}
    cache_changed = cache_readable and not cache_ascii
    now = _time().time()
    out: dict[str, dict[str, Any]] = {}
    pending: list[str] = []
    for gid in unique:
        row = cache.get(gid) if isinstance(cache.get(gid), dict) else None
        age = now - float((row or {}).get("checked_at") or 0)
        status = str((row or {}).get("status") or "")
        ttl = _IGDB_GAME_CACHE_TTL if status == "ok" else 24 * 3600
        meta = row.get("metadata") if isinstance((row or {}).get("metadata"), dict) else None
        metadata_version = int((meta or {}).get("metadata_schema_version") or 0)
        if row and not force_refresh and age < ttl and (status != "ok" or metadata_version >= _IGDB_METADATA_SCHEMA_VERSION):
            stats["cache_hits"] += 1
            if status == "ok" and meta:
                out[gid] = meta
                stats["found"] += 1
            else:
                stats["missing"] += 1
            continue
        pending.append(gid)
    stats["network_ids"] = len(pending)

    headers = {"Client-ID": client_id, "Authorization": f"Bearer {token}", "Accept": "application/json", "User-Agent": "GameSourceHub/0.1.93 identity-metadata"}
    fields = (
        "id,name,summary,storyline,first_release_date,url,parent_game,"
        "cover.image_id,artworks.image_id,screenshots.image_id,genres.name,platforms.name,"
        "involved_companies.company.name,involved_companies.developer,involved_companies.publisher,"
        "game_modes.name,themes.name,franchises.name,collections.name,player_perspectives.name,"
        "alternative_names.name,language_supports.language.name,language_supports.language.locale,"
        "language_supports.language_support_type.name,websites.url,websites.trusted,websites.type.type,"
        "videos.name,videos.video_id,rating,rating_count,aggregated_rating,aggregated_rating_count,"
        "total_rating,total_rating_count,game_type.type,game_status.status,"
        "multiplayer_modes.platform.name,multiplayer_modes.campaigncoop,multiplayer_modes.dropin,"
        "multiplayer_modes.lancoop,multiplayer_modes.offlinecoop,multiplayer_modes.offlinecoopmax,"
        "multiplayer_modes.offlinemax,multiplayer_modes.onlinecoop,multiplayer_modes.onlinecoopmax,"
        "multiplayer_modes.onlinemax,multiplayer_modes.splitscreen,multiplayer_modes.splitscreenonline"
    )
    for offset in range(0, len(pending), 200):
        chunk = pending[offset:offset + 200]
        query = f"fields {fields}; where id = ({','.join(chunk)}); limit 500;"
        try:
            r = _cfg("_igdb_post_with_retry", _igdb_post_with_retry)(
                "https://api.igdb.com/v4/games", data=query.encode("utf-8"),
                headers=headers, timeout=(8, 45), stats=stats,
            )
            if r is None or r.status_code in {401, 403} or r.status_code == 429 or r.status_code >= 500:
                stats["query_errors"] += len(chunk)
                break
            r.raise_for_status()
            payload = [x for x in (r.json() or []) if isinstance(x, dict)]
        except Exception:
            stats["query_errors"] += len(chunk)
            continue
        returned = set()
        for provider_row in payload:
            gid = str(provider_row.get("id") or "")
            if gid not in chunk:
                continue
            returned.add(gid)
            meta = _igdb_metadata_from_row(provider_row)
            out[gid] = meta
            cache[gid] = updates[gid] = {"checked_at": now, "status": "ok", "metadata": meta}
            cache_changed = True
            stats["found"] += 1
            if diagnostics is not None:
                try:
                    diagnostics.emit("igdb_metadata", status="ok", igdb_id=gid, name=meta.get("name"), cover=bool(meta.get("cover")), screenshots=len(meta.get("screenshots") or []))
                except Exception:
                    pass
        for gid in chunk:
            if gid not in returned:
                cache[gid] = updates[gid] = {"checked_at": now, "status": "missing", "metadata": {}}
                cache_changed = True
                stats["missing"] += 1
        if progress_cb:
            try:
                progress_cb({"phase": "igdb_metadata", "detail": f"Métadonnées IGDB: {min(offset + len(chunk), len(pending))}/{len(pending)}", "current": min(offset + len(chunk), len(pending)), "total": len(pending), "cache_hits": stats["cache_hits"], "found": stats["found"]})
            except Exception:
                pass
        if offset + 200 < len(pending):
            _time().sleep(max(0.26, min(float(os.getenv("GSH_IGDB_METADATA_BATCH_DELAY", "0.30") or 0.30), 2.0)))
    # 0.1.423: written only when something changed, and as ASCII: its 34 000 descriptions hold
    # characters outside Latin-1, so the UTF-8 text read back was a 440 MB string; escaped, the
    # same values come back from a string of about 120 MB. Older versions read it unchanged.
    if cache_changed:
        try:
            _merge_json_object_atomic(_IGDB_GAME_CACHE, updates, keep_existing=cache_readable, ensure_ascii=True)
        except Exception:
            pass
    return out, stats


def _merge_names(existing: list[str], incoming: list[str], *, limit: int = 16) -> list[str]:
    out: list[str] = []
    seen = set()
    for value in list(existing or []) + list(incoming or []):
        text = str(value or "").strip()
        key = text.casefold()
        if text and key not in seen:
            seen.add(key)
            out.append(text)
        if len(out) >= limit:
            break
    return out


def _normalize_igdb_platforms(values: list[str]) -> list[str]:
    aliases = {
        "pc (microsoft windows)": "windows", "linux": "linux", "mac": "macos",
        "macos": "macos", "mac os": "macos",
    }
    return [aliases.get(str(x).strip().casefold(), str(x).strip()) for x in values if str(x).strip()]


def enrich_items_from_igdb(items: list[CatalogItem], *, force_refresh: bool = False, progress_cb=None, diagnostics=None) -> dict[str, Any]:
    """Fill bound items with IGDB metadata so clients need no IGDB credentials."""
    ids = [strong_ids(item).get("igdb_id") for item in items]
    ids = [str(x) for x in ids if str(x or "").isdigit()]
    metadata, stats = _cfg("_igdb_game_metadata", _igdb_game_metadata)(ids, force_refresh=force_refresh, progress_cb=progress_cb, diagnostics=diagnostics)
    stats.update({
        "metadata_schema_version": _IGDB_METADATA_SCHEMA_VERSION,
        "items_enriched": 0, "covers_added": 0, "covers_replaced_screenshot": 0,
        "descriptions_added": 0, "screenshots_added": 0, "artworks_added": 0,
        "language_supports_added": 0, "gameplay_added": 0, "ratings_added": 0, "links_added": 0,
    })
    stats["covers_replaced_banner"] = 0
    from app.services.cover_selection import cover_dimensions, is_known_non_cover, is_trusted_portrait, is_measured_portrait
    with cover_dimensions() as dimensions:
        for item in items:
            gid = str(strong_ids(item).get("igdb_id") or "")
            meta = metadata.get(gid)
            if not meta:
                continue
            changed = False
            item.extra = dict(item.extra or {})
            item.extra.setdefault("metadata_sources", {})
            if isinstance(item.extra["metadata_sources"], dict):
                item.extra["metadata_sources"]["igdb"] = gid
            if meta.get("name"):
                # Official provider name, used only for the additive ``display_title``.
                item.extra["igdb_name"] = str(meta["name"])[:300]
            # 0.1.417: the game's own launch date, kept apart from ``release_date`` (where a
            # source's date wins) for « recent releases ». Read only with the current IGDB id.
            if meta.get("release_date"):
                item.extra["igdb_release_date"] = str(meta["release_date"])[:40]
            else:
                item.extra.pop("igdb_release_date", None)

            igdb_cover = str(meta.get("cover") or "").strip()
            if igdb_cover:
                item.artwork = dict(item.artwork or {})
                item.artwork.setdefault("igdb_cover", igdb_cover)
                current_cover = str(item.artwork.get("cover") or "").strip()
                screenshot_like = "/screenshots/" in current_cover.casefold() or "screenshot" in current_cover.casefold()
                if not current_cover:
                    item.artwork["cover"] = igdb_cover
                    stats["covers_added"] += 1
                    changed = True
                elif current_cover != igdb_cover and (screenshot_like or is_known_non_cover(current_cover, *dimensions(current_cover)) or not (is_trusted_portrait(current_cover) or is_measured_portrait(current_cover, *dimensions(current_cover)))):
                    # A source "cover" that is a screenshot, a Steam header/capsule or a
                    # landscape banner is no box cover: clients get the IGDB cover and the
                    # source image stays in ``source_cover``.
                    item.artwork.setdefault("source_cover", current_cover)
                    item.artwork["cover"] = igdb_cover
                    stats["covers_replaced_screenshot" if screenshot_like else "covers_replaced_banner"] += 1
                    changed = True

            before_shots = len(item.screenshots or [])
            item.screenshots = _merge_names(item.screenshots or [], meta.get("screenshots") or [], limit=12)
            if len(item.screenshots) > before_shots:
                stats["screenshots_added"] += len(item.screenshots) - before_shots
                changed = True
            before_artworks = len(item.artworks or [])
            item.artworks = _merge_names(item.artworks or [], meta.get("artworks") or [], limit=12)
            if len(item.artworks) > before_artworks:
                stats["artworks_added"] += len(item.artworks) - before_artworks
                changed = True
            if meta.get("language_supports"):
                support_map = {
                    (str(x.get("language") or "").casefold(), str(x.get("support_type") or "").casefold()): shared_row("language", x)
                    for x in (item.language_supports or []) if isinstance(x, dict) and x.get("language")
                }
                before_supports = len(support_map)
                for row in meta.get("language_supports") or []:
                    if not isinstance(row, dict) or not row.get("language"):
                        continue
                    skey = (str(row.get("language") or "").casefold(), str(row.get("support_type") or "").casefold())
                    support_map.setdefault(skey, shared_row("language", row))
                item.language_supports = list(support_map.values())[:96]
                if len(support_map) > before_supports:
                    stats["language_supports_added"] += len(support_map) - before_supports
                    changed = True
            if not item.description and meta.get("description"):
                item.description = str(meta["description"])[:2000]
                stats["descriptions_added"] += 1
                changed = True
            new_genres = _merge_names(item.genres or [], meta.get("genres") or [], limit=12)
            new_devs = _merge_names(item.developers or [], meta.get("developers") or [], limit=8)
            new_pubs = _merge_names(item.publishers or [], meta.get("publishers") or [], limit=8)
            new_platforms = _merge_names(item.platforms or [], _normalize_igdb_platforms(meta.get("platforms") or []), limit=16)
            if new_genres != list(item.genres or []): item.genres, changed = new_genres, True
            if new_devs != list(item.developers or []): item.developers, changed = new_devs, True
            if new_pubs != list(item.publishers or []): item.publishers, changed = new_pubs, True
            if new_platforms != list(item.platforms or []): item.platforms, changed = new_platforms, True

            gameplay_changed = False
            for attr, limit in (
                ("game_modes", 16), ("themes", 24), ("franchises", 16),
                ("collections", 16), ("player_perspectives", 16), ("alternative_names", 32),
            ):
                merged = _merge_names(getattr(item, attr) or [], meta.get(attr) or [], limit=limit)
                if merged != list(getattr(item, attr) or []):
                    setattr(item, attr, merged)
                    changed = gameplay_changed = True
            if meta.get("websites"):
                by_url = {str(x.get("url")): shared_row("website", x) for x in (item.websites or []) if isinstance(x, dict) and x.get("url")}
                before = len(by_url)
                for row in meta.get("websites") or []:
                    if isinstance(row, dict) and row.get("url"):
                        by_url.setdefault(str(row["url"]), shared_row("website", row))
                item.websites = list(by_url.values())[:24]
                if len(by_url) > before:
                    changed = True
                    stats["links_added"] += len(by_url) - before
            if meta.get("videos"):
                by_video = {str(x.get("video_id")): shared_row("video", x) for x in (item.videos or []) if isinstance(x, dict) and x.get("video_id")}
                before = len(by_video)
                for row in meta.get("videos") or []:
                    if isinstance(row, dict) and row.get("video_id"):
                        by_video.setdefault(str(row["video_id"]), shared_row("video", row))
                item.videos = list(by_video.values())[:12]
                if len(by_video) > before:
                    changed = True
                    stats["links_added"] += len(by_video) - before
            if meta.get("multiplayer_details"):
                details = dict(item.multiplayer_details or {})
                before = dict(details)
                for key, value in (meta.get("multiplayer_details") or {}).items():
                    if key == "platforms" and value:
                        details.setdefault(key, value)
                    elif value is not None and key not in details:
                        details[key] = value
                item.multiplayer_details = details
                if details != before:
                    changed = gameplay_changed = True

            mode_names = {str(x).strip().casefold().replace("-", " ") for x in (item.game_modes or [])}
            details = item.multiplayer_details or {}
            def _detail_int(key: str) -> int:
                try:
                    return max(0, int(details.get(key) or 0))
                except (TypeError, ValueError):
                    return 0
            coop_evidence = any(name in mode_names for name in {"co operative", "cooperative", "co op"}) or any(
                bool(details.get(key)) for key in ("campaigncoop", "dropin", "lancoop", "offlinecoop", "onlinecoop")
            )
            multi_evidence = "multiplayer" in mode_names or coop_evidence or any(
                _detail_int(key) > 1 for key in ("offlinemax", "onlinemax", "offlinecoopmax", "onlinecoopmax")
            )
            if item.coop is None and coop_evidence:
                item.coop = True
                changed = gameplay_changed = True
            if item.multiplayer is None and multi_evidence:
                item.multiplayer = True
                changed = gameplay_changed = True
            if item.coop_slots is None:
                coop_limits = [_detail_int(k) for k in ("offlinecoopmax", "onlinecoopmax") if _detail_int(k) > 0]
                if coop_limits:
                    item.coop_slots = max(coop_limits)
                    changed = gameplay_changed = True
            if item.multi_slots is None:
                multi_limits = [_detail_int(k) for k in ("offlinemax", "onlinemax") if _detail_int(k) > 0]
                if multi_limits:
                    item.multi_slots = max(multi_limits)
                    changed = gameplay_changed = True
            if gameplay_changed:
                stats["gameplay_added"] += 1

            rating_changed = False
            for attr in ("rating", "rating_count", "aggregated_rating", "aggregated_rating_count", "total_rating", "total_rating_count"):
                if getattr(item, attr) is None and meta.get(attr) is not None:
                    setattr(item, attr, meta.get(attr))
                    changed = rating_changed = True
            if rating_changed:
                stats["ratings_added"] += 1
            for attr in ("game_type", "game_status", "igdb_url", "parent_game_id"):
                if getattr(item, attr) is None and meta.get(attr):
                    setattr(item, attr, str(meta.get(attr)))
                    changed = True
            if not item.release_date and meta.get("release_date"):
                item.release_date = str(meta["release_date"])
                changed = True
            if changed:
                stats["items_enriched"] += 1
    return stats


def _igdb_pc_candidates(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        platforms = set()
        platform_values = list(row.get("platforms") or [])
        parent = row.get("version_parent")
        if isinstance(parent, dict):
            platform_values.extend(parent.get("platforms") or [])
        for value in platform_values:
            if isinstance(value, dict):
                value = value.get("id")
            try:
                platforms.add(int(value))
            except (TypeError, ValueError):
                pass
        if platforms & _PC_PLATFORM_IDS:
            out.append(row)
    return out


def _igdb_lookup_key(clean: str, source_title: str | None = None) -> str:
    """Provider-cache key that preserves a source year used for homonym disambiguation.

    `lookup_title()` intentionally strips release-year parentheses.  A cache keyed
    only by the stripped title made an ambiguous "Alone in the Dark" result poison
    "Alone in the Dark (2024)" even though the source supplied enough evidence.
    Stable/manual binding keys are unchanged; this key is only for provider lookup.
    """
    norm = lookup_normalized_title(clean)
    year = _release_year_hint(source_title or "")
    return f"{norm}|year:{year}" if norm and year else norm


def _igdb_row_year(row: dict[str, Any]) -> int | None:
    try:
        ts = int(row.get("first_release_date") or 0)
        if ts > 0:
            return int(time.gmtime(ts).tm_year)
    except Exception:
        pass
    return None


def _igdb_row_platform_ids(row: dict[str, Any]) -> set[int]:
    values = list(row.get("platforms") or [])
    parent = row.get("version_parent")
    if isinstance(parent, dict):
        values.extend(parent.get("platforms") or [])
    out: set[int] = set()
    for value in values:
        if isinstance(value, dict):
            value = value.get("id")
        try:
            out.add(int(value))
        except (TypeError, ValueError):
            pass
    return out


def _source_emulator_platform_ids(source_title: str | None) -> set[int]:
    """Infer an IGDB console platform only from explicit emulator/package evidence."""
    text = str(source_title or "").casefold()
    if not text:
        return set()
    # Deliberately small/high-confidence map.  These markers are emitted by the
    # current FitGirl/LinuxRuleZ console packages and are strong enough to break
    # same-name IGDB platform ties without guessing from the game title itself.
    if re.search(r"\b(?:yuzu|ryujinx)\b|nintendo\s+switch|switch\s+emulator", text):
        return {130}  # Nintendo Switch
    if re.search(r"\bcemu\b|wii\s*u", text):
        return {41}   # Wii U
    if re.search(r"\bdolphin\b", text):
        return {5, 21}  # Wii / Nintendo GameCube
    if re.search(r"\brpcs3\b", text):
        return {9}    # PlayStation 3
    if re.search(r"\bxenia\b", text):
        return {12}   # Xbox 360
    if re.search(r"\bpcsx2\b", text):
        return {8}    # PlayStation 2
    if re.search(r"\bppsspp\b", text):
        return {38}   # PSP
    if re.search(r"\bcitra\b", text):
        return {37}   # Nintendo 3DS
    return set()


def _source_is_desktop_package(source_title: str | None, source_name: str | None = None) -> bool:
    """Return True with explicit desktop evidence or a provider's desktop package semantics.

    FitGirl/DODI also publish emulated console packages, so an explicit emulator marker
    always wins first.  Without such a marker their normal repacks, plus SteamRIP,
    Online-Fix and LinuxRuleZ, are desktop packages.  This hint is used only to break
    exact same-name IGDB platform ties; it never turns a fuzzy/non-exact title into a match.
    """
    text = str(source_title or "").casefold()
    if _source_emulator_platform_ids(source_title):
        return False
    if re.search(r"\b(?:proton|wine|dxvk|vkd3d|windows|win64|win32|linux)\b", text):
        return True
    provider = str(source_name or "").casefold()
    # 0.1.398: Appnetica, Gnarly Repacks, AnkerGames, astralgames and GoG Revived publish
    # desktop packages too. They were missing here, so an exact name shared with a console
    # game stayed « ambiguous » for them even when a single candidate existed on PC.
    # Game PC ISO is not in this list: its homonyms are separated by the year its pages
    # state (see _source_year_must_agree).
    desktop_provider_markers = ("steamrip", "online-fix", "online fix", "linuxrulez", "fitgirl", "dodi",
                                "appnetica", "gnarly", "ankergames", "astralgames", "gog revived", "gog-rev")
    return any(marker in provider for marker in desktop_provider_markers)


_YEAR_BOUND_PROVIDERS = ("game pc iso", "gamepciso")
_DATED_ONLY_PROVIDERS = ("gnarly",)
_NOTED_TITLE_PROVIDERS = ("gnarly", "appnetica")
# Windows, Linux, macOS, DOS and the PC headsets (Windows Mixed Reality, Oculus VR, SteamVR,
# Oculus Rift): what a Windows image can be at IGDB.
_DESKTOP_PLATFORM_IDS = _PC_PLATFORM_IDS | {13, 161, 162, 163, 385}


def _source_year_must_agree(source_name: str | None) -> bool:
    """Sources whose homonyms are separated by the stated year only.

    Game PC ISO lists many old or obscure PC images that IGDB does not know; the only PC
    game of that name at IGDB is then often another game. Its pages state a release year.
    """
    provider = str(source_name or "").casefold()
    return any(marker in provider for marker in _YEAR_BOUND_PROVIDERS)


def _source_needs_dated_candidate(source_name: str | None) -> bool:
    """Sources whose console recompilations carry no emulator marker (Gnarly Repacks).

    A single PC homonym without any release date is then usually a fan project named
    after the console game, not the package.
    """
    provider = str(source_name or "").casefold()
    return any(marker in provider for marker in _DATED_ONLY_PROVIDERS)


def _source_titles_carry_notes(source_name: str | None) -> bool:
    """Sources whose titles end with repack notes, searched also without them (0.1.398).

    The shortened name can be the alternative name of a fan project: « Sonic The Hedgehog 4
    Complete » reached « Sonic Panic », undated, through its alias « Sonic The Hedgehog 4 ».
    """
    provider = str(source_name or "").casefold()
    return any(marker in provider for marker in _NOTED_TITLE_PROVIDERS)


def _parse_observed_timestamp(value: str | None) -> int | None:
    """Parse provider publication/observation timestamps for an upper-bound guard."""
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return None


def _item_observed_at(item: Any) -> str:
    """Earliest trustworthy timestamp showing that a provider package already existed."""
    candidates: list[tuple[int, str]] = []
    for attr in ("source_added_at", "published_at", "updated_at", "scraped_at"):
        raw = str(getattr(item, attr, "") or "").strip()
        ts = _parse_observed_timestamp(raw)
        if ts is not None:
            candidates.append((ts, raw))
    return min(candidates)[1] if candidates else ""


def _rows_observed_at(rows: list[Any]) -> str:
    candidates: list[tuple[int, str]] = []
    for item in rows or []:
        raw = _item_observed_at(item)
        ts = _parse_observed_timestamp(raw)
        if ts is not None:
            candidates.append((ts, raw))
    return min(candidates)[1] if candidates else ""


def _igdb_pick_title_candidate_v29(
    clean: str, rows: list[dict[str, Any]], *, allow_non_pc: bool = False,
    source_title: str | None = None, source_name: str | None = None,
    source_observed_at: str | None = None,
) -> tuple[str | None, str]:
    """Pick a unique conservative candidate and return (igdb_id, kind).

    Kinds: exact, alias_exact, fuzzy, ambiguous, miss. Fuzzy is intentionally strict
    and requires both very high string similarity and a clear margin over runner-up.
    """
    target_keys = _title_match_keys(clean)
    all_candidates = [r for r in rows or [] if isinstance(r, dict)]
    pc_candidates = _igdb_pc_candidates(all_candidates)
    if not target_keys or not all_candidates:
        return None, "miss"

    # Exact title/official-alias identity is platform agnostic.  Requiring a PC IGDB
    # platform for an *exact unique* name left emulated console releases (Bayonetta 2,
    # Xenoblade, etc.) permanently unmatched even though the identity itself was not
    # ambiguous.  We now allow exact/alias-exact matches across all platforms.  Fuzzy
    # matching remains PC-only unless the source explicitly advertises an emulator.
    exact_pool = all_candidates
    fuzzy_pool = pc_candidates if pc_candidates else (all_candidates if allow_non_pc else [])

    exact: list[tuple[str, str]] = []
    for row in exact_pool:
        gid = str(row.get("id") or "")
        if not gid.isdigit():
            continue
        names: list[tuple[str, str]] = [(str(row.get("name") or ""), "exact")]
        for alt in row.get("alternative_names") or []:
            if isinstance(alt, dict) and alt.get("name"):
                names.append((str(alt["name"]), "alias_exact"))
        for name, kind in names:
            if target_keys & _strict_title_match_keys(name):
                exact.append((gid, kind))

    scored: list[tuple[float, float, str, str]] = []
    for row in fuzzy_pool:
        gid = str(row.get("id") or "")
        if not gid.isdigit():
            continue
        names: list[tuple[str, str]] = [(str(row.get("name") or ""), "exact")]
        for alt in row.get("alternative_names") or []:
            if isinstance(alt, dict) and alt.get("name"):
                names.append((str(alt["name"]), "alias_exact"))
        best_ratio = best_jaccard = 0.0
        for name, _kind in names:
            ratio, jaccard = _title_similarity(clean, name)
            if (ratio, jaccard) > (best_ratio, best_jaccard):
                best_ratio, best_jaccard = ratio, jaccard
        scored.append((best_ratio, best_jaccard, gid, str(row.get("name") or "")))

    exact_ids = {gid for gid, _ in exact}
    if len(exact_ids) == 1:
        gid = next(iter(exact_ids))
        kind = "exact" if any(x == gid and k == "exact" for x, k in exact) else "alias_exact"
        if kind == "alias_exact" and _source_titles_carry_notes(source_name):
            only_row = next((r for r in exact_pool if str(r.get("id") or "") == gid), {})
            if not _igdb_row_year(only_row):
                return None, "ambiguous"
        return gid, kind
    if len(exact_ids) > 1:
        # If IGDB returns one base game plus exact-name platform/version children, the
        # base parent is a stronger deterministic identity than treating the title as
        # ambiguous. Require every other exact candidate to point directly to that one
        # parent; unrelated homonyms therefore remain blocked.
        exact_rows_by_id: dict[str, dict[str, Any]] = {}
        for row in exact_pool:
            gid = str(row.get("id") or "")
            if gid in exact_ids:
                exact_rows_by_id[gid] = row
        roots = []
        for gid, row in exact_rows_by_id.items():
            parent = row.get("version_parent")
            parent_id = str(parent.get("id") if isinstance(parent, dict) else parent or "").strip()
            if not parent_id:
                roots.append(gid)
        if len(roots) == 1:
            root = roots[0]
            if all(
                gid == root or str((row.get("version_parent") or {}).get("id") if isinstance(row.get("version_parent"), dict) else row.get("version_parent") or "").strip() == root
                for gid, row in exact_rows_by_id.items()
            ):
                return root, "exact_parent"

        # v38: exact same-name console ports can be disambiguated by explicit emulator
        # evidence carried in the provider title (Yuzu/Ryujinx/Dolphin/etc.).  This is
        # stronger than a generic platform preference and never applies without a marker.
        candidate_ids = set(exact_ids)
        emulator_platforms = _source_emulator_platform_ids(source_title)
        if emulator_platforms:
            platform_ids = {
                gid for gid, row in exact_rows_by_id.items()
                if gid in candidate_ids and (_igdb_row_platform_ids(row) & emulator_platforms)
            }
            if len(platform_ids) == 1:
                return next(iter(platform_ids)), "exact"
            if platform_ids:
                candidate_ids = platform_ids
        elif _source_year_must_agree(source_name):
            # 0.1.398, Game PC ISO: Windows images only. With a stated year, a homonym
            # listed on consoles or phones alone is another game (« Hunter's Moon »,
            # PlayStation 5, was taken for a PC image); it is set aside unless every homonym
            # is, and the year decides below.
            # 0.1.399: without a stated year nothing changes from the versions before
            # 0.1.398. The filter alone left one candidate and the scan-date rule below took
            # it: « CLOWN » went to an undated itch.io game while its page was not read yet.
            if _release_year_hint(source_title or ""):
                desktop_ids = {
                    gid for gid, row in exact_rows_by_id.items()
                    if gid in candidate_ids and (not _igdb_row_platform_ids(row) or _igdb_row_platform_ids(row) & _DESKTOP_PLATFORM_IDS)
                }
                if desktop_ids:
                    candidate_ids = desktop_ids
        elif _source_is_desktop_package(source_title, source_name):
            # For explicit Proton/Wine/Windows packages (and PC-only providers), prefer
            # desktop candidates only when at least one exists. This lets a source year
            # break ties such as Return (2023) without suppressing console-only games.
            pc_ids = {
                gid for gid, row in exact_rows_by_id.items()
                if gid in candidate_ids and (_igdb_row_platform_ids(row) & _PC_PLATFORM_IDS)
            }
            if len(pc_ids) == 1:
                # 0.1.398: a year stated by the source must not be contradicted. Replayed
                # on the unmatched titles of 29 November 2026, the single PC homonym was
                # sometimes another game: « Antidote » (2026) for a page dated 2020,
                # « Dog! » (2020) for a 2026 release. Without a stated year, or when the
                # candidate has no date, the single PC candidate is kept as before; Gnarly
                # Repacks also needs the candidate to be dated.
                only = next(iter(pc_ids))
                stated_year = _release_year_hint(source_title or "")
                only_year = _igdb_row_year(exact_rows_by_id.get(only) or {})
                if _source_needs_dated_candidate(source_name):
                    accepted = bool(only_year) and not (stated_year and abs(only_year - stated_year) > 1)
                else:
                    accepted = not (stated_year and only_year and abs(only_year - stated_year) > 1)
                if accepted:
                    return only, "exact"
            elif pc_ids:
                candidate_ids = pc_ids

        # A provider publication timestamp is only an upper bound, never a release-year
        # guess. A candidate first released well *after* the package was published cannot
        # be that package. Unknown dates remain eligible, and a 14-day tolerance covers
        # preloads/metadata drift.
        observed_ts = _parse_observed_timestamp(source_observed_at)
        if _source_year_must_agree(source_name) and _release_year_hint(source_title or ""):
            # The date known for these sources is the day of the scan, not a publication
            # day: with a stated year it must not pick a game the year contradicts.
            observed_ts = None
        if observed_ts:
            cutoff = observed_ts + 14 * 86400
            eligible_ids = set()
            for gid in candidate_ids:
                row = exact_rows_by_id.get(gid) or {}
                try:
                    release_ts = int(row.get("first_release_date") or 0)
                except Exception:
                    release_ts = 0
                if not release_ts or release_ts <= cutoff:
                    eligible_ids.add(gid)
            if len(eligible_ids) == 1:
                return next(iter(eligible_ids)), "exact_year"
            if eligible_ids:
                candidate_ids = eligible_ids

            # v39: when every remaining exact homonym has a known release date, a package
            # published within 45 days of one candidate is strong deterministic evidence
            # only if the runner-up is at least 180 days farther away.  This is deliberately
            # unavailable when any exact candidate is undated, so old/duplicate IGDB rows
            # cannot be silently guessed.  Future dates are tolerated only inside the same
            # 14-day preload window used by the upper-bound guard above.
            dated: list[tuple[float, str]] = []
            all_dated = True
            for gid in candidate_ids:
                row = exact_rows_by_id.get(gid) or {}
                try:
                    release_ts = int(row.get("first_release_date") or 0)
                except Exception:
                    release_ts = 0
                if not release_ts:
                    all_dated = False
                    break
                delta_days = (observed_ts - release_ts) / 86400.0
                if delta_days >= -14.0:
                    dated.append((delta_days, gid))
            if all_dated and dated:
                dated.sort(key=lambda pair: (abs(pair[0]), pair[0]))
                best_delta, best_gid = dated[0]
                if -14.0 <= best_delta <= 45.0:
                    runner_distance = abs(dated[1][0]) if len(dated) > 1 else float("inf")
                    if runner_distance - abs(best_delta) >= 180.0:
                        return best_gid, "exact_observed_near"

        # IGDB legitimately contains several games with the same display name. Source
        # release titles often retain a year even when lookup_title strips it. Use that
        # year only to break an otherwise exact-name tie; never use it to rescue a
        # different title. A +/-1 tolerance covers regional/date metadata drift.
        hinted_year = _release_year_hint(source_title or clean)
        if hinted_year:
            by_year = []
            for row in exact_pool:
                gid = str(row.get("id") or "")
                if gid not in candidate_ids:
                    continue
                year = _igdb_row_year(row)
                if year and abs(year - hinted_year) <= 1:
                    by_year.append((gid, abs(year - hinted_year)))
            if by_year:
                best_delta = min(delta for _gid, delta in by_year)
                best_ids = {gid for gid, delta in by_year if delta == best_delta}
                if len(best_ids) == 1:
                    return next(iter(best_ids)), "exact_year"
        return None, "ambiguous"

    scored.sort(reverse=True)
    if not scored:
        return None, "miss"
    best = scored[0]
    second_ratio = scored[1][0] if len(scored) > 1 else 0.0
    # Extremely conservative fallback: punctuation/subtitle drift is accepted, but
    # unrelated games sharing one token are not. The margin prevents near-tie guesses.
    if best[0] >= 0.965 and best[1] >= 0.80 and best[0] - second_ratio >= 0.045:
        return best[2], "fuzzy"
    return None, "ambiguous" if best[0] >= 0.90 else "miss"


def _igdb_pick_title_candidate(
    clean: str, rows: list[dict[str, Any]], *, allow_non_pc: bool = False,
    source_title: str | None = None, source_name: str | None = None,
    source_observed_at: str | None = None,
) -> tuple[str | None, str]:
    """v30: keep v29 strict matching, then rescue only unique cross-platform exact names.

    This is intentionally NOT a fuzzy console fallback. It fixes console packages whose
    emulator/platform marker was lost upstream while preserving ambiguity protection.
    """
    gid, kind = _igdb_pick_title_candidate_v29(clean, rows, allow_non_pc=allow_non_pc, source_title=source_title, source_name=source_name, source_observed_at=source_observed_at)
    if gid or kind == "ambiguous":
        return gid, kind
    target_keys = _title_match_keys(clean)
    exact = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        rid = str(row.get("id") or "")
        if not rid:
            continue
        names = [str(row.get("name") or "")]
        for alt in row.get("alternative_names") or []:
            if isinstance(alt, dict) and alt.get("name"):
                names.append(str(alt["name"]))
        if any(target_keys & _title_match_keys(name) for name in names if name):
            exact.append(rid)
    exact_ids = list(dict.fromkeys(exact))
    if len(exact_ids) == 1:
        return exact_ids[0], "exact_cross_platform"
    if len(exact_ids) > 1:
        return None, "ambiguous"
    return None, kind


def _igdb_single_title_search(query_title: str, *, headers: dict[str, str], stats: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Fallback query used when multiquery fails or returns an implausible empty batch."""
    query = (
        f"search {json.dumps(query_title)}; "
        "fields id,name,platforms,alternative_names.name,first_release_date,version_parent,version_parent.platforms; "
        "limit 20;"
    )
    try:
        r = _cfg("_igdb_post_with_retry", _igdb_post_with_retry)(
            "https://api.igdb.com/v4/games", data=query.encode("utf-8"),
            headers=headers, timeout=(8, 35), stats=stats,
        )
        if r is None or r.status_code in {401, 403} or r.status_code == 429 or r.status_code >= 500:
            return None
        r.raise_for_status()
        payload = r.json() or []
        return payload if isinstance(payload, list) else []
    except Exception:
        return None



class _IdentityLookupQuery(str):
    """String-compatible lookup query carrying non-search provenance for tie breaks."""
    def __new__(cls, value: str, source_title: str = "", source: str = "", source_observed_at: str = ""):
        obj = str.__new__(cls, value)
        obj.source_title = source_title
        obj.source = source
        obj.source_observed_at = source_observed_at
        return obj


def _source_variants_with_identity_override(title: str, source: str) -> list[str]:
    """Preserve the old identity.lookup_title_variants extension point.

    The default title normalizer lives in identity_titles since v0.1.204, but
    integrations can still inject a replacement into identity.lookup_title_variants.
    """
    fn = _cfg("lookup_title_variants", lookup_title_variants)
    try:
        return fn(title, source=source)
    except TypeError as exc:
        if "unexpected keyword argument" not in str(exc):
            raise
        return fn(title)


def _igdb_exact_title_bindings(
    titles: list[str], *, force_refresh: bool = False, progress_cb=None,
    allow_non_pc_norms: set[str] | None = None, diagnostics=None
) -> tuple[dict[str, str], dict[str, Any]]:
    """Resolve conservative direct IGDB title matches in bounded multi-query batches.

    Search keys use ``lookup_title`` so release/build/provider suffixes do not poison
    matching, while acceptance stays strict: exactly one normalized title candidate
    with a desktop platform. Exact hits are cached for 30d; misses for 6h and
    ambiguities for 24h, doubled at each consecutive negative answer up to 7 days
    (0.1.430). Manual force passes recheck every negative entry.
    """
    stats = {
        "requested": 0, "network_titles": 0, "cache_hits": 0, "exact": 0,
        "exact_year": 0, "exact_parent": 0, "alias_exact": 0, "fuzzy": 0, "ambiguous": 0, "misses": 0,
        "requests": 0, "processed": 0,
        "remaining": 0, "retries": 0, "rate_limited": 0, "network_errors": 0,
        "auth_errors": 0, "query_errors": 0, "truncated": 0,
        "multiquery_fallback_batches": 0, "single_query_fallbacks": 0,
        "stale_negative_rechecks": 0, "selective_negative_refresh": 0, "positive_cache_preserved": 0, "normalizer_version": _LOOKUP_NORMALIZER_VERSION,
        "fallback_queries": 0, "fallback_resolved": 0,
        "provider_search_batches": 0, "provider_search_candidates": 0, "provider_search_disabled": True,
        "provider_search_detail_requests": 0, "provider_exact_name_batches": 0,
        "provider_exact_name_candidates": 0, "provider_infix_batches": 0,
        "provider_rescue_search_batches": 0, "provider_rescue_search_candidates": 0,
        "provider_rescue_detail_requests": 0, "provider_rescue_empty_rows": 0,
        "provider_rescue_nonempty_rows": 0,
        "provider_strict_variant_batches": 0, "provider_strict_variant_candidates": 0,
        "provider_alt_name_batches": 0, "provider_alt_name_candidates": 0,
        "provider_alt_name_detail_requests": 0,
        "fallback_total": 0, "fallback_processed": 0, "fallback_remaining": 0,
        "fallback_round": 0, "fallback_rounds": 0,
        "_match_kinds": {},
    }
    allow_non_pc_norms = set(allow_non_pc_norms or set())
    client_id, secret = _cfg("_igdb_credentials", _igdb_credentials)()
    if not client_id or not secret or not titles:
        return {}, stats
    token = _cfg("_igdb_access_token", _igdb_access_token)(client_id, secret)
    if not token:
        stats["auth_errors"] = 1
        return {}, stats
    cache = _read_json(_cfg("_IGDB_TITLE_CACHE", _IGDB_TITLE_CACHE)) or {}
    if not isinstance(cache, dict):
        cache = {}
    now = _time().time()
    out: dict[str, str] = {}
    pending: list[tuple[str, str, str, str, str, str]] = []  # lookup_norm, clean title, query title, raw source title, source, observed_at
    seen = set()
    for raw_title in titles:
        source_title = str(getattr(raw_title, "source_title", "") or raw_title or "")
        source_name = str(getattr(raw_title, "source", "") or "")
        source_observed_at = str(getattr(raw_title, "source_observed_at", "") or "")
        raw_title = str(raw_title or "")
        clean = lookup_title(raw_title)
        norm = _igdb_lookup_key(clean, source_title)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        stats["requested"] += 1
        row = cache.get(norm) if isinstance(cache.get(norm), dict) else None
        status = str((row or {}).get("status") or "")
        ttl = _IGDB_TITLE_CACHE_TTL if status in {"exact", "exact_year", "exact_parent", "alias_exact", "fuzzy", "fallback_exact", "fallback_exact_year", "fallback_alias_exact", "fallback_fuzzy"} else _negative_ttl(_IGDB_AMBIGUOUS_CACHE_TTL if status == "ambiguous" else _IGDB_MISS_CACHE_TTL, row)
        cache_version = int((row or {}).get("normalizer_version") or 0)
        negative_version_ok = status in {"exact", "exact_year", "exact_parent", "alias_exact", "fuzzy", "fallback_exact", "fallback_exact_year", "fallback_alias_exact", "fallback_fuzzy"} or cache_version == _LOOKUP_NORMALIZER_VERSION
        positive_status = status in {"exact", "exact_year", "exact_parent", "alias_exact", "fuzzy", "fallback_exact", "fallback_exact_year", "fallback_alias_exact", "fallback_fuzzy"}
        # v36: a forced identity pass is selective. Preserve fresh positive provider
        # evidence, but always revalidate unresolved negative/ambiguous rows. This avoids
        # turning a 150-title repair into a 12k-title IGDB storm while still escaping
        # sticky negative caches. A normalizer bump also invalidates negative rows only.
        fresh = bool(row and negative_version_ok and now - float(row.get("checked_at") or 0) < ttl and (not force_refresh or positive_status))
        if row and positive_status and force_refresh and fresh:
            stats["positive_cache_preserved"] += 1
        if row and status in {"miss", "ambiguous"} and (force_refresh or not negative_version_ok):
            stats["stale_negative_rechecks"] += 1
            stats["selective_negative_refresh"] += 1
        if fresh:
            stats["cache_hits"] += 1
            if str(row.get("igdb_id") or "").isdigit():
                out[norm] = str(row["igdb_id"])
                kind = status if status in {"exact", "exact_year", "exact_parent", "alias_exact", "fuzzy", "fallback_exact", "fallback_exact_year", "fallback_alias_exact", "fallback_fuzzy"} else "exact"
                stats["_match_kinds"][norm] = kind
                stats[kind] = int(stats.get(kind, 0)) + 1
            elif status == "ambiguous":
                stats["ambiguous"] += 1
            else:
                stats["misses"] += 1
            stats["processed"] += 1
            if diagnostics is not None:
                try:
                    diagnostics.emit(
                        "igdb_title_lookup", status=status or "miss", source="cache",
                        title=clean, lookup_norm=norm, query_title=_igdb_search_title(clean),
                        allow_non_pc=(norm in allow_non_pc_norms or norm.split('|year:', 1)[0] in allow_non_pc_norms), picked_igdb_id=out.get(norm),
                    )
                except Exception:
                    pass
            continue
        pending.append((norm, clean, _igdb_search_title(clean), source_title, source_name, source_observed_at))

    # 31k+ catalogues are normal for GameSourceHub. The old 20k default silently left
    # the tail unqueried. Keep a safety valve but default high enough to cover the
    # complete current catalogue in one explicit pass.
    max_per_pass = max(0, int(os.getenv("GSH_IGDB_TITLE_MAX_PER_PASS", "50000") or 50000))
    if max_per_pass and len(pending) > max_per_pass:
        stats["truncated"] = len(pending) - max_per_pass
        pending = pending[:max_per_pass]
    stats["network_titles"] = len(pending)
    stats["remaining"] = len(pending)
    headers = {"Client-ID": client_id, "Authorization": f"Bearer {token}", "Accept": "application/json", "User-Agent": "GameSourceHub/0.1.72 identity-index"}

    def emit(detail: str = "", *, phase: str = "igdb_direct"):
        if not progress_cb:
            return
        try:
            current = int(stats["processed"])
            total = int(stats["requested"])
            if phase == "igdb_fallback":
                current = int(stats.get("fallback_processed") or 0)
                total = int(stats.get("fallback_total") or 0)
            progress_cb({
                "phase": phase,
                "current": current,
                "total": total,
                "network_total": int(stats["network_titles"]),
                "remaining": int(stats["remaining"]),
                "exact": int(stats["exact"]),
                "misses": int(stats["misses"]),
                "ambiguous": int(stats["ambiguous"]),
                "cache_hits": int(stats["cache_hits"]),
                "requests": int(stats["requests"]),
                "rate_limited": int(stats["rate_limited"]),
                "workers": int(stats.get("workers") or 0),
                "fallback_round": int(stats.get("fallback_round") or 0),
                "fallback_rounds": int(stats.get("fallback_rounds") or 0),
                "fallback_processed": int(stats.get("fallback_processed") or 0),
                "fallback_total": int(stats.get("fallback_total") or 0),
                "fallback_remaining": int(stats.get("fallback_remaining") or 0),
                "fallback_resolved": int(stats.get("fallback_resolved") or 0),
                "detail": detail,
            })
        except Exception:
            pass

    emit("Préparation de la recherche directe IGDB")

    def fetch_batch(batch: list[tuple[str, str, str, str, str, str]]) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int]]:
        """Fetch one <=10-title multiquery batch with isolated request stats."""
        local = {
            "requests": 0, "retries": 0, "rate_limited": 0, "network_errors": 0,
            "auth_errors": 0, "query_errors": 0, "multiquery_fallback_batches": 0,
            "single_query_fallbacks": 0,
            "provider_search_batches": 0, "provider_search_candidates": 0, "provider_search_disabled": True,
            "provider_search_detail_requests": 0, "provider_exact_name_batches": 0,
            "provider_exact_name_candidates": 0, "provider_infix_batches": 0,
            "provider_rescue_search_batches": 0, "provider_rescue_search_candidates": 0,
            "provider_rescue_detail_requests": 0,
            "provider_rescue_empty_rows": 0, "provider_rescue_nonempty_rows": 0,
            "provider_strict_variant_batches": 0, "provider_strict_variant_candidates": 0,
            "provider_alt_name_batches": 0, "provider_alt_name_candidates": 0,
            "provider_alt_name_detail_requests": 0,
        }
        parts = []
        for i, (_norm, _clean, query_title, _raw_title, _source_name, _source_observed_at) in enumerate(batch):
            parts.append(
                f'query games "q{i}" {{ search {json.dumps(query_title)}; '
                'fields id,name,platforms,alternative_names.name,first_release_date,version_parent,version_parent.platforms; '
                'limit 20; };'
            )
        batch_rows: dict[str, list[dict[str, Any]]] | None = None
        try:
            r = _cfg("_igdb_post_with_retry", _igdb_post_with_retry)(
                "https://api.igdb.com/v4/multiquery",
                data="\n".join(parts).encode("utf-8"), headers=headers, timeout=(8, 35), stats=local,
            )
            if r is not None and r.status_code < 400:
                payload = r.json() or []
                # IGDB may omit empty subqueries from a multiquery response. Treat
                # those names as successful empty searches instead of falling back
                # to N individual HTTP calls for the whole batch.
                batch_rows = {f"q{i}": [] for i in range(len(batch))}
                for x in payload if isinstance(payload, list) else []:
                    if not isinstance(x, dict):
                        continue
                    name = str(x.get("name") or "")
                    if name in batch_rows:
                        batch_rows[name] = list(x.get("result") or [])

                # Some IGDB deployments/accounts return HTTP 200 but an entirely
                # empty result set for the Games ``search`` directive (observed in
                # real diagnostics even for Portal 2 / Dead Space).  Do not explode
                # that into one request per title.  Retry the *whole empty batch*
                # through IGDB's dedicated Search endpoint, still using multiquery.
                if batch and not any(batch_rows.get(f"q{i}") for i in range(len(batch))):
                    local["provider_search_batches"] += 1
                    search_parts = []
                    for i, (_norm, _clean, query_title, _raw_title, _source_name, _source_observed_at) in enumerate(batch):
                        search_parts.append(
                            f'query search "s{i}" {{ search {json.dumps(query_title)}; '
                            'fields game,name,alternative_name; where game != null; limit 20; };'
                        )
                    search_ids: dict[str, list[str]] = {f"q{i}": [] for i in range(len(batch))}
                    # v35: the dedicated IGDB Search endpoint was 0/N in real
                    # v110 diagnostics. Do not spend requests on it. Continue directly
                    # to deterministic Games exact-name/infix discovery below.
                    search_ids = {f"q{i}": [] for i in range(len(batch))}


                    all_ids = list(dict.fromkeys(
                        gid for values in search_ids.values() for gid in values
                    ))
                    details_by_id: dict[str, dict[str, Any]] = {}
                    if all_ids:
                        local["provider_search_candidates"] += len(all_ids)
                        # Search results expose the referenced game id.  Resolve all
                        # candidate details in one bounded Games request so platform,
                        # year and aliases still go through the same strict picker.
                        try:
                            detail_query = (
                                "fields id,name,platforms,alternative_names.name,first_release_date,"
                                "version_parent,version_parent.platforms; "
                                f"where id = ({','.join(all_ids[:500])}); limit 500;"
                            )
                            dr = _cfg("_igdb_post_with_retry", _igdb_post_with_retry)(
                                "https://api.igdb.com/v4/games",
                                data=detail_query.encode("utf-8"), headers=headers,
                                timeout=(8, 35), stats=local,
                            )
                            local["provider_search_detail_requests"] += 1
                            if dr is not None and dr.status_code < 400:
                                for row in dr.json() or []:
                                    if isinstance(row, dict) and str(row.get("id") or "").isdigit():
                                        details_by_id[str(row["id"])] = row
                        except Exception:
                            details_by_id = {}
                    if details_by_id:
                        for qname, ids in search_ids.items():
                            rows = [details_by_id[x] for x in ids if x in details_by_id]
                            if rows:
                                batch_rows[qname] = rows

                    # v0.1.104: before fuzzy provider discovery, ask IGDB for a strict
                    # case-sensitive name equality. The Games `search` directive and
                    # dedicated Search endpoint can both miss delisted/console/legacy
                    # titles that are nevertheless addressable by an exact `where name
                    # = ...` query. This broadens discovery only; the normal strict
                    # picker below still validates the returned row/aliases.
                    still_empty = [i for i in range(len(batch)) if not batch_rows.get(f"q{i}")]
                    if still_empty:
                        exact_parts = []
                        exact_index_map = []
                        for j, i in enumerate(still_empty):
                            _norm, clean_title, _query_title, _raw_title, _source_name, _source_observed_at = batch[i]
                            anchor = str(clean_title or "").strip()
                            if len(anchor) < 2:
                                continue
                            exact_parts.append(
                                f'query games "e{j}" {{ fields id,name,platforms,alternative_names.name,'
                                'first_release_date,version_parent,version_parent.platforms; '
                                f'where name = {json.dumps(anchor)}; limit 20; }};'
                            )
                            exact_index_map.append((f"e{j}", f"q{i}"))
                        if exact_parts:
                            local["provider_exact_name_batches"] += 1
                            try:
                                er = _cfg("_igdb_post_with_retry", _igdb_post_with_retry)(
                                    "https://api.igdb.com/v4/multiquery",
                                    data="\n".join(exact_parts).encode("utf-8"), headers=headers,
                                    timeout=(8, 35), stats=local,
                                )
                                if er is not None and er.status_code < 400:
                                    emap = {a: b for a, b in exact_index_map}
                                    for entry in er.json() or []:
                                        if not isinstance(entry, dict):
                                            continue
                                        qname = emap.get(str(entry.get("name") or ""))
                                        if not qname:
                                            continue
                                        rows = list(entry.get("result") or [])
                                        if rows:
                                            local["provider_exact_name_candidates"] += len(rows)
                                            batch_rows[qname] = rows
                            except Exception:
                                pass

                    # Last batched discovery route: case-insensitive name infix.  It
                    # is deliberately only used when all exact provider search paths
                    # above yielded no rows; acceptance remains exact/high-confidence.
                    still_empty = [i for i in range(len(batch)) if not batch_rows.get(f"q{i}")]
                    if still_empty:
                        infix_parts = []
                        index_map = []
                        for j, i in enumerate(still_empty):
                            _norm, clean_title, _query_title, _raw_title, _source_name, _source_observed_at = batch[i]
                            # Keep provider punctuation for infix matching; JSON
                            # quoting handles apostrophes/Unicode safely.
                            anchor = str(clean_title or "").strip()
                            if len(anchor) < 3:
                                continue
                            infix_parts.append(
                                f'query games "i{j}" {{ fields id,name,platforms,alternative_names.name,'
                                'first_release_date,version_parent,version_parent.platforms; '
                                f'where name ~ *{json.dumps(anchor)}*; limit 20; }};'
                            )
                            index_map.append((f"i{j}", f"q{i}"))
                        if infix_parts:
                            local["provider_infix_batches"] += 1
                            try:
                                ir = _cfg("_igdb_post_with_retry", _igdb_post_with_retry)(
                                    "https://api.igdb.com/v4/multiquery",
                                    data="\n".join(infix_parts).encode("utf-8"), headers=headers,
                                    timeout=(8, 35), stats=local,
                                )
                                if ir is not None and ir.status_code < 400:
                                    imap = {a: b for a, b in index_map}
                                    for entry in ir.json() or []:
                                        if not isinstance(entry, dict):
                                            continue
                                        qname = imap.get(str(entry.get("name") or ""))
                                        if qname:
                                            batch_rows[qname] = list(entry.get("result") or [])
                            except Exception:
                                pass

                    # 0.1.316: on 16 November 2026 the `search` directive answered an
                    # entirely empty multiquery (HTTP 200, []) while the same search on
                    # /v4/games found « Star Trek: Armada 2 » or « The Chronicles of Riddick:
                    # Assault on Dark Athena ». Exact/infix rescues cannot bridge a colon or a
                    # numeral, so 827 titles stayed unmatched. Titles still empty here get one
                    # paced /v4/games search each; acceptance stays in the strict picker.
                    still_empty = [i for i in range(len(batch)) if not batch_rows.get(f"q{i}")]
                    for i in still_empty:
                        rows = _cfg("_igdb_single_title_search", _igdb_single_title_search)(
                            batch[i][2], headers=headers, stats=local)
                        local["single_query_fallbacks"] += 1
                        if rows:
                            batch_rows[f"q{i}"] = list(rows)

                # v0.1.109 / v32: a non-empty IGDB Games `search` result is not proof
                # that discovery succeeded. For many legacy/delisted/console titles it returns
                # loosely related rows while the dedicated Search endpoint contains the exact
                # game through an alternative name. Previous releases only queried Search when
                # the *whole batch* was empty, so those titles could never reach the strict
                # picker. Probe Search for each item whose current rows still do not produce a
                # deterministic match, hydrate the referenced game IDs, then MERGE the rows.
                # Acceptance remains entirely in _igdb_pick_title_candidate: broad discovery,
                # strict validation.
                unresolved_for_search = []
                for i, (bnorm, bclean, bquery, braw, _bsource, bdate) in enumerate(batch):
                    current_rows = list(batch_rows.get(f"q{i}") or [])
                    allow_np = bnorm in allow_non_pc_norms or bnorm.split('|year:', 1)[0] in allow_non_pc_norms
                    picked, _pick_kind = _cfg("_igdb_pick_title_candidate", _igdb_pick_title_candidate)(
                        bclean, current_rows, allow_non_pc=allow_np, source_title=braw, source_name=_bsource, source_observed_at=bdate
                    )
                    # v33: dedicated Search must run for every unresolved title, including
                    # EMPTY rows in a mixed multiquery batch. v32 only rescued non-empty
                    # wrong candidate sets; the exact/infix fallback for empty rows was
                    # nested under the whole-batch-empty branch, so a single successful
                    # neighbour could suppress Search for titles such as console/delisted
                    # games. Discovery is broad; acceptance remains strict below.
                    if not picked:
                        if current_rows:
                            local["provider_rescue_nonempty_rows"] += 1
                        else:
                            local["provider_rescue_empty_rows"] += 1
                        unresolved_for_search.append((i, bquery))
                if False and unresolved_for_search:
                    search_parts = []
                    search_map = {}
                    for j, (i, query_title) in enumerate(unresolved_for_search):
                        search_parts.append(
                            f'query search "r{j}" {{ search {json.dumps(query_title)}; '
                            'fields game,name,alternative_name; where game != null; limit 30; };'
                        )
                        search_map[f"r{j}"] = i
                    rescue_ids: dict[int, list[str]] = {i: [] for i, _q in unresolved_for_search}
                    local["provider_rescue_search_batches"] += 1
                    try:
                        sr = _cfg("_igdb_post_with_retry", _igdb_post_with_retry)(
                            "https://api.igdb.com/v4/multiquery",
                            data="\n".join(search_parts).encode("utf-8"), headers=headers,
                            timeout=(8, 35), stats=local,
                        )
                        if sr is not None and sr.status_code < 400:
                            for entry in sr.json() or []:
                                if not isinstance(entry, dict):
                                    continue
                                idx = search_map.get(str(entry.get("name") or ""))
                                if idx is None:
                                    continue
                                for hit in entry.get("result") or []:
                                    if not isinstance(hit, dict):
                                        continue
                                    game = hit.get("game")
                                    gid = game.get("id") if isinstance(game, dict) else game
                                    gid = str(gid or "")
                                    if gid.isdigit() and gid not in rescue_ids[idx]:
                                        rescue_ids[idx].append(gid)
                    except Exception:
                        rescue_ids = {i: [] for i, _q in unresolved_for_search}
                    all_rescue_ids = list(dict.fromkeys(gid for ids in rescue_ids.values() for gid in ids))
                    rescue_details: dict[str, dict[str, Any]] = {}
                    if all_rescue_ids:
                        local["provider_rescue_search_candidates"] += len(all_rescue_ids)
                        try:
                            detail_query = (
                                "fields id,name,platforms,alternative_names.name,first_release_date,"
                                "version_parent,version_parent.platforms; "
                                f"where id = ({','.join(all_rescue_ids[:500])}); limit 500;"
                            )
                            dr = _cfg("_igdb_post_with_retry", _igdb_post_with_retry)(
                                "https://api.igdb.com/v4/games",
                                data=detail_query.encode("utf-8"), headers=headers,
                                timeout=(8, 35), stats=local,
                            )
                            local["provider_rescue_detail_requests"] += 1
                            if dr is not None and dr.status_code < 400:
                                for row in dr.json() or []:
                                    if isinstance(row, dict) and str(row.get("id") or "").isdigit():
                                        rescue_details[str(row["id"])] = row
                        except Exception:
                            rescue_details = {}
                    for idx, ids in rescue_ids.items():
                        existing = list(batch_rows.get(f"q{idx}") or [])
                        seen = {str(r.get("id") or "") for r in existing if isinstance(r, dict)}
                        for gid in ids:
                            row = rescue_details.get(gid)
                            if row is not None and gid not in seen:
                                existing.append(row)
                                seen.add(gid)
                        if existing:
                            batch_rows[f"q{idx}"] = existing

                # v34: after broad Games/Search discovery, run a deterministic provider
                # closure for every title that the strict picker still rejects -- not only
                # rows that are completely empty. This closes the remaining gap where Games
                # search returned plausible-but-wrong rows and Search still omitted the exact
                # title. Query exact primary-name variants and IGDB alternative_names, hydrate
                # referenced games, then let the same strict picker decide.
                strict_unresolved: list[int] = []
                for i, (bnorm, bclean, _bquery, braw, _bsource, bdate) in enumerate(batch):
                    current_rows = list(batch_rows.get(f"q{i}") or [])
                    allow_np = bnorm in allow_non_pc_norms or bnorm.split('|year:', 1)[0] in allow_non_pc_norms
                    picked, _kind = _cfg("_igdb_pick_title_candidate", _igdb_pick_title_candidate)(
                        bclean, current_rows, allow_non_pc=allow_np, source_title=braw, source_name=_bsource, source_observed_at=bdate
                    )
                    if not picked:
                        strict_unresolved.append(i)

                if strict_unresolved:
                    anchor_map: list[tuple[int, str]] = []
                    for i in strict_unresolved:
                        _norm, clean_title, _query_title, raw_title, source_name, _source_observed_at = batch[i]
                        candidates = [clean_title]
                        candidates.extend(lookup_title_variants(clean_title, source=source_name)[:8])
                        if raw_title and raw_title != clean_title:
                            candidates.extend(lookup_title_variants(raw_title, source=source_name)[:8])
                        seen_anchor: set[str] = set()
                        for anchor in candidates:
                            anchor = str(anchor or "").strip()
                            akey = _provider_exact_anchor_key(anchor)
                            if len(anchor) < 2 or not akey or akey in seen_anchor:
                                continue
                            seen_anchor.add(akey)
                            anchor_map.append((i, anchor))
                            if len(seen_anchor) >= 8:
                                break

                    # Primary-name exact queries, chunked because IGDB multiquery allows
                    # at most ten subqueries per request.
                    for base in range(0, len(anchor_map), 10):
                        chunk = anchor_map[base:base + 10]
                        parts2 = []
                        map2 = {}
                        for j, (idx, anchor) in enumerate(chunk):
                            name = f"v{j}"
                            parts2.append(
                                f'query games "{name}" {{ fields id,name,platforms,alternative_names.name,'
                                'first_release_date,version_parent,version_parent.platforms; '
                                f'where name = {json.dumps(anchor)}; limit 20; }};'
                            )
                            map2[name] = idx
                        if not parts2:
                            continue
                        local["provider_strict_variant_batches"] += 1
                        try:
                            er = _cfg("_igdb_post_with_retry", _igdb_post_with_retry)(
                                "https://api.igdb.com/v4/multiquery", data="\n".join(parts2).encode("utf-8"),
                                headers=headers, timeout=(8, 35), stats=local,
                            )
                            if er is not None and er.status_code < 400:
                                for entry in er.json() or []:
                                    if not isinstance(entry, dict):
                                        continue
                                    idx = map2.get(str(entry.get("name") or ""))
                                    if idx is None:
                                        continue
                                    rows2 = [x for x in (entry.get("result") or []) if isinstance(x, dict)]
                                    local["provider_strict_variant_candidates"] += len(rows2)
                                    existing_rows = list(batch_rows.get(f"q{idx}") or [])
                                    seen_ids = {str(x.get("id") or "") for x in existing_rows if isinstance(x, dict)}
                                    for row2 in rows2:
                                        rid = str(row2.get("id") or "")
                                        if rid and rid not in seen_ids:
                                            existing_rows.append(row2); seen_ids.add(rid)
                                    batch_rows[f"q{idx}"] = existing_rows
                        except Exception:
                            pass

                    # IGDB stores many legacy/localized names only in alternative_names.
                    # Recompute unresolved rows after exact primary-name discovery so successful
                    # titles do not pay for another provider request. Exact alternative-name
                    # equality is discovery-only; hydrated games still pass the strict picker.
                    alt_targets: set[int] = set()
                    for i in strict_unresolved:
                        bnorm, bclean, _bquery, braw, _bsource, bdate = batch[i]
                        current_rows = list(batch_rows.get(f"q{i}") or [])
                        allow_np = bnorm in allow_non_pc_norms or bnorm.split('|year:', 1)[0] in allow_non_pc_norms
                        picked, _kind = _cfg("_igdb_pick_title_candidate", _igdb_pick_title_candidate)(
                            bclean, current_rows, allow_non_pc=allow_np, source_title=braw, source_name=_bsource, source_observed_at=bdate
                        )
                        if not picked:
                            alt_targets.add(i)
                    alt_anchor_map = [(idx, anchor) for idx, anchor in anchor_map if idx in alt_targets]
                    alt_ids: dict[int, list[str]] = {i: [] for i in alt_targets}
                    for base in range(0, len(alt_anchor_map), 10):
                        chunk = alt_anchor_map[base:base + 10]
                        parts3 = []
                        map3 = {}
                        for j, (idx, anchor) in enumerate(chunk):
                            name = f"a{j}"
                            parts3.append(
                                f'query alternative_names "{name}" {{ fields game,name; '
                                f'where name = {json.dumps(anchor)}; limit 20; }};'
                            )
                            map3[name] = idx
                        if not parts3:
                            continue
                        local["provider_alt_name_batches"] += 1
                        try:
                            ar = _cfg("_igdb_post_with_retry", _igdb_post_with_retry)(
                                "https://api.igdb.com/v4/multiquery", data="\n".join(parts3).encode("utf-8"),
                                headers=headers, timeout=(8, 35), stats=local,
                            )
                            if ar is not None and ar.status_code < 400:
                                for entry in ar.json() or []:
                                    if not isinstance(entry, dict):
                                        continue
                                    idx = map3.get(str(entry.get("name") or ""))
                                    if idx is None:
                                        continue
                                    for hit in entry.get("result") or []:
                                        if not isinstance(hit, dict):
                                            continue
                                        game = hit.get("game")
                                        gid = game.get("id") if isinstance(game, dict) else game
                                        gid = str(gid or "")
                                        if gid.isdigit() and gid not in alt_ids[idx]:
                                            alt_ids[idx].append(gid)
                        except Exception:
                            pass
                    all_alt_ids = list(dict.fromkeys(gid for ids in alt_ids.values() for gid in ids))
                    if all_alt_ids:
                        local["provider_alt_name_candidates"] += len(all_alt_ids)
                        try:
                            detail_query = (
                                "fields id,name,platforms,alternative_names.name,first_release_date,"
                                "version_parent,version_parent.platforms; "
                                f"where id = ({','.join(all_alt_ids[:500])}); limit 500;"
                            )
                            dr = _cfg("_igdb_post_with_retry", _igdb_post_with_retry)(
                                "https://api.igdb.com/v4/games", data=detail_query.encode("utf-8"),
                                headers=headers, timeout=(8, 35), stats=local,
                            )
                            local["provider_alt_name_detail_requests"] += 1
                            details = {}
                            if dr is not None and dr.status_code < 400:
                                for row3 in dr.json() or []:
                                    if isinstance(row3, dict) and str(row3.get("id") or "").isdigit():
                                        details[str(row3["id"])] = row3
                            for idx, ids in alt_ids.items():
                                existing_rows = list(batch_rows.get(f"q{idx}") or [])
                                seen_ids = {str(x.get("id") or "") for x in existing_rows if isinstance(x, dict)}
                                for gid in ids:
                                    row3 = details.get(gid)
                                    if row3 is not None and gid not in seen_ids:
                                        existing_rows.append(row3); seen_ids.add(gid)
                                batch_rows[f"q{idx}"] = existing_rows
                        except Exception:
                            pass
            elif r is not None and r.status_code in {401, 403}:
                local["query_errors"] += len(batch)
                return {}, local
        except Exception:
            batch_rows = None

        if batch_rows is None:
            local["multiquery_fallback_batches"] += 1
            returned: dict[str, list[dict[str, Any]]] = {}
            for i, (_norm, _clean, query_title, _raw_title, _source_name, _source_observed_at) in enumerate(batch):
                rows = _igdb_single_title_search(query_title, headers=headers, stats=local)
                local["single_query_fallbacks"] += 1
                if rows is None:
                    local["query_errors"] += 1
                    continue
                returned[f"q{i}"] = rows
            return returned, local
        return batch_rows, local

    batches = [pending[base:base + 10] for base in range(0, len(pending), 10)]
    try:
        configured_workers = int(os.getenv("GSH_IGDB_TITLE_WORKERS", "8") or 8)
    except Exception:
        configured_workers = 8
    # Keep unit tests deterministic unless a test explicitly opts into concurrency.
    default_workers = 1 if os.getenv("PYTEST_CURRENT_TEST") and "GSH_IGDB_TITLE_WORKERS" not in os.environ else configured_workers
    # IGDB explicitly allows up to 8 open requests. Request starts are still
    # globally paced below 4 req/s, so using the full concurrency window hides the
    # multi-second WAN latency observed in real diagnostics without exceeding quota.
    workers = max(1, min(default_workers, 8))
    stats["workers"] = workers

    def absorb_local(local: dict[str, int]) -> None:
        for key in ("requests", "retries", "rate_limited", "network_errors", "auth_errors",
                    "query_errors", "multiquery_fallback_batches", "single_query_fallbacks",
                    "provider_search_batches", "provider_search_candidates",
                    "provider_search_detail_requests", "provider_exact_name_batches",
                    "provider_exact_name_candidates", "provider_infix_batches",
                    "provider_rescue_search_batches", "provider_rescue_search_candidates",
                    "provider_rescue_detail_requests", "provider_rescue_empty_rows",
                    "provider_rescue_nonempty_rows", "provider_strict_variant_batches",
                    "provider_strict_variant_candidates", "provider_alt_name_batches",
                    "provider_alt_name_candidates", "provider_alt_name_detail_requests"):
            stats[key] = int(stats.get(key) or 0) + int(local.get(key) or 0)

    def process_batch(batch: list[tuple[str, str, str, str, str, str]], returned: dict[str, list[dict[str, Any]]]) -> None:
        for i, (norm, clean, query_title, raw_source_title, source_name, source_observed_at) in enumerate(batch):
            key = f"q{i}"
            if key not in returned:
                if diagnostics is not None:
                    try:
                        diagnostics.emit(
                            "igdb_title_lookup", status="provider_error", source="network",
                            title=clean, lookup_norm=norm, query_title=query_title,
                            allow_non_pc=(norm in allow_non_pc_norms or norm.split('|year:', 1)[0] in allow_non_pc_norms),
                        )
                    except Exception:
                        pass
                stats["processed"] += 1
                stats["remaining"] = max(0, int(stats["remaining"]) - 1)
                continue
            candidate_rows = returned.get(key, [])
            igdb_id, kind = _cfg("_igdb_pick_title_candidate", _igdb_pick_title_candidate)(
                clean, candidate_rows, allow_non_pc=(norm in allow_non_pc_norms or norm.split('|year:', 1)[0] in allow_non_pc_norms), source_title=raw_source_title, source_name=source_name, source_observed_at=source_observed_at
            )
            if igdb_id:
                out[norm] = igdb_id
                stats["_match_kinds"][norm] = kind
                if kind in {"exact", "exact_cross_platform", "exact_observed_near"}:
                    stats["exact"] += 1
                elif kind == "exact_year":
                    stats["exact_year"] += 1
                elif kind == "exact_parent":
                    stats["exact_parent"] += 1
                elif kind == "alias_exact":
                    stats["alias_exact"] += 1
                else:
                    stats["fuzzy"] += 1
                cache[norm] = {"checked_at": now, "igdb_id": igdb_id, "status": kind, "title": clean, "normalizer_version": _LOOKUP_NORMALIZER_VERSION}
            elif kind == "ambiguous":
                stats["ambiguous"] += 1
                cache[norm] = {"checked_at": now, "igdb_id": "", "status": "ambiguous", "title": clean, "normalizer_version": _LOOKUP_NORMALIZER_VERSION,
                               "negative_checks": _next_negative_checks(cache.get(norm))}
            else:
                stats["misses"] += 1
                cache[norm] = {"checked_at": now, "igdb_id": "", "status": "miss", "title": clean, "normalizer_version": _LOOKUP_NORMALIZER_VERSION,
                               "negative_checks": _next_negative_checks(cache.get(norm))}
            if diagnostics is not None:
                try:
                    candidates = []
                    for cand in list(candidate_rows or [])[:20]:
                        if not isinstance(cand, dict):
                            continue
                        candidates.append({
                            "id": cand.get("id"), "name": cand.get("name"),
                            "first_release_date": cand.get("first_release_date"),
                            "platforms": cand.get("platforms") or [],
                            "alternative_names": [str(x.get("name")) for x in (cand.get("alternative_names") or [])[:5] if isinstance(x, dict) and x.get("name")],
                        })
                    diagnostics.emit(
                        "igdb_title_lookup", status=kind, source="network",
                        title=clean, lookup_norm=norm, query_title=query_title, source_title=raw_source_title, source_name=source_name, source_observed_at=source_observed_at,
                        allow_non_pc=(norm in allow_non_pc_norms or norm.split('|year:', 1)[0] in allow_non_pc_norms), candidate_count=len(candidate_rows or []),
                        candidates=candidates, picked_igdb_id=igdb_id,
                        provider_rescue_search_batches=int(stats.get("provider_rescue_search_batches") or 0),
                        provider_rescue_search_candidates=int(stats.get("provider_rescue_search_candidates") or 0),
                        provider_rescue_detail_requests=int(stats.get("provider_rescue_detail_requests") or 0),
                        provider_rescue_empty_rows=int(stats.get("provider_rescue_empty_rows") or 0),
                        provider_rescue_nonempty_rows=int(stats.get("provider_rescue_nonempty_rows") or 0),
                        provider_strict_variant_batches=int(stats.get("provider_strict_variant_batches") or 0),
                        provider_strict_variant_candidates=int(stats.get("provider_strict_variant_candidates") or 0),
                        provider_alt_name_batches=int(stats.get("provider_alt_name_batches") or 0),
                        provider_alt_name_candidates=int(stats.get("provider_alt_name_candidates") or 0),
                        provider_alt_name_detail_requests=int(stats.get("provider_alt_name_detail_requests") or 0),
                    )
                except Exception:
                    pass
            stats["processed"] += 1
            stats["remaining"] = max(0, int(stats["remaining"]) - 1)

    if workers == 1:
        for batch in batches:
            returned, local = fetch_batch(batch)
            absorb_local(local)
            process_batch(batch, returned)
            emit(f"IGDB direct: {stats['processed']}/{stats['requested']} titre(s) traités")
    else:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="gsh-igdb-title") as pool:
            futures = {pool.submit(fetch_batch, batch): batch for batch in batches}
            for future in as_completed(futures):
                batch = futures[future]
                try:
                    returned, local = future.result()
                except Exception:
                    returned, local = {}, {"query_errors": len(batch)}
                absorb_local(local)
                process_batch(batch, returned)
                emit(f"IGDB direct: {stats['processed']}/{stats['requested']} titre(s) traités")

    # Second-chance provider search for exact misses/ambiguities. The variants are
    # deliberately generated only after the precise query failed, and only remove
    # packaging/edition decoration. With working multiquery this costs at most one
    # request per 10 fallback variants instead of one request per title.
    fallback_candidates: dict[str, tuple[str, str, str, str, list[str]]] = {}
    for norm, clean, _query_title, raw_source_title, source_name, source_observed_at in pending:
        if norm in out:
            continue
        row = cache.get(norm) if isinstance(cache.get(norm), dict) else {}
        if str(row.get("status") or "") not in {"miss", "ambiguous"}:
            continue
        variants = [
            v for v in _source_variants_with_identity_override(raw_source_title or clean, source_name)[1:]
            if lookup_normalized_title(v) != norm
        ]
        if variants:
            fallback_candidates[norm] = (clean, raw_source_title, source_name, source_observed_at, variants[:16])

    max_rounds = max((len(v[4]) for v in fallback_candidates.values()), default=0)
    stats["fallback_rounds"] = max_rounds
    for round_index in range(max_rounds):
        fallback_jobs: list[tuple[str, str, str, str, str, str]] = []
        for norm, (clean, raw_source_title, source_name, source_observed_at, variants) in fallback_candidates.items():
            if norm in out or round_index >= len(variants):
                continue
            variant = variants[round_index]
            fallback_jobs.append((norm, variant, _igdb_search_title(variant), raw_source_title, source_name, source_observed_at))
        if not fallback_jobs:
            continue
        stats["fallback_queries"] += len(fallback_jobs)
        stats["fallback_round"] = round_index + 1
        stats["fallback_total"] = len(fallback_jobs)
        stats["fallback_processed"] = 0
        stats["fallback_remaining"] = len(fallback_jobs)
        emit(
            f"IGDB variantes: tour {round_index + 1}/{max_rounds} · 0/{len(fallback_jobs)} titre(s)",
            phase="igdb_fallback",
        )
        fallback_batches = [fallback_jobs[i:i + 10] for i in range(0, len(fallback_jobs), 10)]

        def process_fallback_batch(batch: list[tuple[str, str, str, str, str, str]], returned: dict[str, list[dict[str, Any]]]) -> None:
            for i, (orig_norm, variant, query_title, raw_source_title, source_name, source_observed_at) in enumerate(batch):
                rows = returned.get(f"q{i}", [])
                allow_non_pc = orig_norm in allow_non_pc_norms or orig_norm.split('|year:', 1)[0] in allow_non_pc_norms
                igdb_id, kind = _cfg("_igdb_pick_title_candidate", _igdb_pick_title_candidate)(
                    variant, rows, allow_non_pc=allow_non_pc, source_title=raw_source_title, source_name=source_name, source_observed_at=source_observed_at
                )
                if not igdb_id:
                    if diagnostics is not None:
                        try:
                            diagnostics.emit(
                                "igdb_title_lookup", status=f"fallback_{kind}", source="network_fallback",
                                title=fallback_candidates.get(orig_norm, (variant, "", "", "", []))[0],
                                fallback_title=variant, lookup_norm=orig_norm, query_title=query_title,
                                source_title=raw_source_title, source_name=source_name, source_observed_at=source_observed_at,
                                candidate_count=len(rows),
                                candidates=[{
                                    "id": cand.get("id"), "name": cand.get("name"),
                                    "first_release_date": cand.get("first_release_date"),
                                    "platforms": cand.get("platforms") or [],
                                    "alternative_names": [str(x.get("name")) for x in (cand.get("alternative_names") or [])[:8] if isinstance(x, dict) and x.get("name")],
                                } for cand in list(rows or [])[:20] if isinstance(cand, dict)],
                            )
                        except Exception:
                            pass
                    continue
                fallback_kind = f"fallback_{kind}"
                previous_status = str((cache.get(orig_norm) or {}).get("status") or "")
                if previous_status == "miss" and stats.get("misses", 0):
                    stats["misses"] -= 1
                elif previous_status == "ambiguous" and stats.get("ambiguous", 0):
                    stats["ambiguous"] -= 1
                clean = fallback_candidates.get(orig_norm, (variant, "", "", "", []))[0]
                out[orig_norm] = igdb_id
                stats["_match_kinds"][orig_norm] = fallback_kind
                stats["fallback_resolved"] += 1
                cache[orig_norm] = {
                    "checked_at": now, "igdb_id": igdb_id, "status": fallback_kind,
                    "title": clean, "fallback_title": variant,
                    "normalizer_version": _LOOKUP_NORMALIZER_VERSION,
                }
                if diagnostics is not None:
                    try:
                        diagnostics.emit(
                            "igdb_title_lookup", status=fallback_kind, source="network_fallback",
                            title=clean, fallback_title=variant, lookup_norm=orig_norm,
                            query_title=query_title, source_title=raw_source_title, source_name=source_name, source_observed_at=source_observed_at, picked_igdb_id=igdb_id, candidate_count=len(rows),
                            fallback_round=round_index + 1,
                        )
                    except Exception:
                        pass

        # v0.1.80: the fallback phase used to become serial again after the fast
        # concurrent direct pass. With thousands of misses this looked frozen for many
        # minutes and emitted no progress. Reuse the same bounded worker pool and the
        # global IGDB rate limiter so fallback remains quota-safe but responsive.
        if workers == 1:
            fetched = []
            for batch in fallback_batches:
                returned, local = fetch_batch(batch)
                fetched.append((batch, returned, local))
                absorb_local(local)
                process_fallback_batch(batch, returned)
                stats["fallback_processed"] += len(batch)
                stats["fallback_remaining"] = max(0, stats["fallback_total"] - stats["fallback_processed"])
                emit(
                    f"IGDB variantes: tour {round_index + 1}/{max_rounds} · {stats['fallback_processed']}/{stats['fallback_total']} titre(s)",
                    phase="igdb_fallback",
                )
        else:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="gsh-igdb-fallback") as pool:
                futures = {pool.submit(fetch_batch, batch): batch for batch in fallback_batches}
                for future in as_completed(futures):
                    batch = futures[future]
                    try:
                        returned, local = future.result()
                    except Exception:
                        returned, local = {}, {"query_errors": len(batch)}
                    absorb_local(local)
                    process_fallback_batch(batch, returned)
                    stats["fallback_processed"] += len(batch)
                    stats["fallback_remaining"] = max(0, stats["fallback_total"] - stats["fallback_processed"])
                    emit(
                        f"IGDB variantes: tour {round_index + 1}/{max_rounds} · {stats['fallback_processed']}/{stats['fallback_total']} titre(s)",
                        phase="igdb_fallback",
                    )

    try:
        _write_json_atomic(_cfg("_IGDB_TITLE_CACHE", _IGDB_TITLE_CACHE), cache)
    except Exception:
        pass
    emit("Recherche directe IGDB terminée")
    return out, stats

# v54: audited cross-provider pairs that cannot describe the same product.  These
# are safer than title-only exceptions: the cleanup fires only when the stale external
# id is present *together with* the verified Steam product that contradicts it.
_KNOWN_CROSS_ID_MISMATCH_RULES = (
    ({"steam_appid": {"883710"}}, {"gog_product_id": {"1534123252"}}, "resident_evil_2_remake_with_classic_gog_id"),
    ({"steam_appid": {"1693980"}}, {"gog_product_id": {"1312818781"}}, "dead_space_2023_with_2008_gog_id"),
    ({"steam_appid": {"703860"}}, {"gog_product_id": {"1207659233"}}, "grid_2019_with_2008_gog_id"),
    ({"steam_appid": {"1946700"}}, {"gog_product_id": {"1455107123"}}, "layers_of_fear_2023_with_2016_gog_id"),
)


def _known_cross_id_mismatch(ids: dict[str, str] | None) -> tuple[dict[str, set[str]], str | None]:
    ids = {str(k): str(v) for k, v in (ids or {}).items() if str(v).strip()}
    bad: dict[str, set[str]] = defaultdict(set)
    reasons: list[str] = []
    for required, rejected, reason in _KNOWN_CROSS_ID_MISMATCH_RULES:
        if not all(str(ids.get(namespace) or "") in values for namespace, values in required.items()):
            continue
        hit = False
        for namespace, values in rejected.items():
            current = str(ids.get(namespace) or "")
            if current and current in values:
                bad[namespace].add(current)
                hit = True
        if hit:
            reasons.append(reason)
    return dict(bad), (",".join(sorted(set(reasons))) if reasons else None)


_KNOWN_IDENTITY_MISMATCH_RULES = (
    # v51: LinuxRuleZ/PCGW metadata for SimCity 2013 leaked the release year as a
    # fake GOG product id. SimCity 2013 is not identified by GOG product ``2013``;
    # preserve the valid PCGamingWiki id and remove only that impossible provider id.
    (
        re.compile(r"^Sim\s*City\s+2013\s*\+\s*Cities\s+of\s+Tomorrow\s+Expansion\s+Pack", re.I),
        {"gog_product_id": {"2013"}},
        "simcity_2013_bogus_gog_year_id",
    ),
    # The 2026-10-16 matched export exposed one stale/source-contaminated pair:
    # Steam 850980 / IGDB 9140 identify the original GUILTY GEAR, not STRIVE.
    # Drop only those exact IDs when the title itself explicitly says STRIVE, then let
    # the ordinary exact/local provider pipeline recover the already-known STRIVE row.
    (
        re.compile(r"\bGUILTY\s+GEAR\b.*\bSTRIVE\b", re.I),
        {"steam_appid": {"850980"}, "igdb_id": {"9140"}},
        "guilty_gear_strive_wrong_original_game_ids",
    ),
    # 0.1.400 (GameDeck GD-GSH-IDENTITY-20261129): « Nexuiz (v.2.5.2) » is the free game
    # (DarkPlaces engine, last version 2.5.2). The only Steam app of that name, 96800, is
    # the commercial remake of 2012, which never carried a 2.x version: a release that
    # states version 2 is not that game.
    (
        re.compile(r"^\s*Nexuiz\b[^+]*\(\s*v\.?\s*2\.\d", re.I),
        {"steam_appid": {"96800"}, "igdb_id": {"10595"}},
        "nexuiz_free_game_with_2012_remake_ids",
    ),
)


def _known_identity_mismatch_for_rows(rows: list[CatalogItem]) -> tuple[dict[str, set[str]], str | None]:
    bad: dict[str, set[str]] = defaultdict(set)
    reasons: list[str] = []
    for item in rows:
        title = str(getattr(item, "title", "") or "")
        # 0.1.400: the provider title too, where a version or an edition is still written.
        provider_title = _item_source_title(item)
        for pattern, bad_ids, reason in _KNOWN_IDENTITY_MISMATCH_RULES:
            if not pattern.search(title) and not pattern.search(provider_title):
                continue
            reasons.append(reason)
            for namespace, values in bad_ids.items():
                bad[namespace].update(str(v) for v in values)
    return dict(bad), (",".join(sorted(set(reasons))) if reasons else None)


def _strip_known_identity_mismatches(rows: list[CatalogItem], *, diagnostics=None) -> dict[str, Any]:
    stats = {"items_touched": 0, "ids_removed": 0, "reasons": {}}
    bad, reason = _known_identity_mismatch_for_rows(rows)
    if not bad and not any(_known_cross_id_mismatch(strong_ids(item))[0] for item in rows):
        return stats
    for item in rows:
        changed = []
        item.external_ids = dict(item.external_ids or {})
        item_bad = {namespace: set(values) for namespace, values in bad.items()}
        cross_bad, cross_reason = _known_cross_id_mismatch(strong_ids(item))
        for namespace, values in cross_bad.items():
            item_bad.setdefault(namespace, set()).update(values)
        item_reason = ",".join(x for x in (reason, cross_reason) if x) or None
        namespace_aliases = {
            "steam_appid": ("steam_appid", "steam", "steam_store_appid", "steam_store"),
            "igdb_id": ("igdb_id", "igdb"),
            "gog_product_id": ("gog_product_id", "gog"),
            "epic_id": ("epic_id", "epic"),
            "pcgw_page_id": ("pcgw_page_id",),
            "vndb_id": ("vndb_id",),
            "itchio_project": ("itchio_project",),
        }
        for namespace, bad_values in item_bad.items():
            aliases = namespace_aliases.get(namespace, (namespace,))
            values = []
            if namespace == "steam_appid" and item.steam_appid:
                values.append(str(item.steam_appid))
            values.extend(str(item.external_ids.get(alias) or "").strip() for alias in aliases)
            current = next((value for value in values if value and value in bad_values), "")
            if not current:
                continue
            if namespace == "steam_appid":
                item.steam_appid = None
            for alias in aliases:
                item.external_ids.pop(alias, None)
            changed.append((namespace, current))
        if changed:
            item.extra = dict(item.extra or {})
            item.extra["identity_mismatch_removed"] = {"reason": item_reason, "ids": changed}
            stats["items_touched"] += 1
            stats["ids_removed"] += len(changed)
            stats["reasons"][item_reason or "known_mismatch"] = int(stats["reasons"].get(item_reason or "known_mismatch") or 0) + 1
            if diagnostics is not None:
                try:
                    diagnostics.emit(
                        "identity_known_mismatch", status="removed", title=item.title,
                        reason=item_reason, removed_ids=changed,
                    )
                except Exception:
                    pass
    return stats


def _finalize_known_identity_mismatch_cleanup(
    groups: dict[str, list[CatalogItem]], *, diagnostics=None,
) -> dict[str, Any]:
    """Re-apply audited mismatch removals after every provider/crosswalk pass.

    v51 removed known-bad source IDs before enrichment, but a positive historical or
    provider binding could re-introduce the same namespace later in the run.  The v53
    finalizer makes the cleanup idempotent at the publication boundary: item IDs are
    stripped again and automatic DB bindings are rewritten without the impossible ID.
    Locked/manual bindings are deliberately left untouched.
    """
    stats = {"items_touched": 0, "ids_removed": 0, "bindings_rewritten": 0, "bindings_deleted": 0}
    if not groups:
        return stats

    all_items = [item for rows in groups.values() for item in rows]
    item_stats = _strip_known_identity_mismatches(all_items, diagnostics=diagnostics)
    stats["items_touched"] = int(item_stats.get("items_touched") or 0)
    stats["ids_removed"] = int(item_stats.get("ids_removed") or 0)

    bindings = {row["binding_key"]: row for row in db.list_identity_bindings()}
    for norm, rows in groups.items():
        key = _binding_row_key(norm)
        row = bindings.get(key)
        if not row or bool(row.get("locked")):
            continue
        bad, reason = _known_identity_mismatch_for_rows(rows)
        # Raw stored ids: ``_binding_ids`` already hides structurally impossible
        # Steam/GOG ids from readers, this pass also removes them from SQLite.
        ids = _raw_binding_ids(row)
        cleaned = sanitize_store_ids(ids)
        removed = [(namespace, ids[namespace]) for namespace in ids if namespace not in cleaned]
        cross_bad, cross_reason = _known_cross_id_mismatch(cleaned)
        for namespace, values in cross_bad.items():
            bad.setdefault(namespace, set()).update(values)
        reason = ",".join(x for x in (reason, cross_reason) if x) or None
        if removed and not reason:
            reason = "invalid_store_id"
        for namespace, bad_values in bad.items():
            current = str(cleaned.get(namespace) or "").strip()
            if current and current in bad_values:
                cleaned.pop(namespace, None)
                removed.append((namespace, current))
        if not removed:
            continue
        if cleaned:
            method = str(row.get("match_method") or "identity")
            if "known_mismatch_cleanup_v53" not in method:
                method = (method + "+known_mismatch_cleanup_v53").strip("+")
            db.upsert_identity_binding(
                key,
                str(row.get("canonical_title") or (rows[0].title if rows else "")),
                cleaned,
                confidence=float(row.get("confidence") or 0),
                match_method=method,
                locked=False,
            )
            stats["bindings_rewritten"] += 1
        else:
            db.delete_identity_binding(key)
            stats["bindings_deleted"] += 1
        if diagnostics is not None:
            try:
                diagnostics.emit(
                    "identity_known_mismatch_finalizer", status="cleaned",
                    binding_key=key, title=rows[0].title if rows else "",
                    reason=reason, removed_ids=removed,
                )
            except Exception:
                pass
    return stats


def reconcile_gog_product_ownership(items: list[CatalogItem], *, diagnostics=None) -> dict[str, Any]:
    """Remove a parent/base GOG product id from unrelated core identities.

    The 2026-10-24 export exposed systematic external-id leakage: one GOG product id
    was copied from a base game to Steam-identified DLCs/expansions (Panzer Corps 2,
    Railway Empire 2, Old World, Craft the World, ...).  We only repair a product id
    when exactly one Steam/IGDB core carrying it is backed by the native ``GoG Revived``
    source.  Ambiguous products are left untouched. Manual/locked identity rows are
    also preserved.
    """
    stats = {
        "product_ids_checked": 0, "conflicts": 0, "owners_resolved": 0,
        "items_cleaned": 0, "bindings_rewritten": 0, "bindings_deleted": 0,
        "ambiguous_owner": 0, "locked_skipped": 0,
    }
    if not items:
        return stats

    def core_signature(item: CatalogItem) -> tuple[tuple[str, str], ...]:
        ids = strong_ids(item)
        return tuple(sorted(
            (key, str(ids.get(key) or "").strip())
            for key in ("steam_appid", "igdb_id")
            if str(ids.get(key) or "").strip()
        ))

    def native_gog(item: CatalogItem) -> bool:
        source_key = re.sub(r"[^a-z0-9]+", "-", str(getattr(item, "source", "") or "").casefold()).strip("-")
        return source_key == "gog-revived"

    by_product: dict[str, list[CatalogItem]] = defaultdict(list)
    for item in items:
        gpid = str(strong_ids(item).get("gog_product_id") or "").strip()
        if gpid:
            by_product[gpid].append(item)
    stats["product_ids_checked"] = len(by_product)

    binding_rows = {row["binding_key"]: row for row in db.list_identity_bindings()}
    rewritten_keys: set[str] = set()

    for gpid, rows in by_product.items():
        signatures = {core_signature(item) for item in rows if core_signature(item)}
        if len(signatures) <= 1:
            continue
        stats["conflicts"] += 1
        owner_signatures = {core_signature(item) for item in rows if native_gog(item) and core_signature(item)}
        if len(owner_signatures) != 1:
            stats["ambiguous_owner"] += 1
            continue
        owner_sig = next(iter(owner_signatures))
        stats["owners_resolved"] += 1

        for item in rows:
            sig = core_signature(item)
            if not sig or sig == owner_sig:
                continue
            identity = (item.extra or {}).get("identity") if isinstance(item.extra, dict) else {}
            if bool((identity or {}).get("locked")):
                stats["locked_skipped"] += 1
                continue
            ids = strong_ids(item)
            if str(ids.get("gog_product_id") or "") != gpid:
                continue
            item.external_ids = dict(item.external_ids or {})
            for alias in ("gog_product_id", "gog", "gog_slug"):
                item.external_ids.pop(alias, None)
            item.extra = dict(item.extra or {})
            item.extra["gog_product_ownership_cleanup_v54"] = {
                "removed_gog_product_id": gpid,
                "owner_core": dict(owner_sig),
                "conflicting_core": dict(sig),
            }
            # Recompute publication identity if an earlier phase had chosen GOG as the
            # canonical namespace. Steam/IGDB core ids remain untouched.
            if isinstance(identity, dict):
                fresh_ids = strong_ids(item)
                gid = canonical_game_id(item, fresh_ids)
                item.extra["identity"] = {
                    **identity,
                    "canonical_game_id": gid,
                    "release_id": release_id(item, gid),
                }
            stats["items_cleaned"] += 1

            key = _binding_row_key(normalized_title(item.title))
            if key in rewritten_keys:
                continue
            stored = binding_rows.get(key)
            if not stored or bool(stored.get("locked")):
                continue
            stored_ids = _raw_binding_ids(stored)
            if str(stored_ids.get("gog_product_id") or stored_ids.get("gog") or "") != gpid:
                continue
            stored_core = tuple(sorted(
                (name, str(stored_ids.get(name) or "").strip())
                for name in ("steam_appid", "igdb_id")
                if str(stored_ids.get(name) or "").strip()
            ))
            # Never mutate a title cache that belongs to a different core than the
            # concrete release being repaired.
            if stored_core and stored_core != sig:
                continue
            cleaned = dict(stored_ids)
            for alias in ("gog_product_id", "gog", "gog_slug"):
                cleaned.pop(alias, None)
            method = str(stored.get("match_method") or "identity")
            if "gog_ownership_v54" not in method:
                method = (method + "+gog_ownership_v54").strip("+")
            if cleaned:
                db.upsert_identity_binding(
                    key, str(stored.get("canonical_title") or item.title), cleaned,
                    confidence=float(stored.get("confidence") or 0),
                    match_method=method, locked=False,
                )
                stats["bindings_rewritten"] += 1
            else:
                db.delete_identity_binding(key)
                stats["bindings_deleted"] += 1
            rewritten_keys.add(key)

            if diagnostics is not None:
                try:
                    diagnostics.emit(
                        "identity_gog_ownership_v54", status="cleaned", title=item.title,
                        gog_product_id=gpid, owner_core=dict(owner_sig), conflicting_core=dict(sig),
                    )
                except Exception:
                    pass
    return stats


# v50: exact review resolutions derived from the exported review queue.  These rules
# operate on one *release* at a time because several reviewed names are genuine
# homonyms/re-releases (Evergarden, Flashback, Yakuza Kiwami) or feeds omit the
# edition suffix while still exposing a decisive build/version.  They are therefore
# intentionally narrower than normal title matching and never use fuzzy similarity.
_V50_REVIEW_IDENTITY_ALIASES = {
    "steam_appid", "steam", "steam_store_appid", "steam_store",
    "igdb_id", "igdb", "pcgw_page_id",
}


def _v50_review_version_text(item: CatalogItem) -> str:
    return _SPACE.sub(" ", str(getattr(item, "version", "") or "")).strip().casefold()


def _v50_review_build_digits(item: CatalogItem) -> str:
    value = _v50_review_version_text(item)
    m = re.search(r"(?:build|b)\s*[:#._-]?\s*(\d{5,})", value, re.I)
    if m:
        return m.group(1)
    if re.fullmatch(r"\d{5,}", value):
        return value
    return ""


def _v50_review_source_key(item: CatalogItem) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(getattr(item, "source", "") or "").casefold()).strip("-")


def _v50_review_raw_key(item: CatalogItem) -> str:
    return _SPACE.sub(" ", _item_source_title(item)).strip().casefold()


# "modern warfare ii" is also a substring of "modern warfare iii" (the 2023
# game): match the 2022 numeral as a whole word only.
_MWII_ROMAN = re.compile(r"\bmodern warfare ii\b")


def _v50_review_sensitive_item(item: CatalogItem) -> bool:
    """Titles where one stable text key can legitimately identify several products."""
    raw = _v50_review_raw_key(item)
    lookup = lookup_normalized_title(_item_source_title(item))
    return any((
        lookup in {
            "evergarden", "flashback", "yakuza kiwami", "sleeping dogs",
            "dead space", "dead space remake", "grid", "layers of fear", "riven", "resident evil",
            "resident evil 2", "gabriel knight sins of the fathers",
            "pac man museum",
        },
        raw.startswith("resident evil 2 / biohazard re"),
        raw.startswith("riven: the sequel to myst") or raw.startswith("riven the sequel to myst"),
        raw.startswith("pac-man museum+") or raw.startswith("pac man museum+"),
        "grand theft auto" in lookup and ("san andreas" in lookup or "vice city" in lookup),
        "life is strange" in lookup and "before the storm" in lookup,
        "call of duty" in lookup and _MWII_ROMAN.search(lookup) is not None,
        "city car driving" in lookup,
        "dirt rally" in lookup,
        raw.startswith("dark souls ii"),
        raw.startswith("fallout 3") and ("game of the year" in raw or "goty" in raw),
    ))


def _v50_review_item_resolution(item: CatalogItem) -> tuple[dict[str, str], str] | None:
    """Return one verified review identity from exact release/build evidence.

    The helper is deliberately fail-closed.  Unknown versions of same-name reissues
    return ``None`` so group-level title propagation is blocked by
    ``_v50_review_sensitive_item`` rather than guessing an edition.
    """
    raw = _v50_review_raw_key(item)
    lookup = lookup_normalized_title(_item_source_title(item))
    version = _v50_review_version_text(item)
    version_clean = re.sub(r"^v\s*", "", version, flags=re.I)
    build = _v50_review_build_digits(item)
    observed = strong_ids(item)
    source_key = _v50_review_source_key(item)

    # v54: same-name originals/remakes/reissues observed in the 2026-10-24 matched
    # export. Explicit release/build evidence wins over a previously propagated core
    # ID, because correcting that stale propagation is the purpose of this branch.
    # Unknown/plain releases deliberately return None and therefore remain isolated
    # by the review-sensitive propagation guard.
    if lookup == "resident evil 2" or raw.startswith("resident evil 2 / biohazard re"):
        remake = bool(
            "remake" in raw or "biohazard re:2" in raw or "biohazard re 2" in raw
            or "deluxe edition" in raw or build in {"8814181", "10974716", "11026357", "11636119"}
            or version_clean in {"20220613", "1.05", "1.04", "1.02"}
        )
        classic = bool("(1998" in raw or "1998)" in raw)
        # GOG product 1534123252 is the classic release. The GoG Revived row used the
        # same plain display name as the remake, which is how the v53 catalog attached
        # that provider id to Steam 883710.
        if source_key == "gog-revived" and str(observed.get("gog_product_id") or "") == "1534123252":
            classic = True
            remake = False
        if remake:
            return {"steam_appid": "883710", "igdb_id": "19686"}, "resident_evil_2_remake_release_evidence"
        if classic:
            return {"steam_appid": "4249110", "igdb_id": "396728"}, "resident_evil_2_1998_release_evidence"
        if str(observed.get("steam_appid") or "") == "4249110":
            return {"steam_appid": "4249110", "igdb_id": "396728"}, "resident_evil_2_1998_existing_core"
        if str(observed.get("steam_appid") or "") == "883710":
            return {"steam_appid": "883710", "igdb_id": "19686"}, "resident_evil_2_remake_existing_core"
        return None

    # "Dead Space Remake …" titles keep the word in their lookup key, so they never
    # entered the plain "dead space" branch and a lookup variant without "Remake"
    # attached them to the 2008 game (0.1.453 catalogue, torrminatorr rows).
    if lookup in {"dead space", "dead space remake"}:
        if "(2023" in raw or "remake" in raw or build == "10602756":
            return {"steam_appid": "1693980", "igdb_id": "159119"}, "dead_space_2023_release_evidence"
        if "(2008" in raw or version_clean in {"1.0.0.222", "1.0.0.2.2"} or build == "252137":
            return {"steam_appid": "17470", "igdb_id": "37"}, "dead_space_2008_release_evidence"
        if str(observed.get("steam_appid") or "") == "1693980":
            return {"steam_appid": "1693980", "igdb_id": "159119"}, "dead_space_2023_existing_core"
        if str(observed.get("steam_appid") or "") == "17470":
            return {"steam_appid": "17470", "igdb_id": "37"}, "dead_space_2008_existing_core"
        return None

    if lookup == "grid":
        if "(2008" in raw or build == "252066":
            return {"steam_appid": "12750", "igdb_id": "2159"}, "grid_2008_release_evidence"
        if "2019" in raw or "ultimate edition" in raw or build == "5760143" or version_clean.startswith(("1.0.114.", "1.0.118.")):
            return {"steam_appid": "703860", "igdb_id": "118871"}, "grid_2019_release_evidence"
        if str(observed.get("steam_appid") or "") == "703860":
            return {"steam_appid": "703860", "igdb_id": "118871"}, "grid_2019_existing_core"
        if str(observed.get("steam_appid") or "") == "12750":
            return {"steam_appid": "12750", "igdb_id": "2159"}, "grid_2008_existing_core"
        return None

    if lookup == "layers of fear":
        if "(2023" in raw or "unreal engine 5" in raw or build == "16329825":
            return {"steam_appid": "1946700", "igdb_id": "204363"}, "layers_of_fear_2023_release_evidence"
        if "(2016" in raw or "deluxe edition" in raw or "inhtritance" in raw or "inheritance" in raw:
            return {"steam_appid": "391720", "igdb_id": "12482"}, "layers_of_fear_2016_release_evidence"
        if str(observed.get("steam_appid") or "") == "1946700":
            return {"steam_appid": "1946700", "igdb_id": "204363"}, "layers_of_fear_2023_existing_core"
        if str(observed.get("steam_appid") or "") == "391720":
            return {"steam_appid": "391720", "igdb_id": "12482"}, "layers_of_fear_2016_existing_core"
        return None

    if lookup == "riven" or raw.startswith("riven: the sequel to myst") or raw.startswith("riven the sequel to myst"):
        if "(1997" in raw or "the sequel to myst" in raw or version_clean.startswith("2.0.5"):
            return {"steam_appid": "63610", "igdb_id": "238"}, "riven_1997_release_evidence"
        if "(2024" in raw or "unreal engine 5" in raw or version_clean.startswith(("1.7.", "1.8.", "1.9.")):
            return {"steam_appid": "1712350", "igdb_id": "223112"}, "riven_2024_release_evidence"
        if str(observed.get("steam_appid") or "") == "1712350":
            return {"steam_appid": "1712350", "igdb_id": "223112"}, "riven_2024_existing_core"
        if str(observed.get("steam_appid") or "") == "63610":
            return {"steam_appid": "63610", "igdb_id": "238"}, "riven_1997_existing_core"
        return None

    if lookup == "resident evil":
        gog = str(observed.get("gog_product_id") or "")
        if "(1996" in raw or (source_key == "gog-revived" and gog == "1580232252"):
            return {"steam_appid": "4249100", "igdb_id": "396732"}, "resident_evil_1996_release_evidence"
        if "hd remaster" in raw or "biohazard hd" in raw or (source_key == "gog-revived" and gog == "1999933307"):
            return {"steam_appid": "304240", "igdb_id": "8254"}, "resident_evil_hd_remaster_evidence"
        if str(observed.get("steam_appid") or "") == "4249100":
            return {"steam_appid": "4249100", "igdb_id": "396732"}, "resident_evil_1996_existing_core"
        if str(observed.get("steam_appid") or "") == "304240":
            return {"steam_appid": "304240", "igdb_id": "8254"}, "resident_evil_hd_existing_core"
        return None

    if lookup == "gabriel knight sins of the fathers":
        if "20th anniversary" in raw:
            return {"steam_appid": "262000", "igdb_id": "7859"}, "gabriel_knight_20th_anniversary_evidence"
        if "+ bonus" in raw or str(observed.get("steam_appid") or "") == "495700":
            return {"steam_appid": "495700", "igdb_id": "1250"}, "gabriel_knight_original_evidence"
        if str(observed.get("steam_appid") or "") == "262000":
            return {"steam_appid": "262000", "igdb_id": "7859"}, "gabriel_knight_20th_existing_core"
        return None

    if lookup == "pac man museum":
        plus = "museum+" in raw
        if plus or build == "8457218":
            return {"steam_appid": "1665130", "igdb_id": "182246"}, "pac_man_museum_plus_release_evidence"
        if build == "168051" or str(observed.get("steam_appid") or "") == "236470":
            return {"steam_appid": "236470", "igdb_id": "25074"}, "pac_man_museum_original_evidence"
        if str(observed.get("steam_appid") or "") == "1665130":
            return {"steam_appid": "1665130", "igdb_id": "182246"}, "pac_man_museum_plus_existing_core"
        return None

    # 2022 Modern Warfare II uses the Roman numeral.  The 2009 game is marketed as
    # Modern Warfare 2 and therefore does not enter this exact branch.
    if "call of duty" in lookup and _MWII_ROMAN.search(lookup) is not None:
        return {"steam_appid": "3595230"}, "cod_mwii_2022_roman_title"

    if _v50_semantic_numeric_title(_item_source_title(item)) == "City Car Driving 2.0":
        return {"steam_appid": "2327720"}, "city_car_driving_2_product_title"
    if lookup == "city car driving":
        return {"steam_appid": "493490"}, "city_car_driving_legacy_title"

    if lookup == "dark souls ii" and "scholar of the first sin" not in raw:
        return {"steam_appid": "236430"}, "dark_souls_ii_original_app"

    semantic = _v50_semantic_numeric_title(_item_source_title(item))
    if semantic == "DiRT Rally 2.0":
        return {"steam_appid": "690790"}, "dirt_rally_2_product_title"
    if lookup == "dirt rally":
        return {"steam_appid": "310560"}, "dirt_rally_original_title"

    if lookup == "evergarden":
        if build == "24145714":
            return {"steam_appid": "4542060"}, "evergarden_2026_build_24145714"
        if build == "4397023":
            return {"steam_appid": "576500"}, "evergarden_2018_build_4397023"
        return None

    if raw.startswith("fallout 3") and ("game of the year" in raw or "goty" in raw):
        return {"steam_appid": "22370"}, "fallout_3_goty_exact_edition"

    if lookup == "flashback":
        if build == "7185649":
            return {"steam_appid": "245730"}, "flashback_2013_build_7185649"
        if build == "3259766":
            return {"steam_appid": "961620"}, "flashback_2019_build_3259766"
        return None

    if "grand theft auto" in lookup and "san andreas" in lookup:
        definitive = (
            "definitive" in raw or "remastered" in raw or build == "16391096"
            or any(token in version for token in (
                "1.113.49697469", "1.112.48699928", "1.8.36253235", "1.0.0.22",
            ))
        )
        if definitive:
            return {"steam_appid": "1547000"}, "gta_sa_definitive_release_evidence"
        if build == "459558" or "nextgen edition" not in raw and (
            "dodi repack" in raw or raw.rstrip("™® ") in {
                "grand theft auto: san andreas", "grand theft auto san andreas"
            }
        ):
            return {"steam_appid": "12120"}, "gta_sa_original_release_evidence"
        return None

    if "grand theft auto" in lookup and "vice city" in lookup:
        definitive = (
            "definitive" in raw or build == "16391095"
            or any(token in version for token in (
                "1.113.49697469", "1.112.48699928", "1.8.36253235",
            ))
        )
        if definitive:
            return {"steam_appid": "1546990"}, "gta_vc_definitive_release_evidence"
        if build == "2745" or version_clean == "2745" or "build 2745" in raw or "nextgen edition" in raw or "re3" in raw or raw.rstrip("™® ") == "grand theft auto: vice city":
            return {"steam_appid": "12110"}, "gta_vc_original_release_evidence"
        return None

    if "life is strange" in lookup and "before the storm" in lookup:
        remastered = (
            "remaster" in raw or build in {"20225312", "8195842"}
            or version_clean.startswith("2.0.")
        )
        if remastered:
            return {"steam_appid": "1265930"}, "lis_bts_remastered_release_evidence"
        if "limited edition" in raw or version_clean.startswith("1.4.0.5180515406"):
            return {"steam_appid": "554620"}, "lis_bts_original_release_evidence"
        return None

    if lookup == "max payne":
        return {"steam_appid": "12140"}, "max_payne_exact_title"
    if lookup == "counter strike global offensive":
        return {"steam_appid": "730"}, "csgo_exact_title"

    if raw.startswith("sleeping dogs"):
        if build == "50948":
            return {"steam_appid": "202170"}, "sleeping_dogs_original_build_50948"
        if "definitive" in raw or build == "979344" or version_clean == "1":
            return {"steam_appid": "307690"}, "sleeping_dogs_definitive_release_evidence"
        return None

    if lookup == "yakuza kiwami":
        if build == "21567470":
            return {"steam_appid": "3717330"}, "yakuza_kiwami_2025_build_21567470"
        if version_clean in {"2.12", "2.13"}:
            return {"steam_appid": "834530"}, "yakuza_kiwami_legacy_version"
        return None

    return None


def _apply_v50_review_item_resolutions(items: list[CatalogItem], *, diagnostics=None) -> dict[str, Any]:
    stats = {"items_resolved": 0, "ids_replaced": 0, "sensitive_items": 0, "reasons": {}}
    for item in items or []:
        sensitive = _v50_review_sensitive_item(item)
        if sensitive:
            stats["sensitive_items"] += 1
            item.extra = dict(item.extra or {})
            item.extra["identity_review_sensitive_v50"] = True
        resolved = _v50_review_item_resolution(item)
        if not resolved:
            continue
        ids, reason = resolved
        before = strong_ids(item)
        item.external_ids = dict(item.external_ids or {})
        # The reviewed conflicts are exactly in Steam/IGDB/PCGW aliases. Remove those
        # stale values before installing the build-qualified identity; source-native
        # GOG/Epic/VNDB/itch.io IDs remain untouched.
        for alias in _V50_REVIEW_IDENTITY_ALIASES:
            item.external_ids.pop(alias, None)
        item.steam_appid = None
        if ids.get("steam_appid"):
            item.steam_appid = int(ids["steam_appid"])
            item.external_ids["steam_appid"] = str(ids["steam_appid"])
        for key, value in ids.items():
            if key != "steam_appid" and value:
                item.external_ids[key] = str(value)
        after = strong_ids(item)
        item.extra = dict(item.extra or {})
        item.extra["identity_review_resolution_v50"] = {
            "reason": reason,
            "ids": dict(ids),
            "previous_ids": before,
        }
        stats["items_resolved"] += 1
        stats["ids_replaced"] += sum(1 for key, value in before.items() if key in _V50_REVIEW_IDENTITY_ALIASES and str(after.get(key) or "") != str(value))
        stats["reasons"][reason] = int(stats["reasons"].get(reason) or 0) + 1
        if diagnostics is not None:
            try:
                diagnostics.emit(
                    "identity_review_resolution_v50", status="resolved", title=item.title,
                    source=item.source, version=item.version, reason=reason,
                    previous_ids=before, resolved_ids=ids,
                )
            except Exception:
                pass
    return stats


def _v50_group_resolution_state(rows: list[CatalogItem]) -> tuple[bool, bool, dict[str, str] | None]:
    """Return (sensitive, complete_unanimous, ids) for title-propagation guards."""
    sensitive = any(bool((row.extra or {}).get("identity_review_sensitive_v50")) for row in rows)
    if not sensitive:
        return False, False, None
    signatures: list[tuple[tuple[str, str], ...]] = []
    for row in rows:
        payload = (row.extra or {}).get("identity_review_resolution_v50")
        ids = payload.get("ids") if isinstance(payload, dict) else None
        if not isinstance(ids, dict) or not ids:
            return True, False, None
        signatures.append(tuple(sorted((str(k), str(v)) for k, v in ids.items() if v not in (None, ""))))
    if not signatures or len(set(signatures)) != 1:
        return True, False, None
    return True, True, dict(signatures[0])


def _v50_row_has_verified_resolution(item: CatalogItem) -> bool:
    payload = (item.extra or {}).get("identity_review_resolution_v50")
    ids = payload.get("ids") if isinstance(payload, dict) else None
    return bool(isinstance(ids, dict) and ids)


# v51: exact external-provider -> core identity bridges audited from the category
# export.  These mappings require BOTH the exact cleaned title and the exact source-
# native provider id already present on the release.  They therefore enrich a trusted
# external identity with Steam without turning provider/title search into a fuzzy
# fallback.  A mismatching provider id fails closed.
_V51_VERIFIED_EXTERNAL_CORE_HINTS: dict[tuple[str, str, str], dict[str, str]] = {
    ("agony unrated", "gog_product_id", "1213448387"): {"steam_appid": "879420"},
    ("brok the investigator first hat", "gog_product_id", "1256606926"): {"steam_appid": "4309650"},
    ("medieval total war collection", "gog_product_id", "1397939414"): {"steam_appid": "345260"},
    ("sense 不祥的预感 a cyberpunk ghost story", "gog_product_id", "1427112381"): {"steam_appid": "1120560"},
    ("star fleet ii krellan commander", "gog_product_id", "1187946593"): {"steam_appid": "1470940"},
    ("star wars tie fighter collector s cd", "gog_product_id", "1207667223"): {"steam_appid": "355250"},
    ("star wars x wing collector s cd", "gog_product_id", "1207667213"): {"steam_appid": "354430"},
}


def _v51_verified_external_core_ids(rows: list[CatalogItem]) -> dict[str, str] | None:
    """Return one audited core identity from exact title + native-provider evidence.

    A canonical group may contain a GOG row plus FitGirl/DODI/LinuxRuleZ siblings that
    naturally do not repeat the GOG product id.  One exact native-provider proof is
    enough to enrich those exact-title siblings, but any conflicting provider id or
    title/rule mismatch fails closed.
    """
    signatures: list[tuple[tuple[str, str], ...]] = []
    proven = 0
    for item in rows or []:
        key = lookup_normalized_title(str(item.title or ""))
        observed = strong_ids(item)
        rules = [
            (namespace, expected_value, dict(ids))
            for (expected_title, namespace, expected_value), ids in _V51_VERIFIED_EXTERNAL_CORE_HINTS.items()
            if key == expected_title
        ]
        if len(rules) != 1:
            return None
        namespace, expected_value, ids = rules[0]
        current = str(observed.get(namespace) or "")
        if current and current != expected_value:
            return None
        if current == expected_value:
            proven += 1
        signatures.append(tuple(sorted(ids.items())))
    if not signatures or proven < 1 or len(set(signatures)) != 1:
        return None
    return dict(signatures[0])


# v55: exact product identities recovered from the real 0.1.139 residual composite
# export.  These source titles describe official single Steam products even though
# their packaging enumerates bundled games/expansions.  Keep this table exact and
# export-driven: no fuzzy/substring lookup is allowed here.
_V55_VERIFIED_RESIDUAL_STEAM_HINTS: dict[str, int] = {
    "halo the complete master chief collection": 976730,
    "uncharted legacy of thieves collection a thief s end the lost legacy": 1659420,
    "ground control anthology dark consipracy extension": 254820,
    "disciples ii gallean s return disciples ii dark prophecy disciples ii servants of the dark disciples ii guardians of the light": 1640,
    # LinuxRuleZ currently appends a final parenthetical ``(Disciples 2)`` alias.
    # Keep the bridge exact rather than making the base rule fuzzy/substring-based.
    "disciples ii gallean s return disciples ii dark prophecy disciples ii servants of the dark disciples ii guardians of the light disciples 2": 1640,
    # Complete Half-Life: Alyx package with NoVR + Levitation bundled. The source row
    # is a full game release, not a standalone mod; exact product binding lets the
    # existing mod-parent semantics classify it as ``modded_full_game``.
    "half life alyx novr mod by gb 2 levitation addon": 546560,
    # This is an official DLC bundle rather than a standalone game.  The explicit
    # auxiliary-parent rule below preserves that distinction after exact binding.
    "capcom arcade stadium packs 1 2 and 3": 1674613,
}

# v44: a deliberately tiny set of exact residual Steam identities verified from
# current Steam metadata.  This is NOT a fuzzy fallback.  It exists for retired,
# renamed or newly-added apps that the cached global app list/store search can miss.
# Keys are the exact ``lookup_normalized_title`` emitted by the residual export.
_V44_VERIFIED_RESIDUAL_STEAM_HINTS: dict[str, int] = {
    "afterblast": 1338490,
    "bubble bobble sugar dungeons": 2937770,
    "food truck renovation": 1160920,
    "lust academy season 4": 3230990,
    "mythbusters the game crazy experiments simulator": 811550,
    "napoleon s eagles": 2009780,
    "philna fanstasy": 2591150,
    "polynomial": 67000,
    "the bard s tale iv barrows deep": 566090,
    "warhammer 40 000 herald of oblivion": 389850,
}

# v45: second export-driven exact bridge.  Every row below was verified against the
# corresponding Steam application/history; these are deliberately exact residual
# keys, not fuzzy aliases.  Renames/typos are handled here because Steam's current
# app index may no longer contain the historical source title.
_V45_VERIFIED_RESIDUAL_STEAM_HINTS: dict[str, int] = {
    "1492 colonization of the new world": 3861100,
    "city transport simulator": 2604480,
    "climb human": 1528890,
    "creeperworld": 422910,
    "dark": 225360,
    "defense tactics tactical advantage": 267220,
    "drink more gulp": 1056690,
    "efgh escape from garbage house": 2399120,
    "footage rec footage bodycam": 3111310,
    "hole": 2971610,
    "kind words 1": 1070710,
    "nero the sniper": 1448610,
    "radium 2 ra2": 562460,
    "severance": 3815750,
    "silicon dreams fatality and fame": 1272070,
    "spyfall": 3334280,
    "the lord of the rings durins folk": 2933130,
    "the movies stunts effects": 7910,
}

# ``LEMURIA`` (QTS, AppID 917940) must remain case-sensitive here: another distinct
# Steam title named ``Lemuria`` exists, so the normal lowercase residual key would
# lose evidence that is useful for avoiding a false positive.
_V45_CASE_SENSITIVE_RESIDUAL_STEAM_HINTS: dict[str, int] = {
    "LEMURIA": 917940,
}


# v48-v49: reviewed residual identities with provider/source-independent evidence.
#
# ``LodeRunnerTLR`` is the compact source spelling of Lode Runner: The Legend
# Returns; IGDB exposes that game as id 46964. ``Romance & Reprisal`` is an exact
# Steam DLC title (AppID 2311640). Star Trek is intentionally handled separately
# below because the short title is ambiguous: only the Online-Fix row carrying the
# observed 16062014 version marker is accepted as Star Trek Online (AppID 9900).
_V48_VERIFIED_RESIDUAL_IDS: dict[str, dict[str, str]] = {
    "loderunnertlr": {"igdb_id": "46964"},
    "love n war hero by chance ii romance reprisal": {"steam_appid": "2311640"},
}


def _v48_verified_residual_ids(rows: list[CatalogItem]) -> dict[str, str] | None:
    """Return reviewed v48 identity IDs only when every row agrees exactly.

    Unlike the older Steam-only bridge this helper can bind a non-Steam game by
    stable IGDB/external id. Conditional rules may additionally require source/version
    evidence. Any mixed/unrecognised row fails closed.
    """
    candidates: list[tuple[tuple[str, str], ...]] = []
    for item in rows or []:
        key = lookup_normalized_title(str(item.title or ""))
        ids = dict(_V48_VERIFIED_RESIDUAL_IDS.get(key) or {})
        source_key = re.sub(r"[^a-z0-9]+", "-", str(item.source or "").casefold()).strip("-")
        if not ids and key == "star trek":
            version_key = re.sub(r"\D+", "", str(item.version or ""))
            if "online-fix" in source_key and version_key == "16062014":
                ids = {"steam_appid": "9900"}
        # v49: short homonymous titles are accepted only with source evidence that
        # disambiguates the released product observed in the residual export.
        if not ids and key == "motherland" and "fitgirl" in source_key:
            ids = {"steam_appid": "1791030"}
        if not ids and key == "r o v e r" and source_key == "dodi":
            ids = {"steam_appid": "870160"}
        # Stationmaster is an itch.io-native title; keep its native project identity
        # rather than fabricating a Steam/IGDB mapping.
        if not ids and key == "stationmaster" and ("linuxrulez" in source_key or "torrminatorr" in source_key):
            ids = {"itchio_project": "stationmasterdev/stationmaster"}
        if not ids:
            return None
        candidates.append(tuple(sorted((str(k), str(v)) for k, v in ids.items())))
    if not candidates or len(set(candidates)) != 1:
        return None
    return dict(candidates[0])


# v47: exact residual identities verified from the post-v46 export.  These cover
# deterministic historical/marketing names which current provider indexes either
# omit or expose under a different canonical title.  Keys stay exact lookup keys;
# this table is never consulted through fuzzy/substring matching.
_V47_VERIFIED_RESIDUAL_STEAM_HINTS: dict[str, int] = {
    "love of magic book 1": 1270210,
    "metatron cube": 740340,
    "mwneus 1 0 fix": 2701210,
    "royal roads portal": 1862820,
    "slave lord realms of bondage": 2353700,
}

# v46: exact residual identities verified from the post-v45 export. These are
# intentionally narrow and include build/history evidence for renamed titles where
# Steam's cached global app index can no longer discover the source spelling.
_V46_VERIFIED_RESIDUAL_STEAM_HINTS: dict[str, int] = {
    "casino simulator": 2898270,
    "coins and wishpalm": 2529540,
    "ebaseball pro spirit and world baseball classic": 4128400,
    "jianpo": 1091460,
    "new lands 5 the shadow of alvaria": 4156170,
    "not gta v": 369580,
    "nuwa": 2010980,
    "stranger vr": 1902150,
}


def _verified_residual_steam_hint(rows: list[CatalogItem]) -> int | None:
    """Return a Steam AppID only when exact residual keys unanimously agree.

    Raw release noise is first reduced with the same conservative lookup normalizer
    used by the exported unmatched report.  No substring, fuzzy, year or parent
    matching is performed here.  If multiple exact hints ever collide inside one
    stable group, fail closed.
    """
    appids: set[int] = set()
    for item in rows or []:
        display = lookup_title(str(item.title or "")).strip()
        appid = _V45_CASE_SENSITIVE_RESIDUAL_STEAM_HINTS.get(display)
        if not appid:
            key = lookup_normalized_title(str(item.title or ""))
            appid = (
                _V55_VERIFIED_RESIDUAL_STEAM_HINTS.get(key)
                or _V47_VERIFIED_RESIDUAL_STEAM_HINTS.get(key)
                or _V46_VERIFIED_RESIDUAL_STEAM_HINTS.get(key)
                or _V45_VERIFIED_RESIDUAL_STEAM_HINTS.get(key)
                or _V44_VERIFIED_RESIDUAL_STEAM_HINTS.get(key)
            )
        if appid:
            appids.add(int(appid))
    if len(appids) == 1:
        return next(iter(appids))
    return None


_PCGW_MIGRATION_CONFIG_KEY = "identity_pcgw_parser_version"


def _raw_binding_ids(row: dict[str, Any] | None) -> dict[str, str]:
    """Stored ids exactly as persisted (no structural sanitization)."""
    if not row:
        return {}
    try:
        ids = json.loads(row.get("external_ids_json") or "{}")
    except Exception:
        ids = {}
    if not isinstance(ids, dict):
        ids = {}
    if row.get("steam_appid"):
        ids["steam_appid"] = str(row["steam_appid"])
    if row.get("igdb_id"):
        ids["igdb_id"] = str(row["igdb_id"])
    return {str(k): str(v) for k, v in ids.items() if str(k).strip() and str(v).strip()}


_MATCH_METHOD_COMPACTION_KEY = "identity_match_method_compacted_v0152"


def _compact_match_methods_once() -> int:
    """v0.1.152 one-shot: collapse ``+token`` repeats accumulated by <=0.1.151."""
    try:
        if db.get_app_config(_MATCH_METHOD_COMPACTION_KEY, None):
            return 0
        changed = db.compact_identity_match_methods()
        db.set_app_config(_MATCH_METHOD_COMPACTION_KEY, 1)
        return changed
    except Exception:  # provenance cleanup must never block an identity pass
        return 0


def _migrate_pcgw_parser_bindings(*, diagnostics=None) -> dict[str, Any]:
    """One-shot repair of automatic bindings built with the v1 PCGW infobox parser.

    The v1 parser could read a Steam/GOG id from the line following an empty
    infobox field, so any unlocked binding touched by ``pcgw_exact_title`` may carry a
    wrong Steam id (and an IGDB id crosswalked from it).  Those rows, rows holding a
    structurally impossible store id, and automatic rows that merely copied one of the
    affected Steam/GOG ids are deleted so that this pass recomputes them with the fixed
    parser.  Locked/manual rows are never touched.  The migration only runs when the
    external exact bridges are enabled (otherwise the rows could not be rebuilt and
    the structural sanitization of ``_binding_ids`` is the only protection).
    """
    out: dict[str, Any] = {"ran": False, "pcgw_rows": 0, "invalid_rows": 0, "copied_rows": 0}
    try:
        if int(db.get_app_config(_PCGW_MIGRATION_CONFIG_KEY, 0) or 0) >= _PCGW_PARSER_VERSION:
            return out
        if not _external_exact_bridges_enabled():
            return out
        rows = db.list_identity_bindings()
    except Exception as exc:  # memory/db problems must never block the scan
        out["error"] = str(exc)[:200]
        return out
    doomed: dict[str, str] = {}
    tainted: set[tuple[str, str]] = set()
    for row in rows:
        if bool(row.get("locked")):
            continue
        key = str(row.get("binding_key") or "")
        method = str(row.get("match_method") or "")
        raw = _raw_binding_ids(row)
        if "pcgw_exact_title" in method:
            doomed[key] = "pcgw_exact_title"
            for name in ("steam_appid", "gog_product_id"):
                if raw.get(name):
                    tainted.add((name, raw[name]))
        elif raw != sanitize_store_ids(raw):
            doomed[key] = "invalid_store_id"
    for row in rows:
        key = str(row.get("binding_key") or "")
        if key in doomed or bool(row.get("locked")):
            continue
        method = str(row.get("match_method") or "")
        if method.startswith("source_strong_id"):
            continue  # the source itself carries the id; nothing was inherited
        raw = _raw_binding_ids(row)
        if any((name, raw.get(name)) in tainted for name in ("steam_appid", "gog_product_id") if raw.get(name)):
            doomed[key] = "copied_pcgw_id"
    for key, reason in doomed.items():
        db.delete_identity_binding(key)
        if reason == "pcgw_exact_title":
            out["pcgw_rows"] += 1
        elif reason == "invalid_store_id":
            out["invalid_rows"] += 1
        else:
            out["copied_rows"] += 1
    db.set_app_config(_PCGW_MIGRATION_CONFIG_KEY, _PCGW_PARSER_VERSION)
    out["ran"] = True
    if diagnostics is not None and doomed:
        try:
            diagnostics.emit("identity_pcgw_parser_migration", status="repaired", **{k: v for k, v in out.items() if k != "ran"})
        except Exception:
            pass
    return out


