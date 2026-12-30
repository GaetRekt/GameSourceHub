"""Post-binding identity reconciliation passes (v0.1.204 extract).

DLC/bundle rebinds, shared IGDB children, alternative names, exact lookup
families, mod/parent content, siblings, full-game bundles and unresolved
classification.

Imported at the *end* of ``identity.py`` to avoid circular imports while keeping
a stable public API (``from app.services.identity import reconcile_*``).
"""
from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from typing import Any

from app import db
from app.catalog import CatalogItem, normalize_package_type
from app.services.identity_titles import (
    _BINDING_VERSION,
    _LOOKUP_DIAGNOSTIC_PARENT_RULES,
    _LOOKUP_EXACT_FAMILY_ALIAS_RULES,
    _LOOKUP_FUZZY_PROTECTED_MARKERS,
    _LOOKUP_NONSEP_ANCILLARY_TAIL,
    _LOOKUP_SERIES_COLLECTION,
    _LOOKUP_SOUNDTRACK_BUNDLE_TAIL,
    _LOOKUP_TRAILING_YEAR,
    _SPACE,
    _exact_family_alias_target,
    _item_source_title,
    _local_identity_variants,
    _provider_compact_title_key,
    _provider_equivalent_title_key,
    _release_year_hint,
    canonical_title,
    lookup_normalized_title,
    lookup_title,
    merge_match_method,
    normalized_title,
)

# Late-bound helpers from identity (module partially initialized when we load).
import app.services.identity as _ident


def _strong_ids(item):
    return _ident.strong_ids(item)


def _canonical_game_id(item, ids=None):
    return _ident.canonical_game_id(item, ids)


def _has_trusted_external_identity(item):
    return _ident.has_trusted_external_identity(item)


def _binding_row_key(title):
    return _ident._binding_row_key(title)


def _igdb_game_metadata(*args, **kwargs):
    return _ident._igdb_game_metadata(*args, **kwargs)

# The reconciliation code moved out of identity.py in v0.1.204. Resolve its
# remaining identity-owned helpers explicitly rather than relying on globals
# inherited from the former monolithic module.
def _lookup_parent_prefixes(*args, **kwargs):
    return _ident._lookup_parent_prefixes(*args, **kwargs)


def _eligible_post_provider_parent(*args, **kwargs):
    return _ident._eligible_post_provider_parent(*args, **kwargs)


def _binding_ids(*args, **kwargs):
    return _ident._binding_ids(*args, **kwargs)


def release_id(*args, **kwargs):
    return _ident.release_id(*args, **kwargs)


def apply_identity_bindings(*args, **kwargs):
    return _ident.apply_identity_bindings(*args, **kwargs)


# Bind common names used by the extracted body
strong_ids = _strong_ids
canonical_game_id = _canonical_game_id
has_trusted_external_identity = _has_trusted_external_identity
# _binding_row_key and _igdb_game_metadata already defined above as wrappers

def _igdb_name_matches_title(igdb_name: str, title: str) -> bool:
    name = str(igdb_name or "").strip()
    text = str(title or "").strip()
    if not name or not text:
        return False
    name_keys = {_provider_equivalent_title_key(name), _provider_equivalent_title_key(lookup_title(name))}
    title_keys = {_provider_equivalent_title_key(text), _provider_equivalent_title_key(lookup_title(text))}
    name_keys.discard("")
    title_keys.discard("")
    return bool(name_keys & title_keys)


# v0.1.146 / v56 — releases *named after a DLC* that explicitly ship the base game.
# LinuxRuleZ (and some repackers) title a complete build after its newest DLC:
# ``Old World: Behind The Throne (v.1.0.72483) + 5 DLC``, ``ASTRONEER: Glitchwalkers
# (v.1.32.9.0) + 6 DLC``.  Exact Steam/IGDB title matching then binds the whole game to
# the DLC's AppID/IGDB entry: a separate card with the DLC's cover, and — worse for
# GameDeck — the DLC AppID used for Proton/ProtonDB lookups instead of the game's.
_DLC_INCLUDED_MARKER = re.compile(r"\+\s*(?:all\s+|\d+\s+)?dlcs?\b|\ball\s+dlcs?\b", re.I)
_IGDB_ADDON_GAME_TYPES = {"dlc", "dlc_addon", "dlc / add-on", "add-on", "addon", "expansion", "pack"}
_BUNDLE_REBIND_KEY = "dlc_named_full_bundle_v56"
_IDENTITY_NAMESPACES = (
    "steam_appid", "steam", "steam_store_appid", "steam_store", "igdb_id", "igdb",
    "gog_product_id", "gog", "gog_slug", "epic_id", "epic", "pcgw_page_id", "vndb_id", "itchio_project",
)


def _dlc_included_release(item: CatalogItem) -> bool:
    """The provider title says the package is the game *plus* its DLCs."""
    if not _DLC_INCLUDED_MARKER.search(_item_source_title(item)):
        return False
    # A package made only of sidecars (update/DLC-only payloads) is not a full game.
    uris = list(item.uris or [])
    return not (uris and all(getattr(u, "requires_existing_game", None) is True for u in uris))


def _title_extends(parent_title: str, child_title: str) -> bool:
    """``child_title`` is ``parent_title`` followed by more words (subtitle/DLC name)."""
    parent_keys = {
        _provider_equivalent_title_key(parent_title),
        _provider_equivalent_title_key(lookup_title(parent_title)),
    }
    child = _provider_equivalent_title_key(child_title).split()
    for key in parent_keys:
        tokens = key.split()
        if tokens and len(child) > len(tokens) and child[: len(tokens)] == tokens:
            return True
    return False


def _item_canonical_title(item: CatalogItem) -> str:
    ident = (item.extra or {}).get("identity") if isinstance(item.extra, dict) else None
    return str((ident or {}).get("canonical_title") or canonical_title(item.title) or item.title or "")


def _apply_bundle_rebind_identity(item: CatalogItem) -> None:
    info = (item.extra or {}).get(_BUNDLE_REBIND_KEY) or {}
    ident = dict((item.extra or {}).get("identity") or {})
    gid = canonical_game_id(item, strong_ids(item))
    method = str(ident.get("match_method") or "")
    if "dlc_named_full_bundle_parent_v56" not in method:
        method = (method + "+dlc_named_full_bundle_parent_v56").strip("+")
    ident.update(
        canonical_game_id=gid, release_id=release_id(item, gid), match_method=method,
        canonical_title=str(info.get("parent_title") or ident.get("canonical_title") or canonical_title(item.title)),
        ambiguous=False,
    )
    item.extra["identity"] = ident
    item.extra["content_role"] = "full_game_bundle"
    item.extra["includes_base_game"] = True
    item.extra["requires_base_game"] = False
    if str(item.extra.get("identity_class") or "").lower() == "auxiliary":
        for key in ("identity_class", "identity_class_reason", "auxiliary_identity"):
            item.extra.pop(key, None)


def _rebind_full_bundle_release(
    item: CatalogItem, parent_ids: dict[str, str], parent_title: str, *, reason: str, **details: Any,
) -> None:
    previous = {k: str(v) for k, v in strong_ids(item).items() if k in {"steam_appid", "igdb_id", "gog_product_id", "epic_id"} and v}
    kept = {k: v for k, v in (item.external_ids or {}).items() if k not in _IDENTITY_NAMESPACES}
    item.external_ids = {**kept, **{k: str(v) for k, v in parent_ids.items() if v}}
    try:
        item.steam_appid = int(parent_ids["steam_appid"]) if parent_ids.get("steam_appid") else None
    except (TypeError, ValueError):
        item.steam_appid = None
    item.extra = dict(item.extra or {})
    item.extra[_BUNDLE_REBIND_KEY] = {
        "reason": reason, "dlc_ids": previous, "parent_ids": dict(parent_ids),
        "parent_title": parent_title, **details,
    }
    _apply_bundle_rebind_identity(item)


def dlc_bundle_candidate_igdb_ids(items: list[CatalogItem]) -> set[str]:
    """IGDB ids whose metadata ``reconcile_dlc_named_full_bundles`` needs."""
    out: set[str] = set()
    for item in items:
        igdb = str(strong_ids(item).get("igdb_id") or "").strip()
        if igdb.isdigit() and _dlc_included_release(item):
            out.add(igdb)
    return out


def shared_igdb_candidate_ids(items: list[CatalogItem]) -> set[str]:
    """IGDB ids carried by several distinct Steam AppIDs (see reconcile_shared_igdb_children)."""
    apps: dict[str, set[str]] = defaultdict(set)
    for item in items:
        ids = strong_ids(item)
        igdb = str(ids.get("igdb_id") or "").strip()
        steam = str(ids.get("steam_appid") or "").strip()
        if igdb.isdigit() and steam:
            apps[igdb].add(steam)
    return {igdb for igdb, steams in apps.items() if len(steams) > 1}


def reconcile_dlc_named_full_bundles(
    items: list[CatalogItem], *, metadata_lookup=None, diagnostics=None,
) -> dict[str, Any]:
    """Attach complete ``<Game>: <DLC> + N DLC`` releases to the base game identity.

    Fail-closed, every condition required:

    * the provider title explicitly includes the DLCs (``+ 5 DLC``, ``+ All DLC``) and
      the package is not made only of update/DLC sidecars;
    * the release is bound to an IGDB entry whose official ``game_type`` is a DLC /
      expansion / pack with a ``parent_game`` id (standalone expansions never qualify);
    * that parent IGDB id is already present in this catalogue with exactly one core
      Steam/IGDB identity (no network, no title search);
    * the release title is the parent title followed by more words;
    * the identity is not locked.

    The release keeps its downloads and is re-bound to the parent's Steam/IGDB ids; the
    previous DLC ids stay in ``extra["dlc_named_full_bundle_v56"]`` for diagnostics.
    """
    stats = {"candidates": 0, "dlc_typed": 0, "rebound_items": 0, "skipped_no_metadata": 0,
             "skipped_no_parent": 0, "skipped_ambiguous_parent": 0, "skipped_title": 0}
    candidates = [
        item for item in items
        if str(strong_ids(item).get("igdb_id") or "").isdigit()
        and not bool(((item.extra or {}).get("identity") or {}).get("locked"))
        and _dlc_included_release(item)
    ]
    stats["candidates"] = len(candidates)
    if not candidates or metadata_lookup is None:
        return stats
    try:
        metadata = metadata_lookup(sorted({str(strong_ids(x).get("igdb_id")) for x in candidates})) or {}
    except Exception:
        metadata = {}

    cores: dict[str, set[tuple[tuple[str, str], ...]]] = defaultdict(set)
    titles: dict[str, str] = {}
    for item in items:
        ids = strong_ids(item)
        igdb = str(ids.get("igdb_id") or "").strip()
        if not igdb.isdigit():
            continue
        cores[igdb].add(tuple(sorted((k, str(ids[k])) for k in ("steam_appid", "igdb_id") if ids.get(k))))
        titles.setdefault(igdb, _item_canonical_title(item))

    for item in candidates:
        ids = strong_ids(item)
        igdb = str(ids.get("igdb_id"))
        meta = metadata.get(igdb) if isinstance(metadata.get(igdb), dict) else None
        if not meta:
            stats["skipped_no_metadata"] += 1
            continue
        game_type = str(meta.get("game_type") or "").strip().casefold()
        parent = str(meta.get("parent_game_id") or "").strip()
        if game_type not in _IGDB_ADDON_GAME_TYPES or not parent.isdigit() or parent == igdb:
            continue
        stats["dlc_typed"] += 1
        signatures = cores.get(parent) or set()
        maximal = [s for s in signatures if not any(set(s) < set(o) for o in signatures)]
        if not maximal:
            stats["skipped_no_parent"] += 1
            continue
        if len(maximal) != 1:
            stats["skipped_ambiguous_parent"] += 1
            continue
        parent_ids = dict(maximal[0])
        parent_title = titles.get(parent) or ""
        child_title = _item_canonical_title(item)
        if not parent_title or not _title_extends(parent_title, child_title):
            stats["skipped_title"] += 1
            continue
        _rebind_full_bundle_release(
            item, parent_ids, parent_title, reason="igdb_dlc_parent",
            dlc_igdb_game_type=game_type, dlc_name=str(meta.get("name") or "") or None,
        )
        stats["rebound_items"] += 1
        if diagnostics is not None:
            try:
                diagnostics.emit(
                    "dlc_named_full_bundle", status="rebound", title=item.title,
                    dlc_ids=item.extra[_BUNDLE_REBIND_KEY]["dlc_ids"], parent_ids=parent_ids,
                    parent_title=parent_title, igdb_game_type=game_type,
                )
            except Exception:
                pass
    return stats


def reapply_dlc_named_full_bundles(items: list[CatalogItem]) -> int:
    """Publication-boundary twin of :func:`reapply_shared_igdb_detachments`.

    Later passes can copy the title-level DB binding (still the DLC's ids on the first
    build) back onto a re-bound release; restore the decision taken in this build.
    """
    count = 0
    for item in items:
        extra = item.extra if isinstance(item.extra, dict) else {}
        info = extra.get(_BUNDLE_REBIND_KEY)
        if not isinstance(info, dict) or not isinstance(info.get("parent_ids"), dict):
            continue
        if bool((extra.get("identity") or {}).get("locked")):
            continue
        parent_ids = {k: str(v) for k, v in info["parent_ids"].items() if v}
        current = {k: str(v) for k, v in strong_ids(item).items() if k in parent_ids}
        if current != parent_ids:
            dlc_ids = dict(info.get("dlc_ids") or {})
            kept = {k: v for k, v in (item.external_ids or {}).items() if k not in _IDENTITY_NAMESPACES}
            item.external_ids = {**kept, **parent_ids}
            try:
                item.steam_appid = int(parent_ids["steam_appid"]) if parent_ids.get("steam_appid") else None
            except (TypeError, ValueError):
                item.steam_appid = None
            info["dlc_ids"] = dlc_ids
            count += 1
        _apply_bundle_rebind_identity(item)
    return count


def reconcile_shared_igdb_children(
    items: list[CatalogItem], *, metadata_lookup=None, diagnostics=None,
) -> dict[str, Any]:
    """Detach an IGDB id wrongly shared by a DLC/sequel that has its own Steam app.

    IGDB's Steam crosswalk sometimes maps a DLC AppID (``R-Type Final 2: OFX-X MARIKO
    R-Craft``, ``Railway Empire 2: Steel Dragons``) or a sibling product to the main
    game's IGDB entry.  The child then becomes a separate card carrying the parent's
    cover, description and genres.  Fail-closed rule, per IGDB id shared by several
    distinct Steam AppIDs:

    * the official IGDB name must be known and match (provider-equivalent, editions
      folded) the titles of at least one Steam AppID — the anchor;
    * every other Steam AppID whose titles do *not* match that name loses the IGDB id
      (only the IGDB id: its own Steam identity and canonical id are kept);
    * locked/manual identities are never touched; nothing is written to SQLite, the
      pass is recomputed on every build.
    """
    stats = {"shared_igdb_ids": 0, "detached_items": 0, "detached_steam_apps": 0, "skipped_no_name": 0, "skipped_no_anchor": 0}
    clusters: dict[str, dict[str, list[CatalogItem]]] = defaultdict(lambda: defaultdict(list))
    for item in items:
        ids = strong_ids(item)
        igdb = str(ids.get("igdb_id") or "").strip()
        steam = str(ids.get("steam_appid") or "").strip()
        if igdb.isdigit() and steam:
            clusters[igdb][steam].append(item)
    shared = {igdb: apps for igdb, apps in clusters.items() if len(apps) > 1}
    stats["shared_igdb_ids"] = len(shared)
    if not shared:
        return stats
    names: dict[str, str] = {}
    if metadata_lookup is not None:
        try:
            metadata = metadata_lookup(sorted(shared)) or {}
            for igdb, meta in metadata.items():
                if isinstance(meta, dict) and str(meta.get("name") or "").strip():
                    names[str(igdb)] = str(meta["name"]).strip()
        except Exception:
            names = {}
    for igdb, apps in shared.items():
        name = names.get(igdb)
        if not name:
            stats["skipped_no_name"] += 1
            continue

        def app_titles(rows: list[CatalogItem]) -> set[str]:
            out: set[str] = set()
            for row in rows:
                ident = (row.extra or {}).get("identity") if isinstance(row.extra, dict) else None
                out.add(str((ident or {}).get("canonical_title") or canonical_title(row.title) or row.title))
            return {x for x in out if x}

        anchored = {steam for steam, rows in apps.items() if any(_igdb_name_matches_title(name, t) for t in app_titles(rows))}
        if not anchored:
            stats["skipped_no_anchor"] += 1
            continue
        for steam, rows in apps.items():
            if steam in anchored:
                continue
            if any(bool(((row.extra or {}).get("identity") or {}).get("locked")) for row in rows):
                continue
            # v56: ``R-Type Final 2: OFX-X MARIKO R-Craft (v.1.4.0) + 9 DLC`` is the base
            # game shipped with its DLCs, named after one of them. When every release
            # of the AppID says so and extends the official name, it belongs to the
            # anchor game rather than being a separate card without IGDB.
            if len(anchored) == 1 and all(
                _dlc_included_release(row) and _title_extends(name, _item_canonical_title(row)) for row in rows
            ):
                anchor_steam = next(iter(anchored))
                anchor_ids = {"steam_appid": anchor_steam, "igdb_id": igdb}
                anchor_title = _item_canonical_title(apps[anchor_steam][0]) or name
                for row in rows:
                    _rebind_full_bundle_release(
                        row, anchor_ids, anchor_title, reason="shared_igdb_full_bundle", igdb_name=name,
                    )
                stats["rebound_full_bundle_apps"] = int(stats.get("rebound_full_bundle_apps") or 0) + 1
                stats["rebound_full_bundle_items"] = int(stats.get("rebound_full_bundle_items") or 0) + len(rows)
                continue
            stats["detached_steam_apps"] += 1
            for row in rows:
                row.external_ids = {k: v for k, v in (row.external_ids or {}).items() if k not in {"igdb_id", "igdb"}}
                row.extra = dict(row.extra or {})
                row.extra["identity_igdb_detached"] = {
                    "igdb_id": igdb, "igdb_name": name, "reason": "shared_igdb_title_mismatch",
                    "anchor_steam_appids": sorted(anchored)[:8],
                }
                ident = row.extra.get("identity")
                if isinstance(ident, dict):
                    ident = dict(ident)
                    ident["match_method"] = merge_match_method(ident.get("match_method"), "shared_igdb_child_detached")
                    row.extra["identity"] = ident
                stats["detached_items"] += 1
            if diagnostics is not None:
                try:
                    diagnostics.emit(
                        "shared_igdb_child", status="detached", igdb_id=igdb, igdb_name=name,
                        steam_appid=steam, anchor_steam_appids=sorted(anchored)[:8],
                        titles=sorted(app_titles(rows))[:6],
                    )
                except Exception:
                    pass
    return stats


def reapply_shared_igdb_detachments(items: list[CatalogItem]) -> int:
    """Re-strip IGDB ids detached by :func:`reconcile_shared_igdb_children`.

    Later binding passes may copy the title-level DB binding (which still carries the
    crosswalked IGDB id) back onto the child; this publication-boundary step keeps the
    decision taken earlier in the same build.  Returns the number of items re-stripped.
    """
    count = 0
    for item in items:
        extra = item.extra if isinstance(item.extra, dict) else {}
        detached = extra.get("identity_igdb_detached")
        if not isinstance(detached, dict) or not detached.get("igdb_id"):
            continue
        if bool((extra.get("identity") or {}).get("locked")):
            continue
        if str(strong_ids(item).get("igdb_id") or "") != str(detached.get("igdb_id")):
            continue
        item.external_ids = {k: v for k, v in (item.external_ids or {}).items() if k not in {"igdb_id", "igdb"}}
        count += 1
    return count


def reconcile_igdb_alternative_names(items: list[CatalogItem], *, diagnostics=None) -> dict[str, Any]:
    """Reuse official IGDB alternative names by exact, unique local consensus.

    This pass runs only after ID-based IGDB metadata enrichment.  It never asks IGDB to
    guess a title: an unresolved release must exactly equal an alternative name already
    attached to one trusted canonical game.  If the same alias points at multiple core
    identities, or explicit release-year evidence conflicts, nothing is linked.
    """
    stats = {
        "aliases_indexed": 0,
        "alias_conflicts": 0,
        "groups_resolved": 0,
        "items_propagated": 0,
        "year_conflicts": 0,
    }
    if not items:
        return stats

    evidence: dict[str, list[tuple[dict[str, str], int | None, str]]] = defaultdict(list)
    for item in items:
        ids = strong_ids(item)
        core = {k: str(ids.get(k) or "").strip() for k in ("steam_appid", "igdb_id") if str(ids.get(k) or "").strip()}
        if not core:
            continue
        aliases = list(getattr(item, "alternative_names", None) or [])
        if not aliases:
            continue
        year = _identity_release_year(item)
        canonical = str(((item.extra or {}).get("identity") or {}).get("canonical_title") or item.title)
        for alias in aliases:
            clean = lookup_title(str(alias or ""))
            keys = {lookup_normalized_title(clean), _provider_equivalent_title_key(clean)}
            for key in keys:
                if key and len(key) >= 4:
                    evidence[key].append((core, year, canonical))
                    stats["aliases_indexed"] += 1

    unique: dict[str, tuple[dict[str, str], set[int], str]] = {}
    for key, rows in evidence.items():
        signatures = {
            tuple(sorted((name, value) for name, value in ids.items() if value))
            for ids, _year, _title in rows
        }
        if len(signatures) != 1:
            stats["alias_conflicts"] += 1
            continue
        values: dict[str, set[str]] = defaultdict(set)
        years: set[int] = set()
        display = ""
        for ids, year, title in rows:
            display = display or title
            if year:
                years.add(year)
            for name, value in ids.items():
                if value:
                    values[name].add(value)
        merged = {name: next(iter(vs)) for name, vs in values.items() if len(vs) == 1}
        if merged:
            unique[key] = (merged, years, display)

    groups: dict[str, list[CatalogItem]] = defaultdict(list)
    for item in items:
        if strong_ids(item).get("steam_appid") or strong_ids(item).get("igdb_id"):
            continue
        stable = normalized_title(item.title)
        if stable:
            groups[stable].append(item)

    for stable, rows in groups.items():
        hits: list[tuple[dict[str, str], set[int], str, str]] = []
        signatures: set[tuple[tuple[str, str], ...]] = set()
        for item in rows:
            clean = lookup_title(item.title)
            for key in {lookup_normalized_title(clean), _provider_equivalent_title_key(clean)}:
                hit = unique.get(key) if key else None
                if not hit:
                    continue
                ids, years, display = hit
                sig = tuple(sorted((name, value) for name, value in ids.items() if value))
                if sig:
                    signatures.add(sig)
                    hits.append((ids, years, display, key))
        if len(signatures) != 1 or not hits:
            if len(signatures) > 1:
                stats["alias_conflicts"] += 1
            continue
        ids, years, display, alias_key = hits[0]
        explicit_years = {_identity_release_year(item) for item in rows}
        explicit_years.discard(None)
        if explicit_years:
            if not years or any(min(abs(int(y) - int(anchor)) for anchor in years) > 2 for y in explicit_years):
                stats["year_conflicts"] += 1
                continue

        bind_key = _binding_row_key(stable)
        db.upsert_identity_binding(
            bind_key, display or lookup_title(rows[0].title), ids,
            confidence=0.997, match_method="igdb_alternative_name_exact", locked=False,
        )
        propagated = 0
        for item in rows:
            existing = strong_ids(item)
            additions = {k: v for k, v in ids.items() if v and not existing.get(k)}
            if not additions:
                continue
            item.external_ids = {**(item.external_ids or {}), **additions}
            if additions.get("steam_appid") and not item.steam_appid:
                try:
                    item.steam_appid = int(additions["steam_appid"])
                except (TypeError, ValueError):
                    pass
            merged_ids = strong_ids(item)
            gid = canonical_game_id(item, merged_ids)
            item.extra = dict(item.extra or {})
            previous = item.extra.get("identity") if isinstance(item.extra.get("identity"), dict) else {}
            item.extra["identity"] = {
                **previous,
                "canonical_game_id": gid,
                "canonical_title": display or previous.get("canonical_title") or lookup_title(item.title),
                "release_id": release_id(item, gid),
                "match_method": "igdb_alternative_name_exact",
                "confidence": max(0.997, float(previous.get("confidence") or 0)),
                "binding_version": max(int(previous.get("binding_version") or 0), _BINDING_VERSION + 2),
                "ambiguous": False,
                "matched_alternative_name_key": alias_key,
            }
            propagated += 1
        if propagated:
            stats["groups_resolved"] += 1
            stats["items_propagated"] += propagated
            if diagnostics is not None:
                try:
                    diagnostics.emit(
                        "igdb_alternative_name_reconcile", status="resolved",
                        binding_key=bind_key, title=rows[0].title, alias_key=alias_key,
                        ids=ids, propagated=propagated,
                    )
                except Exception:
                    pass
    return stats

def _identity_release_year(item: CatalogItem) -> int | None:
    """Authoritative/explicit game year used only as a remake/reboot safety guard.

    ``published_at`` and ``source_added_at`` are *release/repack* timestamps.  Treating
    those as the game's original year prevented identical releases published in
    different years from consolidating.  Only IGDB-backed ``release_date`` and an
    explicit parenthesized/bracketed year in the raw source title are trustworthy here.
    """
    text = str(getattr(item, "release_date", None) or "")
    m = re.match(r"\s*((?:19|20)\d{2})", text)
    if m:
        try:
            return int(m.group(1))
        except (TypeError, ValueError):
            pass
    title = str(getattr(item, "title", "") or "")
    explicit = re.search(r"[\(\[]\s*((?:19|20)\d{2})\s*[\)\]]", title)
    if explicit:
        try:
            year = int(explicit.group(1))
            return year if 1970 <= year <= 2100 else None
        except (TypeError, ValueError):
            pass
    return None


_UNRESOLVED_REPACK_DATE_SOURCES = re.compile(
    r"(?:fitgirl|dodi|steamrip|online[- ]?fix|torrminatorr|linuxrulez|hydra|ankergames|astralgames|gog[- ]?revived)",
    re.I,
)


def _identity_explicit_title_year(item: CatalogItem) -> int | None:
    """Return only a year written explicitly in the source title.

    For unresolved/title-only families this is the only trustworthy generation guard:
    scraper ``release_date`` fields can still represent a repack/publication date before
    provider enrichment. Core-ID propagation keeps using ``_identity_release_year``
    because IGDB-backed rows have authoritative metadata at that stage.
    """
    title = str(getattr(item, "title", "") or "")
    explicit = re.search(r"[\(\[]\s*((?:19|20)\d{2})\s*[\)\]]", title)
    if not explicit:
        return None
    try:
        year = int(explicit.group(1))
    except (TypeError, ValueError):
        return None
    return year if 1970 <= year <= 2100 else None


def _identity_unresolved_year(item: CatalogItem) -> int | None:
    """Year guard for rows that still have no trusted Steam/IGDB identity.

    ``release_date`` is authoritative in the generic CatalogItem contract, but several
    repack scrapers historically populated it with their own publication/repack date.
    For those known source families we therefore trust only an explicit year written in
    the title until a provider identity enriches the row. Other integrations keep the
    historical authoritative ``release_date`` behaviour.
    """
    explicit = _identity_explicit_title_year(item)
    if explicit:
        return explicit
    source = str(getattr(item, "source", "") or "")
    if _UNRESOLVED_REPACK_DATE_SOURCES.search(source):
        return None
    return _identity_release_year(item)


def _safe_lookup_family_key(item: CatalogItem) -> str:
    """Conservative exact-equivalence key for canonical sibling consolidation.

    The historical binding key intentionally remains based on ``normalized_title`` so
    manual corrections never move.  This *secondary* key first removes known release
    noise with ``lookup_title`` and then applies the narrow provider-equivalence fold
    (punctuation/connectors/Roman numerals only).  It does **not** drop subtitles or
    editions, and it never uses fuzzy similarity.  Single-word titles are excluded
    because remakes/reboots with identical names are common and cannot be safely
    disambiguated from title evidence alone.
    """
    clean = lookup_title(getattr(item, "title", ""))
    family_alias = _exact_family_alias_target(clean) if clean else None
    if family_alias:
        clean = family_alias
    key = _provider_equivalent_title_key(clean) if clean else ""
    if not key or len(key) < 6:
        return ""
    words = key.split()
    if len(words) < 2 and not (any(ch.isalpha() for ch in key) and any(ch.isdigit() for ch in key)):
        # A curated family alias (or its exact target sibling) is itself the
        # disambiguation evidence. This allows ``Stationmaster + Extreme Content``
        # to join exact ``Stationmaster`` without enabling generic single-word merges.
        is_curated_target = any(
            _provider_equivalent_title_key(lookup_title(alias)) == key
            for _pattern, alias in _LOOKUP_EXACT_FAMILY_ALIAS_RULES
        )
        if not family_alias and not is_curated_target:
            return ""
    return key


def reconcile_exact_lookup_families(items: list[CatalogItem], *, diagnostics=None) -> dict[str, Any]:
    """Consolidate exact/equivalent cleaned-title siblings without fuzzy guessing.

    This pass exists for the residual-export pattern where many raw releases are kept
    in different stable binding groups (versions, LinuxRuleZ suffixes, truncated source
    tags) even though their cleaned provider-equivalence key is byte-for-byte identical.  It performs two
    independent safe operations:

    * if one unique Steam/IGDB core identity already exists in the family, propagate it
      to compatible unresolved siblings;
    * if no core identity exists, assign one shared title-only canonical id so the same
      unresolved game is counted once while all release rows remain available.

    Existing core IDs are never overwritten.  Families with conflicting core IDs or
    contradictory explicit release years are left untouched.  This improves canonical
    dedupe without lowering provider fuzzy thresholds.
    """
    stats = {
        "families": 0,
        "eligible_families": 0,
        "resolved_families": 0,
        "title_only_families_collapsed": 0,
        "items_propagated": 0,
        "items_recanonicalized": 0,
        "binding_rows_written": 0,
        "year_conflicts": 0,
        "core_conflicts": 0,
        "skipped_single_word": 0,
    }
    if not items:
        return stats

    families: dict[str, list[CatalogItem]] = defaultdict(list)
    single_word_candidates: dict[str, list[CatalogItem]] = defaultdict(list)
    for item in items:
        key = _safe_lookup_family_key(item)
        if key:
            families[key].append(item)
            continue
        clean = lookup_title(getattr(item, "title", ""))
        raw_key = _provider_equivalent_title_key(clean) if clean else ""
        if raw_key and len(raw_key) >= 4 and len(raw_key.split()) == 1:
            single_word_candidates[raw_key].append(item)
        elif lookup_normalized_title(getattr(item, "title", "")):
            stats["skipped_single_word"] += 1

    # A single-word name is normally too ambiguous to consolidate. The uploaded
    # residuals expose a safer subcase, though: three or more releases all carrying
    # the same explicit game year (e.g. repeated builds of one title). Admit only that
    # narrow family shape and still never infer a provider ID from it.
    for key, rows in single_word_candidates.items():
        years = [_identity_explicit_title_year(item) for item in rows]
        known = {year for year in years if year}
        if len(rows) >= 3 and len(known) == 1 and all(year is not None for year in years):
            families[key].extend(rows)
        else:
            stats["skipped_single_word"] += len(rows)

    stats["families"] = len(families)
    for family_key, rows in families.items():
        # A singleton is still useful when a historical/current sibling with the same
        # lookup key has already been merged elsewhere only if it carries a core id;
        # otherwise there is nothing to consolidate here.
        if not rows:
            continue

        core_values: dict[str, set[str]] = defaultdict(set)
        for item in rows:
            ids = strong_ids(item)
            for name in ("steam_appid", "igdb_id"):
                value = str(ids.get(name) or "").strip()
                if value:
                    core_values[name].add(value)
        if any(len(values) > 1 for values in core_values.values()):
            stats["core_conflicts"] += 1
            continue

        core_ids = {name: next(iter(values)) for name, values in core_values.items() if len(values) == 1}
        # If both namespaces exist they came from the same exact-title family.  The
        # existing reconciliation already rejects per-namespace conflicts, so keeping
        # the pair is safe here.

        known_years = set()
        unresolved_years = set()
        known_without_year = 0
        unresolved_without_year = 0
        curated_alias_family = any(_exact_family_alias_target(lookup_title(item.title)) for item in rows)
        for item in rows:
            ids = strong_ids(item)
            has_core = bool(ids.get("steam_appid") or ids.get("igdb_id"))
            # ``release_date`` remains authoritative when present (provider metadata
            # enrichment runs before this pass). Explicit title years are its fallback.
            # For an already-bound row, IGDB-enriched ``release_date`` is a valid
            # remake/reboot guard. For an unresolved row it may just be the scraper's
            # repack/publication date, so only an explicit year written in the title is
            # trustworthy. Mixing the two was keeping exact release siblings apart.
            year = _identity_release_year(item) if has_core else _identity_unresolved_year(item)
            if not year:
                if has_core:
                    known_without_year += 1
                else:
                    unresolved_without_year += 1
                continue
            if has_core:
                known_years.add(year)
            else:
                unresolved_years.add(year)

        # Same-name remakes/reboots exist even for multi-word titles (for example an
        # original and a 2023 remake can have the exact same display name).  Treat
        # explicit years as a hard safety signal.  Metadata enrichment runs before this
        # pass, so a known IGDB sibling normally supplies its authoritative release year.
        all_years = known_years | unresolved_years
        broad_year_conflict = len(all_years) > 1 and (max(all_years) - min(all_years) > 2)
        if broad_year_conflict and not core_ids:
            stats["year_conflicts"] += 1
            continue
        # For title-only consolidation, mixing dated and undated rows is not strong
        # enough evidence: the undated row could be another generation with the same
        # name.  Keep both canonical games rather than optimizing the counter.
        if not core_ids and all_years and unresolved_without_year:
            # Two-row dated/undated collisions are normally unsafe (the classic
            # original-vs-reboot case). A narrow exception is safe for long exact
            # titles independently observed in at least two known repack sources: the
            # dated row is overwhelmingly source metadata while the exact multi-token
            # title is unchanged. This only shares a title-only canonical id and never
            # invents a provider identity. Protected remake/remaster markers stay out.
            repack_sources = {str(getattr(item, "source", "") or "").casefold() for item in rows}
            cross_source_long_exact = (
                len(rows) == 2
                and len(all_years) == 1
                and len(repack_sources) >= 2
                and len(family_key.split()) >= 4
                and all(_UNRESOLVED_REPACK_DATE_SOURCES.search(str(getattr(item, "source", "") or "")) for item in rows)
                and not _LOOKUP_FUZZY_PROTECTED_MARKERS.search(family_key)
            )
            if not (curated_alias_family or (len(rows) >= 3 and len(all_years) == 1) or cross_source_long_exact):
                stats["year_conflicts"] += 1
                continue
        # Likewise, do not propagate a dated unresolved row from a core identity whose
        # release year is unknown.  Once IGDB gives us an anchor year this family can be
        # reconsidered automatically on the next rebuild.
        if core_ids and unresolved_years and not known_years and known_without_year:
            stats["year_conflicts"] += 1
            continue

        compatible: list[CatalogItem] = []
        anchor_year = None
        if known_years:
            # Median-ish stable choice; with exact title + unique ID these should
            # normally all be identical/adjacent.
            ordered = sorted(known_years)
            anchor_year = ordered[len(ordered) // 2]
        for item in rows:
            item_has_core = bool(strong_ids(item).get("steam_appid") or strong_ids(item).get("igdb_id"))
            year = _identity_release_year(item) if item_has_core else _identity_unresolved_year(item)
            if anchor_year and year and abs(year - anchor_year) > 2 and not item_has_core:
                continue
            compatible.append(item)
        if not compatible:
            continue
        if len(compatible) == 1 and not core_ids:
            continue

        stats["eligible_families"] += 1
        clean_titles = [lookup_title(item.title) for item in compatible if lookup_title(item.title)]
        canonical_display = min(clean_titles, key=lambda x: (len(x), x.casefold())) if clean_titles else canonical_title(compatible[0].title)

        propagated = 0
        if core_ids:
            for item in compatible:
                existing = strong_ids(item)
                # Core contradiction was already checked at family level; never
                # overwrite anything anyway.
                additions = {k: v for k, v in core_ids.items() if v and not existing.get(k)}
                if not additions:
                    continue
                item.external_ids = {**(item.external_ids or {}), **additions}
                if additions.get("steam_appid") and not item.steam_appid:
                    try:
                        item.steam_appid = int(additions["steam_appid"])
                    except (TypeError, ValueError):
                        pass
                bind_key = _binding_row_key(normalized_title(item.title))
                merged_ids = strong_ids(item)
                db.upsert_identity_binding(
                    bind_key, canonical_display, merged_ids,
                    confidence=0.998, match_method="exact_lookup_family_identity", locked=False,
                )
                stats["binding_rows_written"] += 1
                propagated += 1
            if propagated:
                stats["resolved_families"] += 1
                stats["items_propagated"] += propagated

        # Recalculate canonical identity for every compatible row.  When a core ID is
        # available canonical_game_id naturally becomes pc:steam:/pc:igdb:.  Otherwise
        # all exact-cleaned siblings share a deterministic title-only id.  Release IDs
        # are recomputed so GameDeck still sees every version/source independently.
        fallback_gid = f"pc:title:{hashlib.sha1(('lookup-family-v20|' + family_key).encode('utf-8')).hexdigest()[:16]}"
        changed = 0
        for item in compatible:
            ids = strong_ids(item)
            # Steam/IGDB identify the game itself. Auxiliary store product ids can
            # legitimately differ between releases/editions of the same exact-cleaned
            # title, so they must not prevent title-only consolidation while the core
            # identity is still unresolved. Keep those auxiliary ids on each release;
            # only the canonical *game* id is shared here.
            gid = canonical_game_id(item, ids) if (ids.get("steam_appid") or ids.get("igdb_id")) else fallback_gid
            rid = release_id(item, gid)
            item.extra = dict(item.extra or {})
            previous = item.extra.get("identity") if isinstance(item.extra.get("identity"), dict) else {}
            previous_gid = str(previous.get("canonical_game_id") or "")
            method = str(previous.get("match_method") or ("exact_lookup_family_identity" if core_ids else "title_only_lookup_family"))
            confidence = float(previous.get("confidence") or (0.998 if core_ids else 0.75))
            if core_ids and not (previous.get("locked")):
                method = "exact_lookup_family_identity"
                confidence = max(confidence, 0.998)
            item.extra["identity"] = {
                **previous,
                "canonical_game_id": gid,
                "canonical_title": canonical_display,
                "release_id": rid,
                "match_method": method,
                "confidence": confidence,
                "binding_version": max(int(previous.get("binding_version") or 0), _BINDING_VERSION + 2),
                "ambiguous": False if core_ids else bool(previous.get("ambiguous")),
                "lookup_family_key": family_key,
            }
            if previous_gid != gid:
                changed += 1
        if changed:
            stats["items_recanonicalized"] += changed
            if not core_ids:
                stats["title_only_families_collapsed"] += 1
        if diagnostics is not None and (propagated or changed):
            try:
                diagnostics.emit(
                    "exact_lookup_family", status="merged", lookup_family_key=family_key,
                    title=canonical_display, rows=len(compatible), propagated=propagated,
                    canonical_changes=changed, core_ids=core_ids,
                )
            except Exception:
                pass
    return stats


_EXPLICIT_PARENT_CONTENT_RULES = (
    (re.compile(r"^Chessarama\s*:\s*Grandmaster\s+Edition$", re.I), "Chessarama", "Grandmaster Edition"),
    (re.compile(r"^IL-2\s+Sturmovik\s*:\s*Desert\s+Wings\s*[-–—]\s*Tobruk$", re.I), "IL-2 Sturmovik: Cliffs of Dover - Blitz Edition", "Desert Wings - Tobruk DLC"),
    (re.compile(r"^Tunguska\s*:\s*The\s+Visitation\s*:\s*Ravenwood\s+Stories$", re.I), "Tunguska: The Visitation - Enhanced Edition", "Ravenwood Stories DLC"),
    (re.compile(r"^Painkiller\s*:\s*Metal\s+As\s+Hell(?:\s+Pack)?$", re.I), "Painkiller", "Metal As Hell Pack"),
    (re.compile(r"^Saints\s+Row\s+2022\s*:\s*A\s+Song\s+of\s+Ice\s+and\s+Dust(?:\s*\(Saints\s+Row\s+5\))?$", re.I), "Saints Row", "A Song of Ice and Dust expansion"),
)


def _safe_parent_content_pairs(title: str) -> list[tuple[str, str]]:
    """Return only explicit packaging/content parent candidates.

    This intentionally does not treat arbitrary subtitles as parent relations.  A
    candidate needs either one of the existing strong suffix markers after a separator
    or a tiny allow-list of unmistakable ancillary tails (artbook/toolkit/season pass).
    """
    display = lookup_title(title)
    out: list[tuple[str, str]] = []
    for pattern, parent, suffix in _EXPLICIT_PARENT_CONTENT_RULES:
        if pattern.fullmatch(display):
            out.append((parent, suffix))
    for prefix in _lookup_parent_prefixes(display):
        if not display.startswith(prefix):
            continue
        suffix = display[len(prefix):].strip(" -–—:+,;/")
        if _eligible_post_provider_parent(prefix, suffix, title):
            pair = (prefix, suffix)
            if pair not in out:
                out.append(pair)
    # v54: update-only payloads should attach to the exact installed/base game rather
    # than remain an unrelated auxiliary group.  The parent is accepted later only if
    # it resolves to one unique local Steam/IGDB core, so this parser does not guess.
    for pattern in (
        re.compile(r"^(?P<base>.+?)\s+All[ -]?In[ -]?One\s+Update\b(?P<suffix>.*)$", re.I),
        re.compile(r"^(?P<base>.+?)\s+Update\s+From\b(?P<suffix>.*)$", re.I),
    ):
        m = pattern.match(display)
        if m:
            base = m.group("base").strip(" -–—:+,;/")
            suffix = ("Update " + str(m.group("suffix") or "")).strip()
            if base:
                pair = (base, suffix or "Update")
                if pair not in out:
                    out.append(pair)

    for pattern in (_LOOKUP_NONSEP_ANCILLARY_TAIL, _LOOKUP_SOUNDTRACK_BUNDLE_TAIL):
        m = pattern.match(display)
        if not m:
            continue
        base = m.group("base").strip(" -–—:+,;/")
        if pattern is _LOOKUP_SOUNDTRACK_BUNDLE_TAIL:
            base = re.sub(r"\s+Game\s*$", "", base, flags=re.I).strip()
        suffix = m.group("suffix").strip()
        if base and suffix:
            pair = (base, suffix)
            if pair not in out:
                out.append(pair)
    return out




def _explicit_mod_package_hint(title: str) -> bool:
    """Return True only when the release title explicitly describes a mod/port package.

    This is intentionally narrower than looking for the bare word ``mod`` anywhere.
    Official games can legitimately contain that token in their name; GameSourceHub
    only marks a package when the existing high-confidence residual classifier or a
    packaging-shaped suffix proves that this is modified/community content.
    """
    text = _SPACE.sub(" ", str(title or "")).strip()
    if not text:
        return False
    cls, _reason = _explicit_unresolved_identity_class(text)
    if cls == "mod":
        return True
    return bool(re.search(
        r"(?:\+\s*(?:optional\s+)?[^+]{0,72}\bmods?\b|"
        r"\b(?:optional\s+)?(?:hd\s+)?mod\s*pack\b|"
        r"\b(?:optional\s+)?[^,:;+]{1,48}\s+mod\s*(?:\([^)]*\))?\s*$)",
        text, re.I,
    ))



_ADDITIVE_MOD_MARKER = re.compile(
    r"(?:\+\s*(?:optional\s+)?(?:[^+\n]{0,48}\s+)?mods?\b|"
    r"\+\s*(?:optional\s+)?[^+\n]{0,56}\bmod\b|"
    r"\+\s*(?:widescreen|controller|resolution|silent)\s+(?:fix|patch)\b|"
    r"\+\s*(?:hd\s+project|essential\s+mods?|coop\s+mods?|"
    r"\d+\s*fps\s+mod|(?:hd\s+)?textures?(?:\s+pack)?))",
    re.I,
)


def _additive_modded_full_game_hint(title: str) -> bool:
    """Return True for a complete game release carrying additive mods/fixes.

    The category export showed that a bare ``+ 60FPS Mod``/``+ Essential Mods`` suffix
    was enough to relabel otherwise exact games as community mods.  These packages are
    materially different from standalone source ports/total conversions: the provider
    title still names the base game first and adds optional/integrated modifications
    afterwards.  Keep the check deliberately separator-based so names such as
    ``Daggerfall Unity`` or ``Fallout: London`` remain true mod/source-port entities.
    """
    raw = _SPACE.sub(" ", str(title or "")).strip()
    return bool(raw and _ADDITIVE_MOD_MARKER.search(raw))


_INTEGRATED_MODDED_GAME_MARKER = re.compile(
    r"(?:\bhighly\s+modded\b|"
    r"\bmodded\s*(?:\(|edition\b)|"
    r"\bfull\s*\([^)]*\bmods?\b|"
    r"\+\s*addons?\s*/\s*mods?\b)",
    re.I,
)


def _modded_full_game_hint(title: str) -> bool:
    """Return True when the provider explicitly describes a complete modded game.

    v55 extends the separator-only v54 rule with a few high-signal phrases observed in
    the real 0.1.139 export (``Highly Modded``, ``Modded (...)``, ``Full (... mods)``
    and ``+ Addons/Mods``).  It intentionally does *not* treat arbitrary source ports,
    total conversions or names containing ``Redux/HD/Remake`` as full games by itself.
    Parent binding remains exact/fail-closed.
    """
    raw = _SPACE.sub(" ", str(title or "")).strip()
    return bool(raw and (_additive_modded_full_game_hint(raw) or _INTEGRATED_MODDED_GAME_MARKER.search(raw)))


def _additive_mod_base_title(title: str) -> str:
    """Extract the base-game portion of an additive modded release conservatively."""
    raw = _SPACE.sub(" ", str(title or "")).strip()
    match = _ADDITIVE_MOD_MARKER.search(raw)
    if not match:
        return ""
    # The marker can occur inside a release-metadata parenthesis.  lookup_title already
    # removes dangling/technical groups, which turns e.g. ``Game (v1 + 2 DLC + 60FPS
    # Mod`` back into the real base title without guessing.
    prefix = raw[:match.start()].rstrip(" -–—:+,;/(")
    candidate = lookup_title(prefix)
    # A preceding ``+ N DLC/Addons`` is packaging, not part of the game name.
    candidate = re.sub(
        r"\s+\+\s+(?:all\s+)?\d*\s*(?:dlcs?|add[- ]?ons?)\b.*$",
        "", candidate, flags=re.I,
    ).strip()
    # Some providers chain several additive tweaks: ``Game + Elite Textures +
    # Essential Mods``.  When the main marker is the final mod suffix, strip the
    # immediately preceding visual-tweak sidecar as well.
    candidate = re.sub(
        r"\s+\+\s+(?:(?:elite|hd|high[- ]?resolution)\s+)?textures?(?:\s+pack)?\s*$",
        "", candidate, flags=re.I,
    ).strip()
    return candidate


def _mod_parent_title_candidates(title: str) -> list[str]:
    """Derive conservative base-game title candidates from an explicit mod package.

    Candidates are *not* identities by themselves.  ``reconcile_mod_parent_content``
    accepts one only when it exactly resolves to one unique Steam/IGDB signature that
    already exists in the current catalog.  This lets ``Game + Optional Mod`` and
    ``Game - True Stalker`` attach to the real game without making semantic guesses.
    """
    if not _explicit_mod_package_hint(title):
        return []
    display = lookup_title(title)
    out: list[str] = []

    def add(value: str) -> None:
        value = _SPACE.sub(" ", str(value or "")).strip(" -–—_|[],;/")
        if value and value.casefold() not in {x.casefold() for x in out}:
            out.append(value)

    # Additive full-game packages are the important v54 case: the complete game is
    # named first and a mod/fix is appended afterwards.  Expose that clean base title
    # as an exact candidate before the generic prefix parser.
    if _additive_modded_full_game_hint(title):
        add(_additive_mod_base_title(title))

    # Existing packaging parser already handles strong forms such as
    # ``Game + Optional Resolution Mod`` / ``Game + Addons/Mods``.
    for prefix, _suffix in _safe_parent_content_pairs(title):
        add(prefix)

    # For titles that the explicit mod classifier already proved, separator prefixes
    # are safe *candidate strings*; exact unique local identity evidence is still
    # required later. Prefer the longest successful prefix during reconciliation.
    for prefix in _lookup_parent_prefixes(display):
        add(prefix)

    # Non-separated mod/repack names seen in source feeds. These transformations are
    # only enabled after the title itself was proven mod-like, so official remasters
    # are not stripped by this path.
    # Export-confirmed complete-game mod packages whose marketing label is not a
    # generic "mod" suffix.  The returned parent is still accepted only when it
    # resolves to one unique existing core identity.
    if re.fullmatch(r"Fallout\s*:\s*London(?:\s+One[- ]click\s+Edition)?", display, re.I):
        add("Fallout 4")
    if re.fullmatch(r"Vampire(?:®)?\s*:\s*The\s+Masquerade\s*[-–—:]?\s*Bloodlines(?:™)?\s*[-–—:]?\s*Unofficial\s+Patch", display, re.I):
        add("Vampire: The Masquerade - Bloodlines")
    raw_display = _SPACE.sub(" ", str(title or "")).strip()

    # v55: real v54 exports still contained complete modded packages whose clean base
    # title was hidden behind a marketing modifier (``Bully ... Modded``, ``GTA V
    # Redux``, ``Return to Castle Wolfenstein HD``).  These are candidate strings only:
    # reconcile_mod_parent_content still requires one unique exact existing identity.
    # If both an original and a remaster exist, the conflicting exact signatures make
    # the resolver fail closed rather than guessing.
    marketing = re.match(
        r"^(?P<base>.+?)\s+(?:modded|redux|remastered|modernized|hd)\b",
        lookup_title(raw_display), re.I,
    )
    if marketing:
        add(marketing.group("base"))

    # Parenthetical aliases are common for source-port packages, e.g.
    # ``Daggerfall Unity (The Elder Scrolls II: Daggerfall)``.  Ignore obvious release
    # metadata; exact current-catalog evidence is still mandatory for acceptance.
    for m in re.finditer(r"\(([^()]{4,96})\)", lookup_title(raw_display)):
        inner = lookup_title(m.group(1))
        if not inner or re.fullmatch(r"(?:v(?:ersion)?\s*)?[0-9][0-9A-Za-z._ -]*", inner, re.I):
            continue
        if re.search(r"\b(?:build|multi\d*|dlcs?|mods?|fps|wine|proton|dxvk|vulkan)\b", inner, re.I):
            continue
        add(inner)

    if re.search(r"^Grand\s+Theft\s+Auto(?:\s*\(GTA\))?\s*:\s*San\s+Andreas\s*\+\s*Silent\s+Patch\s+Fix\b", raw_display, re.I):
        add("Grand Theft Auto: San Andreas")
    if re.fullmatch(r"Need\s+For\s+Speed\s*:\s*Most\s+Wanted\s+2012\s+Unofficial\s+Remake", display, re.I):
        add("Need for Speed Most Wanted")

    strip_patterns = (
        r"^(?P<base>.+?)\s+(?:remastered?|hd|redux)\s+mod(?:\s*pack)?(?:\s*\([^)]*\))?\s*$",
        r"^(?P<base>.+?)\s+(?:remastered?|hd|redux)\s*$",
        r"^(?P<base>.+?)\s+(?:source\s+port|community\s+edition|hd\s+project|total\s+conversion)\s*$",
        r"^(?P<base>.+?)\s+pc\s+port\s*$",
        r"^(?P<base>.+?)\s+full\s*$",
        r"^(?P<base>.+?)\s+(?:unity|openxray)\s*$",
    )
    for pattern in strip_patterns:
        m = re.match(pattern, display, re.I)
        if m:
            add(m.group("base"))

    # ``Foo + Mods`` may have produced a prefix ``Foo Full``; expose the clean parent
    # as a second exact candidate without changing arbitrary internal words.
    for candidate in list(out):
        cleaned = re.sub(r"\s+full\s*$", "", candidate, flags=re.I).strip()
        if cleaned and cleaned != candidate:
            add(cleaned)
    return out


def reconcile_mod_parent_content(items: list[CatalogItem], *, diagnostics=None) -> dict[str, Any]:
    """Relate explicit mod packages to the real/base game when evidence is exact.

    The old residual classifier deliberately kept mods out of the unmatched counter,
    but an unresolved mod could therefore end up with *no* relation to the game it
    modifies.  GameDeck needs that relation because many source releases are complete
    game packages with mods already integrated.

    Safety model:
    * a base title is derived only from an explicit mod-shaped release name;
    * that base title must map to one unique current-catalog Steam/IGDB signature;
    * conflicting candidates are left untouched;
    * an existing mod-specific core identity is never overwritten.  Instead it is
      preserved as ``mod_identity`` and the real game is exposed as
      ``base_game_identity``;
    * an otherwise-unbound package may inherit the base game's core IDs so it groups
      under the real game while retaining ``identity_class=mod``.
    """
    stats = {
        "groups_checked": 0,
        "groups_related": 0,
        "groups_bound_to_base": 0,
        "groups_preserved_mod_identity": 0,
        "items_annotated": 0,
        "items_bound_to_base": 0,
        "conflicts": 0,
        "no_parent_evidence": 0,
        "mod_like_groups": 0,
    }
    if not items:
        return stats

    # Exact current-catalog evidence. Include authoritative canonical titles and IGDB
    # alternative names so a feed abbreviation can still resolve without fuzzy logic.
    evidence: dict[str, dict[tuple[tuple[str, str], ...], tuple[dict[str, str], str]]] = defaultdict(dict)
    for item in items:
        ids = strong_ids(item)
        core = {
            k: str(ids.get(k) or "").strip()
            for k in ("steam_appid", "igdb_id")
            if str(ids.get(k) or "").strip()
        }
        if not core:
            continue
        ident = (item.extra or {}).get("identity") if isinstance(item.extra, dict) else {}
        names = [item.title, str((ident or {}).get("canonical_title") or "")]
        names.extend(list(getattr(item, "alternative_names", None) or [])[:32])
        sig = tuple(sorted(core.items()))
        display = str((ident or {}).get("canonical_title") or lookup_title(item.title) or item.title)
        for name in names:
            clean = lookup_title(str(name or ""))
            for key in {
                _provider_equivalent_title_key(clean) if clean else "",
                lookup_normalized_title(clean) if clean else "",
                _provider_compact_title_key(clean) if clean else "",
            }:
                if key:
                    evidence[key][sig] = (core, display)

    unique_evidence: dict[str, tuple[dict[str, str], str]] = {
        key: next(iter(variants.values()))
        for key, variants in evidence.items()
        if len(variants) == 1
    }

    groups: dict[str, list[CatalogItem]] = defaultdict(list)
    for item in items:
        if not _explicit_mod_package_hint(_item_source_title(item)):
            continue
        norm = normalized_title(item.title)
        if norm:
            groups[norm].append(item)
    stats["mod_like_groups"] = len(groups)

    for norm, rows in groups.items():
        stats["groups_checked"] += 1
        hits: list[tuple[int, str, dict[str, str], str]] = []
        signatures: set[tuple[tuple[str, str], ...]] = set()
        for item in rows:
            for candidate in _mod_parent_title_candidates(_item_source_title(item)):
                candidate_keys = []
                for key in (
                    _provider_equivalent_title_key(candidate),
                    lookup_normalized_title(candidate),
                    _provider_compact_title_key(candidate),
                ):
                    if key and key not in candidate_keys:
                        candidate_keys.append(key)
                for key in candidate_keys:
                    found = unique_evidence.get(key)
                    if not found:
                        continue
                    ids, display = found
                    sig = tuple(sorted(ids.items()))
                    signatures.add(sig)
                    # Longer candidate titles are more specific and therefore win when
                    # several textual prefixes resolve to the same base identity.
                    hits.append((len(_provider_equivalent_title_key(candidate)), candidate, ids, display))
        if len(signatures) > 1:
            stats["conflicts"] += 1
            continue
        if len(signatures) != 1 or not hits:
            stats["no_parent_evidence"] += 1
            # v54: an additive package (``Game + Essential Mods/Fix``) still proves
            # that the base game is included even when no separate clean parent row is
            # present in this catalog generation.  Keep it installable as a full game
            # release; a base_game_identity relation is added later only if exact parent
            # evidence appears. Standalone source ports/total conversions remain mods.
            for item in rows:
                item.extra = dict(item.extra or {})
                item.extra["identity_class"] = "mod"
                if _modded_full_game_hint(_item_source_title(item)):
                    item.extra["identity_class_reason"] = (
                        "explicit_additive_modded_full_game"
                        if _additive_modded_full_game_hint(_item_source_title(item))
                        else "explicit_modded_full_game"
                    )
                    item.extra["content_role"] = "modded_full_game"
                    item.extra["includes_base_game"] = True
                    item.extra["requires_base_game"] = False
                else:
                    item.extra["identity_class_reason"] = "explicit_mod_or_source_port"
                    item.extra.setdefault("content_role", "community_mod")
                stats["items_annotated"] += 1
            continue

        _score, parent_candidate, parent_ids, evidence_display = max(hits, key=lambda x: x[0])
        parent_title = lookup_title(parent_candidate) or evidence_display or parent_candidate
        base_gid = canonical_game_id(rows[0], parent_ids)
        related = False
        bound = False
        preserved = False

        for item in rows:
            current = strong_ids(item)
            current_core = {
                k: str(current.get(k) or "").strip()
                for k in ("steam_appid", "igdb_id")
                if str(current.get(k) or "").strip()
            }
            current_sig = tuple(sorted(current_core.items()))
            parent_sig = tuple(sorted(parent_ids.items()))
            item.extra = dict(item.extra or {})

            summary = item.package_summary()
            uri_requirements = [
                getattr(uri, "requires_existing_game", None)
                for uri in (item.uris or [])
                if getattr(uri, "requires_existing_game", None) is not None
            ]
            includes_base_game = True if summary.get("full_game_available") else None
            if includes_base_game is None and uri_requirements and all(bool(x) for x in uri_requirements):
                includes_base_game = False
            if includes_base_game is None and uri_requirements and any(x is False for x in uri_requirements):
                includes_base_game = True
            # v54: a provider title shaped as ``Base Game + Optional/Essential Mod``
            # describes a complete modded game package, even when the URI metadata is
            # too sparse to expose ``full_game_available``.
            if _modded_full_game_hint(_item_source_title(item)):
                includes_base_game = True
            # Audited patch/total-conversion products that are explicitly distributed
            # as add-ons keep a strict base-game requirement even when the source URI
            # itself does not expose package semantics.
            display_title = lookup_title(_item_source_title(item))
            if re.fullmatch(r"Fallout\s*:\s*London(?:\s+One[- ]click\s+Edition)?", display_title, re.I):
                includes_base_game = False
            elif re.fullmatch(r"Vampire(?:®)?\s*:\s*The\s+Masquerade\s*[-–—:]?\s*Bloodlines(?:™)?\s*[-–—:]?\s*Unofficial\s+Patch", display_title, re.I):
                includes_base_game = False

            base_meta = {
                "canonical_game_id": base_gid,
                "canonical_title": parent_title,
                "steam_appid": parent_ids.get("steam_appid"),
                "igdb_id": parent_ids.get("igdb_id"),
                "external_ids": dict(parent_ids),
                "match_method": "exact_mod_parent_identity",
                "confidence": 0.995,
            }
            item.extra["base_game_identity"] = base_meta
            item.extra["identity_class"] = "mod"
            item.extra["identity_class_reason"] = "explicit_mod_with_exact_base_game"
            if includes_base_game is not None:
                item.extra["includes_base_game"] = bool(includes_base_game)
                item.extra["requires_base_game"] = not bool(includes_base_game)
            item.extra["content_role"] = "modded_full_game" if includes_base_game is True else "community_mod"

            if current_core and current_sig != parent_sig:
                # Preserve the mod's own IGDB/Steam entity when one exists. Consumers
                # can group/navigate via base_game_identity without losing mod metadata.
                ident = item.extra.get("identity") if isinstance(item.extra.get("identity"), dict) else {}
                item.extra["mod_identity"] = {
                    "canonical_game_id": str((ident or {}).get("canonical_game_id") or canonical_game_id(item, current)),
                    "canonical_title": str((ident or {}).get("canonical_title") or lookup_title(item.title)),
                    "steam_appid": current_core.get("steam_appid"),
                    "igdb_id": current_core.get("igdb_id"),
                    "external_ids": dict(current_core),
                }
                preserved = True
            elif not current_core:
                item.external_ids = {**(item.external_ids or {}), **parent_ids}
                if parent_ids.get("steam_appid") and not item.steam_appid:
                    try:
                        item.steam_appid = int(parent_ids["steam_appid"])
                    except (TypeError, ValueError):
                        pass
                merged_ids = strong_ids(item)
                gid = canonical_game_id(item, merged_ids)
                previous = item.extra.get("identity") if isinstance(item.extra.get("identity"), dict) else {}
                item.extra["identity"] = {
                    **previous,
                    "canonical_game_id": gid,
                    "canonical_title": parent_title,
                    "release_id": release_id(item, gid),
                    "match_method": "exact_mod_parent_identity",
                    "confidence": max(0.995, float(previous.get("confidence") or 0)),
                    "binding_version": max(int(previous.get("binding_version") or 0), _BINDING_VERSION + 2),
                    "ambiguous": False,
                    "base_game_identity": base_meta,
                }
                db.upsert_identity_binding(
                    _binding_row_key(normalized_title(item.title)), parent_title, merged_ids,
                    confidence=0.995, match_method="exact_mod_parent_identity", locked=False,
                )
                bound = True
                stats["items_bound_to_base"] += 1
            related = True
            stats["items_annotated"] += 1

        if related:
            stats["groups_related"] += 1
        if bound:
            stats["groups_bound_to_base"] += 1
        if preserved:
            stats["groups_preserved_mod_identity"] += 1
        if diagnostics is not None:
            try:
                diagnostics.emit(
                    "mod_parent_content", status="resolved", title=rows[0].title,
                    canonical_title=parent_title, ids=parent_ids,
                    bound_to_base=bound, preserved_mod_identity=preserved,
                    releases=len(rows),
                )
            except Exception:
                pass
    return stats



_EXPLICIT_AUXILIARY_PARENT_RULES = (
    (
        re.compile(r"^BROK\s+the\s+InvestiGator\s*[-–—]\s*First\s+Hat$", re.I),
        "BROK the InvestiGator",
        "digital_comic_dlc",
        "official_media_dlc",
        True,
    ),
    (
        re.compile(r"^Capcom\s+Arcade\s+Stadium:\s*Packs?\s+1,?\s*2,?\s*(?:and|&)\s*3$", re.I),
        "Capcom Arcade Stadium",
        "dlc_bundle",
        "official_dlc_bundle",
        True,
    ),
)


def reconcile_auxiliary_parent_content(items: list[CatalogItem], *, diagnostics=None) -> dict[str, Any]:
    """Attach explicit auxiliary/DLC media to one exact base game without losing child IDs.

    Unlike ``reconcile_safe_parent_content`` this pass is for a sidecar that may have
    its *own* Steam/GOG identity.  The child identity is preserved and the base game is
    exposed separately in ``base_game_identity``.  Exact local evidence is mandatory.
    """
    stats = {
        "groups_checked": 0, "groups_related": 0, "items_annotated": 0,
        "conflicts": 0, "no_parent_evidence": 0,
    }
    if not items:
        return stats

    evidence: dict[str, dict[tuple[tuple[str, str], ...], tuple[dict[str, str], str]]] = defaultdict(dict)
    for item in items:
        ids = strong_ids(item)
        core = {k: str(ids.get(k) or "").strip() for k in ("steam_appid", "igdb_id") if str(ids.get(k) or "").strip()}
        if not core:
            continue
        ident = (item.extra or {}).get("identity") if isinstance(item.extra, dict) else {}
        names = [item.title, str((ident or {}).get("canonical_title") or "")]
        names.extend(list(getattr(item, "alternative_names", None) or [])[:32])
        sig = tuple(sorted(core.items()))
        display = str((ident or {}).get("canonical_title") or lookup_title(item.title) or item.title)
        for name in names:
            clean = lookup_title(str(name or ""))
            for key in {_provider_equivalent_title_key(clean) if clean else "", lookup_normalized_title(clean) if clean else "", _provider_compact_title_key(clean) if clean else ""}:
                if key:
                    evidence[key][sig] = (core, display)
    unique_evidence = {key: next(iter(values.values())) for key, values in evidence.items() if len(values) == 1}

    groups: dict[str, list[CatalogItem]] = defaultdict(list)
    rule_meta: dict[str, tuple[str, str, str, bool]] = {}
    for item in items:
        display = lookup_title(item.title)
        for pattern, parent, role, reason, requires_base in _EXPLICIT_AUXILIARY_PARENT_RULES:
            if pattern.fullmatch(display):
                norm = normalized_title(item.title)
                if norm:
                    groups[norm].append(item)
                    rule_meta[norm] = (parent, role, reason, requires_base)
                break

    for norm, rows in groups.items():
        stats["groups_checked"] += 1
        parent, role, reason, requires_base = rule_meta[norm]
        hits = []
        for key in (_provider_equivalent_title_key(parent), lookup_normalized_title(parent), _provider_compact_title_key(parent)):
            if key and unique_evidence.get(key):
                hits.append(unique_evidence[key])
        signatures = {tuple(sorted(ids.items())) for ids, _display in hits}
        if len(signatures) > 1:
            stats["conflicts"] += 1
            continue
        if len(signatures) != 1 or not hits:
            stats["no_parent_evidence"] += 1
            for item in rows:
                item.extra = dict(item.extra or {})
                item.extra["identity_class"] = "auxiliary"
                item.extra["identity_class_reason"] = reason
                item.extra["content_role"] = role
                stats["items_annotated"] += 1
            continue
        parent_ids, evidence_display = hits[0]
        base_gid = canonical_game_id(rows[0], parent_ids)
        base_meta = {
            "canonical_game_id": base_gid,
            "canonical_title": lookup_title(parent) or evidence_display or parent,
            "steam_appid": parent_ids.get("steam_appid"),
            "igdb_id": parent_ids.get("igdb_id"),
            "external_ids": dict(parent_ids),
            "match_method": "exact_auxiliary_parent_identity",
            "confidence": 0.999,
        }
        for item in rows:
            item.extra = dict(item.extra or {})
            item.extra["identity_class"] = "auxiliary"
            item.extra["identity_class_reason"] = reason
            item.extra["content_role"] = role
            item.extra["base_game_identity"] = dict(base_meta)
            item.extra["requires_base_game"] = bool(requires_base)
            item.extra["includes_base_game"] = False
            child_ids = strong_ids(item)
            child_core = {k: str(child_ids.get(k) or "").strip() for k in ("steam_appid", "igdb_id") if str(child_ids.get(k) or "").strip()}
            if child_core and tuple(sorted(child_core.items())) != tuple(sorted(parent_ids.items())):
                ident = item.extra.get("identity") if isinstance(item.extra.get("identity"), dict) else {}
                item.extra["auxiliary_identity"] = {
                    "canonical_game_id": str((ident or {}).get("canonical_game_id") or canonical_game_id(item, child_ids)),
                    "canonical_title": str((ident or {}).get("canonical_title") or lookup_title(item.title)),
                    "steam_appid": child_core.get("steam_appid"),
                    "igdb_id": child_core.get("igdb_id"),
                    "external_ids": dict(child_ids),
                }
            stats["items_annotated"] += 1
        stats["groups_related"] += 1
        if diagnostics is not None:
            try:
                diagnostics.emit("auxiliary_parent_content", status="resolved", title=rows[0].title, canonical_title=base_meta["canonical_title"], ids=parent_ids, releases=len(rows), role=role)
            except Exception:
                pass
    return stats


def reconcile_safe_parent_content(items: list[CatalogItem], *, diagnostics=None) -> dict[str, Any]:
    """Attach obvious DLC/technical/ancillary rows to one exact known parent game.

    The pass is deliberately local and deterministic: parent titles must resolve to a
    *single existing core Steam/IGDB signature* in the current catalog, all candidate
    prefixes for an unresolved group must converge to that same signature, and existing
    core IDs are never overwritten.  This keeps artbooks, season passes, support packs,
    technical fixes and clearly-labelled DLC packages from polluting the unmatched-game
    counter while preserving each release row for GameDeck.
    """
    stats = {"groups_checked": 0, "groups_resolved": 0, "items_propagated": 0, "conflicts": 0}
    if not items:
        return stats

    evidence: dict[str, dict[tuple[tuple[str, str], ...], tuple[dict[str, str], str]]] = defaultdict(dict)
    for item in items:
        ids = strong_ids(item)
        core = {k: str(ids.get(k) or "").strip() for k in ("steam_appid", "igdb_id") if str(ids.get(k) or "").strip()}
        if not core:
            continue
        key = _provider_equivalent_title_key(lookup_title(item.title))
        if not key:
            continue
        sig = tuple(sorted(core.items()))
        identity = (item.extra or {}).get("identity") if isinstance(item.extra, dict) else {}
        display = str((identity or {}).get("canonical_title") or lookup_title(item.title) or item.title)
        evidence[key][sig] = (core, display)

    unique_evidence: dict[str, tuple[dict[str, str], str]] = {}
    for key, variants in evidence.items():
        if len(variants) == 1:
            unique_evidence[key] = next(iter(variants.values()))

    groups: dict[str, list[CatalogItem]] = defaultdict(list)
    for item in items:
        ids = strong_ids(item)
        if ids.get("steam_appid") or ids.get("igdb_id"):
            continue
        norm = normalized_title(item.title)
        if norm:
            groups[norm].append(item)

    for norm, rows in groups.items():
        stats["groups_checked"] += 1
        hits: list[tuple[str, dict[str, str], str, str, str]] = []
        signatures: set[tuple[tuple[str, str], ...]] = set()
        for item in rows:
            for prefix, suffix in _safe_parent_content_pairs(_item_source_title(item)):
                key = _provider_equivalent_title_key(prefix)
                found = unique_evidence.get(key)
                if not found:
                    continue
                ids, display = found
                sig = tuple(sorted(ids.items()))
                signatures.add(sig)
                # Keep the explicit parent prefix as the display identity. Evidence
                # rows may themselves be an edition/bonus package sharing the same
                # Steam/IGDB IDs; using their display title could accidentally make
                # the child package canonical (e.g. "Baldur's Gate 3 Toolkit").
                # The prefix is the exact parent title that justified this attach.
                hits.append((key, ids, display, prefix, suffix))
        if len(signatures) > 1:
            stats["conflicts"] += 1
            continue
        if len(signatures) != 1 or not hits:
            continue

        _key, inherited, _evidence_display, parent_prefix, suffix = max(hits, key=lambda x: len(x[0]))
        canonical_display = lookup_title(parent_prefix) or parent_prefix
        propagated = 0
        for item in rows:
            existing = strong_ids(item)
            if existing.get("steam_appid") or existing.get("igdb_id"):
                continue
            item.external_ids = {**(item.external_ids or {}), **inherited}
            if inherited.get("steam_appid") and not item.steam_appid:
                try:
                    item.steam_appid = int(inherited["steam_appid"])
                except (TypeError, ValueError):
                    pass
            gid = canonical_game_id(item, strong_ids(item))
            item.extra = dict(item.extra or {})
            previous = item.extra.get("identity") if isinstance(item.extra.get("identity"), dict) else {}
            item.extra["identity"] = {
                **previous,
                "canonical_game_id": gid,
                "canonical_title": canonical_display,
                "release_id": release_id(item, gid),
                "match_method": "safe_parent_content_identity",
                "confidence": max(0.989, float(previous.get("confidence") or 0)),
                "binding_version": max(int(previous.get("binding_version") or 0), _BINDING_VERSION + 2),
                "ambiguous": False,
                "parent_content_suffix": suffix,
                "parent_content_title": canonical_display,
            }
            is_update_only = bool(re.search(
                r"\b(?:all[ -]?in[ -]?one\s+update|update\s+from)\b",
                _item_source_title(item), re.I,
            ))
            if is_update_only:
                base_meta = {
                    "canonical_game_id": gid,
                    "canonical_title": canonical_display,
                    "steam_appid": inherited.get("steam_appid"),
                    "igdb_id": inherited.get("igdb_id"),
                    "external_ids": dict(inherited),
                    "match_method": "exact_update_parent_identity",
                    "confidence": 0.989,
                }
                item.extra["base_game_identity"] = base_meta
                item.extra["identity_class"] = "auxiliary"
                item.extra["identity_class_reason"] = "update_only_payload"
                item.extra["content_role"] = "update"
                item.extra["includes_base_game"] = False
                item.extra["requires_base_game"] = True
            else:
                item.extra.setdefault("content_role", "parent_attached")
            db.upsert_identity_binding(
                _binding_row_key(normalized_title(item.title)), canonical_display, strong_ids(item),
                confidence=0.989, match_method="safe_parent_content_identity", locked=False,
            )
            propagated += 1
        if propagated:
            stats["groups_resolved"] += 1
            stats["items_propagated"] += propagated
            if diagnostics is not None:
                try:
                    diagnostics.emit(
                        "safe_parent_content", status="resolved", title=rows[0].title,
                        canonical_title=canonical_display, ids=inherited, propagated=propagated,
                    )
                except Exception:
                    pass
    return stats


def reconcile_identity_siblings(items: list[CatalogItem], *, diagnostics=None, max_rounds: int = 3) -> dict[str, Any]:
    """Final local fixed-point repair for release-name siblings.

    v0.1.86 deliberately separates *live* evidence from the previous catalog.  A
    stale historical conflict must never poison a unique identity that was resolved
    during the current scan.  The pass also completes missing namespaces (for
    example a GOG-only row can inherit Steam/IGDB from an exact sibling) instead of
    skipping every row that already carries one strong ID.

    Matching stays conservative and local: exact cleaned title, Roman/connector
    equivalent title, year-scoped exact title, and exact compact alphanumeric key.
    No broad fuzzy match is introduced here.  Every inherited namespace must be
    unique for its evidence key and existing core IDs are never overwritten.
    """
    stats = {
        "rounds": 0,
        "propagated_groups": 0,
        "resolved_groups": 0,
        "completed_groups": 0,
        "propagated_items": 0,
        "completed_namespaces": 0,
        "conflicts": 0,
        "year_propagated_groups": 0,
        "compact_propagated_groups": 0,
        "variant_propagated_groups": 0,
        "history_fallback_groups": 0,
    }
    if not items:
        return stats

    id_names = ("steam_appid", "igdb_id", "gog_product_id", "epic_id", "pcgw_page_id", "vndb_id", "itchio_project")
    core_names = ("steam_appid", "igdb_id")
    groups: dict[str, list[CatalogItem]] = defaultdict(list)
    for item in items:
        norm = normalized_title(item.title)
        if norm:
            groups[norm].append(item)

    def add(evidence, key: str, ids: dict[str, str]) -> None:
        if not key:
            return
        for name in id_names:
            value = str((ids or {}).get(name) or "").strip()
            if value:
                evidence[key][name].add(value)

    def partial_unique(evidence) -> dict[str, dict[str, str]]:
        """Keep namespaces that are individually unique, omit only conflicting ones.

        Multiple GOG products can legitimately point at the same Steam/IGDB game.
        Rejecting the *whole* title because only gog_product_id conflicts prevented
        useful core-ID completion in the real exports.
        """
        out: dict[str, dict[str, str]] = {}
        for evidence_key, values in evidence.items():
            if not evidence_key or not values:
                continue
            ids = {
                name: next(iter(candidates))
                for name, candidates in values.items()
                if len(candidates) == 1
            }
            if ids:
                out[evidence_key] = ids
        return out

    def year_key(key: str, year: int | None) -> str:
        return f"{key}|year:{year}" if key and year else ""

    def candidate_signature(candidate: dict[str, str] | None) -> tuple[tuple[str, str], ...]:
        if not candidate:
            return ()
        core = tuple(sorted((name, str(candidate[name])) for name in core_names if candidate.get(name)))
        if core:
            return core
        return tuple(sorted((str(name), str(value)) for name, value in candidate.items() if value))

    def item_title_candidates(item: CatalogItem, *, include_local_variants: bool = True) -> list[str]:
        """Return raw + canonical titles that are safe exact-local evidence.

        The exported canonical title can be much cleaner than the raw source release
        name.  Older fixed-point passes ignored it, so a game already resolved under
        its canonical title could not teach a noisy sibling about that identity until
        a later rebuild.  Local-only variants are acceptable here because all evidence
        still has to collapse to one core Steam/IGDB signature before propagation.
        """
        base: list[str] = []
        raw = str(getattr(item, "title", "") or "").strip()
        if raw:
            base.append(raw)
        extra = item.extra if isinstance(getattr(item, "extra", None), dict) else {}
        ident = extra.get("identity") if isinstance(extra.get("identity"), dict) else {}
        canonical = str((ident or {}).get("canonical_title") or "").strip()
        if canonical and canonical not in base:
            base.append(canonical)
        if not include_local_variants:
            return base
        out: list[str] = []
        for title in base:
            for variant in _local_identity_variants(title, source=getattr(item, "source", None)):
                if variant and variant not in out:
                    out.append(variant)
            if title not in out:
                out.insert(0, title)
        return out

    def variant_consensus(rows: list[CatalogItem], lookup_map, equiv_map, compact_map) -> dict[str, str] | None:
        """Exact local-only variant reuse with one-core-signature consensus."""
        if not (lookup_map or equiv_map or compact_map):
            # Nothing can match (e.g. the disabled historical tier): skip computing
            # every local title variant of every row in the group.
            return None
        candidates: list[dict[str, str]] = []
        signatures: set[tuple[tuple[str, str], ...]] = set()
        for item in rows:
            for variant in item_title_candidates(item, include_local_variants=True):
                for key, mapping in (
                    (lookup_normalized_title(variant), lookup_map),
                    (_provider_equivalent_title_key(variant), equiv_map),
                    (_provider_compact_title_key(variant), compact_map),
                ):
                    candidate = mapping.get(key) if key else None
                    if not candidate:
                        continue
                    signature = candidate_signature(candidate)
                    if not signature:
                        continue
                    signatures.add(signature)
                    candidates.append(candidate)
        if len(signatures) != 1 or not candidates:
            return None
        values: dict[str, set[str]] = defaultdict(set)
        for candidate in candidates:
            for name, value in candidate.items():
                if value:
                    values[name].add(str(value))
        merged = {name: next(iter(vals)) for name, vals in values.items() if len(vals) == 1}
        if not any(merged.get(name) for name in core_names) and not has_trusted_external_identity(merged):
            return None
        return merged

    def add_title_evidence(lookup_evidence, equiv_evidence, compact_evidence,
                           year_lookup_evidence, year_equiv_evidence, year_compact_evidence,
                           title: str, ids: dict[str, str]) -> None:
        display = lookup_title(title)
        lkey = lookup_normalized_title(title)
        ekey = _provider_equivalent_title_key(display)
        ckey = _provider_compact_title_key(display)
        add(lookup_evidence, lkey, ids)
        add(equiv_evidence, ekey, ids)
        add(compact_evidence, ckey, ids)

        year = _release_year_hint(title)
        if not year:
            return
        # Keep the source year only as a disambiguation scope.  A provider/source may
        # write it as ``Foo 2024`` or ``Foo (2024)``; both should yield the same
        # year-scoped key while generic ``Foo`` remains conflict-aware.
        year_displays = [display]
        without_year = _LOOKUP_TRAILING_YEAR.sub("", display).strip(" -–—_|[],;/")
        if without_year and without_year != display:
            year_displays.append(without_year)
        for candidate_title in dict.fromkeys(year_displays):
            yl = lookup_normalized_title(candidate_title)
            ye = _provider_equivalent_title_key(candidate_title)
            yc = _provider_compact_title_key(candidate_title)
            add(year_lookup_evidence, year_key(yl, year), ids)
            add(year_equiv_evidence, year_key(ye, year), ids)
            add(year_compact_evidence, year_key(yc, year), ids)

    # Historical catalog memory is fallback-only.  In v0.1.85 it was merged into the
    # live evidence maps, so one old bad/conflicting ID could suppress a clean current
    # exact match (the uploaded exports expose several such false negatives).
    # v35: historical catalog data is not an automatic evidence tier anymore. v0.1.120
    # also stopped re-reading/normalising the whole previous catalog.index.json here:
    # the result was never used (pure CPU + memory cost, twice per rebuild).
    historical_lookup: dict[str, dict[str, str]] = {}
    historical_equiv: dict[str, dict[str, str]] = {}
    historical_compact: dict[str, dict[str, str]] = {}

    for round_no in range(max(1, int(max_rounds or 1))):
        lookup_evidence: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        equiv_evidence: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        compact_evidence: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        year_lookup_evidence: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        year_equiv_evidence: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        year_compact_evidence: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))

        binding_rows = {row["binding_key"]: row for row in db.list_identity_bindings()}

        # Current item/source identities are the highest-priority evidence.  Core
        # conflicts suppress the group as evidence, but an auxiliary-store conflict
        # does not hide an otherwise unique Steam/IGDB identity.
        for norm, rows in groups.items():
            observed: dict[str, set[str]] = defaultdict(set)
            for item in rows:
                for name, value in strong_ids(item).items():
                    if name in id_names and value:
                        observed[name].add(str(value))
            if any(len(observed.get(name) or ()) > 1 for name in core_names):
                continue
            ids = {
                name: next(iter(values))
                for name, values in observed.items()
                if len(values) == 1
            }
            if not ids:
                continue
            for item in rows:
                for evidence_title in item_title_candidates(item, include_local_variants=False):
                    add_title_evidence(
                        lookup_evidence, equiv_evidence, compact_evidence,
                        year_lookup_evidence, year_equiv_evidence, year_compact_evidence,
                        evidence_title, ids,
                    )

        # Trusted DB rows may represent a provider match whose clean canonical title
        # is not present verbatim in the source feed.  Keep them in the live tier.
        for row in binding_rows.values():
            ids = _binding_ids(row)
            if not ids or (not bool(row.get("locked")) and float(row.get("confidence") or 0) < 0.90):
                continue
            title = str(row.get("canonical_title") or "").strip()
            if title:
                add_title_evidence(
                    lookup_evidence, equiv_evidence, compact_evidence,
                    year_lookup_evidence, year_equiv_evidence, year_compact_evidence,
                    title, ids,
                )

        live_lookup = partial_unique(lookup_evidence)
        live_equiv = partial_unique(equiv_evidence)
        live_compact = partial_unique(compact_evidence)
        live_year_lookup = partial_unique(year_lookup_evidence)
        live_year_equiv = partial_unique(year_equiv_evidence)
        live_year_compact = partial_unique(year_compact_evidence)

        changed_groups = 0
        for norm, rows in groups.items():
            if not rows:
                continue
            bind_key = _binding_row_key(norm)
            stored = binding_rows.get(bind_key)
            if stored and bool(stored.get("locked")):
                # Manual corrections are authoritative.  Never auto-complete or
                # mutate them behind the user's explicit choice.
                continue

            observed: dict[str, set[str]] = defaultdict(set)
            for item in rows:
                for name, value in strong_ids(item).items():
                    if name in id_names and value:
                        observed[name].add(str(value))
            blocked_namespaces = {name for name, values in observed.items() if len(values) > 1}
            if any(name in blocked_namespaces for name in core_names):
                stats["conflicts"] += 1
                continue
            existing = {
                name: next(iter(values))
                for name, values in observed.items()
                if len(values) == 1
            }
            had_core = any(existing.get(name) for name in core_names)
            had_identity = had_core or has_trusted_external_identity(existing)

            display = lookup_title(rows[0].title)
            lkey = lookup_normalized_title(rows[0].title)
            ekey = _provider_equivalent_title_key(display)
            ckey = _provider_compact_title_key(display)
            year = _release_year_hint(rows[0].title)
            is_series_collection = any(_LOOKUP_SERIES_COLLECTION.search(str(item.title or "")) for item in rows)

            choices: list[tuple[str, dict[str, str] | None, float, bool]] = []
            if year:
                choices.extend([
                    ("year_lookup", live_year_lookup.get(year_key(lkey, year)), 0.997, False),
                    ("year_equiv", live_year_equiv.get(year_key(ekey, year)), 0.996, False),
                    ("year_compact", live_year_compact.get(year_key(ckey, year)), 0.994, False),
                ])
            live_variant = variant_consensus(rows, live_lookup, live_equiv, live_compact)
            history_variant = None
            choices.extend([
                ("lookup", live_lookup.get(lkey), 0.996, False),
                ("equiv", live_equiv.get(ekey), 0.995, False),
                ("compact", live_compact.get(ckey), 0.993, False),
                # Broader release/package cleanup is local-only and accepted only if
                # every exact variant converges to one trusted Steam/IGDB signature.
                ("variant_exact", live_variant, 0.992, False),
            ])
            # Historical memory is fallback-only and receives the same consensus
            # guard; it can never veto a live exact identity.
            # Explicit multi-game series collections must never inherit historical
            # automatic evidence.  An older catalog may itself contain the poisoned
            # component binding we are trying to retire (e.g. Parts I-XVIII -> one
            # episode), so history is not an independent source for these rows.
            if not is_series_collection:
                history_variant = variant_consensus(rows, historical_lookup, historical_equiv, historical_compact)
                choices.extend([
                    ("history_lookup", historical_lookup.get(lkey), 0.991, True),
                    ("history_equiv", historical_equiv.get(ekey), 0.990, True),
                    ("history_compact", historical_compact.get(ckey), 0.988, True),
                    ("history_variant_exact", history_variant, 0.987, True),
                ])

            picked: tuple[str, dict[str, str], float, bool, dict[str, str]] | None = None
            for method_kind, candidate, confidence, from_history in choices:
                if not candidate:
                    continue
                # A core-ID contradiction is a hard stop for this candidate.  For
                # auxiliary stores, preserve the row's own value and simply omit the
                # conflicting inherited namespace.
                if any(
                    name in existing and name in candidate and existing[name] != candidate[name]
                    for name in core_names
                ):
                    continue
                additions = {
                    name: value
                    for name, value in candidate.items()
                    if name not in existing and name not in blocked_namespaces and value
                }
                if not additions:
                    continue
                # A new identity may be created from Steam/IGDB or from one of the
                # already-trusted external namespaces (GOG/Epic/PCGW/VNDB). Arbitrary
                # metadata namespaces still cannot turn an unresolved title into a match.
                proposed = {**existing, **additions}
                if not had_core and not any(name in additions for name in core_names) and not has_trusted_external_identity(proposed):
                    continue
                picked = (method_kind, candidate, confidence, from_history, additions)
                break

            if not picked:
                continue

            method_kind, candidate, confidence, from_history, additions = picked
            merged = dict(existing)
            merged.update(additions)
            method = f"final_fixed_point_{method_kind}_identity"
            old_confidence = float((stored or {}).get("confidence") or 0)
            db.upsert_identity_binding(
                bind_key, display, merged,
                confidence=max(confidence, old_confidence), match_method=method, locked=False,
            )

            changed_items = 0
            for item in rows:
                item_ids = strong_ids(item)
                add_for_item = {
                    name: value for name, value in additions.items()
                    if name not in item_ids
                }
                if not add_for_item:
                    continue
                item.external_ids = {**(item.external_ids or {}), **add_for_item}
                if add_for_item.get("steam_appid") and not item.steam_appid:
                    try:
                        item.steam_appid = int(add_for_item["steam_appid"])
                    except (TypeError, ValueError):
                        pass
                changed_items += 1

            has_core = any(merged.get(name) for name in core_names)
            has_identity = has_core or has_trusted_external_identity(merged)
            changed_groups += 1
            stats["propagated_items"] += changed_items
            stats["completed_namespaces"] += len(additions)
            if (not had_core and has_core) or (not had_identity and has_identity):
                stats["resolved_groups"] += 1
            else:
                stats["completed_groups"] += 1
            if method_kind.startswith("year_"):
                stats["year_propagated_groups"] += 1
            if "compact" in method_kind:
                stats["compact_propagated_groups"] += 1
            if "variant" in method_kind:
                stats["variant_propagated_groups"] += 1
            if from_history:
                stats["history_fallback_groups"] += 1

            if diagnostics is not None:
                try:
                    diagnostics.emit(
                        "identity_fixed_point", status="exact", title=rows[0].title,
                        lookup_title=display, method=method, confidence=max(confidence, old_confidence),
                        existing_ids=existing, inherited_ids=candidate, added_ids=additions,
                        year=year, history_fallback=from_history,
                    )
                except Exception:
                    pass

        stats["rounds"] = round_no + 1
        stats["propagated_groups"] += changed_groups
        if not changed_groups:
            break
    return stats




# v0.1.106 / v29: exact residual candidates from the v28 export.
# Candidate generation only; normal unique/convergent provider evidence is still required.
_LOOKUP_DIAGNOSTIC_PARENT_RULES += (
    (re.compile(r"^Arcade\s+Tycoon\s*:\s*Simulation$", re.I), "Arcade Tycoon"),
    (re.compile(r"^Blood\s+Bond\s*:\s*Into\s+the\s+Shroud\s*[-–—]\s*Enhanced\s+Edition$", re.I), "Blood Bond: Into the Shroud"),
    (re.compile(r"^Clara[’']s\s+Love\s+Hotel\s*:\s*Special\s+Edition(?:\s*\([^)]*\))?$", re.I), "Clara's Love Hotel"),
    (re.compile(r"^Darker\s+Skies\s*:\s*Remastered$", re.I), "Darker Skies"),
    (re.compile(r"^Lurking\s+Danger\s+Crackfix$", re.I), "Lurking Danger"),
    (re.compile(r"^Rend\s*[-–—]\s*Early\s+Access$", re.I), "Rend"),
    (re.compile(r"^Soldier\s+of\s+Fortune\s+Gold$", re.I), "Soldier of Fortune"),
    (re.compile(r"^PETER\s+JACKSON[’']S\s+KING\s+KONG\s+GAMER[’']S\s+EDITION$", re.I), "Peter Jackson's King Kong: The Official Game of the Movie"),
    (re.compile(r"^Total\s+Overdose\s*:\s*A\s+Gunslinger[’']s\s+Tale\s+in\s+Mexico$", re.I), "Total Overdose"),
    (re.compile(r"^Need\s+For\s+Speed\s*:\s*Nitro$", re.I), "Need for Speed: Nitro"),
    (re.compile(r"^FIFA\s*:\s*Road\s+to\s+the\s+World\s+Cup\s+98$", re.I), "FIFA: Road to World Cup 98"),
    (re.compile(r"^Koikatsu\s+Sunshine\s+EX\s*[–—-]\s*Compressed\s+BetterRepack\s+Release\s+R\d+(?:\.\d+)?$", re.I), "Koikatsu Sunshine"),
    (re.compile(r"^RoomGirl\s+Paradise\s*[–—-]\s*Compressed\s+BetterRepack\s+Release\s+R\d+(?:\.\d+)?$", re.I), "RoomGirl Paradise"),
    (re.compile(r"^The\s+Chaos\s+Engine\s+Remastered$", re.I), "The Chaos Engine"),
    (re.compile(r"^Game\s+and\s+Watch\s+Popeye$", re.I), "Popeye"),
    (re.compile(r"^Cruis['’]n\s+Blast$", re.I), "Cruis'n Blast"),
    (re.compile(r"^God\s+of\s+War\s+III\s+Remastered$", re.I), "God of War III Remastered"),
    (re.compile(r"^Kirby\s+and\s+the\s+Forgotten\s+Land$", re.I), "Kirby and the Forgotten Land"),
    (re.compile(r"^Pok[eé]mon\s+Legends\s*:\s*Arceus$", re.I), "Pokémon Legends: Arceus"),
    (re.compile(r"^Paper\s+Mario\s*:\s*The\s+Thousand[- ]Year\s+Door$", re.I), "Paper Mario: The Thousand-Year Door"),
    (re.compile(r"^The\s+Legend\s+of\s+Zelda\s*:\s*Link[’']s\s+Awakening$", re.I), "The Legend of Zelda: Link's Awakening"),
    # v0.1.161: exact residual aliases derived from the v0.1.160 identity export.
    # These are provider/local-exact candidates only: the regex itself never assigns
    # an ID.  Each alias must still converge on one trusted Steam/IGDB identity.
    (re.compile(r"^Bloodborne\s*:\s*GOTY\s*\(\s*Recompiled\s*\)$", re.I), "Bloodborne"),
    (re.compile(r"^God\s+of\s+War\s+III\s+Remastered\s*\(\s*Recompiled\s*\)$", re.I), "God of War III Remastered"),
    (re.compile(r"^Kingdoms\s+of\s+Amalur\s*:\s*Re[-–— ]Reckoning\s+Remastered$", re.I), "Kingdoms of Amalur: Re-Reckoning"),
    (re.compile(r"^Yonder\s+The\s+Cloud\s+Catcher\s+Chronicles\s+Knots\s+That\s+Bind$", re.I), "Yonder: The Cloud Catcher Chronicles"),
    (re.compile(r"^UNDER\s+NIGHT\s+IN[- ]BIRTH\s+ExeLate\[st\]?$", re.I), "UNDER NIGHT IN-BIRTH Exe:Late[cl-r]"),
    (re.compile(r"^Fallout\s+Classic$", re.I), "Fallout"),
    (re.compile(r"^Ghostboy\s*:\s*Collector[’']s\s+Edition$", re.I), "Ghostboy"),
    (re.compile(r"^KARM\s*:\s*Headbang\s+Edition$", re.I), "KARM"),
    (re.compile(r"^Quake\s+Full\s*\(\s*All\s+official\s+and\s+unofficial\s+mods\s*\)$", re.I), "Quake"),
)

_EXPLICIT_COMPOSITE_PATTERNS = (
    ("series_part_range", re.compile(r"\bparts?\s+(?:[ivxlcdm]+|\d+)\s*[-–—]\s*(?:[ivxlcdm]+|\d+)\b", re.I)),
    ("duology", re.compile(r"\bduology\b", re.I)),
    ("trilogy", re.compile(r"\btrilogy\b", re.I)),
    ("anthology", re.compile(r"\b(?:anthology|antology)\b", re.I)),
    ("quadrilogy", re.compile(r"\bquadrilogy\b", re.I)),
    ("compilation", re.compile(r"\bcompilation\b", re.I)),
    ("romset", re.compile(r"\bROM\s*set\b|\bROMset\b", re.I)),
    ("numeric_series_plus", re.compile(r"\b[A-Za-z][A-Za-z0-9 .:'’_-]{2,50}\s+\d+\s*\+\s*\d+(?:\s*\+\s*\d+)?\b", re.I)),
    ("stalker_multi_game", re.compile(r"S\.?T\.?A\.?L\.?K\.?E\.?R\.?[^\n]{0,60}Call\s+of\s+Pripyat\s*\+\s*Clear\s+Sky", re.I)),
    ("all_games", re.compile(r"\b(?:all|complete)\s+(?:\d+|two|three|four|five|six|seven|eight|nine|ten)\s+games?\b", re.I)),
    ("numbered_games", re.compile(r"\b\d+\s+games?(?:\s+for\s+\d+\s+platforms?)?\b", re.I)),
    ("all_games_in_one", re.compile(r"\ball\s+games?\s+(?:in\s+one|included)\b", re.I)),
    ("all_parts", re.compile(r"\ball\s+parts?\s+(?:[ivxlcdm]+|\d+)\s*[-–—]\s*(?:[ivxlcdm]+|\d+)\b", re.I)),
    ("multi_game_collection", re.compile(r"\bcollection\b[^\n]{0,120}\b(?:main\s+game\s+parts?|all\s+\d+\s+games?|\d+\s+games?|parts?\s+[ivxlcdm\d]+\s*[-–—]\s*[ivxlcdm\d]+)\b", re.I)),
    ("multi_game_bundle", re.compile(r"\bbundle\b[^\n]{0,80}\b(?:1\s*[&+]\s*2|vol\.?\s*1\s*[+]\s*2|[ivx]+\s*[+]\s*[ivx]+|\d+\s+games?)\b", re.I)),
    ("explicit_games_plural", re.compile(r"\b(?:two|three|four|five|six|seven|eight|nine|ten|\d+)\s+(?:optimized\s+)?games?\b", re.I)),
    ("collection_chapter_range", re.compile(r"\bcollection\b[^\n]{0,100}\bch\.?\s*\d+\s*[-–—]\s*ch\.?\s*\d+\b", re.I)),
    ("collection_volume_pair", re.compile(r"\bcollection\b[^\n]{0,100}\bvol\.?\s*1\s*[+]\s*2\b", re.I)),
    ("collection_roman_pair", re.compile(r"\bcollection\b[^\n]{0,100}\b[ivx]+\s*[+]\s*[ivx]+(?:\s*[+]\s*[ivx]+)?\b", re.I)),
    ("collection_named_plus", re.compile(r"\bcollection\b[^\n]{0,80}\([^)]*[A-Za-z][^)]{1,60}\+[^)]{1,60}[A-Za-z][^)]*\)", re.I)),
    ("series_deluxe_pack", re.compile(r"\bseries\s+deluxe\s+pack\b", re.I)),
    ("roman_range_bundle", re.compile(r"\b[ivxlcdm]+\s*[-–—]\s*[ivxlcdm]+\s+bundle\b", re.I)),
    ("number_pack_limited", re.compile(r"\b\d+\s*[- ]pack\s+limited\s+edition\b", re.I)),
    ("collection_named_list", re.compile(r"\bcollection\b[^\n]{0,80}\([^)]*,[^)]*,[^)]*\)", re.I)),
    ("power_pack_game_list", re.compile(r"\bpower\s+pack\s*[-–—]\s*[^,]+(?:,\s*[^,]+){2,}", re.I)),
    ("metro_redux_bundle", re.compile(r"\bMetro\s+Redux(?:\s+Bundle)?\s*[\[(]\s*2033\s*\+\s*Last\s+Light\b", re.I)),
    # v0.1.97: explicit multi-product residuals. These are deliberately named
    # shapes, not a generic "Complete Pack/Collection => composite" rule.
    ("brothers_in_arms_complete_pack", re.compile(r"^Brothers\s+In\s+Arms\s+Complete\s+Pack$", re.I)),
    ("fm2017_multi_product", re.compile(r"^Football\s+Manager\s+2017\s*\+\s*Football\s+Manager\s+Touch\s+2017\s*\+\s*FM\s+Editor$", re.I)),
    ("gobliiins_1_3_pack", re.compile(r"^Gobliiins\s+pack\s+1\s*[-–—]\s*3$", re.I)),
    ("kings_quest_i_iii_remake", re.compile(r"^King['’]?s\s+Quest\s+I\s*[-–—]\s*III\s+remake$", re.I)),
    ("metal_slug_series_1_2_3_x", re.compile(r"^METAL\s+SLUG\s+Series\s*\(\s*1\s*,\s*2\s*,\s*3\s*,\s*X\s*\)$", re.I)),
    ("pokemon_double_pack", re.compile(r"^Pok[eé]mon\s*:\s*Scarlet\s*/\s*Violet\s*[-–—]\s*Double\s+Pack$", re.I)),
    ("assassins_creed_iii_liberation_bundle", re.compile(r"^Assassin['’]?s\s+Creed\s+(?:III|3)\s+Remastered\s*\+\s*Liberation$", re.I)),
    ("emergency_multi_generation", re.compile(r"^EMERGENCY\s+20\s*\+\s*Emergency\s+5\s*/\s*2016\s*/\s*2017$", re.I)),
    ("half_life_2_all_in_one", re.compile(r"^Half[- ]Life\s+2\s+All[- ]In[- ]One\s*[-–—].*Episode\s+1.*Episode\s+2", re.I)),
    ("ghost_recon_aw_collection", re.compile(r"^Tom\s+Clancy['’]?s\s+Ghost\s+Recon\s+Advanced\s+Warfighter\s+Collection$", re.I)),
    ("mortal_kombat_1_2_3_umk3", re.compile(r"^Mortal\s+Kombat\s+1,\s*Mortal\s+Kombat\s+2,\s*Mortal\s+Kombat\s+3,\s*Ultimate\s+Mortal\s+Kombat\s+3(?:\s*\+.*)?$", re.I)),
    ("medal_of_honor_war_chest", re.compile(r"^Medal\s+of\s+Honor\s*:\s*War\s+Chest\s*\(\s*Allied\s+Assault\s*\+\s*Spearhead\s*\+\s*Breakthrough\s*\)$", re.I)),
    ("command_conquer_first_decade", re.compile(r"^Command\s+and\s+Conquer\s*:\s*The\s+First\s+Decade$", re.I)),
    ("linuxrulez_concatenated_two_games", re.compile(r"^Dawn\s+of\s+the\s+Ashen\s+Queen\s+Tetris\s+Forever$", re.I)),
    ("lotr_bfme2_witch_king", re.compile(r"^The\s+Lord\s+of\s+the\s+Rings\s*:\s*The\s+Battle\s+for\s+Middle[- ]Earth\s+II\s*\+\s*The\s+Rise\s+of\s+the\s+Witch[- ]King(?:\s*\+.*)?$", re.I)),
    # v0.1.99: narrow multi-product shapes still present after v22.
    ("command_conquer_3_tiberium_kane_bundle", re.compile(r"^Command\s*(?:&|and)\s*Conquer\s+3\s*:?\s*Tiberium\s+Wars\s*\+\s*Kane[’\']?s\s+Wrath$", re.I)),
    ("pajama_sam_2_4_bundle", re.compile(r"^Pajama\s+Sam\s+(?:Vol\.?\s*)?2(?:\s*\([^)]*\))?\s*\+\s*(?:(?:Pajama\s+)?Sam\s+)?4(?:\b.*)?$", re.I)),
    ("pokemon_brilliant_shining_pair", re.compile(r"^Pok[eé]mon\s+Brilliant\s+Diamond\s*(?:/|&)\s*Shining\s+Pearl(?:\b.*)?$", re.I)),
    ("pokemon_lets_go_pair", re.compile(r"^Pok[eé]mon\s*:?\s*Let[’\']?s\s+Go[,!]?\s*Pikachu!?\s*/\s*(?:Pok[eé]mon\s*:?\s*Let[’\']?s\s+Go[,!]?\s*)?Eevee!?(?:\b.*)?$", re.I)),
    ("pokemon_sword_shield_pair", re.compile(r"^Pok[eé]mon\s*:?\s*Sword\s*/\s*Shield(?:\b.*)?$", re.I)),
    ("serious_sam_classic_pair", re.compile(r"^Serious\s+Sam\s+Classic\s*[-–—:]\s*(?:Serious\s+Sam\s*:\s*)?The\s+First(?:\s+Encounter)?\s*(?:and|&|\+)\s*The\s+Second\s+Encounter$", re.I)),
    ("spellforce_2_anniversary_pair", re.compile(r"^SpellForce\s+2\s*[-–—]?\s*Anniversary(?:\s+Edition)?\s*\(\s*Shadow\s+Wars\s*\+\s*Dragon\s+Storm\s*\)$", re.I)),
    # v0.1.100: explicit residual packages containing multiple independently named
    # products. Keeping them typed as composites is safer than binding them to the
    # first component discovered by a provider.
    ("half_life_counterstrike_multi_product", re.compile(r"^Half[- ]Life\s*:\s*Counter[- ]Strike\s*\(\s*Half[- ]Life\s*\+\s*Blue\s+Shift\s*\+\s*Counter[- ]Strike\s*\+\s*Half[- ]Life\s*:\s*Opposing\s+Force", re.I)),
    ("call_of_duty_united_offensive_bundle", re.compile(r"^Call\s+of\s+Duty\s+Deluxe\s+Edition\s*\(\s*United\s+Offensive\s*\)$", re.I)),
    ("doom3_resurrection_bundle", re.compile(r"^DOOM\s+3\s*\+\s*Resurrection\s+of\s+Evil$", re.I)),
    ("diablo_hellfire_bundle", re.compile(r"^Diablo\s*\+\s*Diablo\s+Hellfire$", re.I)),
    ("empire_earth_art_of_conquest_bundle", re.compile(r"^Empire\s+Earth\s+Gold\s*\+\s*\+?\s*The\s+Art\s+of\s+Conquest$", re.I)),
    ("medal_of_honor_allied_assault_warchest", re.compile(r"^Medal\s+of\s+Honor\s*:\s*Allied\s+Assault\s+War\s+Chest\s*\+\s*Breakthrough\s+(?:and|&)\s+Spearhead$", re.I)),
    ("ninja_gaiden_master_collection", re.compile(r"^Ninja\s+Gaiden\s*:\s*Master\s+Collection$", re.I)),
    ("spellcasting_123_bundle", re.compile(r"^Spellcasting\s+Bundle$", re.I)),
    ("suikoden_1_2_hd_remaster", re.compile(r"^Suikoden\s+I\s+(?:and|&)\s+II\s+HD\s+Remaster$", re.I)),
    ("bluecoats_two_product_bundle", re.compile(r"^The\s+Bluecoats\s*:\s*North\s*&\s*South\s*\+\s*The\s+Bluecoats\s*:\s*North\s+vs\s+South$", re.I)),
    ("riddick_two_game_bundle", re.compile(r"^The\s+Chronicles\s+of\s+Riddick\s*\([^)]*Escape\s+from\s+Butcher\s+Bay\s*\+\s*Assault\s+on\s+Dark\s+Athena.*\)$", re.I)),
    ("warcraft3_reign_frozen_throne_bundle", re.compile(r"^Warcraft\s+III\s*:\s*Reign\s+of\s+Chaos\s*\+\s*The\s+Frozen\s+Throne$", re.I)),
    ("quake_official_expansions_bundle", re.compile(r"^Quake\s+1\s*\+\s*Official\s+Expansions\s+Quake\s*:\s*Scourge\s+of\s+Armagon\s+(?:and|&)\s+Quake\s*:\s*Dissolution\s+of\s+Eternity$", re.I)),
    # v25 residual collections that explicitly contain more than one named product.
    ("riddick_two_game_bundle_v25", re.compile(r"^The\s+Chronicles\s+of\s+Riddick\b.*Escape\s+from\s+Butcher\s+Bay\s*\+\s*Assault\s+on\s+Dark\s+Athena", re.I)),
    ("quake_four_mission_packs_bundle", re.compile(r"^Quake\s*\+\s*4\s+Mission\s+Packs\b", re.I)),
    ("heroes_chronicles_all_chapters_bundle", re.compile(r"^Heroes\s+Chronicles\s*:\s*All\s+Chapters\s*[-–—]\s*Heroes\s+of\s+Might\s+and\s+Magic\s+3$", re.I)),
    ("lugaru_empire_bundle", re.compile(r"^Lugaru\s+HD\s*\+\s*Lugaru\s*:\s*Empire$", re.I)),
    ("disciples2_galleans_return_compilation", re.compile(r"^Disciples\s+II\s*:\s*Gallean[’\']s\s+Return\b.*Disciples\s+II\s*:\s*Dark\s+Prophecy.*Disciples\s+II\s*:\s*Servants\s+of\s+the\s+Dark.*Disciples\s+II\s*:\s*Guardians\s+of\s+the\s+Light", re.I)),
    ("college_kings_2_episode_collection", re.compile(r"^College\s+Kings\s+2\s*:\s*Collection(?:\b.*)?$", re.I)),
    ("fashion_business_episode_1_4_bundle", re.compile(r"^Fashion\s+Business\s*:\s*Monica[’']s\s+Adventures\s*[-–—]\s*Episode\s+1\s*[-–—]\s*4$", re.I)),
    ("motherless_three_seasons_bundle", re.compile(r"^Motherless\s+Seasons?\s+1\s*,\s*2\s*(?:&|and|\+)\s*3$", re.I)),
    ("sunshine_love_chapters_1_3_bundle", re.compile(r"^Sunshine\s+Love\s+Bundle\s*\(\s*Chapters?\s+1\s*[-–—]\s*3\s*\)$", re.I)),
    ("under_the_witch_hero_journey_pair", re.compile(r"^Under\s+the\s+Witch\s*/\s*Hero[’']s\s+Journey$", re.I)),
    # 0.1.461: « [3 in 1] Doom, Quake, Hexen » — a leading pack counter names several games.
    # Only the leading tag form: « Halo: The Master Chief Collection - (6 in 1) » is one
    # official product and keeps its own binding.
    ("leading_n_in_1_pack", re.compile(r"^\s*[\[(]\s*(?:[2-9]|[1-9]\d{1,2})\s*in\s*1\s*[\])]", re.I)),
)
_EXPLICIT_AUXILIARY = re.compile(
    r"\b(?:dedicated\s+server|server\s+tool|toolkit|redkit|digital\s+(?:art\s*book|artbook)|"
    r"original\s+soundtrack(?:\s+bundle)?|soundtrack\s+bundle|bonus\s+ost|digital\s+deluxe\s+upgrade|"
    r"mod\s+manager|language\s+pack)\b", re.I,
)
# 0.1.461 (Hydra comparison): a trainer or a cheat edition is not the game, and a demo or a
# trial is not the full game. Only release tags count: a whole bracket group
# (« Elden Ring [Cheat Edition] », « Hogwarts Legacy (Trainer) », « Hades [Trial] »,
# « Hollow Knight (Demo) ») or a closing « + Trainer ». Names such as « Space Pirate Trainer »,
# « Animal Trainer Simulator », « Screen Cheat », « Asura's Trial » or « Demolish & Build »
# are games. A repack line listing « + Trainer » among its contents (« (Build … + Trainer +
# MULTi13) [DODI Repack] ») is the game with a trainer, kept by the full-game bundle check.
_EXPLICIT_CHEAT_TAG = re.compile(
    r"[\[(]\s*(?:\+\s*\d{1,3}\s*)?(?:(?:mega\s+)?trainers?(?:\s*\+\s*\d{1,3})?|cheats?|"
    r"cheat\s+(?:edition|table|engine(?:\s+table)?|menu|codes?))\s*[\])]",
    re.I,
)
_EXPLICIT_CHEAT_PLUS_TAIL = re.compile(
    r"\s\+\s*(?:\d{1,3}\s*)?(?:trainers?|cheats?|cheat\s+(?:table|engine(?:\s+table)?|codes?))\s*$",
    re.I,
)
_EXPLICIT_DEMO_TAG = re.compile(
    r"[\[(]\s*(?:(?:free|playable|public|steam\s+next\s+fest)\s+)?(?:demo|trial)"
    r"(?:[\s-]+(?:version|prototype|build|edition))?\s*[\])]",
    re.I,
)
# « Hollow Knight Demo »: a final « Demo » word once versions/repack tags are cut. « Trial » is
# left alone in that position (« Urban Trial », « Asura's Trial »).
_EXPLICIT_DEMO_TAIL = re.compile(r"(?<=\S)\s+demo(?:\s+version)?\s*$", re.I)


def _explicit_demo_or_cheat_class(text: str) -> tuple[str | None, str | None]:
    if _EXPLICIT_CHEAT_TAG.search(text) or _EXPLICIT_CHEAT_PLUS_TAIL.search(text):
        return "auxiliary", "cheat_or_trainer_release"
    if _EXPLICIT_DEMO_TAG.search(text) or _EXPLICIT_DEMO_TAIL.search(lookup_title(text)):
        return "auxiliary", "demo_release"
    return None, None


_RELEASE_TAG_ROLES = {"cheat_or_trainer_release": "trainer", "demo_release": "demo"}


_EXPLICIT_NON_GAME_SOFTWARE = re.compile(
    r"^(?:Arena\s+Chess\s+GUI|Crosshair\s+X|dtSearch\s+Engine|FaceRig\s+Pro|"
    r"Foundry\s+Virtual\s+Tabletop|Guitar\s+Pro\s+6|IBM\s+(?:MQ\s+Server|SPSS\s+Statistics)|"
    r"IDM\s+Internet\s+Download\s+Manager|Longman\s+Dictionary\s+of\s+Contemporary\s+English\b.*|"
    r"Lossless\s+Scaling|Minoqi\s+Dialogue\s+Forge|Nagios\s+Enterprises\s+Nagios\s+Fusion|"
    r"Drafft|Snapclear|Pixelpart|PyMOL|SciTools\s+Understand|Sononym|Zorin[- ]OS[- ].*)$", re.I,
)
_EXPLICIT_MOD = re.compile(
    r"\b(?:mod\s*pack|modpack|modded|(?:compressed\s+)?betterrepack(?:\s+release)?|hd\s+project|source\s+port|total\s+conversion|openxcom|openxray|devilutionx|"
    r"novr\s+mod|retexture(?:d)?|redux\s+mod|true\s+stalker|highly\s+modded|"
    r"fheroes2|openra|daggerfall\s+unity|comm(?:un|um)ity\s+edition|brutal\s+doom|rvgl|ioquake3|"
    r"real\s+remaster|old\s+good\s+s\.?t\.?a\.?l\.?k\.?e\.?r|\d+\s+mods\b|"
    r"serious\s+sam\s+(?:alpha\s+remake|classic\s+hd\s+remake)|"\
    r"half[- ]life\s+2\s*:\s*evacuation|red\s+alert\s+2\s*:\s*mental\s+omega|"\
    r"far\s+cry\s+3\s+remastered|need\s+for\s+speed\s+carbon\s+remastered|"\
    r"need\s+for\s+speed\s*:\s*most\s+wanted\s+2012\s+unofficial\s+remake|"\
    r"scarface\s*:\s*the\s+world\s+is\s+yours\s*[-–—]\s*remastered|"\
    r"return\s+to\s+castle\s+wolfenstein\s+hd|unreal\s+tournament\s+4.*unofficial\s+update|"\
    r"grand\s+theft\s+auto\s+v\s+remastered.*(?:gametest|dodi)|"\
    r"metroid\s+ii.*\bam2r\b|marvel[’']?s\s+wolverine\s+pc\s+port|"\
    r"heart\s+of\s+the\s+alien\s+redux|duke\s*:\s*nuclear\s+winter.*high\s+resolution\s+pack|"\
    r"quake\s+full.*unofficial\s+mods|quake\s+ii.*hd\s+nquake\s+textures|"\
    r"need\s+for\s+speed\s*:\s*high\s+stakes.*addons?/mods?|"\
    r"demon[’']?s\s+souls.*essential\s+mods|"\
    r"fallout\s*:\s*london(?:\s+one[- ]click\s+edition)?|"\
    r"vampire(?:®)?\s*:\s*the\s+masquerade\s*[-–—:]?\s*bloodlines(?:™)?\s*[-–—:]?\s*unofficial\s+patch|"\
    r"grand\s+theft\s+auto(?:\s*\(gta\))?\s*:\s*san\s+andreas\s*\+\s*silent\s+patch\s+fix)\b", re.I,
)


def _explicit_unresolved_identity_class(title: str) -> tuple[str | None, str | None]:
    """Classify only unmistakable non-single-game residuals.

    This runs *after* every provider/local identity pass failed.  It never fabricates an
    external id; it merely prevents explicit anthologies/tools/mod packs from polluting
    the actionable "unmatched game" counter.  Ambiguous words such as plain
    ``Collection``/``Bundle`` are intentionally insufficient on their own.
    """
    text = _SPACE.sub(" ", str(title or "")).strip()
    if not text:
        return None, None
    composite_titles = [text]
    normalized_candidate = lookup_title(text)
    if normalized_candidate and normalized_candidate != text:
        composite_titles.append(normalized_candidate)
    for reason, pattern in _EXPLICIT_COMPOSITE_PATTERNS:
        matched = False
        for candidate in composite_titles:
            match = pattern.search(candidate)
            if not match:
                continue

            # v53: technical counters must not manufacture multi-game composites.
            # Examples seen in the v52 export: ``Build 8640184 + 10 DLCs`` and
            # ``Update 1 + 7/32 DLCs``. Genuine product names such as ``3 + 4``
            # remain composite candidates.
            if reason == "numeric_series_plus":
                suffix = candidate[match.end():match.end() + 32]
                span = match.group(0)
                if re.search(r"\b(?:build|update|patch|hot\s*fix|hotfix)\b", span, re.I):
                    continue
                if re.match(r"\s*(?:/\s*\d+)?\s*dlcs?\b", suffix, re.I):
                    continue

            # ``Collection (Build ... + All DLCs)`` describes one game plus
            # sidecars, not multiple named games.
            if reason == "collection_named_plus":
                paren = re.search(r"\(([^)]*)\)", candidate)
                if paren and re.search(r"\b(?:build|update|patch|hot\s*fix|hotfix|dlcs?|bonus)\b", paren.group(1), re.I):
                    continue

            # ``... Costume Bundle DLC`` is sidecar content for the game.
            if reason == "named_multi_product_bundle" and re.search(
                r"\b(?:costume|soundtrack|ost|artbook|supporter)?\s*bundle\s+dlc\b", candidate, re.I,
            ):
                continue

            # ``Anthology`` is part of these standalone product/franchise names,
            # not evidence that the package contains several independently named games.
            if reason == "anthology" and re.search(
                r"^(?:Anthology\s+of\s+Fear|The\s+Dark\s+Pictures\s+Anthology\s*[:\-–—])",
                text, re.I,
            ):
                continue

            matched = True
            break
        if matched:
            return "composite", reason

    # Explicit bundle names that enumerate two named products are not one bindable
    # game.  Reject sidecar words so ``Game + Original Soundtrack Bundle`` or
    # ``Game & DLC Bundle`` stays eligible for parent attachment instead.
    bundle_sidecar = re.compile(r"\b(?:dlc|soundtrack|ost|artbook|bonus|texture|supporter|season\s+pass|expansion\s+pack)\b", re.I)
    named_bundle = re.search(
        r"(?P<a>[A-Za-z0-9][^\n]{1,80}?)\s+(?:\+|&)\s+(?P<b>[A-Za-z0-9][^\n]{1,80}?)\s+Bundle(?:\s+Pack)?\b",
        text, re.I,
    )
    if named_bundle:
        left = named_bundle.group("a").strip(" -–—:;,.()[]")
        right = named_bundle.group("b").strip(" -–—:;,.()[]")
        bundle_is_dlc = bool(re.search(r"\bBundle(?:\s+Pack)?\s+DLC\b", text, re.I))
        if left and right and not bundle_sidecar.search(right) and not bundle_is_dlc:
            return "composite", "named_multi_product_bundle"


    # Feed display names often append versions/repack tags after otherwise exact
    # software names.  Compare the conservative lookup title as well as the raw
    # display title; the allow-list itself remains fully anchored/named.
    software_title = lookup_title(text)
    if _EXPLICIT_NON_GAME_SOFTWARE.match(text) or _EXPLICIT_NON_GAME_SOFTWARE.match(software_title):
        return "auxiliary", "explicit_non_game_software"
    if _EXPLICIT_MOD.search(text) or _EXPLICIT_MOD.search(lookup_title(text)):
        return "mod", "explicit_mod_or_source_port"
    if _EXPLICIT_AUXILIARY.search(text):
        # ``Game + Original Soundtrack Bundle`` still contains the game and should be
        # matched/parent-attached rather than hidden as soundtrack-only.  Standalone
        # tools/upgrades (REDkit, dedicated server, Digital Deluxe Upgrade...) remain
        # explicit auxiliary content.
        aux_match = _EXPLICIT_AUXILIARY.search(text)
        bundled_sidecar = bool(
            " + " in text
            and re.search(r"soundtrack|art\s*book|artbook|mod\s+manager", aux_match.group(0), re.I)
        )
        if not bundled_sidecar:
            return "auxiliary", "explicit_auxiliary_content"
    tag_cls, tag_reason = _explicit_demo_or_cheat_class(text)
    if tag_cls:
        return tag_cls, tag_reason
    return None, None




_FULL_GAME_BUNDLE_SIDECAR_MARKER = re.compile(
    r"(?:\bgame\s*(?:&|and|\+)\s*(?:ost|soundtrack)\b|"
    r"\+\s*(?:all\s+)?\d*\s*dlcs?\b|"
    r"\+\s*bonus\s+(?:content|soundtrack|ost)\b|"
    r"\+\s*[^+]{0,60}\blanguage\s+pack(?:\s+dlc)?\b|"
    r"\+\s*(?:digital\s+)?artbook\b)",
    re.I,
)
_FULL_GAME_BUNDLE_REPACK_MARKER = re.compile(r"\b(?:fitgirl|dodi|repack|pre[- ]?installed)\b", re.I)
_FULL_GAME_BUNDLE_UPDATE_ONLY = re.compile(
    r"(?:\ball[ -]?in[ -]?one\s+update\b|\bupdate\s+from\b|"
    r"\b(?:update|patch|hot\s*fix|hotfix)\s+only\b|^\s*(?:update|patch|hot\s*fix|hotfix)\b)",
    re.I,
)
_FULL_GAME_BUNDLE_SIDECAR_ONLY = re.compile(
    r"\b(?:soundtrack\s+bundle|original\s+soundtrack|digital\s+deluxe\s+upgrade|"
    r"standalone\s+dlc|dlc\s+only|season\s+pass|dedicated\s+server|toolkit|redkit)\b",
    re.I,
)


def _full_game_bundle_title_hint(title: str) -> bool:
    """Return True when a release title describes a game *plus* sidecars.

    v52 separates a complete repack containing DLC/OST/bonus material from an actual
    sidecar-only payload.  This intentionally ignores generic words such as ``Edition``
    or ``Bundle`` unless there is explicit game/repack evidence, and it rejects known
    update-only shapes.
    """
    text = _SPACE.sub(" ", str(title or "")).strip()
    if not text or _FULL_GAME_BUNDLE_UPDATE_ONLY.search(text):
        return False
    sidecar_only = bool(_FULL_GAME_BUNDLE_SIDECAR_ONLY.search(text))
    explicit_combo = bool(_FULL_GAME_BUNDLE_SIDECAR_MARKER.search(text))
    repack = bool(_FULL_GAME_BUNDLE_REPACK_MARKER.search(text))
    # A standalone mod-pack can itself be repacked; do not call that a full game unless
    # the title explicitly presents the mod as an add-on to a game package.
    bare_mod_pack = bool(re.search(r"\b(?:mod\s*pack|modpack)\b", text, re.I)) and not bool(
        re.search(r"\+[^+]{0,80}\b(?:mod\s*pack|modpack)\b", text, re.I)
    )
    if sidecar_only and not repack:
        return False
    if repack and not bare_mod_pack:
        return True
    return explicit_combo and not sidecar_only


def _semantic_release_class(item: CatalogItem) -> tuple[str | None, str | None, str | None]:
    """Return the semantic class proven by this *release itself*.

    Stored group metadata is deliberately ignored here.  The helper is used at the
    publication boundary so one modded/bonus release cannot relabel every ordinary
    release sharing the same canonical game id.
    """
    # Classification must use the unmodified provider title. clean_base_title strips
    # exactly the packaging clues we need here (``+ Bonus OST``, ``+ Optional Mod``,
    # update markers, emulator/mod suffixes...).
    title = _item_source_title(item)
    extra = item.extra or {}
    cls = str(extra.get("identity_class") or "").strip().lower()
    reason = str(extra.get("identity_class_reason") or "").strip() or None
    role = str(extra.get("content_role") or "").strip() or None
    if cls == "mod":
        # v54: complete releases with additive mods/fixes stay ordinary installable
        # game releases.  The mod relation is preserved in metadata, but the release
        # must not be exported as a mod-only entity.
        if _modded_full_game_hint(title) and extra.get("includes_base_game") is True:
            return None, None, role or "modded_full_game"
        if _explicit_mod_package_hint(title):
            return "mod", reason or "explicit_mod_or_source_port", role or "community_mod"
        return None, None, None
    if cls == "auxiliary":
        if reason == "update_only_payload":
            return None, None, role or "update"
        explicit_cls, explicit_reason = _explicit_unresolved_identity_class(title)
        if explicit_reason == "demo_release":
            # A repacked demo is still a demo, not the full game.
            return "auxiliary", explicit_reason, "demo"
        if _full_game_bundle_title_hint(title):
            return None, None, "full_game_bundle"
        if explicit_cls == "auxiliary" or reason in {"official_media_dlc", "explicit_non_game_software", "explicit_auxiliary_content"}:
            return "auxiliary", reason or explicit_reason, role or "auxiliary"
        # URI-only sidecar evidence is kept only when the title does not explicitly say
        # the game itself is bundled with that sidecar.
        summary = item.package_summary()
        if reason == "sidecar_only_payload" and not summary.get("full_game_available"):
            return "auxiliary", reason, role or "auxiliary"
        return None, None, None
    if cls == "composite":
        # An exact Steam/IGDB identity can legitimately represent a collection/trilogy
        # as one official product (e.g. Spyro Reignited Trilogy, PATAPON 1+2 REPLAY).
        # Keep that useful semantic role without sending the already-matched product
        # to the residual/composite queue.
        ids = strong_ids(item)
        if ids.get("steam_appid") or ids.get("igdb_id"):
            return None, None, "official_collection"
        return "composite", reason, role or "composite"
    explicit_cls, explicit_reason = _explicit_unresolved_identity_class(title)
    if explicit_reason == "demo_release":
        return "auxiliary", explicit_reason, "demo"
    if explicit_cls == "auxiliary" and _full_game_bundle_title_hint(title):
        # ``Game (v1.2 + Bonus OST, MULTi8) [FitGirl Repack]`` is the complete game
        # with a soundtrack, not a soundtrack package (v0.1.136 exports: 25 bound
        # games such as Chicory, BPM, Goodbye Volcano High shown as auxiliary).
        return None, None, "full_game_bundle"
    if explicit_cls:
        if explicit_cls == "composite":
            ids = strong_ids(item)
            if ids.get("steam_appid") or ids.get("igdb_id"):
                return None, None, "official_collection"
        return explicit_cls, explicit_reason, _RELEASE_TAG_ROLES.get(str(explicit_reason or "")) or {"mod":"community_mod","auxiliary":"auxiliary","composite":"composite"}.get(explicit_cls)
    return None, None, None

def reconcile_full_game_bundle_parent_content(items: list[CatalogItem], *, diagnostics=None) -> dict[str, Any]:
    """Attach complete game+sidecar repacks to one exact existing base identity.

    v52 fixes a long-standing category leak where a complete repack containing an OST,
    DLCs or bonus files was treated as an ``auxiliary`` package because its single URI
    inherited a sidecar marker.  Resolution is local and fail-closed: the title must
    explicitly look like a complete bundle and every exact parent candidate must
    converge on one existing Steam/IGDB identity.
    """
    stats = {"checked": 0, "resolved": 0, "items_propagated": 0, "conflicts": 0}
    if not items:
        return stats

    evidence: dict[str, dict[tuple[tuple[str, str], ...], tuple[dict[str, str], str]]] = defaultdict(dict)
    for item in items:
        ids = strong_ids(item)
        core = {k: str(ids.get(k) or "").strip() for k in ("steam_appid", "igdb_id") if str(ids.get(k) or "").strip()}
        if not core:
            continue
        ident = (item.extra or {}).get("identity") if isinstance(item.extra, dict) else {}
        names = [item.title, str((ident or {}).get("canonical_title") or "")]
        names.extend(list(getattr(item, "alternative_names", None) or [])[:32])
        sig = tuple(sorted(core.items()))
        display = str((ident or {}).get("canonical_title") or lookup_title(item.title) or item.title)
        for name in names:
            clean = lookup_title(str(name or ""))
            for key in {
                _provider_equivalent_title_key(clean) if clean else "",
                lookup_normalized_title(clean) if clean else "",
                _provider_compact_title_key(clean) if clean else "",
            }:
                if key:
                    evidence[key][sig] = (core, display)
    unique = {key: next(iter(values.values())) for key, values in evidence.items() if len(values) == 1}

    for item in items:
        ids = strong_ids(item)
        source_title = _item_source_title(item)
        if ids.get("steam_appid") or ids.get("igdb_id") or not _full_game_bundle_title_hint(source_title):
            continue
        stats["checked"] += 1
        candidates: list[str] = []
        display = lookup_title(source_title)
        # The conservative lookup cleaner already removes repack/version/bonus
        # packaging from many provider titles.  When that yields one exact local game
        # name, it is the strongest parent candidate and still remains fail-closed
        # because the evidence index below must resolve it to one unique identity.
        if display:
            candidates.append(display)
        # Existing conservative parent extraction is preferred.  Also consider the
        # title before a packaging separator for common ``Foo: Deluxe ... + DLC``
        # source names; exact local evidence is still mandatory.
        for prefix, _suffix in _safe_parent_content_pairs(source_title):
            if prefix and prefix not in candidates:
                candidates.append(prefix)
        for prefix in _lookup_parent_prefixes(display):
            if prefix and prefix not in candidates:
                candidates.append(prefix)
        m = re.match(r"^(?P<base>.+?)\s*(?:[-–—:]\s+Game\s*(?:&|and|\+)\s*(?:OST|Soundtrack)|\s+Game\s*(?:&|and|\+)\s*(?:OST|Soundtrack))\b", display, re.I)
        if m and m.group("base").strip() not in candidates:
            candidates.append(m.group("base").strip())

        hits: dict[tuple[tuple[str, str], ...], tuple[dict[str, str], str, str]] = {}
        for parent in candidates:
            clean = lookup_title(parent)
            for key in (_provider_equivalent_title_key(clean), lookup_normalized_title(clean), _provider_compact_title_key(clean)):
                if not key or key not in unique:
                    continue
                parent_ids, parent_display = unique[key]
                hits[tuple(sorted(parent_ids.items()))] = (parent_ids, parent_display, clean)
        if len(hits) > 1:
            stats["conflicts"] += 1
            continue
        if len(hits) != 1:
            continue

        parent_ids, parent_display, parent_candidate = next(iter(hits.values()))
        canonical_display = parent_display or parent_candidate
        item.external_ids = {**(item.external_ids or {}), **parent_ids}
        if parent_ids.get("steam_appid") and not item.steam_appid:
            try:
                item.steam_appid = int(parent_ids["steam_appid"])
            except (TypeError, ValueError):
                pass
        gid = canonical_game_id(item, strong_ids(item))
        item.extra = dict(item.extra or {})
        previous = item.extra.get("identity") if isinstance(item.extra.get("identity"), dict) else {}
        item.extra["identity"] = {
            **previous,
            "canonical_game_id": gid,
            "canonical_title": canonical_display,
            "release_id": release_id(item, gid),
            "match_method": "exact_full_game_bundle_parent_v52",
            "confidence": max(0.995, float(previous.get("confidence") or 0)),
            "binding_version": max(int(previous.get("binding_version") or 0), _BINDING_VERSION + 2),
            "ambiguous": False,
        }
        # Clear stale auxiliary classification inherited from URI-only sidecar parsing.
        if str(item.extra.get("identity_class") or "").lower() == "auxiliary":
            item.extra.pop("identity_class", None)
            item.extra.pop("identity_class_reason", None)
            item.extra.pop("auxiliary_identity", None)
        item.extra["content_role"] = "full_game_bundle"
        item.extra["includes_base_game"] = True
        item.extra["requires_base_game"] = False
        db.upsert_identity_binding(
            _binding_row_key(normalized_title(item.title)), canonical_display, strong_ids(item),
            confidence=0.995, match_method="exact_full_game_bundle_parent_v52", locked=False,
        )
        stats["resolved"] += 1
        stats["items_propagated"] += 1
        if diagnostics is not None:
            try:
                diagnostics.emit(
                    "full_game_bundle_parent", status="resolved", title=item.title,
                    canonical_title=canonical_display, ids=parent_ids,
                )
            except Exception:
                pass
    return stats


def classify_unresolved_identity_content(items: list[CatalogItem], *, diagnostics=None) -> dict[str, Any]:
    """Tag explicit composite/auxiliary/mod groups after all real matching failed.

    Besides textual markers, a plus-separated package is a composite when at least two
    of its components resolve *exactly* to two distinct trusted Steam/IGDB signatures
    already present in the current catalog.  This is deterministic local evidence, not
    fuzzy matching.  Groups made exclusively of update/hotfix/DLC/language/bonus URIs
    are auxiliary packages rather than failed standalone games.
    """
    stats = {
        "groups": 0, "composite": 0, "auxiliary": 0, "mod": 0,
        "items_tagged": 0, "trusted_multi_game": 0, "sidecar_only": 0,
    }
    if not items:
        return stats

    # Exact trusted-title index used only to prove that a package contains multiple
    # already-known games.  Ambiguous titles are intentionally excluded.
    trusted_candidates: dict[str, dict[tuple[str, str], tuple[dict[str, str], str]]] = defaultdict(dict)
    for item in items:
        ids = strong_ids(item)
        steam = str(ids.get("steam_appid") or "").strip()
        igdb = str(ids.get("igdb_id") or "").strip()
        if not (steam or igdb):
            continue
        core = {k: str(ids.get(k) or "").strip() for k in ("steam_appid", "igdb_id") if str(ids.get(k) or "").strip()}
        sig = (steam, igdb)
        candidates = [item.title]
        ident = (item.extra or {}).get("identity") if isinstance(item.extra, dict) else {}
        canonical_title = str((ident or {}).get("canonical_title") or "").strip()
        display = canonical_title or lookup_title(item.title) or item.title
        if canonical_title:
            candidates.append(canonical_title)
        candidates.extend(list(getattr(item, "alternative_names", None) or [])[:32])
        for candidate in candidates:
            key = _provider_equivalent_title_key(lookup_title(str(candidate or "")))
            if key:
                trusted_candidates[key][sig] = (core, display)
    trusted = {key: set(values) for key, values in trusted_candidates.items() if len(values) == 1}
    trusted_detail = {key: next(iter(values.values())) for key, values in trusted_candidates.items() if len(values) == 1}

    groups: dict[str, list[CatalogItem]] = defaultdict(list)
    for item in items:
        ident = (item.extra or {}).get("identity") if isinstance(item.extra, dict) else {}
        gid = str((ident or {}).get("canonical_game_id") or normalized_title(item.title) or item.title)
        groups[gid].append(item)

    sidecar_types = {"update", "hotfix", "dlc", "language_pack", "bonus_content", "dependency"}

    def trusted_component_signatures(title: str) -> set[tuple[str, str]]:
        # ``+`` is chosen deliberately: slashes are very often aliases (GTA / Grand
        # Theft Auto) and hyphens/colons are ordinary title punctuation.
        clean = lookup_title(title)
        parts = [x.strip(" ()[]-–—_|,;/") for x in re.split(r"\s+\+\s+", clean) if x.strip()]
        if len(parts) < 2:
            return set()
        sigs: set[tuple[str, str]] = set()
        for part in parts:
            # Remove collection/bundle lead-in before an opening parenthesis so e.g.
            # ``Anno History Collection (Anno 1404 + Anno 1503 + ...)`` can prove
            # itself through the later exact game components.
            part = re.sub(r"^.*\((?=[^()]*$)", "", part).strip()
            part = re.sub(r"\s+(?:bundle(?:\s+pack)?|collection)\s*$", "", part, flags=re.I).strip()
            key = _provider_equivalent_title_key(lookup_title(part))
            candidates = trusted.get(key) or set()
            if len(candidates) == 1:
                sigs.update(candidates)
        return sigs

    def trusted_component_identities(title: str) -> list[dict[str, Any]]:
        clean = lookup_title(title)
        parts = [x.strip(" ()[]-–—_|,;/") for x in re.split(r"\s+\+\s+", clean) if x.strip()]
        if len(parts) < 2:
            return []
        out: list[dict[str, Any]] = []
        seen: set[tuple[tuple[str, str], ...]] = set()
        for part in parts:
            part = re.sub(r"^.*\((?=[^()]*$)", "", part).strip()
            part = re.sub(r"\s+(?:bundle(?:\s+pack)?|collection)\s*$", "", part, flags=re.I).strip()
            key = _provider_equivalent_title_key(lookup_title(part))
            found = trusted_detail.get(key)
            if not found:
                continue
            ids, display = found
            sig = tuple(sorted(ids.items()))
            if sig in seen:
                continue
            seen.add(sig)
            out.append({
                "canonical_game_id": canonical_game_id(rows[0], ids),
                "canonical_title": display,
                "steam_appid": ids.get("steam_appid"),
                "igdb_id": ids.get("igdb_id"),
                "external_ids": dict(ids),
                "match_method": "exact_composite_component_v52",
                "confidence": 0.999,
            })
        return out

    for gid, rows in groups.items():
        if any(
            strong_ids(item).get("steam_appid") or strong_ids(item).get("igdb_id")
            for item in rows
        ):
            continue

        classes = [_explicit_unresolved_identity_class(_item_source_title(item)) for item in rows]
        classes = [(cls, reason) for cls, reason in classes if cls]

        chosen: tuple[str, str] | None = None
        composite = next(((cls, reason) for cls, reason in classes if cls == "composite"), None)
        if composite:
            chosen = composite
        else:
            multi_game = set()
            for item in rows:
                multi_game.update(trusted_component_signatures(_item_source_title(item)))
            if len(multi_game) >= 2:
                chosen = ("composite", "multiple_trusted_games")
                stats["trusted_multi_game"] += 1

        # URI classification is stronger than wording for sidecars. If every known
        # payload in every row is non-standalone, this group is not a failed game.
        if chosen is None:
            row_types: list[set[str]] = []
            all_known = True
            for item in rows:
                types = {
                    normalize_package_type(getattr(uri, "package_type", None))
                    for uri in (item.uris or [])
                }
                types.discard("unknown")
                if not types:
                    all_known = False
                    break
                row_types.append(types)
            if (all_known and row_types and all(types <= sidecar_types for types in row_types)
                    and not any(_full_game_bundle_title_hint(_item_source_title(item)) for item in rows)):
                chosen = ("auxiliary", "sidecar_only_payload")
                stats["sidecar_only"] += 1

        # v35: source feeds also publish a named DLC/expansion as a standalone-looking
        # title while appending "+ N DLC" to the package. If the prefix before the
        # subtitle is already an exact trusted game in this same catalog, classify the
        # unresolved child package as auxiliary instead of a failed standalone game.
        # This deliberately requires BOTH a trusted parent prefix and explicit DLC
        # packaging evidence; arbitrary subtitles remain actionable unmatched games.
        if chosen is None:
            parent_hits: set[tuple[str, str]] = set()
            dlc_packaging = False
            for item in rows:
                raw = _item_source_title(item)
                dlc_packaging = dlc_packaging or bool(re.search(r"\+\s*(?:all\s+)?\d*\s*dlcs?\b|\ball\s+dlcs?\b", raw, re.I))
                display = lookup_title(raw)
                for match in re.finditer(r"\s*(?::|\s[-–—]\s)\s*", display):
                    prefix = display[:match.start()].strip()
                    if len(prefix) < 3:
                        continue
                    key = _provider_equivalent_title_key(prefix)
                    sigs = trusted.get(key) or set()
                    if len(sigs) == 1:
                        parent_hits.update(sigs)
            requires_existing = bool(rows) and all(
                bool(item.uris) and all(getattr(uri, "requires_existing_game", None) is True for uri in (item.uris or []))
                for item in rows
            )
            if dlc_packaging and len(parent_hits) == 1 and requires_existing:
                chosen = ("auxiliary", "trusted_parent_dlc_package")
                stats["sidecar_only"] += 1

        # For textual mod/auxiliary classification, require every row in the canonical
        # group to carry explicit evidence so a mixed base-game family never vanishes
        # from the actionable unmatched bucket.
        if chosen is None and classes and len(classes) == len(rows):
            unique_classes = {cls for cls, _ in classes}
            if len(unique_classes) == 1:
                chosen = classes[0]
        if not chosen:
            continue

        cls, reason = chosen
        stats["groups"] += 1
        stats[cls] += 1
        for item in rows:
            item.extra = dict(item.extra or {})
            item.extra["identity_class"] = cls
            item.extra["identity_class_reason"] = reason
            if cls == "composite":
                item.extra.setdefault("content_role", "composite")
                components = trusted_component_identities(_item_source_title(item))
                if len(components) >= 2:
                    item.extra["composite_components"] = components
            elif cls == "auxiliary":
                item.extra.setdefault("content_role", "auxiliary")
            elif cls == "mod":
                item.extra.setdefault("content_role", "community_mod")
            stats["items_tagged"] += 1
        if diagnostics is not None:
            try:
                diagnostics.emit(
                    "identity_residual_classification", status=cls, canonical_game_id=gid,
                    title=rows[0].title, reason=reason, releases=len(rows),
                )
            except Exception:
                pass
    return stats


def reconcile_local_identity_closure(
    items: list[CatalogItem], *, diagnostics=None, max_rounds: int = 4,
) -> dict[str, Any]:
    """Run the safe local identity passes to a fixed point.

    Provider enrichment can resolve one release, family consolidation can then expose a
    clean canonical title, and parent/alias attachment can create more trusted evidence.
    Older builds stopped after one pass, so those newly-safe identities were only reused
    on the *next* rebuild.  This helper repeats the exact/local passes until no item gains
    a core id and no canonical family changes, with a hard round cap.

    No network call or fuzzy threshold change happens here.  Existing core IDs are never
    overwritten by any constituent pass.
    """
    stats: dict[str, Any] = {
        "rounds": 0,
        "changed_rounds": 0,
        "core_items_before": 0,
        "core_items_after": 0,
        "core_items_gained": 0,
        "propagated_items": 0,
        "canonical_changes": 0,
        "per_round": [],
    }
    if not items:
        return stats

    def has_core(item: CatalogItem) -> bool:
        ids = strong_ids(item)
        return bool(ids.get("steam_appid") or ids.get("igdb_id"))

    stats["core_items_before"] = sum(1 for item in items if has_core(item))

    for round_no in range(max(1, int(max_rounds or 1))):
        core_before = sum(1 for item in items if has_core(item))

        sibling = reconcile_identity_siblings(items, diagnostics=diagnostics, max_rounds=4)
        if int(sibling.get("propagated_groups") or 0) or int(sibling.get("completed_groups") or 0):
            # Re-apply persisted rows so canonical identity metadata and IDs remain in
            # sync with the bindings the sibling pass just wrote.
            apply_identity_bindings(items)

        aliases = reconcile_igdb_alternative_names(items, diagnostics=diagnostics)
        families = reconcile_exact_lookup_families(items, diagnostics=diagnostics)
        parents = reconcile_safe_parent_content(items, diagnostics=diagnostics)

        core_after = sum(1 for item in items if has_core(item))
        gained = max(0, core_after - core_before)
        canonical_changes = int(families.get("items_recanonicalized") or 0)
        propagated = (
            int(sibling.get("propagated_items") or 0)
            + int(aliases.get("items_propagated") or 0)
            + int(families.get("items_propagated") or 0)
            + int(parents.get("items_propagated") or 0)
        )
        changed = bool(gained or propagated or canonical_changes)

        row = {
            "round": round_no + 1,
            "changed": changed,
            "core_items_gained": gained,
            "propagated_items": propagated,
            "canonical_changes": canonical_changes,
            "sibling": sibling,
            "aliases": aliases,
            "families": families,
            "parents": parents,
        }
        stats["per_round"].append(row)
        stats["rounds"] = round_no + 1
        stats["core_items_gained"] += gained
        stats["propagated_items"] += propagated
        stats["canonical_changes"] += canonical_changes
        if changed:
            stats["changed_rounds"] += 1
        else:
            break

    stats["core_items_after"] = sum(1 for item in items if has_core(item))
    return stats
