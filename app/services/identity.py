"""Identity binding, provider matching and reconciliation.

Title normalisation lives in ``identity_titles`` (imported and re-exported here
for stable public API). This module owns DB-backed bindings, Steam/IGDB/VNDB
lookups and the various reconcile_* passes.
"""
from __future__ import annotations

# Re-export the pure title layer so existing
#   from app.services.identity import canonical_title, lookup_title, ...
# keeps working without changes.
from app.services.identity_titles import *  # noqa: F401,F403
from app.services.identity_titles import (  # explicit anchors for critical public/private API
    _BINDING_VERSION,
    _LOOKUP_NORMALIZER_VERSION,
    _IGDB_METADATA_SCHEMA_VERSION,
    _SPACE,
    canonical_title,
    normalized_title,
    lookup_title,
    lookup_title_variants,
    lookup_normalized_title,
    display_title_for,
    merge_match_method,
    _provider_equivalent_title_key,
    _provider_compact_title_key,
    _match_normalized_title,
    _item_source_title,
    _fuzzy_protected_markers,
    _identity_numeric_signature,
)

import hashlib
import json
import re
import shutil
import threading
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from difflib import SequenceMatcher
from typing import Any

from app import db
from app.catalog import CatalogItem, clean_base_title, normalize_package_type, sanitize_store_ids, valid_gog_product_id, valid_steam_appid
from app.memo import memoize, memoize_list
from app.paths import state_root

def _historical_identity_evidence() -> tuple[dict[str, dict[str, set[str]]], dict[str, dict[str, set[str]]], int]:
    """Read the last compact catalog as a safe local identity memory.

    A rebuild starts from raw source manifests, so identities already present in the
    previous ``catalog.index.json`` can otherwise disappear from the in-memory source
    rows until Steam/IGDB rediscovers them.  Reusing the previous catalog is safe only
    through exact lookup/equivalence keys, and conflicts are intentionally preserved
    as multi-value sets so the caller can reject them.
    """
    root = db.DATA_DIR.parent if getattr(db.DATA_DIR, "name", "") == "data" else db.DATA_DIR
    candidates = [
        root / "exports" / "unified" / "catalog.index.json",
        db.DATA_DIR / "unified" / "catalog.index.json",
    ]
    # 0.1.379: stream the games one by one. ``json.loads`` of the whole index (210 MB
    # in production) cost +2 GiB at the peak of every PC rebuild, which then ran out of
    # memory on the 6 GiB VM. Same candidates, same order, same result.
    from app.services.catalog_audit import iter_top_level_array
    for path in candidates:
        if not path.is_file():
            continue
        try:
            return _historical_evidence_from(iter_top_level_array(path, "games"))
        except Exception:
            pass
        # A file not written by the canonical (indented) writer: the previous full read.
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("games"), list):
                return _historical_evidence_from(raw["games"])
        except Exception:
            continue
    return {}, {}, 0


def _historical_evidence_from(games) -> tuple[dict[str, dict[str, set[str]]], dict[str, dict[str, set[str]]], int]:
    lookup: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    equiv: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    accepted = 0
    for game in games:
        if not isinstance(game, dict) or bool(game.get("identity_ambiguous")):
            continue
        ids: dict[str, str] = {}
        raw_ids = game.get("external_ids") or {}
        if isinstance(raw_ids, dict):
            for k, v in raw_ids.items():
                if v not in (None, ""):
                    ids[str(k)] = str(v)
        if game.get("steam_appid") not in (None, ""):
            ids["steam_appid"] = str(game.get("steam_appid"))
        if game.get("igdb_id") not in (None, ""):
            ids["igdb_id"] = str(game.get("igdb_id"))
        aliases = {"steam": "steam_appid", "igdb": "igdb_id", "gog": "gog_product_id", "epic": "epic_id"}
        for old, new in aliases.items():
            if old in ids and new not in ids:
                ids[new] = ids[old]
        ids = {k: v for k, v in ids.items() if k in {"steam_appid", "igdb_id", "gog_product_id", "epic_id"} and v}
        if not ids:
            continue

        titles: list[str] = []
        canonical = str(game.get("canonical_title") or "").strip()
        canonical_lookup = lookup_normalized_title(canonical) if canonical else ""
        canonical_equiv = _provider_equivalent_title_key(lookup_title(canonical)) if canonical else ""
        if canonical:
            titles.append(canonical)
        # v34: never teach the next reindex that every release title inside a merged
        # historical game is an alias of that game's identity. A bundle/DLC/edition can
        # legitimately sit under one catalog game while still having a different provider
        # identity. Only retain release-title memory when it collapses to the same exact
        # lookup/equivalence key as the canonical title. This makes repeated reindexes
        # idempotent instead of recursively broadening historical evidence.
        for release in (game.get("releases") or [])[:64]:
            if not isinstance(release, dict):
                continue
            title = str(release.get("title") or "").strip()
            if not title:
                continue
            release_lookup = lookup_normalized_title(title)
            release_equiv = _provider_equivalent_title_key(lookup_title(title))
            if (canonical_lookup and release_lookup == canonical_lookup) or (canonical_equiv and release_equiv == canonical_equiv):
                titles.append(title)
        if not titles:
            continue

        accepted += 1
        for title in dict.fromkeys(titles):
            lookup_key = lookup_normalized_title(title)
            equiv_key = _provider_equivalent_title_key(lookup_title(title))
            for id_key, value in ids.items():
                if lookup_key:
                    lookup[lookup_key][id_key].add(value)
                if equiv_key:
                    equiv[equiv_key][id_key].add(value)
    return lookup, equiv, accepted


def _build_near_exact_reuse_index(
    reusable_equiv: dict[str, dict[str, str]],
) -> tuple[dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]], dict[str, set[str]]]:
    records: dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]] = {}
    gram_index: dict[str, set[str]] = defaultdict(set)
    for candidate_key in reusable_equiv:
        compact = candidate_key.replace(" ", "")
        if len(compact) < 7:
            continue
        grams = {compact[i:i + 3] for i in range(max(1, len(compact) - 2))}
        records[candidate_key] = (
            compact,
            _identity_numeric_signature(candidate_key),
            _fuzzy_protected_markers(candidate_key),
        )
        for gram in grams:
            gram_index[gram].add(candidate_key)
    return records, gram_index


def _near_exact_reuse_candidate(
    query_title: str,
    reusable_equiv: dict[str, dict[str, str]],
    near_index: tuple[dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]], dict[str, set[str]]] | None = None,
) -> tuple[str, dict[str, str], float] | None:
    """Find one typo-level local match without allowing sequel/edition drift.

    The function intentionally works only against identities that are already unique
    and trusted locally.  A 96.5% character ratio, matching numeric signature,
    matching protected edition markers and a clear runner-up gap are required.
    It is a last-resort local typo repair, not general fuzzy provider matching.
    """
    query_key = _provider_equivalent_title_key(query_title)
    if len(query_key) < 8 or not reusable_equiv:
        return None
    query_numbers = _identity_numeric_signature(query_title)
    query_markers = _fuzzy_protected_markers(query_title)
    compact = query_key.replace(" ", "")
    if len(compact) < 7:
        return None

    # Cheap trigram shortlist keeps a 10k+ identity catalog fast without adding a
    # fuzzy-search dependency to the runtime image.
    grams = {compact[i:i + 3] for i in range(max(1, len(compact) - 2))}
    records, gram_index = near_index or _build_near_exact_reuse_index(reusable_equiv)
    overlap_counts: dict[str, int] = defaultdict(int)
    for gram in grams:
        for candidate_key in gram_index.get(gram, ()):
            if candidate_key != query_key:
                overlap_counts[candidate_key] += 1
    scored_overlap: list[tuple[int, str]] = sorted(
        ((overlap, candidate_key) for candidate_key, overlap in overlap_counts.items()),
        reverse=True,
    )
    if not scored_overlap:
        return None
    scored_overlap.sort(reverse=True)

    candidates: list[tuple[float, str, dict[str, str]]] = []
    for _overlap, candidate_key in scored_overlap[:24]:
        record = records.get(candidate_key)
        if record is None:
            continue
        ccompact, candidate_numbers, candidate_markers = record
        if abs(len(ccompact) - len(compact)) > max(4, int(len(compact) * 0.12)):
            continue
        if candidate_numbers != query_numbers:
            continue
        if candidate_markers != query_markers:
            continue
        ratio = SequenceMatcher(None, compact, ccompact, autojunk=False).ratio()
        if ratio >= 0.965:
            candidates.append((ratio, candidate_key, reusable_equiv[candidate_key]))
    if not candidates:
        return None
    candidates.sort(key=lambda x: (x[0], len(x[1])), reverse=True)
    best = candidates[0]
    second = candidates[1][0] if len(candidates) > 1 else 0.0
    if best[0] < 0.965 or (second and best[0] - second < 0.035):
        return None
    return best[1], best[2], best[0]


def _lookup_parent_prefixes(title: str) -> list[str]:
    """Return progressively specific prefixes ending at packaging/DLC separators."""
    text = str(title or "")
    out: list[str] = []
    for match in re.finditer(r"(?::|\s[-–—]\s|,\s|\s\+\s)", text):
        prefix = _SPACE.sub(" ", text[:match.start()]).strip(" -–—_|[],;/")
        if prefix and prefix not in out:
            out.append(prefix)
    return out


def _eligible_local_parent_prefix(prefix: str, raw_title: str) -> bool:
    """Allow local parent inheritance only for strong full-game repack evidence."""
    key = _provider_equivalent_title_key(prefix)
    if not key or not _LOOKUP_ANY_DLC_BUNDLE_MARKER.search(str(raw_title or "")):
        return False
    words = key.split()
    clean=lookup_title(raw_title)
    suffix=clean[len(prefix):].strip(' -–—:+,;/') if clean.startswith(prefix) else ''
    from app.services.identity_titles import safe_parent_suffix
    # A qualified base (already containing a subtitle) can retain a short named
    # DLC bundle, but a franchise prefix cannot consume another episode/subtitle.
    named_package = ':' in prefix and bool(re.fullmatch(r"[A-Za-z][A-Za-z'’]*(?:\s+[A-Za-z][A-Za-z'’]*){0,3}\s+(?:Bundle|Pack|Season\s+Pass)",suffix,re.I))
    return bool(suffix and (safe_parent_suffix(suffix) or named_package) and (len(words)>=2 or key in _LOCAL_SINGLE_WORD_PARENT_ALLOWLIST))


def _eligible_post_provider_parent(prefix: str, suffix: str, raw_title: str) -> bool:
    """Conservative base-game inheritance after provider search has failed.

    ``Foo: Soundtrack Edition`` and ``Foo + Multiplayer`` are packaging/content
    variants, but ``Homefront: The Revolution`` or a multi-game ``DOOM + DOOM II``
    must never collapse to the first title simply because a later word says Bundle,
    Mods or Multiplayer.
    """
    if not prefix or not suffix or not _LOOKUP_SAFE_PARENT_SUFFIX.search(suffix):
        return False
    from app.services.identity_titles import safe_parent_suffix
    if not safe_parent_suffix(suffix):return False
    blocked_suffix = _LOOKUP_BLOCKED_PARENT_SUFFIX.search(suffix.strip())
    if blocked_suffix:
        parent_probe = _provider_equivalent_title_key(prefix)
        # SnowRunner uses numbered "Season N" DLC names under one base game; unlike
        # narrative season-based games these are not standalone sequel identities.
        if not (parent_probe in _LOCAL_SEASON_PARENT_ALLOWLIST and re.match(r"^season\s+\d+\b", suffix.strip(), re.I)):
            return False
    if _LOOKUP_SERIES_COLLECTION.search(str(raw_title or "")):
        return False

    parent_key = _provider_equivalent_title_key(prefix)
    suffix_key = _provider_equivalent_title_key(suffix)
    parent_words = parent_key.split()
    suffix_words = suffix_key.split()
    if not parent_words or not suffix_words:
        return False

    # Multi-game aggregations often repeat the first game stem in the suffix
    # (``Mortal Kombat 1, Mortal Kombat 2...`` / ``DOOM + DOOM II``).
    significant = [w for w in parent_words if not w.isdigit() and len(w) > 1]
    if significant:
        stem = " ".join(significant[: min(2, len(significant))])
        if stem and re.search(rf"(?:^|\s){re.escape(stem)}(?:\s|$)", suffix_key):
            return False

    # A one-word parent is too generic unless it is a known-safe base game or the
    # suffix is a short packaging phrase (``Patron: Ultimate Bundle``). This blocks
    # e.g. ``Homefront: The Revolution – Freedom Fighter Bundle`` -> ``Homefront``.
    if len(parent_words) == 1 and parent_key not in _LOCAL_SINGLE_WORD_PARENT_ALLOWLIST:
        season_parent = parent_key in _LOCAL_SEASON_PARENT_ALLOWLIST and re.match(r"^season\s+\d+\b", suffix_key, re.I)
        if len(suffix_words) > 4 and not season_parent:
            return False
        # For a generic one-word parent, the *suffix must itself start like content
        # packaging*.  Merely containing "Edition" later is not enough: otherwise
        # ``Fallout: London One-click Edition`` would collapse to ``Fallout``.
        # A few common update phrases are allowed explicitly.
        if not season_parent and not re.match(
            r"^(?:(?:the\s+)?final\s+chapter\b|wide\s+screen\s+fix\b|"
            r"(?:digital\s+)?(?:deluxe|ultimate|complete|gold|premium|special|collector'?s?)\s+(?:edition|bundle|pack)\b|"
            r"(?:edition|bundle|pack|upgrade|hotfix|update|mode|soundtrack|ost|bonus|dlcs?|"
            r"season|expansion|skin|content|campaign|chapter|artbook|toolkit|mods?|add[- ]?ons?|fix)\b)",
            suffix_key,
            re.I,
        ):
            return False
    return True


def _singular_equivalent_norm(value: str) -> str:
    """Tiny comparison-only plural fold (minute/minutes, empire/empires, etc.)."""
    out = []
    for tok in str(value or "").split():
        if len(tok) >= 5 and tok.endswith("s") and not tok.endswith(("ss", "us", "is")):
            tok = tok[:-1]
        out.append(tok)
    return " ".join(out)


def _strict_title_match_keys(title: str) -> set[str]:
    """Provider-side keys without dropping meaningful official edition names.

    Relaxation must be directional: a noisy source titled ``Foo Definitive Edition``
    may safely fall back to a provider's ``Foo`` when that base title is unique, but a
    plain source ``Foo`` must never be upgraded to ``Foo Definitive Edition`` merely
    because the remaster is the only provider row currently indexed.
    """
    base = _match_normalized_title(title)
    if not base:
        return set()
    keys = {base, _numeric_equivalent_norm(base)}
    # Comparison-only creator prefix used by IGDB for a subset of Chilla's Art games.
    # Dropping it cannot bind a different subtitle: the entire remaining game title
    # must still match exactly.
    brandless = re.sub(r"^chillas\s+art\s+", "", base).strip()
    if brandless and brandless != base:
        keys.add(brandless)
        keys.add(_numeric_equivalent_norm(brandless))
    for candidate in list(keys):
        compact = _compact_equivalent_norm(candidate)
        if len(compact) >= 6:
            keys.add(compact)
    return keys


def _title_match_keys(title: str) -> set[str]:
    keys = set(_strict_title_match_keys(title))
    if not keys:
        return set()
    base = _match_normalized_title(title)
    # Provider names sometimes include the trailing edition word while source
    # releases omit only the literal word “Edition”. Keep this relaxation local to
    # candidate comparison; it never changes persistent binding keys or display titles.
    relaxed_values = {
        re.sub(r"\b(?:deluxe|ultimate|complete|gold|premium|definitive|enhanced|anniversary|special|goty)\s+edition\s*$", "", base, flags=re.I).strip(),
        re.sub(r"\b(?:deluxe|ultimate|complete|gold|premium|definitive|enhanced|anniversary|special|goty)\s*$", "", base, flags=re.I).strip(),
    }
    for relaxed in relaxed_values:
        if relaxed:
            keys.add(relaxed)
            keys.add(_numeric_equivalent_norm(relaxed))
    for candidate in list(keys):
        connector = _connector_equivalent_norm(candidate)
        if connector:
            keys.add(connector)
            keys.add(_numeric_equivalent_norm(connector))
        singular = _singular_equivalent_norm(candidate)
        if singular:
            keys.add(singular)
            keys.add(_numeric_equivalent_norm(singular))
            singular_connector = _connector_equivalent_norm(singular)
            if singular_connector:
                keys.add(singular_connector)
                keys.add(_numeric_equivalent_norm(singular_connector))
    return keys


def _single_word_fold_only(rows: list[CatalogItem], app_name: str) -> bool:
    """0.1.456: a one-word title reaches a Steam app only through the plural fold (final
    « s » dropped): « Outland » → « Outlands », « Moods » → « Mood », « Horses » →
    « Horse ». Such a match names another game; several-word titles keep the fold. The
    space fold stays (« Warparty » → « WAR PARTY », « ReLegend » → « Re:Legend »)."""
    name = _match_normalized_title(app_name or "")
    if not name:
        return False
    name_keys = {name, _numeric_equivalent_norm(name)}
    compact = _compact_equivalent_norm(name)
    if compact:
        name_keys.update({compact, _numeric_equivalent_norm(compact)})
    for item in rows or []:
        base = _match_normalized_title(lookup_title(str(getattr(item, "title", "") or "")))
        if base and len(base.split()) == 1 and base not in name_keys and _numeric_equivalent_norm(base) not in name_keys:
            return True
    return False


def _title_similarity(left: str, right: str) -> tuple[float, float]:
    """Return the best conservative similarity across numeric title variants."""
    left_keys, right_keys = _title_match_keys(left), _title_match_keys(right)
    if not left_keys or not right_keys:
        return 0.0, 0.0
    best = (0.0, 0.0)
    for a in left_keys:
        for b in right_keys:
            ratio = SequenceMatcher(None, a, b, autojunk=False).ratio()
            ta, tb = set(a.split()), set(b.split())
            union = ta | tb
            jaccard = (len(ta & tb) / len(union)) if union else 0.0
            if (ratio, jaccard) > best:
                best = (ratio, jaccard)
    return best


def _igdb_search_title(title: str) -> str:
    # Provider full-text search benefits from a punctuation-light query. Acceptance
    # remains strict against the returned names/aliases, so this broadens discovery
    # without weakening binding safety.
    clean = lookup_title(title)
    simplified = unicodedata.normalize("NFKC", clean)
    simplified = simplified.replace("™", " ").replace("®", " ").replace("©", " ")
    simplified = simplified.replace("’", "'").replace("‘", "'").replace("–", "-").replace("—", "-")
    simplified = re.sub(r"^[#@!]+", "", simplified).strip()
    simplified = re.sub(r"[^\w'#+.-]+", " ", simplified, flags=re.UNICODE)
    simplified = _SPACE.sub(" ", simplified).strip(" -._")
    return simplified or clean


def _safe_id(value: Any) -> str | None:
    text = str(value or "").strip()
    return text[:256] if text else None


def strong_ids(item: CatalogItem) -> dict[str, str]:
    ids = {str(k): str(v) for k, v in (item.external_ids or {}).items() if str(k).strip() and str(v).strip()}
    if item.steam_appid:
        ids["steam_appid"] = str(item.steam_appid)
    # Normalize common aliases without deleting source-specific ids.
    aliases = {
        "steam": "steam_appid", "steam_store_appid": "steam_appid", "steam_store": "steam_appid",
        "igdb": "igdb_id", "gog": "gog_product_id", "epic": "epic_id",
    }
    for old, new in aliases.items():
        if old in ids and new not in ids:
            ids[new] = ids[old]
    return ids


def has_trusted_external_identity(ids: dict[str, Any] | None) -> bool:
    """Return True for exact provider identities that are valid without Steam/IGDB.

    These namespaces are only populated from source-native IDs or exact-page providers;
    they must never be populated by fuzzy title search.  They are therefore strong
    enough to distinguish a known external game from a genuinely unresolved title.
    """
    ids = ids or {}
    return any(str(ids.get(key) or "").strip() for key in (
        "gog_product_id", "epic_id", "pcgw_page_id", "vndb_id", "itchio_project",
    ))


def canonical_game_id(item: CatalogItem, ids: dict[str, str] | None = None) -> str:
    ids = ids or strong_ids(item)
    for key, ns in (("steam_appid", "steam"), ("igdb_id", "igdb"), ("gog_product_id", "gog"), ("epic_id", "epic"), ("pcgw_page_id", "pcgw"), ("vndb_id", "vndb"), ("itchio_project", "itchio")):
        value = _safe_id(ids.get(key))
        if value:
            return f"pc:{ns}:{value}"
    norm = normalized_title(item.title)
    if not norm:
        # A title with no letters or digits left (RuTracker titles whose CJK/Greek
        # characters became "?" in the forum's cp1251 encoding) carries no game name
        # at all.  Hashing the empty string would give every such release the same
        # game; key it on its own source page instead so each stays apart.
        source = str((item.extra or {}).get("source_id") or item.source or "").strip().casefold()
        page = str(item.page_url or "").strip()
        digest = hashlib.sha1(f"untitled|{source}|{page}|{item.title or ''}".encode("utf-8")).hexdigest()[:16]
        return f"pc:title:{digest}"
    digest = hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]
    return f"pc:title:{digest}"


def release_id(item: CatalogItem, game_id: str) -> str:
    source_id = str((item.extra or {}).get("source_id") or item.source or "source").strip().casefold()
    source_id = re.sub(r"[^a-z0-9._-]+", "-", source_id).strip("-") or "source"
    version = str(item.version or "unknown").strip().casefold()
    fingerprint = "|".join(sorted(str(u.url) for u in item.uris if getattr(u, "url", None)))
    raw = f"{game_id}|{source_id}|{version}|{fingerprint}"
    return f"rel:{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:20]}"


@memoize()
def _binding_row_key(norm: str) -> str:
    return f"title:{hashlib.sha1(norm.encode('utf-8')).hexdigest()}"


def _binding_ids(row: dict[str, Any] | None) -> dict[str, str]:
    if not row:
        return {}
    try:
        ids = json.loads(row.get("external_ids_json") or "{}")
    except Exception:
        ids = {}
    if row.get("steam_appid"):
        ids["steam_appid"] = str(row["steam_appid"])
    if row.get("igdb_id"):
        ids["igdb_id"] = str(row["igdb_id"])
    ids = {str(k): str(v) for k, v in ids.items() if str(k).strip() and str(v).strip()}
    # Structurally impossible Steam/GOG ids persisted by older parsers are ignored
    # (and repaired by the one-shot migration in auto_enrich_identity_bindings).
    return sanitize_store_ids(ids)


def _unsafe_cached_series_collection_binding(stored: dict[str, Any] | None, rows: list[CatalogItem]) -> bool:
    """Reject stale automatic parent/fuzzy bindings for explicit series anthologies.

    Older normalizers could query a component/base title for names such as
    ``Collection (Parts I-XVIII)`` and persist that automatic result.  A normalizer
    bump alone does not erase positive DB rows, so the unsafe association would keep
    winning forever.  Manual/locked rows are handled before this helper and remain
    authoritative. Exact/direct bindings are also preserved.
    """
    if not stored or not any(_LOOKUP_SERIES_COLLECTION.search(str(row.title or "")) for row in rows):
        return False
    method = str(stored.get("match_method") or "").casefold()
    if not method:
        return False
    unsafe_markers = ("variant", "fuzzy", "parent", "fallback", "history", "base_game", "base-game")
    return any(marker in method for marker in unsafe_markers)


# Identities that an earlier rule (a review resolution or a hard-coded lookup variant)
# applied too widely.  The ids were then persisted as ordinary automatic binding rows
# for the affected titles, and the cache would keep them after the rule is fixed.  Each entry: the core id the old rule
# installed, and the lookup-key predicate of the titles it must no longer bind.
_RETIRED_V50_RESOLUTION_CACHE = (
    # "modern warfare ii" also matched "modern warfare iii" (the 2023 game) as a
    # substring, so MW III releases were cached as Steam 3595230 (MW II, 2022).
    ("steam_appid", "3595230", re.compile(r"\bmodern warfare iii\b")),
    # A hard-coded lookup variant sent "Pile Up!" to "Pile Up! Box by Box" (Steam
    # 1109820, 2021); Steam 2094910 "Pile Up!" (2025) is a different game.
    ("steam_appid", "1109820", re.compile(r"^pile up$")),
)


def _retired_v50_cached_binding(stored: dict[str, Any] | None, rows: list[CatalogItem]) -> bool:
    if not stored:
        return False
    ids = _binding_ids(stored)
    for name, value, pattern in _RETIRED_V50_RESOLUTION_CACHE:
        if str(ids.get(name) or "") != value:
            continue
        if any(pattern.search(lookup_normalized_title(str(row.title or ""))) for row in rows):
            return True
    return False


def _stale_cached_parent_binding(stored: dict[str, Any] | None, rows: list[CatalogItem]) -> bool:
    """Reject automatic base-game (bundle parent) rows the current rules no longer make.

    ``full_bundle_parent_identity_propagation`` gives a ``Foo: Bar + DLC`` release the
    identity of ``Foo``.  Older rules accepted subtitles such as ``Dungeon Defenders:
    Awakened`` as packaging, and the cached row kept attaching that separate game to
    the base game after the rule was narrowed.  The row is reusable only while at least
    one release of the group still has an eligible parent prefix under the current
    rule.  Locked rows are handled before this helper and stay authoritative.
    """
    if not stored:
        return False
    method = str(stored.get("match_method") or "").casefold()
    if "full_bundle_parent_identity_propagation" not in method:
        return False
    for row in rows:
        title = str(row.title or "")
        clean = lookup_title(title)
        if any(_eligible_local_parent_prefix(prefix, title) for prefix in _lookup_parent_prefixes(clean)):
            return False
    return True


def apply_identity_bindings(items: list[CatalogItem]) -> dict[str, Any]:
    """Apply source, cached and manual identities without guessing across conflicts.

    Locked rows are explicit user corrections and therefore win even when source rows
    disagree. Unlocked rows are reusable automatic cache only when they do not
    contradict strong IDs currently observed in the source data.
    """
    from app.services.release_identity_review import repair_scan_items
    reviewed_repairs=repair_scan_items(items)
    review_resolution = _apply_v50_review_item_resolutions(items)
    stats = {"items": len(items), "bound": 0, "propagated": 0, "manual": 0, "cached": 0,
             "ambiguous": 0, "title_only": 0, "cache_conflicts": 0,
             "title_propagation_blocked": 0, "review_resolution_v50": review_resolution, "reviewed_identity_repairs": reviewed_repairs}
    groups: dict[str, list[CatalogItem]] = defaultdict(list)
    for item in items:
        groups[normalized_title(item.title)].append(item)

    stored_rows = {row["binding_key"]: row for row in db.list_identity_bindings()}
    for norm, rows in groups.items():
        if not norm:
            # No title key: nothing can be bound or shared by name.  Each release still
            # gets its own title-only identity so the exporter does not fall back to the
            # raw title and fold unrelated "????" releases into one game.
            for row in rows:
                ids = strong_ids(row)
                gid = canonical_game_id(row, ids)
                row.extra = dict(row.extra or {})
                row.extra["identity"] = {
                    "canonical_game_id": gid,
                    "canonical_title": canonical_title(row.title),
                    "release_id": release_id(row, gid),
                    "match_method": "source_strong_id" if ids else "title_only",
                    "confidence": 0.97 if ids else 0.55,
                    "binding_version": _BINDING_VERSION + 1,
                    "ambiguous": False,
                    "locked": False,
                }
                stats["bound" if ids else "title_only"] += 1
            continue
        key = _binding_row_key(norm)
        stored = stored_rows.get(key)
        stored_ids = _binding_ids(stored)
        locked = bool(stored and stored.get("locked"))

        candidates: dict[str, set[str]] = defaultdict(set)
        for row in rows:
            for k, v in strong_ids(row).items():
                if k in {"steam_appid", "igdb_id", "gog_product_id", "epic_id"} and v:
                    candidates[k].add(v)
        conflict = any(len(values) > 1 for values in candidates.values())
        v50_sensitive, v50_complete, _v50_ids = _v50_group_resolution_state(rows)
        block_title_propagation = bool(v50_sensitive and not v50_complete)
        if block_title_propagation:
            stats["title_propagation_blocked"] += len(rows)

        trusted: dict[str, str] = {}
        method = "title_only"
        confidence = 0.55

        if locked:
            # A user-locked correction is authoritative, including over conflicting
            # source IDs. This is the only path allowed to override a real conflict.
            trusted.update(stored_ids)
            method = str(stored.get("match_method") or "manual")
            confidence = float(stored.get("confidence") or 1.0)
            stats["manual"] += len(rows)
        elif stored_ids and not conflict and not block_title_propagation:
            # Automatic cache is reusable only while it is compatible with every
            # strong ID currently observed from the sources.  Explicit series
            # anthologies additionally reject legacy variant/fuzzy/parent cache rows:
            # those may have mapped the entire collection to one component before the
            # v17 collection guard existed.
            unsafe_series_cache = (
                _unsafe_cached_series_collection_binding(stored, rows)
                or _stale_cached_parent_binding(stored, rows)
                or _retired_v50_cached_binding(stored, rows)
            )
            if unsafe_series_cache:
                # This is an unlocked automatic cache row produced by an older unsafe
                # parent/variant rule. Remove it so later phases and unresolved totals
                # cannot accidentally treat the rejected association as authoritative.
                db.delete_identity_binding(key)
            cache_conflict = unsafe_series_cache or any(
                key_name in candidates and candidates[key_name] and cached_value not in candidates[key_name]
                for key_name, cached_value in stored_ids.items()
                if key_name in {"steam_appid", "igdb_id", "gog_product_id", "epic_id"}
            )
            if not cache_conflict:
                trusted.update(stored_ids)
                method = str(stored.get("match_method") or "cached_binding")
                confidence = float(stored.get("confidence") or 0.97)
                stats["cached"] += len(rows)
            else:
                stats["cache_conflicts"] += len(rows)

        if not trusted and not conflict and not block_title_propagation:
            for key_name, values in candidates.items():
                if len(values) == 1:
                    trusted[key_name] = next(iter(values))
            if trusted:
                method, confidence = "exact_title_strong_id_propagation", 0.97

        unresolved_conflict_rows = [
            row for row in rows
            if conflict and not locked and not (block_title_propagation and _v50_row_has_verified_resolution(row))
        ]
        if unresolved_conflict_rows:
            stats["ambiguous"] += len(unresolved_conflict_rows)

        canonical = canonical_title(rows[0].title)
        for row in rows:
            before = strong_ids(row)
            row_v50_verified = _v50_row_has_verified_resolution(row)
            if trusted and (locked or (not conflict and not block_title_propagation)):
                row.external_ids = {**(row.external_ids or {}), **trusted}
                if trusted.get("steam_appid"):
                    try:
                        row.steam_appid = int(trusted["steam_appid"])
                    except (TypeError, ValueError):
                        pass
                if before != strong_ids(row):
                    stats["propagated"] += 1
            ids = strong_ids(row)
            gid = canonical_game_id(row, ids)
            rid = release_id(row, gid)
            row.extra = dict(row.extra or {})
            row_method = "verified_exact_review_resolution_v50" if row_v50_verified and not locked else method
            row_confidence = 0.999 if row_v50_verified and not locked else confidence
            row.extra["identity"] = {
                "canonical_game_id": gid,
                "canonical_title": canonical,
                "release_id": rid,
                "match_method": row_method if ids else (method if locked else "title_only"),
                "confidence": row_confidence if ids else (confidence if locked else 0.55),
                "binding_version": _BINDING_VERSION + 1,
                "ambiguous": bool(conflict and not locked and not (block_title_propagation and row_v50_verified)),
                "locked": locked,
            }
            if ids:
                stats["bound"] += 1
            else:
                stats["title_only"] += 1

        # Persist only an unambiguous automatic result. Locked rows are never
        # overwritten; a stale unlocked cache can be repaired by fresh source IDs.
        if trusted and not conflict and not locked and not block_title_propagation:
            if not stored_ids or method == "exact_title_strong_id_propagation":
                db.upsert_identity_binding(key, canonical, trusted, confidence=confidence, match_method=method, locked=False)
    return stats



# --- provider layer (extracted) ---
from app.services import source_release_years  # noqa: E402
from app.services import stated_year_check  # noqa: E402
from app.services import build_memory as _build_memory  # noqa: E402
from app.services.identity_providers import (  # noqa: E402
    _wikidata_search_state_path,
    _migrate_legacy_identity_cache,
    _identity_auto_enabled,
    _external_exact_bridges_enabled,
    _steam_store_exact_enabled,
    _read_json,
    _write_json_atomic,
    _steam_web_api_key,
    invalidate_steam_identity_cache,
    _pcgw_cache_key,
    _pcgw_exact_title_candidates,
    _pcgw_infobox_kind,
    _pcgw_parse_infobox,
    _pcgw_exact_title_bindings,
    _likely_vndb_title_group,
    _vndb_exact_names,
    _vndb_query_candidates,
    _vndb_exact_title_bindings,
    _wikidata_claim_values,
    _wikidata_exact_title_bindings,
    _provider_exact_anchor_key,
    _wikidata_search_exact_title_bindings,
    _steam_modern_app_rows,
    _steam_app_rows,
    _steam_exact_index,
    _steam_store_search_exact_bindings,
    _igdb_credentials,
    _igdb_access_token,
    _igdb_rate_wait,
    _igdb_post_with_retry,
    _igdb_external_source_id,
    _igdb_from_external_uids,
    _igdb_from_steam,
    _igdb_from_gog,
    _igdb_from_epic,
    _igdb_steam_ids_for_games,
    _igdb_steam_id_lists_for_games,
    _igdb_release_years_for_games,
    _igdb_image_url,
    _igdb_metadata_from_row,
    _igdb_game_metadata,
    _merge_names,
    _normalize_igdb_platforms,
    enrich_items_from_igdb,
    _igdb_pc_candidates,
    _igdb_lookup_key,
    _igdb_row_year,
    _igdb_row_platform_ids,
    _source_emulator_platform_ids,
    _source_is_desktop_package,
    _parse_observed_timestamp,
    _item_observed_at,
    _rows_observed_at,
    _igdb_pick_title_candidate_v29,
    _igdb_pick_title_candidate,
    _igdb_single_title_search,
    _igdb_exact_title_bindings,
    _known_cross_id_mismatch,
    _known_identity_mismatch_for_rows,
    _strip_known_identity_mismatches,
    _finalize_known_identity_mismatch_cleanup,
    reconcile_gog_product_ownership,
    _v50_review_version_text,
    _v50_review_build_digits,
    _v50_review_source_key,
    _v50_review_raw_key,
    _v50_review_sensitive_item,
    _v50_review_item_resolution,
    _apply_v50_review_item_resolutions,
    _v50_group_resolution_state,
    _v50_row_has_verified_resolution,
    _v51_verified_external_core_ids,
    _v48_verified_residual_ids,
    _verified_residual_steam_hint,
    _raw_binding_ids,
    _compact_match_methods_once,
    _migrate_pcgw_parser_bindings,
)
def _declared_desktop_evidence(rows, evidence: str) -> str:
    """0.1.420: a source that declares its files for Windows, Linux or macOS publishes PC packages.

    The title lookup prefers the single PC candidate of an exact homonym only for sources it
    knows as PC packagers (a list of site names). An extension now says it in
    ``declared_payload_platforms``: RuTracker's « Grand Theft Auto: Vice City » stayed
    ambiguous between the 2002 PC game and its 2013 PlayStation re-release of the same name.
    The declared system is added to the lookup evidence as a word the lookup already reads
    (« [windows] »); a title that names an emulator or a console keeps its console reading.
    """
    text = str(evidence or "")
    if re.search(r"\b(?:proton|wine|dxvk|vkd3d|windows|win64|win32|linux|macos)\b", text, re.I):
        return text
    declared = []
    for row in rows or []:
        for name in getattr(row, "declared_payload_platforms", None) or []:
            name = str(name or "").casefold()
            if name in ("windows", "linux", "macos") and name not in declared:
                declared.append(name)
    return f"{text} [{declared[0]}]" if declared else text


def _run_stated_year_check(groups, *, emit=None, force_refresh: bool = False, diagnostics=None) -> dict[str, Any]:
    """Provider-pass half of ``stated_year_check``: find the contradicted groups, write nothing."""
    def lookup(triples):
        queries, keys = [], {}
        for key, item, year in triples:
            evidence = f"{_item_source_title(item)} ({year})"
            clean = lookup_title(item.title)
            keys[key] = _igdb_lookup_key(clean, evidence)
            queries.append(_IdentityLookupQuery(clean, evidence, item.source, ""))
        kwargs = {"force_refresh": force_refresh}
        if diagnostics is not None:
            kwargs["diagnostics"] = diagnostics
        found, lookup_stats = _igdb_exact_title_bindings(queries, **kwargs)
        kinds = dict(lookup_stats.get("_match_kinds") or {})
        complete = not any(int(lookup_stats.get(name) or 0) for name in ("network_errors", "query_errors", "auth_errors", "rate_limited", "truncated"))
        return ({key: (str(found[lk]), str(kinds.get(lk) or "exact")) for key, lk in keys.items() if found.get(lk)}, complete)

    return stated_year_check.detect(
        groups,
        bindings={row["binding_key"]: row for row in db.list_identity_bindings()},
        reviews={str(row["binding_key"]): row for row in db.list_identity_reviews()},
        binding_key=_binding_row_key, strong_ids=strong_ids, source_title=_item_source_title,
        lookup=lookup, years_for=_igdb_release_years_for_games,
    )


def _mark_stated_year_doubt(item: CatalogItem) -> bool:
    identity = dict((item.extra or {}).get("identity") or {})
    method = stated_year_check.with_token(identity.get("match_method"))
    if identity.get("confidence") == stated_year_check.LOW_CONFIDENCE and identity.get("match_method") == method:
        return False
    identity["confidence"] = stated_year_check.LOW_CONFIDENCE
    identity["match_method"] = method
    item.extra["identity"] = identity
    return True


def _unmark_stated_year_doubt(item: CatalogItem) -> bool:
    extra = item.extra if isinstance(item.extra, dict) else None
    identity = extra.get("identity") if extra else None
    had_flag = bool(extra and extra.pop("identity_stated_year_doubt", None))
    if not isinstance(identity, dict) or stated_year_check.TOKEN not in str(identity.get("match_method") or ""):
        return had_flag
    identity = dict(identity)
    identity["match_method"] = stated_year_check.without_token(identity.get("match_method")) or "unknown"
    if identity.get("confidence") == stated_year_check.LOW_CONFIDENCE:
        identity["confidence"] = stated_year_check.RESTORED_CONFIDENCE
    extra["identity"] = identity
    return True


def reapply_stated_year_marks(items: list[CatalogItem]) -> int:
    """Put the « stated year » mark back on releases a later family pass rebuilt (0.1.401).

    Same pattern as ``reapply_shared_igdb_detachments``: decided once, re-applied at the
    publication boundary. A release whose IGDB id changed since the decision is left alone.
    """
    restored = 0
    for item in items:
        extra = item.extra if isinstance(item.extra, dict) else None
        doubt = extra.get("identity_stated_year_doubt") if extra else None
        if not isinstance(doubt, dict) or not doubt.get("igdb_id"):
            continue
        if str(strong_ids(item).get("igdb_id") or "") != str(doubt["igdb_id"]):
            continue
        restored += 1 if _mark_stated_year_doubt(item) else 0
    return restored


def settle_stated_year_marks(items: list[CatalogItem], decision: dict[str, Any] | None, *, emit=None) -> dict[str, Any]:
    """Export half of ``stated_year_check``: mark the releases once every reconcile step is done."""
    groups: dict[str, list[CatalogItem]] = defaultdict(list)
    for item in items:
        groups[normalized_title(item.title)].append(item)

    def mark_item(item: CatalogItem) -> None:
        item.extra = dict(item.extra or {})
        # Remembered on the release: the publication boundary runs one more family pass
        # that rebuilds identities, reapply_stated_year_marks() puts the mark back.
        item.extra["identity_stated_year_doubt"] = {"igdb_id": str(strong_ids(item).get("igdb_id") or "")}
        _mark_stated_year_doubt(item)

    return stated_year_check.settle(
        decision, groups,
        bindings={row["binding_key"]: row for row in db.list_identity_bindings()},
        reviews={str(row["binding_key"]): row for row in db.list_identity_reviews()},
        binding_key=_binding_row_key, binding_ids=_binding_ids,
        item_igdb=lambda item: strong_ids(item).get("igdb_id"), mark_item=mark_item, unmark_item=_unmark_stated_year_doubt,
        upsert_binding=db.upsert_identity_binding, upsert_review=db.upsert_identity_review, delete_review=db.delete_identity_review,
        emit=emit,
    )


def auto_enrich_identity_bindings(
    items: list[CatalogItem], *, force_refresh: bool = False, progress_cb=None, diagnostics=None
) -> dict[str, Any]:
    """Automatically bind every unresolved PC title group before export.

    Binding keys stay based on the historical normalized title for compatibility with
    existing manual reviews. Matching uses ``lookup_title``/``lookup_normalized_title``
    so release noise does not block Steam/IGDB discovery.
    """
    stats: dict[str, Any] = {
        "enabled": _identity_auto_enabled(), "normalizer_version": _LOOKUP_NORMALIZER_VERSION,
        "groups": 0, "cached": 0,
        "steam_exact": 0, "steam_variant_exact": 0, "steam_store_exact": 0,
        "verified_exact_steam_hints": 0, "verified_exact_igdb_hints": 0, "verified_exact_external_hints": 0, "verified_conditional_identity_hints": 0,
        "verified_external_core_hints_v51": 0,
        "pcgw_exact": 0, "pcgw_steam": 0, "pcgw_gog": 0,
        "wikidata_exact": 0, "wikidata_search_exact": 0, "wikidata_steam": 0, "wikidata_igdb": 0,
        "vndb_exact": 0,
        "igdb_crosswalk": 0, "igdb_crosswalk_unchanged": 0, "igdb_crosswalk_items": 0, "igdb_gog_crosswalk": 0, "igdb_epic_crosswalk": 0,
        "igdb_title_exact": 0, "igdb_title_alias": 0, "igdb_title_fuzzy": 0, "steam_from_igdb": 0,
        "lookup_propagated": 0, "lookup_equiv_propagated": 0, "lookup_compact_propagated": 0,
        "lookup_variant_propagated": 0, "lookup_parent_propagated": 0,
        "lookup_history_propagated": 0, "lookup_history_evidence": 0, "history_cache_invalidated": 0,
        "history_reuse_disabled": 0,
        "explicit_composite_skipped": 0,
        "lookup_post_provider_propagated": 0, "lookup_safe_parent_propagated": 0,
        "lookup_near_exact_propagated": 0, "lookup_conflicts": 0,
        "unresolved": 0,
        "steam_index_source": "disabled", "steam_store_search_lookup": {},
        "igdb_configured": False, "igdb_title_lookup": {}, "pcgw_title_lookup": {},
        "wikidata_title_lookup": {}, "wikidata_search_lookup": {}, "vndb_title_lookup": {},
        "lookup_unique": 0, "lookup_collapsed": 0,
        "verified_review_resolution_v50": 0, "review_sensitive_groups_blocked": 0,
        "review_sensitive_bindings_removed": 0, "review_resolution_v50": {},
    }

    def emit(phase: str, detail: str = "", **extra):
        if not progress_cb:
            return
        payload = {"phase": phase, "detail": detail, **extra}
        try:
            progress_cb(payload)
        except Exception:
            pass

    if not stats["enabled"] or not items:
        return stats

    # 0.1.454: time of each provider stage, in the rebuild's memory report only
    # (pc-build-memory.json), never in ``stats`` (written into the catalogue headers).
    _build_memory.stage_mark("identity:local")
    from app.services.release_identity_review import repair_scan_items
    stats['reviewed_identity_repairs']=repair_scan_items(items)
    stats["pcgw_parser_migration"] = _migrate_pcgw_parser_bindings(diagnostics=diagnostics)
    stats["match_method_compacted"] = _compact_match_methods_once()
    stats["review_resolution_v50"] = _apply_v50_review_item_resolutions(items, diagnostics=diagnostics)

    groups: dict[str, list[CatalogItem]] = defaultdict(list)
    for item in items:
        norm = normalized_title(item.title)
        if norm:
            groups[norm].append(item)
    stats["groups"] = len(groups)
    lookup_norms = {lookup_normalized_title(rows[0].title) for rows in groups.values() if rows and lookup_normalized_title(rows[0].title)}
    stats["lookup_unique"] = len(lookup_norms)
    stats["lookup_collapsed"] = max(0, len(groups) - len(lookup_norms))
    existing = {row["binding_key"]: row for row in db.list_identity_bindings()}
    stats["known_mismatch_cleanup"] = {"items_touched": 0, "ids_removed": 0, "bindings_removed": 0, "reasons": {}}

    unresolved: list[tuple[str, str, str, list[CatalogItem]]] = []  # stable norm, lookup norm, key, rows
    for norm, rows in groups.items():
        key = _binding_row_key(norm)
        cleanup = _strip_known_identity_mismatches(rows, diagnostics=diagnostics)
        for stat_key in ("items_touched", "ids_removed"):
            stats["known_mismatch_cleanup"][stat_key] += int(cleanup.get(stat_key) or 0)
        for reason, count in (cleanup.get("reasons") or {}).items():
            stats["known_mismatch_cleanup"]["reasons"][reason] = int(stats["known_mismatch_cleanup"]["reasons"].get(reason) or 0) + int(count or 0)
        cached = existing.get(key)
        cached_ids = _binding_ids(cached)
        bad_ids, bad_reason = _known_identity_mismatch_for_rows(rows)
        stale_cached = bool(cached_ids and any(
            str(cached_ids.get(namespace) or "") in values
            for namespace, values in bad_ids.items()
            if cached_ids.get(namespace)
        ))
        if stale_cached and not bool((cached or {}).get("locked")):
            db.delete_identity_binding(key)
            existing.pop(key, None)
            cached = None
            cached_ids = {}
            stats["known_mismatch_cleanup"]["bindings_removed"] += 1
            if diagnostics is not None:
                try:
                    diagnostics.emit(
                        "identity_known_mismatch_binding", status="removed", binding_key=key,
                        title=rows[0].title if rows else "", reason=bad_reason,
                    )
                except Exception:
                    pass
        cached_locked = bool(cached and cached.get("locked"))

        # v50: reviewed same-title reissues/homonyms must not reuse one historical
        # title-only cache across distinct releases.  A complete unanimous release
        # resolution may persist one high-confidence exact binding; mixed/partial
        # groups keep their per-item strong IDs and deliberately have no title cache.
        v50_sensitive, v50_complete, v50_ids = _v50_group_resolution_state(rows)
        if v50_sensitive and not cached_locked:
            if v50_complete and v50_ids:
                if cached_ids != v50_ids or str((cached or {}).get("match_method") or "") != "verified_exact_review_resolution_v50":
                    db.upsert_identity_binding(
                        key, canonical_title(rows[0].title), v50_ids,
                        confidence=0.999, match_method="verified_exact_review_resolution_v50", locked=False,
                    )
                stats["verified_review_resolution_v50"] += 1
                refreshed_row = db.get_identity_binding(key)
                if refreshed_row is not None:
                    existing[key] = refreshed_row
                continue
            if cached_ids:
                db.delete_identity_binding(key)
                existing.pop(key, None)
                stats["review_sensitive_bindings_removed"] += 1
            stats["review_sensitive_groups_blocked"] += 1
            continue

        # v34: history-derived automatic bindings are intentionally ephemeral. A source
        # deployment can start with an empty/replaced SQLite DB and rebuild bindings from
        # the previous catalog; persisting those rows across the next pass makes historical
        # output recursively become stronger evidence and can merge distinct base/DLC or
        # original/Definitive identities over successive reindexes. Locked/manual rows stay
        # authoritative, while unlocked history rows are recomputed from live source/provider
        # evidence on this generation.
        cached_method = str((cached or {}).get("match_method") or "")
        if cached and cached_ids and not cached_locked and "history_" in cached_method:
            db.delete_identity_binding(key)
            existing.pop(key, None)
            cached = None
            cached_ids = {}
            cached_locked = False
            stats["history_cache_invalidated"] += 1

        # Named residual packages that unmistakably enumerate multiple standalone
        # products must never be auto-bound to whichever component happens to match a
        # shortened lookup variant. Manual/locked corrections remain authoritative.
        # This guard intentionally covers only the named high-confidence composite
        # reasons, not every title containing words such as Collection/Bundle.
        hard_composite_reasons = {
            "brothers_in_arms_complete_pack", "fm2017_multi_product", "gobliiins_1_3_pack",
            "kings_quest_i_iii_remake", "metal_slug_series_1_2_3_x", "pokemon_double_pack",
            "assassins_creed_iii_liberation_bundle", "emergency_multi_generation",
            "half_life_2_all_in_one", "ghost_recon_aw_collection", "mortal_kombat_1_2_3_umk3",
            "medal_of_honor_war_chest", "command_conquer_first_decade",
            "linuxrulez_concatenated_two_games", "lotr_bfme2_witch_king",
            "command_conquer_3_tiberium_kane_bundle", "pajama_sam_2_4_bundle",
            "pokemon_brilliant_shining_pair", "pokemon_lets_go_pair", "pokemon_sword_shield_pair",
            "serious_sam_classic_pair", "spellforce_2_anniversary_pair",
        }
        hard_composite = any(
            (lambda result: result[0] == "composite" and result[1] in hard_composite_reasons)(
                _explicit_unresolved_identity_class(str(row.title or ""))
            )
            for row in rows
        )

        observed = defaultdict(set)
        for row in rows:
            for k, v in strong_ids(row).items():
                if k in {"steam_appid", "igdb_id", "gog_product_id", "epic_id"} and v:
                    observed[k].add(v)
        conflict = any(len(v) > 1 for v in observed.values())

        if cached_locked and cached_ids:
            stats["cached"] += 1
            continue
        if hard_composite:
            if cached_ids:
                db.delete_identity_binding(key)
                existing.pop(key, None)
            stats["explicit_composite_skipped"] += 1
            if diagnostics is not None:
                try:
                    diagnostics.emit(
                        "identity_group_prepared", status="explicit_composite", binding_key=key,
                        canonical_title=canonical_title(rows[0].title),
                        release_titles=[_item_source_title(x) for x in rows[:12]],
                    )
                except Exception:
                    pass
            continue
        if conflict:
            continue

        trusted = {k: next(iter(v)) for k, v in observed.items() if len(v) == 1}

        # v51 external->core bridge must run even when a previous generation already
        # cached the source-native GOG identity. Positive source bindings intentionally
        # survive normalizer bumps, so without this pre-cache enrichment they would
        # short-circuit forever and never gain the newly audited Steam identity.
        v51_core = _v51_verified_external_core_ids(rows) if trusted else None
        v51_cache_upgrade = False
        if v51_core:
            trusted = {**trusted, **v51_core}
            for namespace, value in v51_core.items():
                observed[namespace].add(str(value))
            for item in rows:
                item.external_ids = {**(item.external_ids or {}), **v51_core}
                if v51_core.get("steam_appid") and not item.steam_appid:
                    try:
                        item.steam_appid = int(v51_core["steam_appid"])
                    except (TypeError, ValueError):
                        pass
            v51_cache_upgrade = any(str(cached_ids.get(k) or "") != str(v) for k, v in v51_core.items())
        if cached_ids:
            # Positive auto-bind rows survive a normalizer bump. Explicit series
            # collections therefore need the same stale variant/fuzzy/parent guard as
            # apply_identity_bindings(), otherwise an old component match is accepted
            # before the new provider-safe rules even get a chance to run.
            unsafe_series_cache = _unsafe_cached_series_collection_binding(cached, rows)
            if unsafe_series_cache:
                # Remove only the unlocked automatic row. Keeping it in SQLite would
                # make later post-provider/final-stat passes treat the rejected
                # component identity as resolved again. Locked/manual rows never reach
                # this branch.
                db.delete_identity_binding(key)
            cache_conflict = unsafe_series_cache or any(
                key_name in observed and observed[key_name] and cached_value not in observed[key_name]
                for key_name, cached_value in cached_ids.items()
                if key_name in {"steam_appid", "igdb_id", "gog_product_id", "epic_id"}
            )
            if not cache_conflict and not v51_cache_upgrade:
                stats["cached"] += 1
                continue
            if unsafe_series_cache and diagnostics is not None:
                try:
                    diagnostics.emit(
                        "identity_cached_binding_rejected", status="unsafe_series_collection",
                        binding_key=key, canonical_title=canonical_title(rows[0].title),
                        previous_method=str(cached.get("match_method") or ""),
                        previous_ids=cached_ids,
                    )
                except Exception:
                    pass
        if trusted:
            # v51: some source-native GOG identities are exact and trustworthy but
            # previously short-circuited the group before Steam/IGDB discovery.
            if v51_core:
                stats["verified_external_core_hints_v51"] += 1
                match_method = "verified_external_core_hint_v51"
                confidence = 0.999
            else:
                match_method = "source_strong_id"
                confidence = 0.99
            db.upsert_identity_binding(
                key, lookup_title(rows[0].title), trusted,
                confidence=confidence, match_method=match_method, locked=False,
            )
            stats["cached"] += 1
        else:
            lookup_norm = lookup_normalized_title(rows[0].title)
            unresolved.append((norm, lookup_norm, key, rows))
            if diagnostics is not None:
                try:
                    diagnostics.emit(
                        "identity_group_prepared", status="unresolved", binding_key=key,
                        canonical_title=canonical_title(rows[0].title),
                        lookup_title=lookup_title(rows[0].title), lookup_norm=lookup_norm,
                        allow_non_pc=any(_lookup_allows_non_pc(_item_source_title(x)) for x in rows),
                        release_titles=[_item_source_title(x) for x in rows[:12]],
                        sources=sorted({str(x.source) for x in rows}),
                    )
                except Exception:
                    pass

    # Reuse trusted identities across noisy release-title variants before any
    # provider request. v0.1.89 keeps live evidence separate from historical memory:
    # stale catalog data can no longer veto a fresh exact identity.  Every inherited
    # candidate is namespace-unique and every variant match must converge to one core
    # Steam/IGDB signature before it is accepted.
    refreshed = {row["binding_key"]: row for row in db.list_identity_bindings()}
    lookup_evidence: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    equiv_evidence: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    compact_evidence: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))

    def _add_reuse_evidence(target, evidence_key: str, ids: dict[str, str]) -> None:
        if not evidence_key:
            return
        for key_name in ("steam_appid", "igdb_id", "gog_product_id", "epic_id", "pcgw_page_id", "vndb_id", "itchio_project"):
            value = str(ids.get(key_name) or "").strip()
            if value:
                target[evidence_key][key_name].add(value)

    for stable_norm, rows in groups.items():
        if not rows:
            continue
        row = refreshed.get(_binding_row_key(stable_norm))
        ids = _binding_ids(row) if row else {}
        unsafe_series_row = bool(
            row and not bool(row.get("locked")) and _unsafe_cached_series_collection_binding(row, rows)
        )
        row_trusted = bool(
            row and not unsafe_series_row
            and (bool(row.get("locked")) or float(row.get("confidence") or 0) >= 0.90)
        )

        observed_ids: dict[str, set[str]] = defaultdict(set)
        for item in rows:
            for key_name, value in strong_ids(item).items():
                if key_name in {"steam_appid", "igdb_id", "gog_product_id", "epic_id", "pcgw_page_id", "vndb_id", "itchio_project"} and value:
                    observed_ids[key_name].add(str(value))
        core_conflict = any(len(observed_ids.get(name) or ()) > 1 for name in ("steam_appid", "igdb_id"))
        if not ids and not core_conflict:
            # Auxiliary store conflicts do not suppress a perfectly unique core ID.
            ids = {key_name: next(iter(values)) for key_name, values in observed_ids.items() if len(values) == 1}
            row_trusted = bool(ids)
        if not row_trusted or not ids or core_conflict:
            continue

        # Index every source title in the group.  A group can contain a clean SteamRIP
        # title and a noisy LinuxRuleZ title; using rows[0] alone left exact evidence on
        # the floor depending on source ordering.
        for item in rows:
            display = lookup_title(item.title)
            _add_reuse_evidence(lookup_evidence, lookup_normalized_title(item.title), ids)
            _add_reuse_evidence(equiv_evidence, _provider_equivalent_title_key(display), ids)
            _add_reuse_evidence(compact_evidence, _provider_compact_title_key(display), ids)

    historical_lookup, historical_equiv, historical_games = _historical_identity_evidence()
    stats["lookup_history_evidence"] = historical_games
    historical_compact_raw: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for evidence_key, evidence in historical_equiv.items():
        compact_key = _compact_equivalent_norm(evidence_key)
        if len(compact_key) < 6:
            continue
        for key_name, values in evidence.items():
            historical_compact_raw[compact_key][key_name].update(values)

    def _unique_reuse(evidence_map: dict[str, dict[str, set[str]]], *, count_conflicts: bool = True) -> dict[str, dict[str, str]]:
        reusable: dict[str, dict[str, str]] = {}
        for evidence_key, evidence in evidence_map.items():
            # Core identity ambiguity is fatal. Auxiliary storefront IDs may differ
            # when a core Steam/IGDB identity exists. For an external-only identity,
            # however, conflicting exact provider IDs are also fatal: never choose one
            # PCGW/VNDB/GOG/Epic page arbitrarily.
            if any(len(evidence.get(name) or ()) > 1 for name in ("steam_appid", "igdb_id")):
                if count_conflicts:
                    stats["lookup_conflicts"] += 1
                continue
            has_core_evidence = any(evidence.get(name) for name in ("steam_appid", "igdb_id"))
            if not has_core_evidence and any(
                len(evidence.get(name) or ()) > 1
                for name in ("gog_product_id", "epic_id", "pcgw_page_id", "vndb_id", "itchio_project")
            ):
                if count_conflicts:
                    stats["lookup_conflicts"] += 1
                continue
            merged = {key_name: next(iter(values)) for key_name, values in evidence.items() if len(values) == 1}
            if merged:
                reusable[evidence_key] = merged
        return reusable

    reusable_lookup = _unique_reuse(lookup_evidence)
    reusable_equiv = _unique_reuse(equiv_evidence)
    reusable_compact = _unique_reuse(compact_evidence)
    # v35: previous-catalog history is diagnostic memory only. It must never create
    # an automatic binding during a rebuild: otherwise one generated catalog becomes
    # evidence for the next and identities drift/fuse over repeated reindexes.
    stats["history_reuse_disabled"] = historical_games

    def _identity_signature(candidate: dict[str, str]) -> tuple[tuple[str, str], ...]:
        # Consensus is based on the core namespaces when present; auxiliary IDs are
        # allowed to differ between storefront releases of the same game.
        core = tuple(sorted((k, str(candidate[k])) for k in ("steam_appid", "igdb_id") if candidate.get(k)))
        if core:
            return core
        return tuple(sorted((str(k), str(v)) for k, v in candidate.items() if v))

    def _variant_consensus(rows: list[CatalogItem], maps: tuple[dict[str, dict[str, str]], ...]):
        found: list[tuple[str, dict[str, str], str]] = []
        signatures: set[tuple[tuple[str, str], ...]] = set()
        for item in rows:
            variants = _local_identity_variants(item.title, source=item.source)
            for variant in variants:
                keys = (
                    (lookup_normalized_title(variant), maps[0], "lookup"),
                    (_provider_equivalent_title_key(variant), maps[1], "equiv"),
                    (_provider_compact_title_key(variant), maps[2], "compact"),
                )
                for variant_key, mapping, kind in keys:
                    candidate = mapping.get(variant_key) if variant_key else None
                    if not candidate:
                        continue
                    signature = _identity_signature(candidate)
                    if not signature:
                        continue
                    signatures.add(signature)
                    found.append((variant_key, candidate, kind))
        if len(signatures) != 1 or not found:
            return None
        # Merge only namespaces that are themselves unanimous across every candidate.
        values: dict[str, set[str]] = defaultdict(set)
        for _, candidate, _ in found:
            for name, value in candidate.items():
                if value:
                    values[name].add(str(value))
        merged = {name: next(iter(candidates)) for name, candidates in values.items() if len(candidates) == 1}
        if not any(merged.get(name) for name in ("steam_appid", "igdb_id")) and not has_trusted_external_identity(merged):
            return None
        return found[0][0], merged, found[0][2]

    still_unresolved: list[tuple[str, str, str, list[CatalogItem]]] = []
    for stable_norm, lookup_norm, key, rows in unresolved:
        display = lookup_title(rows[0].title)
        equiv_norm = _provider_equivalent_title_key(display)
        compact_norm = _provider_compact_title_key(display)
        inherited: dict[str, str] | None = None
        inherited_norm = ""
        inherited_method = ""
        inherited_confidence = 0.0

        direct_choices = (
            (lookup_norm, reusable_lookup, "lookup_title_identity_propagation", 0.994),
            (equiv_norm, reusable_equiv, "provider_equivalent_identity_propagation", 0.993),
            (compact_norm, reusable_compact, "provider_compact_identity_propagation", 0.992),
        )
        for candidate_key, mapping, method, confidence in direct_choices:
            candidate = mapping.get(candidate_key) if candidate_key else None
            if candidate:
                inherited, inherited_norm = candidate, candidate_key
                inherited_method, inherited_confidence = method, confidence
                break

        # Exact variants are safer than semantic parent inheritance, so try all
        # source-aware lookup/equivalent/compact variants first and require consensus.
        if not inherited:
            variant_hit = _variant_consensus(rows, (reusable_lookup, reusable_equiv, reusable_compact))
            if variant_hit:
                inherited_norm, inherited, variant_kind = variant_hit
                inherited_method = f"lookup_variant_{variant_kind}_identity_propagation"
                inherited_confidence = 0.990

        if not inherited and _LOOKUP_ANY_DLC_BUNDLE_MARKER.search(rows[0].title):
            parent_candidates: list[tuple[int, str, dict[str, str]]] = []
            parent_signatures: set[tuple[tuple[str, str], ...]] = set()
            for item in rows:
                for prefix in _lookup_parent_prefixes(lookup_title(item.title)):
                    if not _eligible_local_parent_prefix(prefix, item.title):
                        continue
                    pkey = _provider_equivalent_title_key(prefix)
                    candidate = reusable_equiv.get(pkey)
                    if not candidate:
                        continue
                    signature = _identity_signature(candidate)
                    if not signature:
                        continue
                    parent_signatures.add(signature)
                    parent_candidates.append((len(pkey.split()), pkey, candidate))
            if len(parent_signatures) == 1 and parent_candidates:
                parent_candidates.sort(key=lambda x: (x[0], len(x[1])), reverse=True)
                _, inherited_norm, inherited = parent_candidates[0]
                inherited_method = "full_bundle_parent_identity_propagation"
                inherited_confidence = 0.991
            elif len(parent_signatures) > 1:
                stats["lookup_conflicts"] += 1

        # No historical auto-inheritance. History is useful for review/diagnostics
        # only; current source/provider evidence must independently prove the identity.

        if not inherited:
            still_unresolved.append((stable_norm, lookup_norm, key, rows))
            continue

        db.upsert_identity_binding(
            key, display, inherited, confidence=inherited_confidence,
            match_method=inherited_method, locked=False,
        )
        if inherited_method == "provider_compact_identity_propagation":
            stats["lookup_compact_propagated"] += 1
        elif inherited_method.startswith("lookup_variant_"):
            stats["lookup_variant_propagated"] += 1
        elif inherited_method == "provider_equivalent_identity_propagation":
            stats["lookup_equiv_propagated"] += 1
        elif inherited_method == "full_bundle_parent_identity_propagation":
            stats["lookup_parent_propagated"] += 1
        elif inherited_method.startswith("history_variant_"):
            stats["lookup_history_propagated"] += 1
        else:
            stats["lookup_propagated"] += 1
        if diagnostics is not None:
            try:
                diagnostics.emit(
                    "lookup_identity_propagation", status="exact", binding_key=key,
                    title=rows[0].title, lookup_title=display,
                    lookup_norm=lookup_norm, inherited_lookup_norm=inherited_norm,
                    inherited_ids=inherited, method=inherited_method,
                )
            except Exception:
                pass
    unresolved = still_unresolved

    # v44-v48: reviewed residual IDs are a fail-closed bridge for titles that
    # disappear from or lag behind provider indexes. v48 additionally supports a
    # stable IGDB-only identity and source/version-qualified Steam evidence.
    verified_remaining: list[tuple[str, str, str, list[CatalogItem]]] = []
    for stable_norm, lookup_norm, key, rows in unresolved:
        ids = _v48_verified_residual_ids(rows)
        conditional_v48 = bool(ids)
        if not ids:
            appid = _verified_residual_steam_hint(rows)
            ids = {"steam_appid": str(appid)} if appid else None
        if not ids:
            verified_remaining.append((stable_norm, lookup_norm, key, rows))
            continue
        if set(ids) == {"igdb_id"}:
            method = "verified_exact_residual_igdb_id"
        elif set(ids) == {"steam_appid"}:
            method = "verified_exact_residual_steam_id"
        else:
            method = "verified_exact_residual_external_id"
        db.upsert_identity_binding(
            key, lookup_title(rows[0].title), ids,
            confidence=0.999, match_method=method, locked=False,
        )
        if "steam_appid" in ids:
            stats["verified_exact_steam_hints"] += 1
        if "igdb_id" in ids:
            stats["verified_exact_igdb_hints"] += 1
        if any(name not in {"steam_appid", "igdb_id"} for name in ids):
            stats["verified_exact_external_hints"] += 1
        if conditional_v48:
            stats["verified_conditional_identity_hints"] += 1
        if diagnostics is not None:
            try:
                diagnostics.emit(
                    "verified_residual_identity_hint", status="exact", binding_key=key,
                    title=rows[0].title, lookup_title=lookup_title(rows[0].title),
                    lookup_norm=lookup_norm, ids=ids, method=method,
                    conditional_v48=conditional_v48,
                )
            except Exception:
                pass
    unresolved = verified_remaining

    _build_memory.stage_mark("identity:steam_index")
    emit(
        "steam_index", "Chargement de l’index global Steam", current=0, total=len(unresolved),
        propagated=(stats["lookup_propagated"] + stats.get("lookup_equiv_propagated", 0) +
                    stats.get("lookup_compact_propagated", 0) + stats.get("lookup_variant_propagated", 0) +
                    stats.get("lookup_parent_propagated", 0) + stats.get("lookup_history_propagated", 0)),
    )
    apps, source = _steam_app_rows(force_refresh=force_refresh)
    stats["steam_index_source"] = source
    exact = _steam_exact_index(apps) if apps else {}
    steam_names: dict[int, str] = {}
    stats.setdefault("steam_single_word_fold_blocked", 0)
    for idx, (_norm, lookup_norm, key, rows) in enumerate(unresolved, 1):
        appid = None
        variant_match = False

        # Query every release spelling in the stable group.  Exact Steam keys include
        # punctuation/roman/compact folds, so requiring one unanimous AppID across all
        # matching keys is both broader and safer than trusting rows[0].
        direct_ids: set[int] = set()
        for item in rows:
            display = lookup_title(item.title)
            direct_keys = set(_strict_title_match_keys(display))
            direct_norm = lookup_normalized_title(item.title)
            if direct_norm:
                direct_keys.add(direct_norm)
            for match_key in direct_keys:
                candidate = exact.get(match_key)
                if candidate:
                    direct_ids.add(candidate)
        if len(direct_ids) == 1:
            appid = next(iter(direct_ids))
        elif len(direct_ids) > 1:
            stats["lookup_conflicts"] += 1

        if not appid and len(direct_ids) <= 1:
            relaxed_ids: set[int] = set()
            for item in rows:
                for match_key in _title_match_keys(item.title):
                    candidate = exact.get(match_key)
                    if candidate:
                        relaxed_ids.add(candidate)
            if len(relaxed_ids) == 1:
                appid = next(iter(relaxed_ids))
            elif len(relaxed_ids) > 1:
                stats["lookup_conflicts"] += 1

        if not appid and len(direct_ids) <= 1:
            variant_ids: set[int] = set()
            for item in rows:
                for variant in _local_identity_variants(item.title, source=item.source)[1:]:
                    for match_key in _title_match_keys(variant):
                        candidate = exact.get(match_key)
                        if candidate:
                            variant_ids.add(candidate)
            if len(variant_ids) == 1:
                appid = next(iter(variant_ids))
                variant_match = True
            elif len(variant_ids) > 1:
                stats["lookup_conflicts"] += 1
        if appid:
            if not steam_names:
                for app in apps or []:
                    try:
                        steam_names[int(app.get("appid") or 0)] = str(app.get("name") or "")
                    except (TypeError, ValueError):
                        continue
            if _single_word_fold_only(rows, steam_names.get(int(appid), "")):
                stats["steam_single_word_fold_blocked"] += 1
                appid = None
        if appid:
            method = "steam_global_variant_lookup_title" if variant_match else "steam_global_exact_lookup_title"
            confidence = 0.990 if variant_match else 0.995
            db.upsert_identity_binding(
                key, lookup_title(rows[0].title), {"steam_appid": str(appid)},
                confidence=confidence, match_method=method, locked=False,
            )
            if variant_match:
                stats["steam_variant_exact"] += 1
            else:
                stats["steam_exact"] += 1
            if diagnostics is not None:
                try:
                    diagnostics.emit(
                        "steam_title_lookup", status="exact", binding_key=key,
                        title=rows[0].title, lookup_title=lookup_title(rows[0].title),
                        lookup_norm=lookup_norm, steam_appid=str(appid), variant_match=variant_match,
                    )
                except Exception:
                    pass
        if idx % 1000 == 0 or idx == len(unresolved):
            emit("steam_match", f"Steam: {idx}/{len(unresolved)} groupe(s)", current=idx, total=len(unresolved), matches=stats["steam_exact"])

    # v0.1.97: residual exact Steam Store search. The global app list remains the
    # primary/fast path; this only touches groups still missing core Steam/IGDB ids.
    # Search ranking is never accepted fuzzily, and all exact aliases for one group
    # must converge on one AppID before the binding is persisted.
    _build_memory.stage_mark("identity:steam_store_search")
    steam_store_rows = {row["binding_key"]: row for row in db.list_identity_bindings()}
    steam_store_targets: list[tuple[str, list[CatalogItem], list[str]]] = []
    steam_store_queries: list[str] = []
    for stable_norm, rows in groups.items():
        if not rows:
            continue
        key = _binding_row_key(stable_norm)
        current = steam_store_rows.get(key)
        if current and bool(current.get("locked")):
            continue
        ids = _binding_ids(current)
        if ids.get("steam_appid") or ids.get("igdb_id"):
            continue

        candidates: list[str] = []

        def add_store_candidate(value: str) -> None:
            value = _SPACE.sub(" ", str(value or "")).strip(" -–—_|[],;/")
            if value and value not in candidates:
                candidates.append(value)

        for item in rows:
            primary = lookup_title(item.title)
            add_store_candidate(primary)

            # Prefer the explicit residual aliases before generic cleanup so renamed
            # Steam products (DRIFT21 -> DRIFT CE, Pronty: Fishy Adventure -> Pronty)
            # are reached without issuing many extra Store queries.
            for pattern, alias in _LOOKUP_DIAGNOSTIC_PARENT_RULES:
                if pattern.match(primary):
                    add_store_candidate(alias)

            # One additional conservative local exact candidate catches harmless
            # packaging/technical cleanup while bounding Store traffic.
            for candidate in _local_identity_variants(item.title, source=item.source):
                add_store_candidate(candidate)
                if len(candidates) >= 3:
                    break
            if len(candidates) >= 3:
                break

        if not candidates:
            continue
        candidates = candidates[:3]
        steam_store_targets.append((key, rows, candidates))
        steam_store_queries.extend(candidates)

    if steam_store_queries and _steam_store_exact_enabled():
        steam_store_map, steam_store_stats = _steam_store_search_exact_bindings(
            list(dict.fromkeys(steam_store_queries)),
            force_refresh=force_refresh, progress_cb=progress_cb, diagnostics=diagnostics,
        )
        stats["steam_store_search_lookup"] = steam_store_stats
        steam_store_rows = {row["binding_key"]: row for row in db.list_identity_bindings()}
        for key, rows, candidates in steam_store_targets:
            appids: set[str] = set()
            for candidate in candidates:
                hit = steam_store_map.get(_pcgw_cache_key(candidate)) or {}
                appid = str(hit.get("steam_appid") or "").strip()
                if appid.isdigit():
                    appids.add(appid)
            if len(appids) != 1:
                if len(appids) > 1:
                    stats["lookup_conflicts"] += 1
                continue

            appid = next(iter(appids))
            current = steam_store_rows.get(key)
            ids = _binding_ids(current)
            if ids.get("steam_appid") and ids["steam_appid"] != appid:
                stats["lookup_conflicts"] += 1
                continue
            if ids.get("steam_appid"):
                continue
            merged = {**ids, "steam_appid": appid}
            db.upsert_identity_binding(
                key, lookup_title(rows[0].title), merged,
                confidence=max(0.994, float((current or {}).get("confidence") or 0)),
                match_method=merge_match_method((current or {}).get("match_method"), "steam_store_exact_search"),
                locked=False,
            )
            stats["steam_store_exact"] += 1
            if diagnostics is not None:
                try:
                    diagnostics.emit(
                        "steam_store_identity_bridge", status="exact", binding_key=key,
                        title=rows[0].title, candidates=candidates, steam_appid=appid,
                    )
                except Exception:
                    pass

    # v0.1.94: exact PCGamingWiki fallback.  Steam/IGDB title APIs occasionally miss
    # a perfectly valid PC game because the source spelling is not represented in their
    # search result window.  PCGW can act as a second independent identity bridge: an
    # exact page name (or explicit wiki redirect) exposes primary Steam/GOG ids.  No
    # MediaWiki search/fuzzy route is used, and all variants in one source group must
    # converge to one id signature before anything is persisted.
    _build_memory.stage_mark("identity:pcgw", stats.get("steam_store_search_lookup"))
    pcgw_rows = {row["binding_key"]: row for row in db.list_identity_bindings()}
    pcgw_targets: list[tuple[str, list[CatalogItem], list[str]]] = []
    pcgw_queries: list[str] = []
    for stable_norm, rows in groups.items():
        if not rows:
            continue
        key = _binding_row_key(stable_norm)
        current = pcgw_rows.get(key)
        if current and bool(current.get("locked")):
            continue
        ids = _binding_ids(current)
        if ids.get("steam_appid") or ids.get("igdb_id"):
            continue
        candidates: list[str] = []
        for item in rows:
            for candidate in _pcgw_exact_title_candidates(item.title, source=item.source):
                if candidate and candidate not in candidates:
                    candidates.append(candidate)
        if not candidates:
            continue
        pcgw_targets.append((key, rows, candidates))
        pcgw_queries.extend(candidates)

    if pcgw_queries and _external_exact_bridges_enabled():
        pcgw_map, pcgw_stats = _pcgw_exact_title_bindings(
            list(dict.fromkeys(pcgw_queries)), force_refresh=force_refresh,
            progress_cb=progress_cb, diagnostics=diagnostics,
        )
        stats["pcgw_title_lookup"] = pcgw_stats
        pcgw_rows = {row["binding_key"]: row for row in db.list_identity_bindings()}
        for key, rows, candidates in pcgw_targets:
            hits: list[dict[str, str]] = []
            signatures: set[tuple[tuple[str, str], ...]] = set()
            for candidate in candidates:
                hit = pcgw_map.get(_pcgw_cache_key(candidate))
                if not hit:
                    continue
                signature = tuple(sorted((str(k), str(v)) for k, v in hit.items() if v))
                if signature:
                    signatures.add(signature)
                    hits.append(hit)
            if len(signatures) != 1 or not hits:
                if len(signatures) > 1:
                    stats["lookup_conflicts"] += 1
                continue
            inherited = dict(hits[0])
            current = pcgw_rows.get(key)
            ids = _binding_ids(current)
            # Never replace any source/provider id.  A contradiction means PCGW is not
            # independent enough evidence for this row and the group remains unresolved.
            if any(ids.get(name) and inherited.get(name) and ids[name] != inherited[name]
                   for name in ("steam_appid", "gog_product_id")):
                stats["lookup_conflicts"] += 1
                continue
            additions = {name: value for name, value in inherited.items() if value and not ids.get(name)}
            if not additions:
                continue
            merged = {**ids, **additions}
            db.upsert_identity_binding(
                key, lookup_title(rows[0].title), merged,
                confidence=max(0.996, float((current or {}).get("confidence") or 0)),
                match_method=merge_match_method((current or {}).get("match_method"), "pcgw_exact_title"),
                locked=False,
            )
            stats["pcgw_exact"] += 1
            stats["pcgw_steam"] += int(bool(additions.get("steam_appid")))
            stats["pcgw_gog"] += int(bool(additions.get("gog_product_id")))
            stats["pcgw_external_page"] = int(stats.get("pcgw_external_page") or 0) + int(bool(additions.get("pcgw_page_id")))
            if diagnostics is not None:
                try:
                    diagnostics.emit(
                        "pcgw_identity_bridge", status="exact", binding_key=key,
                        title=rows[0].title, candidates=candidates[:6], inherited_ids=inherited,
                    )
                except Exception:
                    pass

    # v0.1.94: second exact-only bridge through English Wikipedia -> Wikidata.  This
    # catches established games whose exact encyclopedia page exposes a stable Steam or
    # IGDB numeric identifier.  No search endpoint is used; exact page/redirect only.
    _build_memory.stage_mark("identity:wikidata", stats.get("pcgw_title_lookup"))
    wikidata_rows = {row["binding_key"]: row for row in db.list_identity_bindings()}
    wikidata_targets: list[tuple[str, list[CatalogItem], list[str]]] = []
    wikidata_queries: list[str] = []
    for stable_norm, rows in groups.items():
        if not rows:
            continue
        key = _binding_row_key(stable_norm)
        current = wikidata_rows.get(key)
        if current and bool(current.get("locked")):
            continue
        ids = _binding_ids(current)
        # Steam/IGDB are already core identity; a GOG-only row will be handled by the
        # existing GOG -> IGDB crosswalk immediately below, so avoid redundant traffic.
        if ids.get("steam_appid") or ids.get("igdb_id") or ids.get("gog_product_id"):
            continue
        candidates: list[str] = []
        for item in rows:
            for candidate in _pcgw_exact_title_candidates(item.title, source=item.source):
                if candidate and candidate not in candidates:
                    candidates.append(candidate)
        if not candidates:
            continue
        wikidata_targets.append((key, rows, candidates))
        wikidata_queries.extend(candidates)

    if wikidata_queries and _external_exact_bridges_enabled():
        wikidata_map, wikidata_stats = _wikidata_exact_title_bindings(
            list(dict.fromkeys(wikidata_queries)), force_refresh=force_refresh,
            progress_cb=progress_cb, diagnostics=diagnostics,
        )
        stats["wikidata_title_lookup"] = wikidata_stats

        # v0.1.95: an exact Wikipedia page is deliberately strict but misses games
        # whose encyclopedia article is disambiguated or differently titled. Search
        # Wikidata only for the *primary* title of groups still missed here, and accept
        # a result only when one unique English label/alias is exactly equivalent.
        # This bounds traffic to at most one search request per unresolved group.
        wikidata_search_queries: list[str] = []
        for _target_key, _target_rows, target_candidates in wikidata_targets:
            if not target_candidates:
                continue
            if any(wikidata_map.get(_pcgw_cache_key(candidate)) for candidate in target_candidates):
                continue
            primary = target_candidates[0]
            if primary not in wikidata_search_queries:
                wikidata_search_queries.append(primary)
        wikidata_search_map: dict[str, dict[str, str]] = {}
        if wikidata_search_queries:
            _build_memory.stage_mark("identity:wikidata_search", stats.get("wikidata_title_lookup"))
            wikidata_search_map, wikidata_search_stats = _wikidata_search_exact_title_bindings(
                wikidata_search_queries, force_refresh=force_refresh,
                progress_cb=progress_cb, diagnostics=diagnostics,
            )
            stats["wikidata_search_lookup"] = wikidata_search_stats
        combined_wikidata_map = dict(wikidata_map)
        combined_wikidata_map.update(wikidata_search_map)

        wikidata_rows = {row["binding_key"]: row for row in db.list_identity_bindings()}
        for key, rows, candidates in wikidata_targets:
            hits: list[dict[str, str]] = []
            signatures: set[tuple[tuple[str, str], ...]] = set()
            search_hit = False
            for candidate in candidates:
                candidate_key = _pcgw_cache_key(candidate)
                hit = combined_wikidata_map.get(candidate_key)
                if not hit:
                    continue
                if candidate_key in wikidata_search_map:
                    search_hit = True
                signature = tuple(sorted((str(k), str(v)) for k, v in hit.items() if v))
                if signature:
                    signatures.add(signature)
                    hits.append(hit)
            if len(signatures) != 1 or not hits:
                if len(signatures) > 1:
                    stats["lookup_conflicts"] += 1
                continue
            inherited = dict(hits[0])
            current = wikidata_rows.get(key)
            ids = _binding_ids(current)
            if any(ids.get(name) and inherited.get(name) and ids[name] != inherited[name]
                   for name in ("steam_appid", "igdb_id")):
                stats["lookup_conflicts"] += 1
                continue
            additions = {name: value for name, value in inherited.items() if value and not ids.get(name)}
            if not additions:
                continue
            merged = {**ids, **additions}
            match_label = "wikidata_exact_search" if search_hit else "wikidata_exact_title"
            db.upsert_identity_binding(
                key, lookup_title(rows[0].title), merged,
                confidence=max(0.997, float((current or {}).get("confidence") or 0)),
                match_method=merge_match_method((current or {}).get("match_method"), match_label),
                locked=False,
            )
            stats["wikidata_search_exact" if search_hit else "wikidata_exact"] += 1
            stats["wikidata_steam"] += int(bool(additions.get("steam_appid")))
            stats["wikidata_igdb"] += int(bool(additions.get("igdb_id")))
            if diagnostics is not None:
                try:
                    diagnostics.emit(
                        "wikidata_identity_bridge", status=("exact_search" if search_hit else "exact"), binding_key=key,
                        title=rows[0].title, candidates=candidates[:6], inherited_ids=inherited,
                    )
                except Exception:
                    pass

    # Exact VNDB fallback for visual-novel-like residuals. The API search is
    # candidate generation only; only one exact normalized title/alias may bind.
    # Traffic stays bounded to titles carrying explicit Ren'Py/RPGMaker/VN/adult markers.
    _build_memory.stage_mark("identity:vndb", stats.get("wikidata_search_lookup") or stats.get("wikidata_title_lookup"))
    vndb_rows = {row["binding_key"]: row for row in db.list_identity_bindings()}
    vndb_targets: list[tuple[str, list[CatalogItem], list[str]]] = []
    vndb_queries: list[str] = []
    for stable_norm, rows in groups.items():
        if not rows or not _likely_vndb_title_group(rows):
            continue
        key = _binding_row_key(stable_norm)
        current = vndb_rows.get(key)
        if current and bool(current.get("locked")):
            continue
        ids = _binding_ids(current)
        if ids.get("steam_appid") or ids.get("igdb_id") or has_trusted_external_identity(ids):
            continue
        candidates: list[str] = []
        for item in rows:
            for clean in _vndb_query_candidates(item.title):
                if clean and clean not in candidates:
                    candidates.append(clean)
        if not candidates:
            continue
        vndb_targets.append((key, rows, candidates))
        vndb_queries.extend(candidates)
    if vndb_queries and _external_exact_bridges_enabled():
        vndb_map, vndb_stats = _vndb_exact_title_bindings(
            list(dict.fromkeys(vndb_queries)), force_refresh=force_refresh,
            progress_cb=progress_cb, diagnostics=diagnostics,
        )
        stats["vndb_title_lookup"] = vndb_stats
        vndb_rows = {row["binding_key"]: row for row in db.list_identity_bindings()}
        for key, rows, candidates in vndb_targets:
            hits: list[dict[str, str]] = []
            signatures: set[tuple[tuple[str, str], ...]] = set()
            for candidate in candidates:
                hit = vndb_map.get(_pcgw_cache_key(candidate))
                if hit:
                    signature = tuple(sorted((str(k), str(v)) for k, v in hit.items() if v))
                    if signature:
                        signatures.add(signature); hits.append(hit)
            if len(signatures) != 1 or not hits:
                if len(signatures) > 1:
                    stats["lookup_conflicts"] += 1
                continue
            current = vndb_rows.get(key); ids = _binding_ids(current); inherited = dict(hits[0])
            if ids.get("vndb_id") and ids.get("vndb_id") != inherited.get("vndb_id"):
                stats["lookup_conflicts"] += 1
                continue
            additions = {k: v for k, v in inherited.items() if v and not ids.get(k)}
            if not additions:
                continue
            db.upsert_identity_binding(
                key, lookup_title(rows[0].title), {**ids, **additions},
                confidence=max(0.995, float((current or {}).get("confidence") or 0)),
                match_method=merge_match_method((current or {}).get("match_method"), "vndb_exact_title"),
                locked=False,
            )
            stats["vndb_exact"] += 1

    _build_memory.stage_mark("identity:crosswalk", stats.get("vndb_title_lookup"))
    client_id, secret = _igdb_credentials()
    stats["igdb_configured"] = bool(client_id and secret)
    if client_id and secret:
        # Cross-walk every known Steam binding to IGDB first: this is cheap and strong.
        refreshed = {row["binding_key"]: row for row in db.list_identity_bindings()}
        binding_need = [str(row.get("steam_appid")) for row in refreshed.values() if row.get("steam_appid") and not row.get("igdb_id")]
        # v50: same-title reissues can intentionally have no title-level DB binding.
        # Include their per-item Steam IDs in the strong crosswalk so de-merging an
        # edition never costs IGDB metadata/artwork merely because one title key cannot
        # safely represent both AppIDs.
        item_need = []
        for item in items:
            item_ids = strong_ids(item)
            if item_ids.get("steam_appid") and not item_ids.get("igdb_id"):
                item_need.append(str(item_ids["steam_appid"]))
        need = list(dict.fromkeys(binding_need + item_need))
        emit("igdb_crosswalk", f"Crosswalk Steam → IGDB pour {len(need)} AppID", current=0, total=len(need))
        mapping = _igdb_from_steam(need)
        if mapping:
            for key, row in refreshed.items():
                steam = str(row.get("steam_appid") or "")
                igdb = mapping.get(steam)
                if not igdb:
                    continue
                try:
                    ids = json.loads(row.get("external_ids_json") or "{}")
                except Exception:
                    ids = {}
                method = str(row.get("match_method") or "")
                # v0.1.152: ``need`` also contains every per-release Steam id, so the
                # mapping covers ~all bound AppIDs. Re-upserting rows that already
                # carry exactly this IGDB id rewrote ~15k bindings per pass (one
                # commit + identity-generation bump each) and appended one more
                # ``+igdb_steam_crosswalk`` to their method every time (up to 20x).
                if (
                    str(row.get("igdb_id") or ids.get("igdb_id") or "") == str(igdb)
                    and float(row.get("confidence") or 0) >= 0.995
                    and "igdb_steam_crosswalk" in method.split("+")
                ):
                    stats["igdb_crosswalk_unchanged"] = int(stats.get("igdb_crosswalk_unchanged") or 0) + 1
                    continue
                ids["steam_appid"] = steam
                ids["igdb_id"] = igdb
                db.upsert_identity_binding(
                    key, str(row.get("canonical_title") or ""), ids,
                    confidence=max(0.995, float(row.get("confidence") or 0)),
                    match_method=merge_match_method(method, "igdb_steam_crosswalk"),
                    locked=bool(row.get("locked")),
                )
                stats["igdb_crosswalk"] += 1
            for item in items:
                item_ids = strong_ids(item)
                steam = str(item_ids.get("steam_appid") or "")
                igdb = mapping.get(steam) if steam and not item_ids.get("igdb_id") else None
                if not igdb:
                    continue
                item.external_ids = dict(item.external_ids or {})
                item.external_ids["igdb_id"] = str(igdb)
                item.extra = dict(item.extra or {})
                item.extra.setdefault("identity_igdb_crosswalk", "steam_appid")
                stats["igdb_crosswalk_items"] += 1
        emit("igdb_crosswalk", f"Crosswalk terminé: {stats['igdb_crosswalk']} binding(s), {stats['igdb_crosswalk_items']} release(s)", current=len(need), total=len(need), matches=stats["igdb_crosswalk"])

        # Strong GOG/Epic product ids are even safer than title search. Crosswalk them
        # through IGDB external_games before using the fuzzy/title fallback.
        for id_key, resolver, stat_key, label in (
            ("gog_product_id", _igdb_from_gog, "igdb_gog_crosswalk", "GOG"),
            ("epic_id", _igdb_from_epic, "igdb_epic_crosswalk", "Epic"),
        ):
            refreshed = {row["binding_key"]: row for row in db.list_identity_bindings()}
            need_store = []
            for row in refreshed.values():
                ids = _binding_ids(row)
                if ids.get(id_key) and not ids.get("igdb_id"):
                    need_store.append(str(ids[id_key]))
            need_store = list(dict.fromkeys(need_store))
            if not need_store:
                continue
            emit("igdb_store_crosswalk", f"Crosswalk {label} → IGDB pour {len(need_store)} identifiant(s)", current=0, total=len(need_store), store=label)
            store_map = resolver(need_store)
            if store_map:
                for key, row in refreshed.items():
                    ids = _binding_ids(row)
                    uid = str(ids.get(id_key) or "")
                    igdb = store_map.get(uid)
                    if not igdb or ids.get("igdb_id"):
                        continue
                    ids["igdb_id"] = igdb
                    method = str(row.get("match_method") or "source_strong_id")
                    suffix = f"igdb_{label.casefold()}_crosswalk"
                    if suffix not in method:
                        method = (method + "+" + suffix).strip("+")
                    db.upsert_identity_binding(
                        key, str(row.get("canonical_title") or ""), ids,
                        confidence=max(0.995, float(row.get("confidence") or 0)),
                        match_method=method, locked=bool(row.get("locked")),
                    )
                    stats[stat_key] += 1
            emit("igdb_store_crosswalk", f"Crosswalk {label} terminé: {stats[stat_key]} correspondance(s)", current=len(need_store), total=len(need_store), matches=stats[stat_key], store=label)

        _build_memory.stage_mark("identity:igdb_title")
        # Direct IGDB fallback for every group still lacking an IGDB ID. Multiple raw
        # release titles can collapse to the same clean lookup title, so IGDB is queried
        # once and the result is propagated back to all stable binding keys.
        refreshed = {row["binding_key"]: row for row in db.list_identity_bindings()}
        direct_targets: list[tuple[str, str, str, list[CatalogItem]]] = []
        for norm, rows in groups.items():
            key = _binding_row_key(norm)
            row = refreshed.get(key)
            if row and bool(row.get("locked")):
                continue
            ids = _binding_ids(row)
            # Repair old/stale rows that already carry an IGDB id but still have a
            # title_only/low-confidence method. Re-querying them once lets the exact
            # provider evidence restore the right confidence/method instead of showing
            # e.g. "IGDB: 194466" with "55% title_only" in the review UI.
            row_method = str((row or {}).get("match_method") or "")
            row_confidence = float((row or {}).get("confidence") or 0)
            stale_igdb_identity = bool(ids.get("igdb_id")) and (row_method in {"", "title_only", "unknown"} or row_confidence < 0.90)
            if ids.get("igdb_id") and not stale_igdb_identity:
                continue
            observed: dict[str, set[str]] = defaultdict(set)
            for item in rows:
                for k, v in strong_ids(item).items():
                    if k in {"steam_appid", "igdb_id", "gog_product_id", "epic_id"} and v:
                        observed[k].add(v)
            if any(len(v) > 1 for v in observed.values()):
                continue
            lookup_norm = lookup_normalized_title(rows[0].title)
            if lookup_norm:
                direct_targets.append((norm, lookup_norm, key, rows))

        _igdb_kwargs = {"force_refresh": force_refresh}
        if progress_cb is not None:
            _igdb_kwargs["progress_cb"] = progress_cb
        if diagnostics is not None:
            _igdb_kwargs["diagnostics"] = diagnostics
        # 0.1.398: a release year the source states on its page (Game PC ISO) separates
        # games of the same name. Missing years are read once, a bounded number per pass.
        try:
            stats["source_release_years"] = source_release_years.ensure(
                [rows for _norm, _lookup, _key, rows in direct_targets],
                log=lambda line: emit("source_release_years", line),
            )
            _stated_year_pages = source_release_years._read_cache()
        except Exception:
            _stated_year_pages = {}
        _evidence_titles = {
            key: _declared_desktop_evidence(rows, source_release_years.evidence_title(rows, _stated_year_pages))
            for _norm, _lookup, key, rows in direct_targets
        }
        allow_non_pc_norms = {
            lookup_norm for _norm, lookup_norm, _key, rows in direct_targets
            if any(
                _lookup_allows_non_pc(_item_source_title(x))
                or bool(str(getattr(x, "emulator", "") or "").strip())
                or any(str(p or "").lower() in {"switch", "nintendo switch", "ps3", "playstation 3", "ps4", "playstation 4", "wii", "wii u", "gamecube"} for p in (getattr(x, "platforms", None) or []))
                for x in rows
            )
        }
        if allow_non_pc_norms:
            _igdb_kwargs["allow_non_pc_norms"] = allow_non_pc_norms
        direct_map, direct_stats = _igdb_exact_title_bindings(
            [_IdentityLookupQuery(
                lookup_title(rows[0].title), _evidence_titles[key], rows[0].source, _rows_observed_at(rows)
            ) for _, _, key, rows in direct_targets],
            **_igdb_kwargs,
        )
        match_kinds = dict(direct_stats.pop("_match_kinds", {}) or {})
        stats["igdb_title_lookup"] = direct_stats
        steam_from_games = _igdb_steam_ids_for_games(list(direct_map.values())) if direct_map else {}
        refreshed = {row["binding_key"]: row for row in db.list_identity_bindings()}
        # 0.1.399: a date separates homonyms, it does not prove which one the group is. When
        # the group already has a Steam app and the game the date designates links to other
        # Steam apps only, they are two games of the same name: the IGDB id is not added.
        # Seen on 29 November 2026: « Automaton », « NOMAD », « Profane », « Lost in Space ».
        _dated_kinds = {"exact_year", "fallback_exact_year", "exact_observed_near"}
        _steam_conflicts: dict[str, tuple[str, str]] = {}
        for _norm, lookup_norm, key, rows in direct_targets:
            provider_lookup_key = _igdb_lookup_key(lookup_title(rows[0].title), _evidence_titles[key])
            igdb_id = direct_map.get(provider_lookup_key) or direct_map.get(lookup_norm)
            kind = str(match_kinds.get(provider_lookup_key) or match_kinds.get(lookup_norm) or "exact")
            bound_steam = str(_binding_ids(refreshed.get(key)).get("steam_appid") or "")
            linked_steam = str(steam_from_games.get(str(igdb_id)) or "")
            if igdb_id and kind in _dated_kinds and bound_steam and linked_steam and linked_steam != bound_steam:
                _steam_conflicts[key] = (str(igdb_id), bound_steam)
        if _steam_conflicts:
            _steam_links = _igdb_steam_id_lists_for_games([gid for gid, _steam in _steam_conflicts.values()])
            _steam_conflicts = {
                key: pair for key, pair in _steam_conflicts.items()
                if pair[1] not in (_steam_links.get(pair[0]) or [steam_from_games.get(pair[0])])
            }
        stats["igdb_title_steam_conflict"] = len(_steam_conflicts)
        for _norm, lookup_norm, key, rows in direct_targets:
            provider_lookup_key = _igdb_lookup_key(lookup_title(rows[0].title), _evidence_titles[key])
            # Year-aware resolver keys prevent homonym cache poisoning. Keep
            # compatibility with older/mocked resolvers returning the historical
            # plain lookup norm.
            igdb_id = direct_map.get(provider_lookup_key) or direct_map.get(lookup_norm)
            if not igdb_id or key in _steam_conflicts:
                continue
            row = refreshed.get(key)
            ids = _binding_ids(row)
            ids["igdb_id"] = igdb_id
            steam_appid = steam_from_games.get(str(igdb_id))
            if steam_appid and not ids.get("steam_appid"):
                ids["steam_appid"] = steam_appid
                stats["steam_from_igdb"] += 1
            kind = str(match_kinds.get(provider_lookup_key) or match_kinds.get(lookup_norm) or "exact")
            suffix = {
                "exact": "igdb_exact_lookup_title",
                "exact_year": "igdb_exact_title_year",
                "exact_parent": "igdb_exact_version_parent",
                "alias_exact": "igdb_alias_exact_title",
                "fuzzy": "igdb_high_confidence_title",
                "fallback_exact": "igdb_fallback_exact_title",
                "fallback_exact_year": "igdb_fallback_exact_title_year",
                "fallback_alias_exact": "igdb_fallback_alias_exact_title",
                "fallback_fuzzy": "igdb_fallback_high_confidence_title",
            }.get(kind, "igdb_exact_lookup_title")
            method = str((row or {}).get("match_method") or suffix)
            if suffix not in method:
                method = (method + "+" + suffix).strip("+")
            confidence = (
                0.997 if kind == "exact_year" else
                0.996 if kind == "exact_parent" else
                0.995 if kind == "exact" else
                0.992 if kind == "alias_exact" else
                0.990 if kind in {"fallback_exact", "fallback_exact_year"} else
                0.988 if kind == "fallback_alias_exact" else
                0.982 if kind == "fallback_fuzzy" else 0.985
            )
            db.upsert_identity_binding(
                key, lookup_title(rows[0].title), ids,
                confidence=max(confidence, float((row or {}).get("confidence") or 0)),
                match_method=method, locked=False,
            )
            if kind in {"alias_exact", "fallback_alias_exact"}:
                stats["igdb_title_alias"] += 1
            elif kind in {"fuzzy", "fallback_fuzzy"}:
                stats["igdb_title_fuzzy"] += 1
            else:
                stats["igdb_title_exact"] += 1


        # Any path can yield an IGDB id (GOG crosswalk, Epic crosswalk, cached/manual
        # identity or title search). Resolve the corresponding Steam AppID in bulk so
        # GameDeck can use Valve artwork even when the original source never exposed
        # a Steam id.
        refreshed = {row["binding_key"]: row for row in db.list_identity_bindings()}
        igdb_without_steam = []
        for row in refreshed.values():
            ids = _binding_ids(row)
            if ids.get("igdb_id") and not ids.get("steam_appid"):
                igdb_without_steam.append(str(ids["igdb_id"]))
        steam_by_igdb = _igdb_steam_ids_for_games(igdb_without_steam) if igdb_without_steam else {}
        if steam_by_igdb:
            for key, row in refreshed.items():
                ids = _binding_ids(row)
                gid = str(ids.get("igdb_id") or "")
                steam_appid = steam_by_igdb.get(gid)
                if not steam_appid or ids.get("steam_appid"):
                    continue
                ids["steam_appid"] = steam_appid
                method = str(row.get("match_method") or "igdb_identity")
                if "steam_from_igdb" not in method:
                    method = (method + "+steam_from_igdb").strip("+")
                db.upsert_identity_binding(
                    key, str(row.get("canonical_title") or ""), ids,
                    confidence=max(0.99, float(row.get("confidence") or 0)),
                    match_method=method, locked=bool(row.get("locked")),
                )
                stats["steam_from_igdb"] += 1

    _build_memory.stage_mark("identity:fallback", stats.get("igdb_title_lookup"))
    # v0.1.83: second local pass after provider lookups.  This is deliberately later
    # than Steam/IGDB so a real standalone expansion/remaster always gets a chance to
    # resolve to its own provider identity before we consider inheriting a known base
    # game.  It also lets one successful provider hit repair sibling release names in
    # the *same* reindex instead of requiring another full pass.
    post_rows = {row["binding_key"]: row for row in db.list_identity_bindings()}
    post_lookup_evidence: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    post_equiv_evidence: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    post_compact_evidence: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))

    # v35: do not seed post-provider evidence from a previous generated catalog.
    # Only identities proven in this run may propagate to sibling release names.

    for stable_norm, rows in groups.items():
        if not rows:
            continue
        row = post_rows.get(_binding_row_key(stable_norm))
        ids = _binding_ids(row) if row else {}
        trusted = bool(row and ids and (bool(row.get("locked")) or float(row.get("confidence") or 0) >= 0.90))
        if not trusted:
            observed: dict[str, set[str]] = defaultdict(set)
            for item in rows:
                for key_name, value in strong_ids(item).items():
                    if key_name in {"steam_appid", "igdb_id", "gog_product_id", "epic_id", "pcgw_page_id", "vndb_id", "itchio_project"} and value:
                        observed[key_name].add(str(value))
            if observed and not any(len(values) > 1 for values in observed.values()):
                ids = {key_name: next(iter(values)) for key_name, values in observed.items() if len(values) == 1}
                trusted = bool(ids)
        if not trusted or not ids:
            continue
        for item in rows:
            lookup_key = lookup_normalized_title(item.title)
            display_key = lookup_title(item.title)
            equiv_key = _provider_equivalent_title_key(display_key)
            compact_key = _provider_compact_title_key(display_key)
            for key_name in ("steam_appid", "igdb_id", "gog_product_id", "epic_id", "pcgw_page_id", "vndb_id", "itchio_project"):
                value = str(ids.get(key_name) or "").strip()
                if not value:
                    continue
                if lookup_key:
                    post_lookup_evidence[lookup_key][key_name].add(value)
                if equiv_key:
                    post_equiv_evidence[equiv_key][key_name].add(value)
                if compact_key:
                    post_compact_evidence[compact_key][key_name].add(value)

    post_reusable_lookup = _unique_reuse(post_lookup_evidence)
    post_reusable_equiv = _unique_reuse(post_equiv_evidence)
    post_reusable_compact = _unique_reuse(post_compact_evidence)
    post_near_index = _build_near_exact_reuse_index(post_reusable_equiv)

    for stable_norm, rows in groups.items():
        if not rows:
            continue
        key = _binding_row_key(stable_norm)
        current = post_rows.get(key)
        if current and _binding_ids(current):
            # A current-pass direct provider/source/manual identity is authoritative,
            # including a genuine exact store product for a collection.
            continue
        if any(_LOOKUP_SERIES_COLLECTION.search(str(item.title or "")) for item in rows):
            # Do not resurrect a historical component identity through post-provider
            # exact/variant/near-parent reuse. Explicit series anthologies stay
            # unmatched/reviewable unless the current provider pass matched the full
            # collection title itself.
            continue

        display = lookup_title(rows[0].title)
        lookup_key = lookup_normalized_title(rows[0].title)
        equiv_key = _provider_equivalent_title_key(display)
        compact_key = _provider_compact_title_key(display)
        inherited: dict[str, str] | None = None
        inherited_key = ""
        method = ""
        confidence = 0.0

        if lookup_key and post_reusable_lookup.get(lookup_key):
            inherited = post_reusable_lookup[lookup_key]
            inherited_key = lookup_key
            method = "post_provider_lookup_identity_propagation"
            confidence = 0.994
        elif equiv_key and post_reusable_equiv.get(equiv_key):
            inherited = post_reusable_equiv[equiv_key]
            inherited_key = equiv_key
            method = "post_provider_equivalent_identity_propagation"
            confidence = 0.993
        elif compact_key and post_reusable_compact.get(compact_key):
            inherited = post_reusable_compact[compact_key]
            inherited_key = compact_key
            method = "post_provider_compact_identity_propagation"
            confidence = 0.992

        if not inherited:
            variant_candidates: list[tuple[str, dict[str, str]]] = []
            signatures: set[tuple[tuple[str, str], ...]] = set()
            for item in rows:
                for variant in _local_identity_variants(item.title, source=item.source)[1:]:
                    for variant_key, mapping in (
                        (lookup_normalized_title(variant), post_reusable_lookup),
                        (_provider_equivalent_title_key(variant), post_reusable_equiv),
                        (_provider_compact_title_key(variant), post_reusable_compact),
                    ):
                        candidate = mapping.get(variant_key) if variant_key else None
                        if not candidate:
                            continue
                        signature = _identity_signature(candidate)
                        if not signature:
                            continue
                        signatures.add(signature)
                        variant_candidates.append((variant_key, candidate))
            if len(signatures) == 1 and variant_candidates:
                inherited_key, inherited = variant_candidates[0]
                method = "post_provider_variant_identity_propagation"
                confidence = 0.990

        if not inherited:
            # Packaging/content suffixes are only allowed to inherit *after* all
            # provider searches failed. This covers ``+ Multiplayer``, soundtrack /
            # supporter editions, DLC packs, update names, hotfixes, etc. without
            # flattening arbitrary subtitles or sequels.
            parent_candidates: list[tuple[int, str, dict[str, str]]] = []
            parent_signatures: set[tuple[tuple[str, str], ...]] = set()
            for prefix in _lookup_parent_prefixes(display):
                if not display.startswith(prefix):
                    continue
                suffix = display[len(prefix):].strip(" -–—:+,;/")
                if not _eligible_post_provider_parent(prefix, suffix, rows[0].title):
                    continue
                pkey = _provider_equivalent_title_key(prefix)
                candidate = post_reusable_equiv.get(pkey)
                if not candidate:
                    continue
                signature = tuple(sorted((str(k), str(v)) for k, v in candidate.items() if v))
                if not signature:
                    continue
                parent_signatures.add(signature)
                parent_candidates.append((len(pkey.split()), pkey, candidate))
            if len(parent_signatures) == 1 and parent_candidates:
                parent_candidates.sort(key=lambda x: (x[0], len(x[1])), reverse=True)
                _, inherited_key, inherited = parent_candidates[0]
                method = "post_provider_safe_parent_identity_propagation"
                confidence = 0.988

        if not inherited:
            near = _near_exact_reuse_candidate(display, post_reusable_equiv, post_near_index)
            if near:
                inherited_key, inherited, ratio = near
                method = "post_provider_near_exact_identity_propagation"
                confidence = min(0.989, max(0.975, ratio))

        if not inherited:
            continue

        db.upsert_identity_binding(
            key, display, inherited, confidence=confidence,
            match_method=method, locked=False,
        )
        stats["lookup_post_provider_propagated"] += 1
        if method == "post_provider_safe_parent_identity_propagation":
            stats["lookup_safe_parent_propagated"] += 1
        elif method == "post_provider_near_exact_identity_propagation":
            stats["lookup_near_exact_propagated"] += 1
        if diagnostics is not None:
            try:
                diagnostics.emit(
                    "lookup_identity_post_provider", status="exact", binding_key=key,
                    title=rows[0].title, lookup_title=display,
                    inherited_lookup_norm=inherited_key, inherited_ids=inherited,
                    method=method, confidence=confidence,
                )
            except Exception:
                pass

    # The post-provider pass can inherit an IGDB id after the earlier IGDB->Steam
    # crosswalk. Fill those Steam IDs in one tiny bulk call when credentials exist.
    if client_id and secret and stats["lookup_post_provider_propagated"]:
        post_rows = {row["binding_key"]: row for row in db.list_identity_bindings()}
        missing_steam = []
        for row in post_rows.values():
            ids = _binding_ids(row)
            if ids.get("igdb_id") and not ids.get("steam_appid"):
                missing_steam.append(str(ids["igdb_id"]))
        steam_map = _igdb_steam_ids_for_games(list(dict.fromkeys(missing_steam))) if missing_steam else {}
        if steam_map:
            for bind_key, row in post_rows.items():
                ids = _binding_ids(row)
                steam_appid = steam_map.get(str(ids.get("igdb_id") or ""))
                if not steam_appid or ids.get("steam_appid"):
                    continue
                ids["steam_appid"] = steam_appid
                method = str(row.get("match_method") or "post_provider_identity")
                if "steam_from_igdb" not in method:
                    method = (method + "+steam_from_igdb").strip("+")
                db.upsert_identity_binding(
                    bind_key, str(row.get("canonical_title") or ""), ids,
                    confidence=max(0.99, float(row.get("confidence") or 0)),
                    match_method=method, locked=bool(row.get("locked")),
                )
                stats["steam_from_igdb"] += 1

    # v53: provider/history propagation can re-introduce an ID that was correctly
    # stripped at the start of the pass.  Reconcile once more before computing final
    # totals/publication so known impossible IDs cannot survive in catalog exports.
    stats["known_mismatch_finalizer_v53"] = _finalize_known_identity_mismatch_cleanup(
        groups, diagnostics=diagnostics,
    )
    # 0.1.400: a year stated in a source title that designates another game of the same
    # name. Found here, where the lookup is; written by settle_stated_year_marks() at the
    # very end of the export (0.1.401), because later steps rebuild release identities.
    if stats.get("igdb_configured"):
        try:
            stats["stated_year_check"] = _run_stated_year_check(groups, emit=emit, force_refresh=force_refresh, diagnostics=diagnostics)
        except Exception:
            stats["stated_year_check"] = {"error": True}
    final = {row["binding_key"]: row for row in db.list_identity_bindings()}
    unresolved_count = 0
    for norm in groups:
        ids = _binding_ids(final.get(_binding_row_key(norm)))
        if not any(ids.get(k) for k in ("steam_appid", "igdb_id", "gog_product_id", "epic_id")) and not has_trusted_external_identity(ids):
            unresolved_count += 1
    stats["unresolved"] = unresolved_count
    total_steam = total_igdb = total_locked = 0
    method_counts: dict[str, int] = defaultdict(int)
    current_rows = [final.get(_binding_row_key(norm)) for norm in groups]
    current_rows = [row for row in current_rows if row]
    for row in current_rows:
        ids = _binding_ids(row)
        if ids.get("steam_appid"):
            total_steam += 1
        if ids.get("igdb_id"):
            total_igdb += 1
        if bool(row.get("locked")):
            total_locked += 1
        method_counts[str(row.get("match_method") or "unknown")] += 1
    stats["binding_totals"] = {
        "bindings": len(current_rows), "steam": total_steam, "igdb": total_igdb,
        "locked": total_locked, "methods": dict(method_counts),
    }
    if diagnostics is not None:
        try:
            diagnostics.emit(
                "identity_totals", status="done", groups=len(groups), unresolved=unresolved_count,
                binding_totals=stats["binding_totals"], identity_scan=stats,
            )
        except Exception:
            pass
    emit("done", f"Identité terminée: {len(groups)-unresolved_count}/{len(groups)} groupe(s) liés", current=len(groups)-unresolved_count, total=len(groups), unresolved=unresolved_count)
    _build_memory.stage_close()
    return stats





# Re-export provider module state used by tests and diagnostics

# Test/monkeypatch compatibility: historical tests patch identity.requests / identity.time
import requests as requests  # noqa: E402
import time as time  # noqa: E402

from app.services import identity_providers as _providers_mod
for _name in (
    "_IGDB_TITLE_CACHE", "_IGDB_GAME_CACHE", "_STEAM_APPS_CACHE", "_STEAM_STORE_SEARCH_CACHE",
    "_CACHE_DIR", "_LEGACY_CACHE_DIR", "_ROOT_DIR", "_PCGW_TITLE_CACHE", "_WIKIDATA_TITLE_CACHE", "_WIKIDATA_SEARCH_CACHE", "_WIKIDATA_SEARCH_STATE", "_WIKIDATA_SEARCH_COOLDOWN_SECONDS", "_VNDB_TITLE_CACHE",
    "_IGDB_TOKEN", "_IGDB_EXTERNAL_SOURCE_IDS", "_IdentityLookupQuery", "_PCGW_PARSER_VERSION", "_PCGW_MIGRATION_CONFIG_KEY", "_WIKIPEDIA_API_URL", "_WIKIDATA_API_URL",
):
    if hasattr(_providers_mod, _name):
        globals()[_name] = getattr(_providers_mod, _name)
# Also expose any def not already bound
for _name in dir(_providers_mod):
    if _name.startswith("_") and _name not in globals() and callable(getattr(_providers_mod, _name, None)):
        globals()[_name] = getattr(_providers_mod, _name)

# --- reconciliation layer (extracted) ---
from app.services.identity_reconcile import (  # noqa: E402
    _igdb_name_matches_title,
    _dlc_included_release,
    _title_extends,
    _item_canonical_title,
    _apply_bundle_rebind_identity,
    _rebind_full_bundle_release,
    dlc_bundle_candidate_igdb_ids,
    shared_igdb_candidate_ids,
    reconcile_dlc_named_full_bundles,
    reapply_dlc_named_full_bundles,
    reconcile_shared_igdb_children,
    reapply_shared_igdb_detachments,
    reconcile_igdb_alternative_names,
    _identity_release_year,
    _identity_explicit_title_year,
    _identity_unresolved_year,
    _safe_lookup_family_key,
    reconcile_exact_lookup_families,
    _safe_parent_content_pairs,
    _explicit_mod_package_hint,
    _additive_modded_full_game_hint,
    _modded_full_game_hint,
    _additive_mod_base_title,
    _mod_parent_title_candidates,
    reconcile_mod_parent_content,
    reconcile_auxiliary_parent_content,
    reconcile_safe_parent_content,
    reconcile_identity_siblings,
    _explicit_unresolved_identity_class,
    _full_game_bundle_title_hint,
    _semantic_release_class,
    reconcile_full_game_bundle_parent_content,
    classify_unresolved_identity_content,
    reconcile_local_identity_closure,
)
