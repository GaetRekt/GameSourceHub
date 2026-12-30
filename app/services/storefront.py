"""Local, paginated catalogue discovery for GameDeck's future Store experience.

No player library is modified.  A small atomic SQLite snapshot is derived from the
*canonical games* in catalog.index.json, never from individual release rows.  API
reads remain local and do not fetch covers or third-party metadata.  v1 rankings are
metadata heuristics, NOT popularity telemetry or behavioural recommendations.
"""
from __future__ import annotations
from app.services.release_evidence import bonus_evidence

import datetime as dt
from contextlib import closing
from collections import OrderedDict
from copy import deepcopy
from functools import wraps
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time
import unicodedata
from typing import Any, Iterable, Iterator
from urllib.parse import parse_qsl, quote, urlsplit, urlencode

from app.services.provider_certification import decorate as certify_provider,certificate as provider_certificate
from app.services import execution_context as execution
from app.services import launch_dates
from app.paths import state_root
from app.services.cover_selection import select_cover, cover_dimensions as _cover_dimensions
from app.services.discovery_errors import DiscoveryIndexError

SCHEMA = 'gamesourcehub-storefront-v1'
CONTRACT_VERSION = 1
# Internal DB format only; public API schema/contract stays v1.
_SNAPSHOT_VERSION = '18'  # 0.1.439: execution contexts with the platforms sources declare for their files (RuTracker); 0.1.431: release freshness (last source date, dotted version label); 0.1.418: « files » tags (systems the release files are for); 0.1.417: launch_date column (IGDB launch date) for recent releases; 0.1.391: Microsoft Store GDK editions kept off GameDeck; 0.1.385: Game PC ISO installers and declared PC ports of console games in executionContext
_LOCK = threading.RLock()
# Shared across requests, but bounded and isolated from response mutations. The
# key contains the SQLite snapshot stamp, root path and local date so a catalogue
# rebuild, a test root switch or a new release day cannot serve stale browse data.
_BROWSE_CACHE_LOCK = threading.RLock()
_BROWSE_CACHE: OrderedDict[tuple, dict[str, Any]] = OrderedDict()
_BROWSE_CACHE_MAX = 32
# One producer per cold cache key; readers of unrelated keys remain concurrent.
_BROWSE_INFLIGHT: dict[tuple, threading.Event] = {}


def _cached_browse(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        ensure_ready()
        snapshot = _path()
        try:
            stat = snapshot.stat()
            key = (fn.__name__, str(snapshot), stat.st_mtime_ns, stat.st_size,
                   dt.date.today().isoformat(), execution.scope(), args, tuple(sorted(kwargs.items())))
        except OSError:
            return fn(*args, **kwargs)

        # The first request computes the value. Other requests for the same
        # snapshot and parameters wait instead of repeating costly SQLite
        # queries. The lock is *never* held while executing the query.
        while True:
            with _BROWSE_CACHE_LOCK:
                cached = _BROWSE_CACHE.get(key)
                if cached is not None:
                    _BROWSE_CACHE.move_to_end(key)
                    return deepcopy(cached)
                pending = _BROWSE_INFLIGHT.get(key)
                if pending is None:
                    pending = threading.Event()
                    _BROWSE_INFLIGHT[key] = pending
                    break
            pending.wait()
            # A failed producer does not poison the key: another caller may
            # attempt it. Avoid returning the old snapshot if a rebuild ran.
            try:
                new_stat = snapshot.stat()
                if (new_stat.st_mtime_ns, new_stat.st_size) != (stat.st_mtime_ns, stat.st_size):
                    return wrapped(*args, **kwargs)
            except OSError:
                return fn(*args, **kwargs)

        try:
            result = fn(*args, **kwargs)
            # If publication replaced the snapshot during computation, do not
            # cache the result under the previous revision.
            try:
                after = snapshot.stat()
                unchanged = (after.st_mtime_ns, after.st_size) == (stat.st_mtime_ns, stat.st_size)
            except OSError:
                unchanged = False
            if unchanged:
                with _BROWSE_CACHE_LOCK:
                    _BROWSE_CACHE[key] = deepcopy(result)
                    _BROWSE_CACHE.move_to_end(key)
                    while len(_BROWSE_CACHE) > _BROWSE_CACHE_MAX:
                        _BROWSE_CACHE.popitem(last=False)
            return result
        finally:
            # Wake blocked readers also on exception; never leave a stuck key.
            with _BROWSE_CACHE_LOCK:
                if _BROWSE_INFLIGHT.get(key) is pending:
                    del _BROWSE_INFLIGHT[key]
                    pending.set()
    return wrapped


_MAX_GAME_BYTES = 4 * 1024 * 1024
_SORT = {
    'recommended': 'g.score DESC, g.title COLLATE NOCASE, g.game_id',
    'top_rated': 'g.rating DESC, g.score DESC, g.title COLLATE NOCASE, g.game_id',
    'recently_added': 'g.added_at DESC, g.score DESC, g.game_id',
    # 0.1.417: game launch date (IGDB), see launch_dates; released games first.
    'new_releases': "g.launch_date > date('now'), g.launch_date DESC, g.score DESC, g.game_id",
    'alphabetical': 'g.title COLLATE NOCASE, g.game_id',
}
# v0.1.218: names sent by GameDeck rc421–rc441 (every one was a HTTP 400 before).
_SORT_ALIASES = {
    'recent': 'recently_added', 'updated': 'recently_added', 'newest': 'new_releases',
    'popular': 'recommended', 'relevance': 'recommended', 'rating': 'top_rated',
    'title': 'alphabetical',
}
_BASE_EXCLUDE = ('mod', 'auxiliary', 'composite')
# 0.1.418: systems a game's copies are for (``payload_platforms`` of its releases), as
# « files » tags: a game with a Linux copy, not a game IGDB lists on Linux.
_FILES_LABELS = {'windows': 'Windows', 'linux': 'Linux', 'macos': 'macOS'}
_TAG_KINDS = ('genre', 'theme', 'mode', 'platform', 'source', 'files')


def files_platform(value: Any) -> str:
    """Tag label for a ``files_platform`` filter (``linux`` or ``Linux``), or ``''``."""
    key = str(value or '').strip().casefold()
    return _FILES_LABELS.get(key) or next((label for label in _FILES_LABELS.values() if label.casefold() == key), '')


def _release_files(row: dict[str, Any]) -> list[str]:
    from app.services.version_evidence import payload_platforms
    declared = row.get('payload_platforms')
    values = declared if isinstance(declared, list) else payload_platforms(row)
    return [str(v) for v in values if str(v) in _FILES_LABELS]


def _path() -> Path:
    return state_root() / 'data' / 'discovery' / 'storefront.sqlite3'


def _index_path() -> Path:
    return state_root() / 'exports' / 'unified' / 'catalog.index.json'


def _fingerprint(path: Path) -> str:
    st = path.stat()
    return f'{st.st_mtime_ns}:{st.st_size}'


def _search(value: Any) -> str:
    raw = unicodedata.normalize('NFKD', str(value or '').casefold())
    return ' '.join(''.join(c for c in raw if not unicodedata.combining(c)).split())[:300]


def _text(value: Any, size: int = 256) -> str:
    return str(value or '').strip()[:size]


def _date(value: Any) -> str:
    raw = _text(value, 40)[:10]
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', raw):
        return ''
    try:
        date = dt.date.fromisoformat(raw)
        # Do not feature implausible future dates as new releases.
        return raw if dt.date(1970, 1, 1) <= date <= dt.date.today() + dt.timedelta(days=370) else ''
    except ValueError:
        return ''


def _seen_date(value: Any) -> str:
    # The date of first publication on GameSourceHub cannot be in the future.
    # Keep future game release dates separately for forthcoming-games filters.
    date = _date(value)
    return date if date and date <= dt.date.today().isoformat() else ''


def _strings(values: Any, limit: int = 12) -> list[str]:
    if not isinstance(values, (list, tuple)):
        return []
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        # Some providers use {"name": "Adventure"} rather than a bare string.
        # Never publish a Python dict's repr as a navigable category label.
        if isinstance(value, dict):
            value = value.get('name') or value.get('label') or ''
        elif not isinstance(value, str):
            continue
        s = _text(value, 96)
        if s and s.casefold() not in seen:
            result.append(s)
            seen.add(s.casefold())
        if len(result) >= limit:
            break
    return result


_NON_GENRE_TAGS = frozenset({
    'officialservers', 'unofficialservers', 'full version pre-installed game',
    '3d', '2d', 'controller', 'first-person', 'third-person',
})
_GENRE_ALIASES = {
    'role-playing (rpg)': 'RPG', 'role-playing': 'RPG',
    'simulator': 'Simulation', 'adventures': 'Adventure',
}


def _discovery_genres(value: Any) -> list[str]:
    """Curate storefront genre labels only, leaving original catalog data intact."""
    results: list[str] = []
    seen: set[str] = set()
    # Filter *before* the final limit so early SEO tags cannot crowd real genres.
    for name in _strings(value, limit=64):
        key = name.casefold()
        if key in _NON_GENRE_TAGS:
            continue
        clean = _GENRE_ALIASES.get(key, name)
        if clean.casefold() in seen:
            continue
        results.append(clean)
        seen.add(clean.casefold())
        if len(results) >= 12:
            break
    return results


def _play_flags(game: dict[str, Any], modes: list[str]) -> tuple[bool, bool, bool]:
    """Merge explicit mode evidence without assuming split-screen implies co-op."""
    labels = {x.casefold() for x in modes}
    details = game.get('multiplayer_details') if isinstance(game.get('multiplayer_details'), dict) else {}
    platform_details = details.get('platforms') if isinstance(details.get('platforms'), list) else []
    rows = [details] + [row for row in platform_details if isinstance(row, dict)]
    split_screen = 'split screen' in labels or any(row.get('splitscreen') is True for row in rows)
    coop = game.get('coop') is True or bool(labels & {'co-operative', 'cooperative', 'co-op'}) or any(
        row.get(flag) is True for row in rows for flag in ('onlinecoop', 'offlinecoop', 'lancoop', 'campaigncoop'))
    multi = game.get('multiplayer') is True or coop or split_screen or 'multiplayer' in labels
    return coop, multi, split_screen


_INTERNAL_HOST_SUFFIXES = (
    '.local', '.localdomain', '.lan', '.home', '.home.arpa', '.internal',
    '.intranet', '.corp', '.private', '.localhost',
)


def _public_media_origin(host: str) -> bool:
    """Cheap syntactic-only check; no networking or scraper imports in store build.

    The mediaService independently enforces its full allowlist and DNS checks on
    every actual fetch. This is only for refusing unsafe URLs in the discovery
    JSON, and avoids importing the heavy resolver/scraper tree for 14k cards.
    """
    host = host.casefold().rstrip('.')
    if not host or host in {'localhost', 'localhost.localdomain'}:
        return False
    if '.' not in host and ':' not in host:
        return False
    if any(host.endswith(suffix) for suffix in _INTERNAL_HOST_SUFFIXES):
        return False
    try:
        addr = ipaddress.ip_address(host.strip('[]'))
    except ValueError:
        return True
    mapped = getattr(addr, 'ipv4_mapped', None)
    if mapped is not None:
        addr = mapped
    return bool(addr.is_global) and not addr.is_multicast


def _media_asset_path(url: str) -> str | None:
    return '/api/media/assets/' + hashlib.sha256(url.encode('utf-8')).hexdigest() if url else None


_SENSITIVE_MEDIA_QUERY_KEYS = frozenset({
    'token', 'access_token', 'refresh_token', 'auth', 'authorization',
    'password', 'passwd', 'secret', 'signature', 'sig', 'key', 'api_key',
    'awsaccesskeyid', 'x-amz-signature', 'x-amz-credential',
    'x-amz-security-token', 'x-goog-signature', 'x-goog-credential',
})


def _art_url(value: Any, *, expose: bool = True) -> str:
    if isinstance(value, dict):
        value = value.get('url') or value.get('src') or ''
    raw = _text(value, 2048)
    try:
        parts = urlsplit(raw)
        if parts.scheme.lower() in {'https', 'http'} and parts.hostname and not parts.username and not parts.password:
            # Match the registry's public-origin policy, never hand the consumer
            # a private/loopback media URL from untrusted scraped metadata.
            if _public_media_origin(parts.hostname) and not parts.fragment:
                # Signed CDN URLs can still be used by the server-side registry.
                # Never leak their tokens into PUBLIC /api/discovery card JSON.
                if expose and any(key.casefold() in _SENSITIVE_MEDIA_QUERY_KEYS
                                  for key, _ in parse_qsl(parts.query, keep_blank_values=True)):
                    return ''
                return raw
    except ValueError:
        pass
    return ''


def _number(value: Any) -> float:
    try:
        f = float(value)
        return f if math.isfinite(f) else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _quality_score(game: dict[str, Any], rating: float, sources: int, has_cover: bool) -> float:
    # Deterministic editorial ordering, *not* measured downloads/Steam popularity.
    raw_votes = max(_number(game.get('total_rating_count')),
                    _number(game.get('rating_count')),
                    _number(game.get('aggregated_rating_count')))
    confidence = min(1.0, math.log1p(raw_votes) / math.log1p(150)) if raw_votes else 0.25
    rating_part = min(100.0, max(0.0, rating)) * confidence
    return round(rating_part * 0.76 + min(sources, 6) * 2.0 + (5 if has_cover else 0)
                 + min(max(0, int(_number(game.get('release_count')))), 8) * 0.25, 3)


def _card_from_game(game: dict[str, Any], *, cover_dimensions=None, runtime_context=None) -> tuple[tuple, list[tuple[str, str, str]]]:
    gid = _text(game.get('canonical_game_id'), 256)
    if not gid:
        raise ValueError('game without canonical_game_id')
    title = _text(game.get('display_title') or game.get('canonical_title'), 320) or gid
    genres = _discovery_genres(game.get('genres'))
    themes = _strings(game.get('themes'))
    modes = _strings(game.get('game_modes'))
    coop, multiplayer, split_screen = _play_flags(game, modes)
    if split_screen and not any(label.casefold() == 'split screen' for label in modes):
        modes.append('Split screen')
    platforms = _strings(game.get('platforms'))
    releases = game.get('releases') if isinstance(game.get('releases'), list) else []
    sources = sorted({s for row in releases if isinstance(row, dict)
                      if (s := _text(row.get('source'), 80))})
    # source_added_at describes appearance in GameSource, release_date = game launch.
    added = max((_seen_date(row.get('source_added_at') or row.get('published_at'))
                 for row in releases if isinstance(row, dict)), default='')
    # 0.1.417: the IGDB launch date of the game wins. Without it, the earliest date a
    # source declares (before: the latest, which let a site's post date pass for a launch).
    launch = launch_dates.valid(game.get('launch_date'))
    dates = [_date(game.get('release_date'))]
    dates.extend(_date(row.get('release_date')) for row in releases if isinstance(row, dict))
    dates = [date for date in dates if date]
    released = launch or min(dates, default='')
    artwork = game.get('artwork') if isinstance(game.get('artwork'), dict) else {}
    extra = game.get('extra') if isinstance(game.get('extra'), dict) else {}
    # An explicit Identity/admin image choice keeps precedence. Automatic source
    # thumbnails, often Steam headers or article banners, do not outrank IGDB covers.
    candidates = {key: _art_url(artwork.get(key), expose=False) for key in ('cover', 'igdb_cover')}
    registered_cover = select_cover(candidates, manual=bool(extra.get('catalog_admin_override')),
                                    dimensions=cover_dimensions)
    cover = _art_url(registered_cover)
    background = _art_url(artwork.get('background') or artwork.get('hero') or artwork.get('header'))
    registered_background = _art_url(artwork.get('background') or artwork.get('hero'), expose=False)
    cover_path = _media_asset_path(registered_cover)
    background_path = _media_asset_path(registered_background)
    if not cover and isinstance(game.get('artworks'), list):
        # Do not guess a landscape image is a portrait cover.
        cover = ''
    rating = max(_number(game.get('total_rating')),
                 _number(game.get('rating')),
                 _number(game.get('aggregated_rating')))
    if 0.0 < rating <= 10.0:
        rating *= 10.0
    if rating < 0 or rating > 100:
        rating = 0.0
    source_count = len(sources)
    files = [name for name in _FILES_LABELS if any(name in _release_files(row) for row in releases if isinstance(row, dict))]
    card = {
        'canonical_game_id': gid, 'title': title, 'display_title': title,
        'genres': genres, 'themes': themes, 'game_modes': modes, 'platforms': platforms,
        'sources': sources, 'source_count': source_count,
        'release_count': max(0, int(_number(game.get('release_count') if game.get('release_count') is not None else len(releases)))),
        'coop': coop, 'multiplayer': multiplayer, 'split_screen': split_screen,
        'rating': round(rating, 1) if rating else None,
        'release_date': released or None, 'added_at': added or None,
        'launch_date': launch or None,
        # 0.1.418: systems the game's copies are for (from its releases' files).
        'files_platforms': files, 'linux_files': 'linux' in files,
        'release_date_provenance': (launch_dates.PC_PROVENANCE if launch
                                    else launch_dates.SOURCE_PROVENANCE if released else None),
        'artwork': {'cover': cover or None, 'background': background or None},
        'media_game_path': '/api/media/games/' + quote(gid, safe=''),
        'media_cover_path': cover_path, 'media_background_path': background_path,
        'identity_class': _text(game.get('identity_class'), 40) or None,
        'steam_appid': game.get('steam_appid'),
        'igdb_id': game.get('igdb_id'),
        'rating_count': max(0, int(_number(game.get('total_rating_count') or game.get('rating_count')))),
        'detailPath': '/api/discovery/games/' + quote(gid, safe=''),
        'releasesPath': '/api/discovery/games/' + quote(gid, safe='') + '/releases',
        'availability': {'state': 'listed' if releases else 'metadata_only',
                         'hasReleaseCandidates': any(isinstance(r, dict) and _number(r.get('uri_count')) > 0 for r in releases),
                         'downloadReadinessChecked': False},
    }
    card['executionContext']=execution.aggregate(game,runtime_context)
    card['game_platforms']=card['executionContext']['gamePlatforms']
    score = _quality_score(game, rating, source_count, bool(cover))
    tags = {(kind, label.casefold(), label) for kind, values in (
        ('genre', genres), ('theme', themes), ('mode', modes),
        ('platform', platforms), ('source', sources),
        ('files', [_FILES_LABELS[name] for name in files])) for label in values}
    return ((gid, title, _search(title), added, released, launch, rating, score,
             int(card['coop']), int(card['multiplayer']), card['identity_class'] or '',
             json.dumps(card, ensure_ascii=False, separators=(',', ':'))),
            [(gid, kind, label) for kind, _folded, label in sorted(tags)])


# This metadata is copied only from the published canonical index: no network
# enrichment, no local Steam library, and never a scraped download URL/token.
# GameDeck can request up to 100 known identities after opening a set of cards
# instead of issuing one IGDB/PCGamingWiki request per title.
_METADATA_ID_FIELDS = ('steam_appid', 'igdb_id', 'pcgw_page_id', 'gog_product_id', 'vndb_id')
_METADATA_ALIAS_PREFIXES = {
    'steam_appid': 'steam', 'igdb_id': 'igdb', 'pcgw_page_id': 'pcgw',
    'gog_product_id': 'gog', 'vndb_id': 'vndb',
}


def _provider_id(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    raw = str(value).strip()
    return raw if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}', raw) else None


def _metadata_from_game(game: dict[str, Any], card: dict[str, Any]) -> tuple[str, list[str]]:
    ext = game.get('external_ids') if isinstance(game.get('external_ids'), dict) else {}
    ids: dict[str, str] = {}
    for field in _METADATA_ID_FIELDS:
        candidate = game.get(field) or ext.get(field)
        if field == 'gog_product_id':
            candidate = candidate or game.get('gog_id') or ext.get('gog_id')
        parsed = _provider_id(candidate)
        if parsed:
            ids[field] = parsed
    gid = card['canonical_game_id']
    # Prefer canonical descriptions carried by the compact index. Never fetch
    # providers synchronously while GameDeck navigates a game card.
    extra = game.get('extra') if isinstance(game.get('extra'), dict) else {}
    description = next((v.strip() for v in (game.get('description'), game.get('summary'),
                       extra.get('description'), extra.get('summary'))
                       if isinstance(v, str) and v.strip()), '')[:6000]
    aliases = [gid]
    aliases.extend('pc:' + _METADATA_ALIAS_PREFIXES[key] + ':' + value for key, value in ids.items())
    # 0.1.420: canonical IDs of games joined into this one keep opening it.
    aliases.extend(str(x) for x in (game.get('merged_game_ids') or []) if isinstance(x, str) and x.startswith('pc:'))
    # Keep the original canonical record as the authority. In case two games
    # claim one provider ID, the lookup must fail closed rather than cross-link.
    details = {
        'canonical_game_id': gid,
        'executionContext':card.get('executionContext'), 'game_platforms':card.get('game_platforms'),
        'display_title': card['display_title'],
        'description': description or None,
        'external_ids': ids,
        'genres': card['genres'], 'themes': card['themes'],
        'game_modes': card['game_modes'], 'platforms': card['platforms'],
        'developers': _strings(game.get('developers'), 8),
        'publishers': _strings(game.get('publishers'), 8),
        'franchises': _strings(game.get('franchises'), 8),
        'collections': _strings(game.get('collections'), 8),
        'player_perspectives': _strings(game.get('player_perspectives'), 8),
        'alternative_names': _strings(game.get('alternative_names'), 8),
        'coop': card['coop'], 'multiplayer': card['multiplayer'],
        'split_screen': card['split_screen'],
        'coop_slots': game.get('coop_slots') if isinstance(game.get('coop_slots'), int) and not isinstance(game.get('coop_slots'), bool) else None,
        'multi_slots': game.get('multi_slots') if isinstance(game.get('multi_slots'), int) and not isinstance(game.get('multi_slots'), bool) else None,
        'release_date': card['release_date'],
        'rating': card['rating'],
        'rating_count': card['rating_count'],
        'screenshots': [url for raw in (game.get('screenshots') or [])[:12] if (url := _art_url(raw))] if isinstance(game.get('screenshots'), list) else [],
        'videos': [{'video_id': row['video_id'], 'name': _text(row.get('name'), 160)}
                   for row in (game.get('videos') or [])[:8] if isinstance(row, dict)
                   and isinstance(row.get('video_id'), str) and re.fullmatch(r'[A-Za-z0-9_-]{11}', row['video_id'])] if isinstance(game.get('videos'), list) else [],
        'language_supports': [{'language': _text(row.get('language'), 80), 'support_type': _text(row.get('support_type'), 80), 'locale': _text(row.get('locale'), 24)}
                              for row in (game.get('language_supports') or [])[:64] if isinstance(row, dict)] if isinstance(game.get('language_supports'), list) else [],
        'release_count': card['release_count'],
        'sources': card['sources'],
        'latest_version': _text(game.get('latest_version'), 96) or None,
        'media_cover_path': card['media_cover_path'],
        'media_background_path': card['media_background_path'],
        'media_game_path': card['media_game_path'],
        # No claim of provider calls: only says whether the published index
        # already contains the corresponding identifiers/metadata.
        'metadata_source': 'gamesourcehub-canonical-index',
        'needs_library_import': False,
    }
    return json.dumps(details, ensure_ascii=False, separators=(',', ':')), list(dict.fromkeys(aliases))


# Bounded per-game detail: the publication index already has these values.
# Keep source URLs, tokens, mirrors, and raw release metadata out of public discovery.
def _detail_from_game(game: dict[str, Any], card: dict[str, Any], metadata_wire: str) -> str:
    source_rows = game.get('releases') if isinstance(game.get('releases'), list) else []
    releases: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    truncated = False
    for entry_index, entry in enumerate(source_rows):
        if not isinstance(entry, dict):
            continue
        source = _text(entry.get('source'), 80)
        version = _text(entry.get('version') or entry.get('build'), 96)
        title = _text(entry.get('title'), 220)
        key = (source, version, title)
        if key in seen:
            continue
        seen.add(key)
        releases.append({
            'source': source or None, 'title': title or None,
            'version': version or None,
            'size_bytes': entry.get('size_bytes') if isinstance(entry.get('size_bytes'), int) and 0 <= entry['size_bytes'] <= 10**15 else None,
            'date': _date(entry.get('source_added_at') or entry.get('published_at') or entry.get('date')) or None,
            'release_id': _text(entry.get('release_id'), 128) or None,
            'content_kind': _text(entry.get('content_kind'), 48) or None,
            'content_role': _text(entry.get('content_role'), 48) or None,
            'uri_count': max(0, min(10000, entry.get('uri_count'))) if isinstance(entry.get('uri_count'), int) else 0,
            'requires_base_game': entry.get('requires_base_game') is True,
            'includes_base_game': entry.get('includes_base_game') is True,
            'hypervisor_required': entry.get('hypervisor_required') is True,
            'languages': _strings(entry.get('languages'), 12),
        })
        if len(releases) >= 48:
            # Preserve truncation even when later source rows are duplicates.
            truncated = any(
                isinstance(rest, dict) and (
                    _text(rest.get('source'), 80),
                    _text(rest.get('version') or rest.get('build'), 96),
                    _text(rest.get('title'), 220),
                ) not in seen for rest in source_rows[entry_index + 1:]
            )
            break
    details = json.loads(metadata_wire)
    return json.dumps({
        'schema': SCHEMA, 'contractVersion': CONTRACT_VERSION,
        'canonical_game_id': card['canonical_game_id'], 'card': card,
        'metadata': details, 'releases': releases,
        'releasesTruncated': truncated,
        'media_game_path': card['media_game_path'],
        'requiresLibraryImport': False, 'downloadLinksIncluded': False,
    }, ensure_ascii=False, separators=(',', ':'))


_SCHEMA_SQL = '''
CREATE TABLE games (
    game_id TEXT PRIMARY KEY, title TEXT NOT NULL, search_title TEXT NOT NULL,
    added_at TEXT NOT NULL, release_date TEXT NOT NULL, launch_date TEXT NOT NULL, rating REAL NOT NULL,
    score REAL NOT NULL, coop INTEGER NOT NULL, multiplayer INTEGER NOT NULL,
    identity_class TEXT NOT NULL, card TEXT NOT NULL
);
CREATE TABLE tags (
    game_id TEXT NOT NULL, kind TEXT NOT NULL, label TEXT NOT NULL COLLATE NOCASE,
    PRIMARY KEY (game_id, kind, label)
) WITHOUT ROWID;
CREATE INDEX idx_tags_filter ON tags(kind, label, game_id);
CREATE INDEX idx_tags_game ON tags(game_id, kind, label);
CREATE INDEX idx_games_added ON games(added_at DESC, game_id);
CREATE INDEX idx_games_release ON games(release_date DESC, game_id);
CREATE INDEX idx_games_launch ON games(launch_date DESC, game_id);
CREATE INDEX idx_games_rating ON games(rating DESC, game_id);
CREATE INDEX idx_games_score ON games(score DESC, game_id);
CREATE INDEX idx_games_pc_execution ON games(COALESCE(json_extract(card,'$.executionContext.pcReleaseCount'),0));
CREATE INDEX idx_games_console_execution ON games(COALESCE(json_extract(card,'$.executionContext.consoleReleaseCount'),0));
CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE game_metadata (game_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE game_details (game_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE game_releases (game_id TEXT NOT NULL, ordinal INTEGER NOT NULL, release_id TEXT, payload TEXT NOT NULL,
    PRIMARY KEY(game_id, ordinal));
CREATE INDEX idx_releases_id ON game_releases(release_id);
CREATE INDEX idx_releases_execution ON game_releases(json_extract(payload,'$.executionContext.recommendedClient'),game_id);
CREATE TABLE game_aliases (
    alias_id TEXT NOT NULL, game_id TEXT NOT NULL,
    PRIMARY KEY(alias_id, game_id)
) WITHOUT ROWID;
CREATE INDEX idx_game_aliases_game ON game_aliases(game_id);
'''


def rebuild(games: Iterable[dict[str, Any]], *, index_path: Path | None = None, fingerprint: str | None = None) -> dict[str, Any]:
    """Publish a fully built, fsynced SQLite DB by atomic replace; readers see old or new.

    ``fingerprint`` (0.1.445): the fingerprint of the index about to be renamed into
    ``index_path``, when the snapshot is built before that rename."""
    target = _path()
    index_path = index_path or _index_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    # Record the source revision *before* consuming the generator. If another
    # process replaces the index while we read it, the snapshot stays marked
    # stale and the next request rebuilds instead of accepting mixed revisions.
    if fingerprint is None:
        fingerprint = _source_fingerprint(index_path) if index_path.is_file() else ''
    build_started = time.monotonic()
    with _LOCK:
        fd, name = tempfile.mkstemp(prefix='storefront-', suffix='.sqlite3', dir=target.parent)
        os.close(fd)
        temp = Path(name)
        con: sqlite3.Connection | None = None
        try:
            con = sqlite3.connect(str(temp), timeout=30)
            con.execute('PRAGMA temp_store=MEMORY')
            con.executescript(_SCHEMA_SQL)
            # In rare index corruption or identity merge races a canonical ID can
            # occur more than once. Last record wins, including ALL its tags.
            # Keep only 250 pending cards to preserve the streaming RAM budget.
            pending: dict[str, tuple[tuple, list[tuple[str, str, str]], str, list[str], str]] = {}
            processed = 0

            def flush() -> None:
                if not pending:
                    return
                # SQLite replaces the game row but does not cascade deletions of
                # its old tag set. Remove stale tags before inserting replacements.
                con.executemany('DELETE FROM tags WHERE game_id=?', ((gid,) for gid in pending))
                con.executemany('DELETE FROM game_aliases WHERE game_id=?', ((gid,) for gid in pending))
                con.executemany('INSERT OR REPLACE INTO games VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                                (entry[0] for entry in pending.values()))
                con.executemany('INSERT OR IGNORE INTO tags VALUES(?,?,?)',
                                (tag for _, tags, _, _, _ in pending.values() for tag in tags))
                con.executemany('INSERT OR REPLACE INTO game_metadata VALUES(?,?)',
                                ((gid, entry[2]) for gid, entry in pending.items()))
                con.executemany('INSERT OR REPLACE INTO game_details VALUES(?,?)',
                                ((gid, entry[4]) for gid, entry in pending.items()))
                con.executemany('INSERT OR IGNORE INTO game_aliases VALUES(?,?)',
                                ((alias, gid) for gid, entry in pending.items() for alias in entry[3]))
                pending.clear()

            runtime_context=execution.build_context()
            with _cover_dimensions() as dimensions:
                from app.services.release_identity_review import reviewed_games
                for game in reviewed_games(games):
                    # 0.1.445: aggregate() stores the contract of every release of the game it
                    # classifies, and each one is read only by that game's loop below. Kept
                    # until the end, the 126,000 contracts added about 200 MiB at the peak.
                    runtime_context[2].clear()
                    if not isinstance(game, dict):
                        continue
                    try:
                        card, tags = _card_from_game(game, cover_dimensions=dimensions,runtime_context=runtime_context)
                    except (ValueError, TypeError):
                        continue
                    card_data = json.loads(card[-1])
                    detail, aliases = _metadata_from_game(game, card_data)
                    detailed = _detail_from_game(game, card_data, detail)
                    con.execute('DELETE FROM game_releases WHERE game_id=?', (card[0],))
                    source_releases = game.get('releases') if isinstance(game.get('releases'), list) else []
                    for ordinal, release in enumerate(source_releases[:2000]):
                        if isinstance(release, dict):
                            summary = _release_summary(release)
                            if release.get('identityCorrection'):summary['identityCorrection']=release['identityCorrection']
                            summary['executionContext']=runtime_context[2].get(release.get('release_id')) or execution.classify(release)
                            con.execute('INSERT INTO game_releases VALUES(?,?,?,?)',
                                (card[0], ordinal, summary['release_id'], json.dumps(summary, ensure_ascii=False)))
                    pending[card[0]] = (card, tags, detail, aliases, detailed)
                    processed += 1
                    if len(pending) >= 250:
                        flush()
                flush()
            runtime_context = None
            # Count the distinct canonical IDs, not raw source rows.
            seen = int(con.execute('SELECT COUNT(*) FROM games').fetchone()[0])
            # Precompute facet coverage once at snapshot creation, never with a
            # 30k-game join on every GameDeck capabilities handshake.
            tag_counts = {row[0]: (int(row[1]), int(row[2])) for row in con.execute(
                "SELECT t.kind, COUNT(DISTINCT t.game_id), COUNT(DISTINCT t.label) "
                "FROM tags t JOIN games g ON g.game_id=t.game_id "
                "WHERE g.identity_class NOT IN ('mod','auxiliary','composite') GROUP BY t.kind"
            )}
            eligible = int(con.execute(
                "SELECT COUNT(*) FROM games WHERE identity_class NOT IN ('mod','auxiliary','composite')"
            ).fetchone()[0])
            # One-time coverage accounting during the snapshot build, not per
            # capabilities request. Count only eligible games with descriptions.
            described = int(con.execute("SELECT COUNT(*) FROM game_metadata m JOIN games g ON g.game_id=m.game_id "
                "WHERE g.identity_class NOT IN ('mod','auxiliary','composite') "
                "AND json_extract(m.payload, '$.description') IS NOT NULL").fetchone()[0])
            # 0.1.417: an index written before launch dates existed has none at all; until
            # the next catalogue rebuild, recent releases keep the earlier release dates
            # (stated in the capabilities) instead of an empty list.
            launch_count = int(con.execute("SELECT COUNT(*) FROM games WHERE launch_date != ''").fetchone()[0])
            launch_basis = launch_dates.PC_PROVENANCE if launch_count else 'legacy_release_date'
            if not launch_count:
                con.execute('UPDATE games SET launch_date=release_date')
            metadata_rows = [
                ('launch_date_count', str(launch_count)), ('launch_date_basis', launch_basis),
                ('schema', SCHEMA), ('fingerprint', fingerprint),
                ('count', str(seen)), ('eligible_count', str(eligible)),
                ('description_count', str(described)),
                ('contract_version', str(CONTRACT_VERSION)),
                ('snapshot_version', _SNAPSHOT_VERSION),
                # 0.1.436: how long a rebuild takes, for the retry delay of the next one.
                ('build_seconds', str(round(time.monotonic() - build_started, 3))),
            ]
            for kind in _TAG_KINDS:
                n_games, n_values = tag_counts.get(kind, (0, 0))
                metadata_rows.extend([('facet_games_' + kind, str(n_games)),
                                      ('facet_values_' + kind, str(n_values))])
            # Compute domain coverage once, alongside the atomic snapshot.
            # Handshakes and pagination must not recount all facets on every read.
            for domain in ('gamedeck','romdeck'):
                token=execution.select_scope(domain)
                try:
                    execution.apply_scope(con)
                    scoped={'count':con.execute('SELECT COUNT(*) FROM games').fetchone()[0],
                            'eligible_count':con.execute("SELECT COUNT(*) FROM games WHERE identity_class NOT IN ('mod','auxiliary','composite')").fetchone()[0],
                            'description_count':con.execute("SELECT COUNT(*) FROM game_metadata m JOIN games g ON g.game_id=m.game_id WHERE g.identity_class NOT IN ('mod','auxiliary','composite') AND json_extract(m.payload,'$.description') IS NOT NULL").fetchone()[0]}
                    for kind,ng,nv in con.execute("SELECT t.kind,COUNT(DISTINCT t.game_id),COUNT(DISTINCT t.label) FROM tags t JOIN games g ON g.game_id=t.game_id WHERE g.identity_class NOT IN ('mod','auxiliary','composite') GROUP BY t.kind"):
                        scoped['facet_games_'+kind]=ng;scoped['facet_values_'+kind]=nv
                    metadata_rows.append(('execution_stats_'+domain,json.dumps(scoped)))
                finally:
                    for view in ('tags','game_aliases','game_details','game_metadata','game_releases','games'):
                        con.execute('DROP VIEW IF EXISTS temp.'+view)
                    execution.reset_scope(token)
            con.executemany('INSERT INTO metadata VALUES (?,?)', metadata_rows)
            con.commit()
            con.close(); con = None
            # This DB uses DELETE journaling: a single self-contained file can be replaced.
            with temp.open('rb') as stream:
                os.fsync(stream.fileno())
            os.chmod(temp, 0o644)
            os.replace(temp, target)
            try:
                d = os.open(str(target.parent), os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
                try: os.fsync(d)
                finally: os.close(d)
            except OSError:
                pass
            return {'games': seen, 'path': str(target), 'sourceFingerprint': fingerprint}
        finally:
            if con is not None:
                con.close()
            temp.unlink(missing_ok=True)
            # 0.1.445: a snapshot built outside a unified build (start-up, stale index) drops
            # the IGDB platform map at once; the unified build releases it when it ends.
            from app.services.exporter import unified_build_in_progress
            if not unified_build_in_progress():
                execution.release_provider_cache()


def _iter_games_from_index(path: Path) -> Iterator[dict[str, Any]]:
    """Read only the top-level ``games`` array, one JSON object at a time.

    Generated index files use stable 2-space pretty formatting.  We skip its large
    ``items`` array without decoding it, preserving low RAM on upgrades. Unknown or
    minified formats fail explicitly rather than materializing hundreds of MiB.
    """
    in_games = False
    current: list[str] = []
    size = 0
    completed = False
    with path.open('r', encoding='utf-8') as stream:
        for line in stream:
            if not in_games:
                if line.startswith('  "games": ['):
                    in_games = True
                    if re.search(r'\[\]\s*,?$', line.strip()):
                        completed = True
                        break
                continue
            if line.startswith('  ]'):
                if current:
                    raise ValueError('incomplete games entry')
                completed = True
                break
            if not current and not line.startswith('    {'):
                continue
            if not current:
                # 0.1.311 layout: one compact line per game. The older two-space layout
                # (one game over many lines) is still read below.
                one = line.strip().removesuffix(',')
                if one.startswith('{') and one.endswith('}') and one != '{':
                    if len(line) > _MAX_GAME_BYTES:
                        raise ValueError('single game entry exceeds discovery safety limit')
                    try:
                        obj = json.loads(one)
                    except ValueError:
                        obj = None
                    if isinstance(obj, dict):
                        yield obj
                        continue
            current.append(line)
            size += len(line)
            if size > _MAX_GAME_BYTES:
                raise ValueError('single game entry exceeds discovery safety limit')
            if line.startswith('    }') and line.strip() in ('}', '},'):
                obj = json.loads(''.join(current).rstrip().removesuffix(','))
                if not isinstance(obj, dict):
                    raise ValueError('invalid games entry')
                yield obj
                current = []
                size = 0
    if not completed:
        raise ValueError('top-level games array unavailable or malformed; republish catalogue')


def _read_conn() -> sqlite3.Connection:
    # SQLite URI parsing treats '?' and '#' as syntax. as_uri() percent-escapes
    # them, so a configured GSH_ROOT like '/srv/GameSource #1' remains usable.
    con = sqlite3.connect(_path().resolve().as_uri() + '?mode=ro', uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    execution.apply_scope(con)
    con.execute('PRAGMA query_only=ON')
    con.execute('PRAGMA busy_timeout=2000')
    return con


def _meta_conn() -> sqlite3.Connection:
    """0.1.445: read-only connection for the ``metadata`` table, without the client-domain
    views (a PRAGMA and seven CREATE TEMP VIEW per GameDeck connection, three to nine
    connections per request)."""
    con = sqlite3.connect(_path().resolve().as_uri() + '?mode=ro', uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA query_only=ON')
    con.execute('PRAGMA busy_timeout=2000')
    return con


def current(index_path: Path | None = None) -> bool:
    index = index_path or _index_path()
    if not _path().is_file() or not index.is_file():
        return False
    try:
        with closing(_meta_conn()) as con:
            rows = dict(con.execute("SELECT key,value FROM metadata WHERE key IN ('fingerprint','snapshot_version')").fetchall())
        return rows.get('fingerprint') == _source_fingerprint(index) and rows.get('snapshot_version') == _SNAPSHOT_VERSION
    except (sqlite3.Error, OSError):
        return False


def note_header_only_index_change(index_path: Path, old_fingerprint: str) -> bool:
    """A catalogSet/runtime/media-advertisement edit does not change games.

    Advance the existing snapshot's source stamp without rebuilding 14k cards.
    This method must ONLY be called by the exporter's known metadata-only writer,
    never after editing items, games or the admin artwork metadata.
    """
    if not old_fingerprint or index_path.name != 'catalog.index.json':
        return False
    old_fingerprint=old_fingerprint+':execution:'+execution.stamp()
    new_fingerprint = _source_fingerprint(index_path)
    if old_fingerprint == new_fingerprint or not _path().is_file():
        return False
    with _LOCK:
        with closing(sqlite3.connect(str(_path()), timeout=5)) as con:
            row = con.execute("SELECT value FROM metadata WHERE key='fingerprint'").fetchone()
            if not row or row[0] != old_fingerprint:
                return False
            # An old snapshot must be migrated, not marked fresh by a metadata-
            # only publisher update that happens before the next discovery read.
            version = con.execute("SELECT value FROM metadata WHERE key='snapshot_version'").fetchone()
            if not version or version[0] != _SNAPSHOT_VERSION:
                return False
            con.execute("UPDATE metadata SET value=? WHERE key='fingerprint'", (new_fingerprint,))
            con.commit()
            return True


def ensure_ready() -> None:
    if current():
        return
    # The publisher writes the index before its derived SQLite snapshot. Readers
    # may keep serving the complete old snapshot, explicitly marked stale, while
    # that publisher finishes. Never start a competing rebuild in its write gap.
    if snapshot_info():
        from app.services.exporter import unified_build_in_progress
        if unified_build_in_progress():
            return
    if not _LOCK.acquire(blocking=False):
        if snapshot_info(): return
        raise RuntimeError('discovery_index_preparing')
    try:
        if current(): return
        index = _index_path()
        if not index.is_file():
            raise FileNotFoundError('catalog.index.json absent; publish unified catalogue first')
        try:
            rebuild(_iter_games_from_index(index), index_path=index)
        except ValueError as exc:
            raise DiscoveryIndexError(str(exc)) from exc
    finally:
        _LOCK.release()


def _source_fingerprint(index):
    return _fingerprint(index)+':execution:'+execution.stamp()


def _revision(index: Path) -> str | None:
    if not index.is_file():
        return None
    try:
        # Opaque identity of the published index, not its private filesystem path.
        return hashlib.sha256((_source_fingerprint(index) + ':' + _SNAPSHOT_VERSION).encode()).hexdigest()[:24]
    except OSError:
        return None


def status() -> dict[str, Any]:
    index = _index_path()
    info = snapshot_info()
    ready = bool(info)
    revision = info['catalogRevision'] if info else _revision(index)
    count = 0
    eligible = 0
    facet_coverage: dict[str, dict[str, int]] = {}
    if ready:
        try:
            with closing(_read_conn()) as con:
                stats = dict(con.execute('SELECT key,value FROM metadata').fetchall())
            if execution.scope():stats.update(json.loads(stats.get('execution_stats_'+execution.scope(),'{}')))
            count = int(stats.get('count', 0))
            eligible = int(stats.get('eligible_count', 0))
            facet_coverage = {kind: {
                'games': int(stats.get('facet_games_' + kind, 0)),
                'values': int(stats.get('facet_values_' + kind, 0)),
            } for kind in _TAG_KINDS}
        except (sqlite3.Error, TypeError, ValueError, OSError):
            ready = False
    result = {**provider_certificate(),'schema': SCHEMA, 'contractVersion': CONTRACT_VERSION,
            'snapshotVersion': _SNAPSHOT_VERSION, 'available': ready,
            'state': ('stale' if info['stale'] else 'ready') if ready else ('needs_build' if revision else 'missing_catalog'),
            'stale': info['stale'] if info else False,
            'indexAvailable': revision is not None, 'snapshotAvailable': _path().is_file(),
            'catalogRevision': revision, 'gameCount': count if ready else None,
            'eligibleGameCount': eligible if ready else None,
            'descriptionCount': int(stats.get('description_count', 0)) if ready else None,
            'descriptionCoveragePercent': round(100.0 * int(stats.get('description_count', 0)) / eligible, 2) if ready and eligible else (0.0 if ready else None),
            'facetCoverage': facet_coverage if ready else None,
            'genresAvailable': bool(facet_coverage.get('genre', {}).get('values')) if ready else None,
            'categoryBrowsing': True, 'categoryFallbacks': ['source', 'platform', 'mode', 'coop', 'multiplayer', 'split_screen'],
            'splitScreenFiltering': True,
            **launch_dates.capabilities('pc'),
            'filesPlatformFiltering': True, 'filesPlatformParameter': 'files_platform',
            'filesPlatformValues': list(_FILES_LABELS), 'filesPlatformBasis': 'release_payload_platforms_not_igdb_game_platforms',
            'recentReleasesDateBasis': stats.get('launch_date_basis') or launch_dates.PC_PROVENANCE if ready else None,
            'launchDateCount': int(stats.get('launch_date_count', 0)) if ready else None,
            'buildsOnFirstRead': True,
            'requiresFullCatalogFetch': False, 'requiresLibraryImport': False,
            'imagesOnDemand': True, 'directMediaPathsInCards': True,
            'canonicalMetadataBatch': True, 'canonicalMetadataBatchMax': 100,
            'canonicalCardBatch': True, 'canonicalCardBatchMax': 100,
            'canonicalGameDetail': True, 'revisionChecking': True,
            'ratingsArePopularity': False,
            'recommendationStrategy': 'metadata-only-content-similarity',
            'endpoints': {'home': '/api/discovery/home', 'categories': '/api/discovery/categories', 'games': '/api/discovery/games',
                          'detail': '/api/discovery/games/{canonical_game_id}',
                          'cards': '/api/discovery/cards', 'revision': '/api/discovery/revision',
                          'facets': '/api/discovery/facets',
                          'similar': '/api/discovery/games/{canonical_game_id}/similar',
                          'recommendations': '/api/discovery/recommendations',
                          'metadata': '/api/discovery/metadata'}}
    from app.services import discovery_store
    result.update(discovery_store.contract())
    result.update(execution.contract())
    ranked = discovery_store.rankings.status()
    result['storeRevision'] = hashlib.sha256(json.dumps([result['catalogRevision'], ranked['updatedAt'], ranked['available'], ranked['stale']], separators=(',', ':')).encode()).hexdigest()[:24]
    return result


def capabilities() -> dict[str, Any]:
    # A freshly updated container can have a catalogue but no SQLite snapshot.
    # Build on the capabilities handshake so clients see actual readiness instead
    # of mistaking a lazy initialisation for a missing discovery feature.
    # During publication ensure_ready keeps the complete prior snapshot. Outside
    # that window, retain the historical first-read/repair behavior for clients.
    if _index_path().is_file() and not current():
        try:
            ensure_ready()
        except DiscoveryIndexError:
            raise
        except (OSError, ValueError, sqlite3.Error):
            pass
    from app.services.link_health import contract as link_contract
    return {**status(),**link_contract()}


def revision() -> dict[str, Any]:
    state = status()
    from app.services import discovery_rankings
    ranked = discovery_rankings.status()
    store_revision = hashlib.sha256(json.dumps([state['catalogRevision'], ranked['updatedAt'], ranked['available'], ranked['stale']], separators=(',', ':')).encode()).hexdigest()[:24]
    return {'schema': SCHEMA, 'catalogRevision': state['catalogRevision'],
            'available': state['available'], 'state': state['state'],
            'gameCount': state['gameCount'], 'requiresFullCatalogFetch': False,
            'storeRevision': store_revision, 'rankingsUpdatedAt': ranked['updatedAt']}


def _where(*, q: str = '', genre: str = '', theme: str = '', mode: str = '',
           platform: str = '', source: str = '', coop: bool | None = None,
           multiplayer: bool | None = None, split_screen: bool | None = None, include_extras: bool = False,
           exclude_id: str = '', collection: str = '', files: str = '') -> tuple[str, list[Any]]:
    clauses: list[str] = []
    args: list[Any] = []
    if not include_extras:
        clauses.append("g.identity_class NOT IN ('mod','auxiliary','composite')")
    if q.strip():
        clauses.append('instr(g.search_title, ?) > 0')
        args.append(_search(q))
    for kind, label in [('genre', genre), ('theme', theme), ('mode', mode),
                        ('platform', platform), ('source', source)]:
        if label.strip():
            clauses.append('EXISTS (SELECT 1 FROM tags t WHERE t.game_id=g.game_id AND t.kind=? AND t.label=?)')
            args.extend((kind, label.strip()[:96]))
    if files:
        label = files_platform(files)
        if not label:
            raise ValueError('invalid files_platform')
        clauses.append("EXISTS (SELECT 1 FROM tags t WHERE t.game_id=g.game_id AND t.kind='files' AND t.label=?)")
        args.append(label)
    if coop is not None:
        clauses.append('g.coop=?'); args.append(int(coop))
    if multiplayer is not None:
        clauses.append('g.multiplayer=?'); args.append(int(multiplayer))
    if split_screen is not None:
        # Split-screen is indexed as a mode tag. No JSON1 extension or schema
        # rebuild is needed, including when filtering for false.
        predicate = 'EXISTS' if split_screen else 'NOT EXISTS'
        clauses.append(f"{predicate} (SELECT 1 FROM tags t WHERE t.game_id=g.game_id AND t.kind='mode' AND t.label='Split screen' COLLATE NOCASE)")
    if exclude_id:
        clauses.append('g.game_id != ?'); args.append(exclude_id)
    if collection == 'recently_added':
        clauses.append("g.added_at != ''")
    elif collection == 'new_releases':
        clauses.append("g.launch_date != '' AND g.launch_date <= ?")
        args.append(dt.date.today().isoformat())
    elif collection == 'top_rated':
        clauses.append('g.rating > 0')
    elif collection:
        raise ValueError('invalid discovery collection')
    return (' WHERE ' + ' AND '.join(clauses)) if clauses else '', args


def _rows(con: sqlite3.Connection, where: str, args: list[Any], order: str, limit: int, offset: int) -> list[dict[str, Any]]:
    return [execution.decorate_card(json.loads(row[0])) for row in con.execute(
        f'SELECT g.card FROM games g{where} ORDER BY {order} LIMIT ? OFFSET ?',
        (*args, limit, offset))]


def _random_order(seed: int) -> str:
    # Stable for one seed (pages never repeat or skip a game), different per seed.
    # Integers only: the seed is validated before it reaches the SQL text.
    return f'((g.rowid * 2654435761 + {int(seed) % 4294967296}) % 4294967296), g.game_id'


@_cached_browse
def games(*, q: str = '', genre: str = '', theme: str = '', mode: str = '', platform: str = '',
          source: str = '', coop: bool | None = None, multiplayer: bool | None = None,
          split_screen: bool | None = None, sort: str = 'recommended', limit: int = 24, offset: int = 0,
          include_extras: bool = False, collection: str = '', similar_to: str = '',
          seed: int = 0, files_platform: str = '') -> dict[str, Any]:
    ensure_ready()
    requested_sort = sort
    sort = _SORT_ALIASES.get(sort, sort)
    if sort not in _SORT and sort != 'random':
        raise ValueError('invalid discovery sort')
    limit = max(1, min(int(limit), 60)); offset = max(0, min(int(offset), 200_000))
    if similar_to:
        # v0.1.218: GameDeck asks « jeux similaires » through /games?similar_to=; it used
        # to get the unfiltered catalogue. Same ranking as /games/{id}/similar, one page.
        try:
            related = similar(similar_to, limit=limit)['items'] if offset == 0 else []
        except KeyError:
            related = []
        return {'schema': SCHEMA, 'items': related, 'total': len(related), 'limit': limit,
                'offset': offset, 'nextOffset': None, 'sort': 'similar', 'requestedSort': requested_sort,
                'similarTo': similar_to, 'rankingsAreHeuristic': True, 'requiresLibraryImport': False}
    where, args = _where(q=q, genre=genre, theme=theme, mode=mode,
                         platform=platform, source=source, coop=coop,
                         multiplayer=multiplayer, split_screen=split_screen, include_extras=include_extras,
                         collection=collection, files=files_platform)
    with closing(_read_conn()) as con:
        total = int(con.execute(f'SELECT COUNT(*) FROM games g{where}', args).fetchone()[0])
        order = _random_order(seed or int(dt.date.today().strftime('%Y%m%d'))) if sort == 'random' else _SORT[sort]
        result = _rows(con, where, args, order, limit, offset)
    return {'schema': SCHEMA, 'items': result, 'total': total, 'limit': limit,
            'offset': offset, 'nextOffset': offset+len(result) if offset+len(result) < total else None,
            'sort': sort, 'requestedSort': requested_sort, 'rankingsAreHeuristic': True,
            'requiresLibraryImport': False}




def _canonical_for_ids(con: sqlite3.Connection, ids: list[str]) -> dict[str, str]:
    if not ids:
        return {}
    marks = ','.join('?' for _ in ids)
    direct = {row[0]: row[0] for row in con.execute(
        f'SELECT game_id FROM games WHERE game_id IN ({marks})', ids)}
    unresolved = [gid for gid in ids if gid not in direct]
    if unresolved:
        marks = ','.join('?' for _ in unresolved)
        matches: dict[str, set[str]] = {}
        for alias, game_id in con.execute(
            f'SELECT alias_id,game_id FROM game_aliases WHERE alias_id IN ({marks})', unresolved):
            matches.setdefault(alias, set()).add(game_id)
        # If more than one game claims the same external ID, do not link it.
        direct.update({alias: next(iter(owners)) for alias, owners in matches.items()
                       if len(owners) == 1})
    return direct


def _checked_ids(ids: list[str]) -> list[str]:
    if not isinstance(ids, list) or len(ids) > 100:
        raise ValueError('maximum 100 game IDs per request')
    requested = list(dict.fromkeys(ids))
    if any(not isinstance(gid, str) or not gid or len(gid) > 256
           or any(ord(ch) < 32 for ch in gid) for gid in requested):
        raise ValueError('invalid game ID')
    return requested


def cards(ids: list[str]) -> dict[str, Any]:
    """Resolve canonical/provider IDs in a single SQLite read without fetching images."""
    requested = _checked_ids(ids)
    ensure_ready()
    if not requested:
        return {'schema': SCHEMA, 'items': [], 'missing': [], 'requested': 0,
                'requiresLibraryImport': False}
    with closing(_read_conn()) as con:
        canonicals = _canonical_for_ids(con, requested)
        distinct = list(dict.fromkeys(canonicals.values()))
        marks = ','.join('?' for _ in distinct)
        card_map = {row[0]: execution.decorate_card(json.loads(row[1])) for row in con.execute(
            f'SELECT game_id,card FROM games WHERE game_id IN ({marks})', distinct)} if distinct else {}
    found, missing = [], []
    for gid in requested:
        card = card_map.get(canonicals.get(gid, ''))
        if card is None:
            missing.append(gid)
        else:
            found.append(dict(card, requested_game_id=gid))
    return {'schema': SCHEMA, 'items': found, 'missing': missing,
            'requested': len(requested), 'requiresLibraryImport': False}


def detail(game_id: str) -> dict[str, Any]:
    """Rich single-game descriptor from local published metadata (not a new scrape)."""
    requested = _checked_ids([game_id])
    ensure_ready()
    with closing(_read_conn()) as con:
        mapping = _canonical_for_ids(con, requested)
        canonical = mapping.get(game_id)
        if canonical is None:
            raise KeyError(game_id)
        row = con.execute('SELECT payload FROM game_details WHERE game_id=?', (canonical,)).fetchone()
    if row is None:
        raise KeyError(game_id)
    result = execution.decorate_card(json.loads(row[0]))
    if isinstance(result.get('card'),dict):result['card']=execution.decorate_card(result['card'])
    result['requested_game_id'] = game_id
    return result


def metadata(ids: list[str]) -> dict[str, Any]:
    """Read-only, bounded canonical metadata batch for GameDeck's enrich-on-open.

    Unknown IDs remain unknown. Alternate provider IDs resolve only when exactly
    one canonical game claims them; ambiguous mappings never return a wrong game.
    """
    if not isinstance(ids, list) or len(ids) > 100:
        raise ValueError('maximum 100 game IDs per metadata request')
    requested = list(dict.fromkeys(ids))
    if any(not isinstance(x, str) or not x or len(x) > 256 or any(ord(c) < 32 for c in x) for x in requested):
        raise ValueError('invalid game ID')
    ensure_ready()
    if not requested:
        return {'schema': SCHEMA, 'items': [], 'missing': [], 'requested': 0,
                'metadataSource': 'canonical-index', 'requiresLibraryImport': False}
    placeholders = ','.join('?' for _ in requested)
    with closing(_read_conn()) as con:
        direct = {row['game_id']: execution.decorate_card(json.loads(row['payload'])) for row in con.execute(
            f'SELECT game_id,payload FROM game_metadata WHERE game_id IN ({placeholders})', requested)}
        unresolved = [gid for gid in requested if gid not in direct]
        resolved: dict[str, str] = {}
        if unresolved:
            marks = ','.join('?' for _ in unresolved)
            matches: dict[str, set[str]] = {}
            for row in con.execute(f'SELECT alias_id, game_id FROM game_aliases WHERE alias_id IN ({marks})', unresolved):
                matches.setdefault(row['alias_id'], set()).add(row['game_id'])
            resolved = {alias: next(iter(games)) for alias, games in matches.items() if len(games) == 1}
            targets = sorted(set(resolved.values()) - set(direct))
            if targets:
                marks = ','.join('?' for _ in targets)
                direct.update({row['game_id']: execution.decorate_card(json.loads(row['payload'])) for row in con.execute(
                    f'SELECT game_id,payload FROM game_metadata WHERE game_id IN ({marks})', targets)})
    found = []
    missing = []
    for gid in requested:
        record = direct.get(gid) or direct.get(resolved.get(gid, ''))
        if record is None:
            missing.append(gid)
        else:
            # Preserve requested identity, useful when a non-Steam GameDeck
            # shortcut still references an old IGDB-prefixed identifier.
            # v0.1.218: GameDeck rc430–rc441 read ``title`` and ``requested_id``
            # only, so they silently dropped every row (no title): send both too.
            found.append(dict(record, requested_game_id=gid, requested_id=gid,
                              title=record.get('title') or record.get('display_title')))
    return {'schema': SCHEMA, 'items': found, 'missing': missing,
            'requested': len(requested), 'metadataSource': 'canonical-index',
            'requiresLibraryImport': False}


@_cached_browse
def facets(*, kind: str = 'genre', limit: int = 50, include_extras: bool = False) -> dict[str, Any]:
    ensure_ready()
    if kind not in _TAG_KINDS:
        raise ValueError('invalid discovery facet')
    where = '' if include_extras else "AND g.identity_class NOT IN ('mod','auxiliary','composite')"
    with closing(_read_conn()) as con:
        rows = con.execute(
            f'SELECT t.label, COUNT(*) AS n FROM tags t JOIN games g ON g.game_id=t.game_id '
            f'WHERE t.kind=? {where} GROUP BY t.label ORDER BY n DESC,t.label LIMIT ?',
            (kind, max(1, min(int(limit), 100))),
        ).fetchall()
    result = {'schema': SCHEMA, 'kind': kind,
              'items': [{'value': r[0], 'count': r[1]} for r in rows]}
    if not rows:
        # Keep the facet semantically correct; a "FitGirl" source is NOT a genre.
        # Clients can navigate actual /categories filters instead of a blank store.
        fallback = categories(limit=24, include_extras=include_extras)
        result['fallbackCategories'] = fallback['items']
        result['categoryFallbackAvailable'] = bool(fallback['items'])
        result['emptyReason'] = 'no_' + kind + '_metadata_in_index'
    return result


def facets_many(*, kinds: str, limit: int = 50, include_extras: bool = False) -> dict[str, Any]:
    """0.1.349: genre, source and platform lists in one answer (each one cached as with ``kind``)."""
    wanted = [k for k in dict.fromkeys(x.strip() for x in str(kinds).split(',')) if k]
    if not wanted or len(wanted) > 5:
        raise ValueError('invalid discovery facet')
    by_kind = {k: facets(kind=k, limit=limit, include_extras=include_extras) for k in wanted}
    return {'schema': SCHEMA, 'kinds': wanted, 'facetsByKind': by_kind, 'facetsContractVersion': 1}


@_cached_browse
def categories(*, limit: int = 48, include_extras: bool = False) -> dict[str, Any]:
    """Navigable and *truthful* browse categories even with zero genre metadata.

    Genre/theme/source/platform remain distinct, with typed filters that can be
    passed verbatim to /api/discovery/games. Curated sections rely only on local
    counts, dates and booleans. No network, user profiling, or invented genres.
    """
    ensure_ready()
    limit = max(1, min(int(limit), 100))
    where = '' if include_extras else " WHERE g.identity_class NOT IN ('mod','auxiliary','composite')"
    and_prefix = ' AND ' if where else ' WHERE '
    items: list[dict[str, Any]] = []
    def add(identifier: str, label: str, kind: str, count: int, filters: dict[str, str], *, group: str) -> None:
        if count <= 0 or len(items) >= limit:
            return
        items.append({'id': identifier, 'label': label, 'title': label,
                      'kind': kind, 'count': count, 'group': group,
                      'filters': filters, 'gamesPath': '/api/discovery/games' +
                      ('?' + urlencode(filters) if filters else '')})
    with closing(_read_conn()) as con:
        total = int(con.execute('SELECT COUNT(*) FROM games g' + where).fetchone()[0])
        if total:
            add('all', 'Tous les jeux', 'all', total, {}, group='browse')
            # 0.1.418: games with a copy for Linux (or macOS), before the tag families so a
            # short menu keeps them. Not Windows: nearly every PC copy is for Windows, and the
            # entry would only take a place from another family (filter and facet remain).
            for name, label in ((n, l) for n, l in _FILES_LABELS.items() if n != 'windows'):
                n = int(con.execute("SELECT COUNT(DISTINCT t.game_id) FROM tags t JOIN games g ON g.game_id=t.game_id "
                                    "WHERE t.kind='files' AND t.label=? " +
                                    ("AND g.identity_class NOT IN ('mod','auxiliary','composite')" if not include_extras else ''),
                                    (label,)).fetchone()[0])
                add('files:' + name, label, 'files', n, {'files_platform': name}, group='files')
            # Reserve space for the play/collection shortcuts. Previously 48 genre
            # labels could fill the whole response before coop and multiplayer
            # were evaluated, making these features disappear on rich catalogues.
            reserved = min(6, max(0, limit - len(items)))
            tag_budget = max(0, limit - len(items) - reserved)
            per_kind = {'genre': 12, 'theme': 8, 'mode': 6, 'platform': 6, 'source': 8}
            tag_groups = [('genre', 'genres'), ('theme', 'themes'),
                          ('mode', 'modes'), ('platform', 'platforms'),
                          ('source', 'sources')]
            # First offer each populated family one entry, then distribute the
            # remaining slots in rounds. A short GameDeck menu must not become
            # all genres just because genre tags sort first.
            available: dict[str, list[tuple[str, int]]] = {}
            for kind, _ in tag_groups:
                rows = con.execute(
                    'SELECT t.label, COUNT(*) AS n FROM tags t JOIN games g ON g.game_id=t.game_id '
                    'WHERE t.kind=? ' + ("AND g.identity_class NOT IN ('mod','auxiliary','composite') " if not include_extras else '') +
                    'GROUP BY t.label ORDER BY n DESC, t.label LIMIT ?',
                    (kind, per_kind[kind]),
                ).fetchall()
                available[kind] = [(str(value), int(n)) for value, n in rows]
            selected: dict[str, list[tuple[str, int]]] = {kind: [] for kind, _ in tag_groups}
            while tag_budget > 0 and any(available.values()):
                progressed = False
                for kind, _ in tag_groups:
                    if available[kind] and tag_budget > 0:
                        selected[kind].append(available[kind].pop(0))
                        tag_budget -= 1
                        progressed = True
                if not progressed:
                    break
            for kind, group in tag_groups:
                for value, n in selected[kind]:
                    key = re.sub(r'[^a-z0-9]+', '-', _search(value)).strip('-')[:60]
                    add(f'{kind}:{key}', value, kind, n, {kind: value}, group=group)
            for key, label, column in [('coop', 'Coopération', 'coop'),
                                       ('multiplayer', 'Multijoueur', 'multiplayer')]:
                n = int(con.execute('SELECT COUNT(*) FROM games g' + where +
                      and_prefix + 'g.' + column + '=1').fetchone()[0])
                add(key, label, key, n, {key: 'true'}, group='play')
            split_count = int(con.execute(
                "SELECT COUNT(DISTINCT t.game_id) FROM tags t JOIN games g ON g.game_id=t.game_id "
                "WHERE t.kind='mode' AND t.label='Split screen' COLLATE NOCASE " +
                ("AND g.identity_class NOT IN ('mod','auxiliary','composite')" if not include_extras else '')
            ).fetchone()[0])
            add('split_screen', 'Écran partagé', 'split_screen', split_count,
                {'split_screen': 'true'}, group='play')
            # Recent/new/top-rated are also navigable when the catalogue has no
            # IGDB genre or source tags at all.
            for key, label, condition, params, sort in [
                ('recently_added', 'Récemment ajoutés', "g.added_at != ''", (), 'recently_added'),
                ('new_releases', 'Sorties récentes', "g.launch_date != '' AND g.launch_date <= ?",
                 (dt.date.today().isoformat(),), 'new_releases'),
                ('top_rated', 'Mieux notés', 'g.rating > 0', (), 'top_rated'),
            ]:
                n = int(con.execute('SELECT COUNT(*) FROM games g' + where + and_prefix + condition, params).fetchone()[0])
                add(key, label, key, n, {'collection': key, 'sort': sort}, group='collections')
    groups = [{'id': group, 'title': title,
               'items': [item for item in items if item['group'] == group]}
              for group, title in [('browse', 'Explorer'), ('genres', 'Genres'),
                                   ('themes', 'Thèmes'), ('modes', 'Modes de jeu'),
                                   ('platforms', 'Plateformes'), ('files', 'Copies par système'), ('sources', 'Sources'),
                                   ('play', 'Pour jouer ensemble'), ('collections', 'Collections')]
              if any(item['group'] == group for item in items)]
    return {'schema': SCHEMA, 'contractVersion': CONTRACT_VERSION,
            'items': items, 'groups': groups, 'count': len(items), 'gameCount': total,
            'fallbackUsed': total > 0 and not any(item['kind'] == 'genre' for item in items),
            'genresUnavailableReason': 'no_genre_metadata_in_index' if total > 0 and not any(item['kind'] == 'genre' for item in items) else None,
            'requiresLibraryImport': False, 'requiresFullCatalogFetch': False}


def _ranked_related(con: sqlite3.Connection, seeds: list[str], limit: int,
                    *, exclude: list[str] | None = None) -> list[dict[str, Any]]:
    if not seeds:
        return []
    placeholders = ','.join('?' for _ in seeds)
    interests = con.execute(
        f'SELECT kind,label FROM tags WHERE game_id IN ({placeholders}) AND kind IN (\'genre\',\'theme\',\'mode\')',
        seeds).fetchall()
    weights = {'genre': 4, 'theme': 2, 'mode': 1}
    # Deduplicate tags across favourite games, don't favour players with many seeds.
    wanted = {(r[0], r[1].casefold()) for r in interests}
    if not wanted:
        return []
    seed_exclude = sorted(set(seeds + (exclude or [])))
    exclude_placeholders = ','.join('?' for _ in seed_exclude)
    # At ~15k canonical games a bounded SQL ranking query is fast, with an index on tags.
    sql = f'''SELECT g.card, SUM(CASE t.kind WHEN 'genre' THEN 4 WHEN 'theme' THEN 2 ELSE 1 END) AS overlap
        FROM games g JOIN tags t ON t.game_id=g.game_id
        WHERE g.identity_class NOT IN ('mod','auxiliary','composite')
        AND g.game_id NOT IN ({exclude_placeholders}) AND ('''
    clauses: list[str] = []
    params: list[Any] = list(seed_exclude)
    # Cap complex multi-seed recommendations: a huge OR tree slows SQLite and
    # can hit the host-variable limit when a client submits many metadata-rich IDs.
    for kind, label in sorted(wanted, key=lambda row: (-weights[row[0]], row[0], row[1]))[:48]:
        clauses.append('(t.kind=? AND t.label=?)'); params.extend([kind, label])
    sql += ' OR '.join(clauses) + ''') GROUP BY g.game_id
        ORDER BY overlap DESC, g.score DESC, g.game_id LIMIT ?'''
    rows = con.execute(sql, (*params, min(60, max(1, limit)))).fetchall()
    return [dict(execution.decorate_card(json.loads(r[0])), similarity_score=int(r[1])) for r in rows]


def similar(game_id: str, *, limit: int = 18) -> dict[str, Any]:
    ensure_ready()
    game_id = _text(game_id, 256)
    with closing(_read_conn()) as con:
        canonical = _canonical_for_ids(con, [game_id]).get(game_id)
        if canonical is None:
            raise KeyError(game_id)
        result = _ranked_related(con, [canonical], limit)
    return {'schema': SCHEMA, 'seedId': canonical, 'requestedSeedId': game_id, 'items': result,
            'strategy': 'metadata-overlap', 'personalized': False}


def recommendations(seed_ids: list[str], *, limit: int = 24, exclude_ids: list[str] | None = None) -> dict[str, Any]:
    ensure_ready()
    seeds = list(dict.fromkeys(_text(v, 256) for v in seed_ids if _text(v, 256)))[:8]
    with closing(_read_conn()) as con:
        mapping = _canonical_for_ids(con, seeds)
        present = list(dict.fromkeys(mapping[s] for s in seeds if s in mapping))
        excluded = _checked_ids((exclude_ids or [])[:100])
        exclude_mapping = _canonical_for_ids(con, excluded)
        result = _ranked_related(con, present, limit, exclude=list(exclude_mapping.values())) if present else []
        for row in result:
            row['recommendationReason'] = {'strategy': 'shared-metadata', 'seedIds': present, 'score': row['similarity_score']}
    return {'schema': SCHEMA, 'seedIds': present, 'items': result,
            'strategy': 'metadata-overlap', 'personalized': False,
            'basedOnSeedIds': bool(present), 'requiresLibraryImport': False}


@_cached_browse
def home(*, section_limit: int = 12) -> dict[str, Any]:
    ensure_ready()
    n = max(1, min(int(section_limit), 24))
    base = " WHERE g.identity_class NOT IN ('mod','auxiliary','composite')"
    sections = []
    with closing(_read_conn()) as con:
        for key, title, condition, order in [
            ('recommended', 'À découvrir', '', _SORT['recommended']),
            ('recently_added', 'Récemment ajoutés au catalogue', " AND g.added_at != ''", _SORT['recently_added']),
            ('new_releases', 'Sorties récentes', " AND g.launch_date != '' AND g.launch_date <= ?", _SORT['new_releases']),
            ('top_rated', 'Mieux notés', ' AND g.rating > 0', _SORT['top_rated']),
            ('coop', 'Coopération', ' AND g.coop=1', _SORT['recommended']),
            ('multiplayer', 'Multijoueur', ' AND g.multiplayer=1', _SORT['recommended']),
            ('split_screen', 'Écran partagé', " AND EXISTS (SELECT 1 FROM tags t WHERE t.game_id=g.game_id AND t.kind='mode' AND t.label='Split screen' COLLATE NOCASE)", _SORT['recommended']),
        ]:
            params = [dt.date.today().isoformat()] if key == 'new_releases' else []
            rows = _rows(con, base + condition, params, order, n, 0)
            sections.append({'id': key, 'title': title, 'items': rows})
        count = con.execute('SELECT COUNT(*) FROM games g' + base).fetchone()[0]
    browse = categories(limit=24)
    return {'schema': SCHEMA, 'sections': sections, 'gameCount': count,
            'categories': browse['items'], 'categoryCount': browse['count'],
            'genreMetadataAvailable': not browse['fallbackUsed'],
            'rankingsAreHeuristic': True, 'personalized': False,
            'requiresLibraryImport': False}


def _release_summary(row: dict[str, Any]) -> dict[str, Any]:
    """Public choice metadata. URLs/passwords/headers stay behind download consent."""
    rid = _text(row.get('release_id'), 128) or None
    result = {key: _text(row.get(key), 220 if key == 'title' else 96) or None
              for key in ('title', 'source', 'version', 'content_kind', 'content_role', 'release_variant')}
    from app.services.source_provenance import published_source_id
    result['source_id'] = published_source_id(row)
    result.update({'release_id': rid,
        'size_bytes': max(0, int(_number(row.get('size_bytes')))) or None,
        'date': _seen_date(row.get('source_added_at') or row.get('published_at')) or None,
        'uri_count': max(0, min(10000, int(_number(row.get('uri_count'))))),
        'uri_digest': _text(row.get('uri_digest'), 40) or None,
        'requires_base_game': row.get('requires_base_game') is True,
        'includes_base_game': row.get('includes_base_game') is True,
        'hypervisor_required': row.get('hypervisor_required') is True,
        'downloadsPath': '/api/store-downloads/releases/' + quote(rid, safe='') if rid else None,
        'readiness': 'not_checked', 'downloadConsentRequired': True})
    # 0.1.426: kept for ``releases()``, which shows it in versionInfo and removes it.
    files = _release_files(row)
    if files:
        result['payload_platforms'] = files
    # 0.1.431: kept for ``releases()`` (``freshness``), removed from the answer.
    last = max((d for d in (_seen_date(row.get(k)) for k in ('updated_at', 'published_at', 'source_added_at')) if d), default='')
    if last:
        result['last_source_date'] = last
    label = _dotted_version(row.get('version'))
    if label:
        result['dotted_version'] = label
    return result


# 0.1.431 (GameDeck GD-GSH-VERSION-MAGE-ARENA-20261202): a plain dotted version label, with an
# optional « v »/« V » before it (« 0.7.6 », « V 0.9.5 », « v1.42.3.0 »). Build numbers, dates
# and labels with words are not versions to compare.
_DOTTED_VERSION_RE = re.compile(r'(?i)^v?\s*(\d{1,6}(?:\.\d{1,8}){1,3})$')


def _dotted_version(value: Any) -> str:
    match = _DOTTED_VERSION_RE.match(str(value or '').strip())
    return match.group(1) if match else ''


def _version_tuple(label: str) -> tuple[int, ...]:
    parts = [int(x) for x in label.split('.')]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def _freshness(rid: str, date: str, label: str, game_rows: list[tuple[str, str, str]]) -> dict[str, Any]:
    """Later source dates and higher dotted versions among the releases of the same game.

    Dates are the source pages' own (publication, update, first seen); version labels are
    compared only when both are plain dotted numbers. Neither says what an archive contains."""
    newer = sorted(((d, r) for r, d, _ in game_rows if r != rid and d and date and d > date), reverse=True)
    mine = _version_tuple(label) if label else None
    higher = sorted(((_version_tuple(v), r) for r, _, v in game_rows if r != rid and v and mine is not None and _version_tuple(v) > mine), reverse=True)
    known = bool(date or label)
    return {'contractVersion': 1, 'lastSourceDate': date or None,
            'gameLastSourceDate': max((d for _, d, _ in game_rows if d), default=None),
            'newerSourceDateReleaseIds': [r for _, r in newer[:5]], 'newerSourceDateCount': len(newer),
            'versionLabel': label or None,
            'higherVersionReleaseIds': [r for _, r in higher[:5]], 'higherVersionCount': len(higher),
            'isNewestKnown': (not newer and not higher) if known else None,
            'basis': 'source_page_dates_and_same_game_dotted_version_labels', 'payloadVerified': False}


def releases(game_id: str, *, limit: int = 24, offset: int = 0, catalog_revision: str = '') -> dict[str, Any]:
    ensure_ready()
    snapshot = snapshot_info()
    from app.services.discovery_errors import check_catalog_revision
    if selection_blocked(snapshot):raise RuntimeError('catalog_index_preparing')
    check_catalog_revision(catalog_revision, snapshot)
    limit, offset = max(1, min(int(limit), 60)), max(0, int(offset))
    with closing(_read_conn()) as con:
        canonical = _canonical_for_ids(con, _checked_ids([game_id])).get(game_id)
        if canonical is None:
            raise KeyError(game_id)
        count = con.execute('SELECT COUNT(*) FROM game_releases WHERE game_id=?', (canonical,)).fetchone()[0]
        rows = con.execute('SELECT payload FROM game_releases WHERE game_id=? ORDER BY ordinal LIMIT ? OFFSET ?',
                           (canonical, max(1, min(int(limit), 60)), max(0, int(offset)))).fetchall()
        card = json.loads(con.execute('SELECT card FROM games WHERE game_id=?', (canonical,)).fetchone()[0])
        # 0.1.431: dates and dotted versions of every release of this game (freshness).
        game_rows = [(str(r[0] or ''), str(r[1] or ''), str(r[2] or '')) for r in con.execute(
            "SELECT release_id, json_extract(payload,'$.last_source_date'), json_extract(payload,'$.dotted_version') "
            'FROM game_releases WHERE game_id=?', (canonical,))]
    items = [certify_provider(json.loads(row[0])) for row in rows]
    from app.services import store_downloads
    facts = store_downloads.release_facts_for([r['release_id'] for r in items if r.get('release_id')])
    from app.services.source_provenance import published_source_id, source_identity
    from app.services.version_evidence import describe, release_platforms
    from app.services.online_play import describe as online_play
    for item in items:
        evidence = facts.get(item.get('release_id'), {})
        if evidence.get('canonical_game_id') != canonical: evidence = {}
        if 'uri_count' in evidence:item['uri_count']=evidence['uri_count']
        if evidence.get('downloadAutomation'):item['downloadAutomation']=evidence['downloadAutomation']
        item['availability'] = evidence.get('availability', {'state':'unknown','reason':'index_preparing','checkedAt':None,'verification':'not_checked'})
        listed_id = published_source_id(item)
        unit_id = evidence.get('source_id')
        conflict = bool(listed_id and unit_id and listed_id != unit_id)
        item['source_id'] = listed_id or unit_id
        item['sourceIdentityContractVersion']=1
        item['bonusEvidence']=evidence.get('bonusEvidence') or bonus_evidence(item)
        # 0.1.433: online play the release declares; from its title and source alone while the
        # download index (which also has its file names) is being prepared.
        item['onlinePlay']=evidence.get('onlinePlay') or online_play(item, scope='source_title_only')
        # 0.1.436: Steam build stated by the source page (null while the download index prepares).
        item['steamBuild']=evidence.get('steamBuild')
        # 0.1.438 (GameDeck GD-GSH-SIZE-SCOPE-20261203): same size meaning as the download detail.
        from app.services.size_semantics import list_sizes
        list_sizes(item, evidence.get('sizeSemantics') if evidence else None, known=bool(evidence))
        item['sourceIdentity'] = source_identity(item['source_id'], item.get('source'), conflict=conflict)
        if conflict:
            item['availability'] = {'state':'unavailable','reason':'source_identity_conflict',
                'checkedAt':None,'verification':'published_metadata','retryable':False,'requiresPreflight':True}
        from app.services.client_evidence import date_evidence
        item['dateEvidence']=evidence.get('dateEvidence') or date_evidence(item)
        item.update(evidence.get('dates',{}))
        # 0.1.426: the index row carries the platforms its source declared (extensions
        # included); the release list keeps its shape and shows them in versionInfo.
        stored_platforms = item.pop('payload_platforms', None)
        item.pop('uri_digest', None)  # 0.1.441: internal, for the download index only.
        item['freshness'] = _freshness(str(item.get('release_id') or ''), str(item.pop('last_source_date', '') or ''),
                                       str(item.pop('dotted_version', '') or ''), game_rows)
        item['versionInfo']=describe(item.get('version'),title=item.get('title'),source=item.get('source'),game_id=canonical,platforms=release_platforms(item.get('source'),variant=item.get('release_variant'),declared=item.get('declared_payload_platforms') or stored_platforms),variant=item.get('release_variant'))
        item['canonical_game_id'] = canonical
        item['releaseMetadata'] = {'platforms': item['versionInfo']['platforms'],
            'platformProvenance': 'source_contract' if item['versionInfo']['platforms'] else None,
            'platformsVerified': False, 'scope': 'release'}
        item['association'] = {'provenance': 'published_catalog', 'canonical_game_id': canonical,
            'release_id': item.get('release_id'), 'catalogRevision': snapshot['catalogRevision']}
        if item.get('identityCorrection'):item['association']['correctionProvenance']='reviewed_identity_correction'
        item['version_scheme']=item['versionInfo']['scheme']
        from app.services.release_observations import annotate as annotate_observations
        annotate_observations(item)
        item['comparable_version_key']=item['versionInfo']['comparableKey']
    if snapshot_info() != snapshot:
        raise RuntimeError('discovery_snapshot_changed')
    return {'sourceIdentityContractVersion':1,'bonusEvidenceContractVersion':1,'releaseListContractVersion': 1, 'maxPageSize': 60,
            'releaseOnlinePlayContractVersion': 1, 'releaseSteamBuildContractVersion': 1,
            'snapshotStale': bool(snapshot.get('stale')), 'snapshotStaleReason': snapshot.get('staleReason'),
            'association': {'requestedGameId': game_id, 'canonicalGameId': canonical,
                'match': 'canonical' if game_id == canonical else 'published_alias', 'provenance': 'published_catalog'},
            'unitContextParameters': ['canonical_game_id', 'catalog_revision', 'source_id','client_domain','execution_revision'],
            'schema': SCHEMA, 'canonical_game_id': canonical, 'pageCount':len(items), 'sourceCount':card['source_count'], 'availabilityScope':'page', **revision(), 'items': items, 'total': count,
            'limit': limit, 'offset': offset, 'nextOffset': offset + len(items) if offset + len(items) < count else None,
            'truncated': card['release_count'] > count, 'downloadLinksIncluded': False,
            'requiresFullCatalogFetch': False, 'requiresLibraryImport': False}


def selection_blocked(snapshot) -> bool:
    """Releases and links are not served from this snapshot (0.1.436: only a stale index blocks)."""
    return bool(snapshot and snapshot.get('stale') and snapshot.get('staleReason') != 'execution')


def snapshot_info():
    """Identity of the complete snapshot actually served, independently of next index."""
    if not _index_path().is_file(): return None
    try:
        with closing(_meta_conn()) as con:
            values=dict(con.execute("SELECT key,value FROM metadata WHERE key IN ('fingerprint','snapshot_version')").fetchall())
        stamp=values.get('fingerprint')
        if not stamp or values.get('snapshot_version')!=_SNAPSHOT_VERSION:return None
        served=hashlib.sha256((stamp+':'+_SNAPSHOT_VERSION).encode()).hexdigest()[:24]
        current=_source_fingerprint(_index_path())
        stale=stamp!=current
        # 0.1.436 (GameDeck GD-GSH-INDEX-503-20261203): why the snapshot is stale. « execution »:
        # only the IGDB cache behind execution contexts changed (rewritten early in a rebuild, ~25
        # min before the new index); games, releases and links are still those of the published
        # index, and each release keeps the execution context it was listed with. « index »: the
        # published index itself changed; releases and links are not served from the old snapshot.
        reason=None
        if stale:
            reason='execution' if stamp.split(':execution:')[0]==current.split(':execution:')[0] else 'index'
        return {'catalogRevision':served,'stale':stale,'staleReason':reason,'targetCatalogRevision':_revision(_index_path())}
    except (OSError,sqlite3.Error):return None
