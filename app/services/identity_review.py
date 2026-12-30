from __future__ import annotations

import json
import threading
from typing import Any

from app import db
from app.catalog import sanitize_store_ids
from app.services.identity import _binding_row_key, normalized_title, lookup_title, _steam_app_rows
from app.paths import state_root

ROOT = state_root()
INDEX_PATH = ROOT / 'exports' / 'unified' / 'catalog.index.json'



_CORE_ID_FIELDS = ('steam_appid', 'igdb_id', 'gog_product_id', 'epic_id', 'pcgw_page_id', 'vndb_id', 'itchio_project')
_TRUSTED_AMBIGUITY_BASES = {
    'source_strong_id',
    'steam_global_exact_lookup_title',
    'steam_store_exact_search',
    'igdb_exact_lookup_title',
    'igdb_alternative_name_exact',
    'igdb_fallback_exact_title',
    'pcgw_exact_title',
    'exact_mod_parent_identity',
    'safe_parent_content_identity',
    'final_fixed_point_variant_exact_identity',
    'final_fixed_point_equiv_identity',
}
_TRUSTED_AMBIGUITY_NEUTRAL = {
    'igdb_steam_crosswalk', 'igdb_gog_crosswalk', 'igdb_epic_crosswalk',
    'steam_from_igdb',
}


def _binding_external_ids(binding: dict[str, Any] | None) -> dict[str, str]:
    if not isinstance(binding, dict):
        return {}
    raw = binding.get('external_ids_json') or binding.get('external_ids') or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = {}
    out = {str(k): str(v) for k, v in (raw.items() if isinstance(raw, dict) else []) if v not in (None, '')}
    for key in _CORE_ID_FIELDS:
        value = binding.get(key)
        if value not in (None, ''):
            out[key] = str(value)
    return sanitize_store_ids(out)


def deterministic_binding_resolves_ambiguity(
    binding: dict[str, Any] | None,
    *,
    id_candidates: dict[str, list[str] | set[str] | tuple[str, ...]] | None = None,
    source_ids: dict[str, Any] | None = None,
) -> bool:
    """Return True only when an old ambiguity flag is contradicted by exact evidence.

    Some catalog rows keep ``identity_ambiguous`` from an earlier provider pass even after
    a later exact/verified binding has selected one deterministic identity.  We can clear
    the *review status* safely when the binding is high-confidence, comes from an exact
    evidence family, and no source/canonical row advertises a conflicting ID.  This does
    not mutate IDs and deliberately refuses fuzzy/low-confidence methods.
    """
    if not isinstance(binding, dict) or bool(binding.get('locked')):
        return False
    try:
        confidence = float(binding.get('confidence') or 0)
    except (TypeError, ValueError):
        return False
    if confidence < 0.995:
        return False
    method = str(binding.get('match_method') or '').strip().lower()
    if not method:
        return False
    parts = [part.strip() for part in method.split('+') if part.strip()]
    if not parts:
        return False
    trusted_base = any(
        part in _TRUSTED_AMBIGUITY_BASES
        or part.startswith('verified_exact_')
        or part.startswith('verified_conditional_')
        for part in parts
    )
    if not trusted_base:
        return False
    for part in parts:
        if (
            part in _TRUSTED_AMBIGUITY_BASES
            or part in _TRUSTED_AMBIGUITY_NEUTRAL
            or part.startswith('verified_exact_')
            or part.startswith('verified_conditional_')
        ):
            continue
        return False

    binding_ids = _binding_external_ids(binding)
    core_binding = {k: v for k, v in binding_ids.items() if k in _CORE_ID_FIELDS and v}
    if not core_binding:
        return False

    candidates: dict[str, set[str]] = {}
    if isinstance(id_candidates, dict):
        for key, values in id_candidates.items():
            if key not in _CORE_ID_FIELDS:
                continue
            if isinstance(values, (list, tuple, set)):
                bucket = {str(v) for v in values if v not in (None, '')}
            elif values not in (None, ''):
                bucket = {str(values)}
            else:
                bucket = set()
            if bucket:
                candidates[key] = bucket
    if isinstance(source_ids, dict):
        for key, value in source_ids.items():
            if key in _CORE_ID_FIELDS and value not in (None, ''):
                candidates.setdefault(key, set()).add(str(value))

    for key, values in candidates.items():
        if len(values) > 1:
            return False
        only = next(iter(values)) if values else None
        if only and core_binding.get(key) and core_binding[key] != only:
            return False
    return True

DEFAULT_POLICY = {
    'enabled': True,
    'block_needs_review': True,
    'block_rejected': True,
    'block_unresolved': False,
    'min_auto_confidence': 0.99,
}


def policy() -> dict[str, Any]:
    raw = db.get_app_config('identity.review_policy', {}) or {}
    out = dict(DEFAULT_POLICY)
    out.update({k: raw[k] for k in DEFAULT_POLICY if k in raw})
    out['min_auto_confidence'] = max(0.0, min(1.0, float(out.get('min_auto_confidence', .99))))
    return out


def save_policy(payload: dict[str, Any]) -> dict[str, Any]:
    out = policy()
    for key in DEFAULT_POLICY:
        if key in payload:
            out[key] = payload[key]
    out['enabled'] = bool(out['enabled'])
    out['block_needs_review'] = bool(out['block_needs_review'])
    out['block_rejected'] = bool(out['block_rejected'])
    out['block_unresolved'] = bool(out['block_unresolved'])
    out['min_auto_confidence'] = max(0.0, min(1.0, float(out['min_auto_confidence'])))
    db.set_app_config('identity.review_policy', out)
    return out


def _load_games():
    """Games of the unified index, one at a time.

    0.1.395: the whole index used to be decoded at once. It is 463 MB in production
    (28 November 2026): +1 266 MiB and 17 s for the publication gate, at every new index
    version, from the Publication page and from each publication, although every game is
    classified alone and only its small review row is kept. The ``games`` array is now
    streamed, as the Identités page does since 0.1.356."""
    if not INDEX_PATH.exists():
        return
    stream = None
    try:
        from app.services.storefront import _iter_games_from_index
        stream = _iter_games_from_index(INDEX_PATH)
        first = next(stream, None)
    except Exception:
        stream = None  # minified or older layout: small files only, read them whole
    if stream is None:
        try:
            raw = json.loads(INDEX_PATH.read_text(encoding='utf-8'))
        except Exception:
            return
        for game in (raw.get('games') if isinstance(raw, dict) else None) or []:
            if isinstance(game, dict):
                yield game
        return
    if isinstance(first, dict):
        yield first
    for game in stream:
        if isinstance(game, dict):
            yield game


# 0.1.396: what a review row needs to be classified, merged with the other rows of its
# title, counted, filtered and sorted. Everything else of a game (its releases, languages,
# screenshots and description: 189 MiB of the production index, about 900 MiB once decoded)
# is only needed for the rows actually returned.
_LIGHT_KEYS = ('canonical_title', 'title', 'canonical_game_id', 'release_count', 'versions',
               'identity_ambiguous', 'ambiguous', 'external_ids', 'confidence', 'match_method')


class _IndexChanged(RuntimeError):
    """The index was replaced between two readings of the same request."""


def _classified_rows(reviews, bindings, cfg, *, light: bool = False, positions=None) -> list[dict[str, Any]]:
    """One review row per game of the index. An index that cannot be read to its end
    gives no row at all, as when it was decoded whole.

    ``light`` keeps only the fields the review needs and notes the position of each game;
    ``positions`` builds the complete rows of these positions only."""
    rows: list[dict[str, Any]] = []
    games = iter(_load_games())
    position = -1
    while True:
        try:
            game = next(games)
        except StopIteration:
            return rows
        except Exception:
            return []
        position += 1
        if positions is not None and position not in positions:
            continue
        if light:
            row = classify({key: game[key] for key in _LIGHT_KEYS if key in game}, reviews=reviews, bindings=bindings, cfg=cfg)
            row['_position'] = position
        else:
            row = classify(game, reviews=reviews, bindings=bindings, cfg=cfg)
            if positions is not None:
                row['_position'] = position
        rows.append(row)


def _light_review(reviews, bindings, cfg) -> tuple[list[dict[str, Any]], dict[str, list[int]]]:
    """Merged review rows without the heavy fields, and where the games of each row are."""
    raw = _classified_rows(reviews, bindings, cfg, light=True)
    where: dict[str, list[int]] = {}
    for row in raw:
        where.setdefault(str(row.get('binding_key') or ''), []).append(row.pop('_position'))
    return _coalesce_review_rows(raw), where


def _complete_rows(page: list[dict[str, Any]], where: dict[str, list[int]], reviews, bindings, cfg) -> list[dict[str, Any]]:
    """The rows of one page as they were always returned, read again from the index."""
    if not page:
        return []
    keys = [str(row.get('binding_key') or '') for row in page]
    wanted = {position: key for key in keys for position in where.get(key, ())}
    raw = _classified_rows(reviews, bindings, cfg, positions=wanted)
    if len(raw) != len(wanted) or any(str(row.get('binding_key') or '') != wanted.get(row.pop('_position')) for row in raw):
        raise _IndexChanged('the index changed while the page was read')
    complete = {str(row.get('binding_key') or ''): row for row in _coalesce_review_rows(raw)}
    rows = [complete[key] for key in keys if key in complete]
    if len(rows) != len(page) or any(a.get('review_status') != b.get('review_status') for a, b in zip(rows, page)):
        raise _IndexChanged('the index changed while the page was read')
    return rows


def _review_map() -> dict[str, dict[str, Any]]:
    return {str(x['binding_key']): x for x in db.list_identity_reviews()}


def _binding_map() -> dict[str, dict[str, Any]]:
    return {str(x['binding_key']): x for x in db.list_identity_bindings()}


def classify(game: dict[str, Any], *, reviews: dict[str, dict[str, Any]] | None = None,
             bindings: dict[str, dict[str, Any]] | None = None, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    reviews = reviews if reviews is not None else _review_map()
    bindings = bindings if bindings is not None else _binding_map()
    cfg = cfg or policy()
    title = str(game.get('canonical_title') or game.get('title') or '').strip()
    key = _binding_row_key(normalized_title(title))
    review = reviews.get(key) or {}
    binding = bindings.get(key) or {}
    source_ids = dict(game.get('external_ids') or {})
    ids = dict(source_ids)
    if binding.get('steam_appid'):
        ids['steam_appid'] = str(binding['steam_appid'])
    if binding.get('igdb_id'):
        ids['igdb_id'] = str(binding['igdb_id'])
    confidence = float(binding.get('confidence') if binding.get('confidence') is not None else game.get('confidence') or 0)
    method = str(binding.get('match_method') or game.get('match_method') or 'unknown')
    ambiguous = bool(game.get('identity_ambiguous') or game.get('ambiguous'))
    explicit = str(review.get('status') or '').strip().lower()
    locked = bool(binding.get('locked'))
    if explicit == 'rejected':
        status = 'rejected'
    elif locked:
        status = 'manual_lock'
    elif explicit == 'approved':
        status = 'approved'
    elif ambiguous:
        status = 'needs_review'
    elif not any(ids.get(k) for k in ('steam_appid','igdb_id','gog_product_id','epic_id','pcgw_page_id','vndb_id','itchio_project')):
        status = 'unresolved'
    elif confidence >= float(cfg['min_auto_confidence']):
        status = 'auto_validated'
    else:
        status = 'needs_review'
    return {
        **game,
        'binding_key': key,
        'review_status': status,
        'review_note': review.get('note') or '',
        'reviewed_at': review.get('reviewed_at'),
        'locked': locked,
        'confidence': confidence,
        'match_method': method,
        'external_ids': ids,
        'source_external_ids': source_ids,
        'lookup_title': lookup_title(title),
        '_review_explicit_status': explicit,
        '_review_binding_snapshot': dict(binding),
    }


def _coalesce_review_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One review row per canonical title/binding key.

    Conflicting source IDs can split one title into several canonical_game_id groups in
    the lightweight index. The review UI must still present a single actionable title
    with every candidate ID visible.
    """
    grouped: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = str(row.get('binding_key') or '')
        target = grouped.get(key)
        source_ids = dict(row.get('source_external_ids') or row.get('external_ids') or {})
        if target is None:
            target = dict(row)
            target['canonical_game_ids'] = [str(row.get('canonical_game_id'))] if row.get('canonical_game_id') else []
            target['id_candidates'] = {}
            grouped[key] = target
        else:
            target['release_count'] = int(target.get('release_count') or 0) + int(row.get('release_count') or 0)
            versions = list(target.get('versions') or [])
            for value in row.get('versions') or []:
                if value not in versions:
                    versions.append(value)
            target['versions'] = versions
            gid = str(row.get('canonical_game_id') or '')
            if gid and gid not in target['canonical_game_ids']:
                target['canonical_game_ids'].append(gid)
            target['identity_ambiguous'] = bool(target.get('identity_ambiguous') or row.get('identity_ambiguous'))
        for id_name, value in source_ids.items():
            if id_name not in {'steam_appid','igdb_id','gog_product_id','epic_id','pcgw_page_id','vndb_id','itchio_project'} or not str(value).strip():
                continue
            bucket = target['id_candidates'].setdefault(id_name, [])
            text = str(value)
            if text not in bucket:
                bucket.append(text)
    for row in grouped.values():
        for values in row.get('id_candidates', {}).values():
            values.sort()
        conflict = any(len(values) > 1 for values in row.get('id_candidates', {}).values())
        if conflict and not row.get('locked') and row.get('review_status') not in {'approved','rejected'}:
            row['review_status'] = 'needs_review'
            row['review_reason'] = 'conflicting_source_ids'
        elif (
            row.get('review_status') == 'needs_review'
            and not str(row.get('_review_explicit_status') or '').strip()
            and deterministic_binding_resolves_ambiguity(
                row.get('_review_binding_snapshot'), id_candidates=row.get('id_candidates') or {}
            )
        ):
            row['review_status'] = 'auto_validated'
            row['review_reason'] = 'stale_ambiguity_resolved_by_exact_binding'
        elif row.get('review_status') == 'needs_review':
            row['review_reason'] = 'explicit_or_provider_ambiguity' if str(row.get('_review_explicit_status') or '').strip() else 'provider_ambiguity_or_low_confidence'
        row.pop('_review_explicit_status', None)
        row.pop('_review_binding_snapshot', None)
    return list(grouped.values())


# v0.1.196: the publication gate (Publisher tab, every publish) only needs the status
# counts, but rebuilt every review row from the 50+ MiB index on each call (~0.5 s for
# 4 000 games). Counts are memoised on (index file version, identity DB token, policy):
# any binding/review write or index rebuild changes the key.
_SUMMARY_LOCK = threading.Lock()
_SUMMARY_CACHE: dict[str, Any] = {'key': None, 'summary': None}


def _summary_key(cfg: dict[str, Any]) -> tuple[Any, ...] | None:
    try:
        st = INDEX_PATH.stat()
        index_version: tuple[Any, ...] = (str(INDEX_PATH), int(st.st_size), int(st.st_mtime_ns), int(st.st_ino))
    except OSError:
        index_version = (str(INDEX_PATH), None)
    try:
        token = db.identity_state_version()
    except Exception:
        return None
    return (index_version, token, json.dumps(cfg, sort_keys=True, default=str))


def _counts(rows: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {x: 0 for x in ('auto_validated','approved','manual_lock','needs_review','unresolved','rejected')}
    for row in rows:
        counts[row['review_status']] = counts.get(row['review_status'], 0) + 1
    return {'total': len(rows), **counts}


def _remember_summary(summary_key, summary: dict[str, Any]) -> None:
    if summary_key is not None:
        with _SUMMARY_LOCK:
            _SUMMARY_CACHE.update({'key': summary_key, 'summary': dict(summary)})


def review_summary() -> dict[str, Any]:
    cfg = policy()
    key = _summary_key(cfg)
    with _SUMMARY_LOCK:
        if key is not None and _SUMMARY_CACHE.get('key') == key and isinstance(_SUMMARY_CACHE.get('summary'), dict):
            return dict(_SUMMARY_CACHE['summary'])
    # 0.1.396: the counts never needed the games themselves. The publication gate (page
    # Publication, every publication) kept every game of the index to count six statuses:
    # +934 MiB and 12,5 s in production on 0.1.395.
    rows, _where = _light_review(_review_map(), _binding_map(), cfg)
    summary = _counts(rows)
    _remember_summary(key, summary)
    return dict(summary)


def _select(rows: list[dict[str, Any]], q: str, status: str) -> list[dict[str, Any]]:
    needle = normalized_title(q) if q else ''
    if needle:
        rows = [x for x in rows if needle in normalized_title(str(x.get('canonical_title') or ''))]
    if status:
        rows = [x for x in rows if x.get('review_status') == status]
    rows = list(rows)
    rows.sort(key=lambda x: (0 if x['review_status'] in {'needs_review','rejected'} else 1, str(x.get('canonical_title') or '').casefold()))
    return rows


def review_catalog(*, q: str = '', status: str = '', limit: int = 200, offset: int = 0) -> dict[str, Any]:
    cfg = policy()
    limit = max(1, min(int(limit or 200), 1000)); offset = max(0, int(offset or 0))
    for _attempt in range(2):
        summary_key = _summary_key(cfg)
        reviews, bindings = _review_map(), _binding_map()
        all_rows, where = _light_review(reviews, bindings, cfg)
        rows = _select(all_rows, q, status)
        summary = _counts(all_rows)
        try:
            items = _complete_rows(rows[offset:offset+limit], where, reviews, bindings, cfg)
        except _IndexChanged:
            continue  # a rebuild replaced the index between the two readings: read it again
        _remember_summary(summary_key, summary)
        return {'summary': summary, 'policy': cfg, 'count': len(rows),
                'offset': offset, 'limit': limit, 'items': items}
    return _review_catalog_whole(q=q, status=status, limit=limit, offset=offset, cfg=cfg)


def _review_catalog_whole(*, q: str, status: str, limit: int, offset: int, cfg: dict[str, Any]) -> dict[str, Any]:
    """Every row complete in memory, as before 0.1.396: the reference the lighter path is
    tested against, and the last resort when the index keeps changing under the reader."""
    summary_key = _summary_key(cfg)
    all_rows = _coalesce_review_rows(_classified_rows(_review_map(), _binding_map(), cfg))
    rows = _select(all_rows, q, status)
    summary = _counts(all_rows)
    _remember_summary(summary_key, summary)
    return {'summary': summary, 'policy': cfg, 'count': len(rows),
            'offset': offset, 'limit': limit, 'items': rows[offset:offset+limit]}


def set_review(binding_key: str, status: str, note: str = '') -> dict[str, Any]:
    if status not in {'approved','rejected','clear'}:
        raise ValueError('status must be approved, rejected or clear')
    if status == 'clear':
        db.delete_identity_review(binding_key)
    else:
        db.upsert_identity_review(binding_key, status, note=note)
    return {'ok': True, 'binding_key': binding_key, 'status': status}


def publication_gate() -> dict[str, Any]:
    cfg = policy()
    s = review_summary()
    blockers = []
    if cfg['enabled']:
        if cfg['block_needs_review'] and s.get('needs_review', 0): blockers.append({'status':'needs_review','count':s['needs_review']})
        if cfg['block_rejected'] and s.get('rejected', 0): blockers.append({'status':'rejected','count':s['rejected']})
        if cfg['block_unresolved'] and s.get('unresolved', 0): blockers.append({'status':'unresolved','count':s['unresolved']})
    return {'ok': not blockers, 'enabled': bool(cfg['enabled']), 'blockers': blockers, 'summary': s, 'policy': cfg}


def steam_candidates(query: str, limit: int = 20) -> list[dict[str, Any]]:
    norm = normalized_title(query)
    if not norm:
        return []
    apps, source = _steam_app_rows(force_refresh=False)
    scored = []
    for row in apps or []:
        name = str(row.get('name') or '').strip()
        appid = row.get('appid')
        if not name or not appid: continue
        n = normalized_title(name)
        if norm == n: score = 0
        elif n.startswith(norm): score = 1
        elif norm in n: score = 2
        else: continue
        scored.append((score, abs(len(n)-len(norm)), name.casefold(), {'steam_appid': int(appid), 'name': name, 'source': source}))
    scored.sort(key=lambda x: x[:3])
    return [x[3] for x in scored[:max(1, min(int(limit or 20), 50))]]
