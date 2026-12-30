"""Server-owned, durable IGDB selections. Public reads never contact a provider."""
from __future__ import annotations

from copy import deepcopy
import datetime as dt
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time
from typing import Any

from app import db
from app.paths import state_root
from app.services import storefront as sf

SETTINGS_KEY = 'discovery.store.settings'
CACHE_VERSION = 1
MAX_CACHE_BYTES = 12 * 1024 * 1024
MAX_STALE_SECONDS = 7 * 86400
_LOCK = threading.Lock()
_STATE_LOCK = threading.Lock()
_STOP = threading.Event()
_THREAD: threading.Thread | None = None
_REFRESH_PENDING = False
_STATE: dict[str, Any] = {'running': False, 'lastError': None, 'lastAttempt': None, 'lastSuccess': None}
_MEMORY: dict[str, Any] = {'stamp': None, 'payload': {}}

# Type IDs are discovered, never guessed from examples in IGDB's documentation.
PRIMITIVES = {
    'igdb_trending': ('Consultés sur IGDB', {'visits', 'igdb visits'}, 121, 'igdb-page-visits'),
    'igdb_most_wanted': ('Envies de jouer sur IGDB', {'want to play', 'igdb want to play'}, 121, 'igdb-want-to-play-lists'),
    'igdb_playing': ('En cours — listes IGDB', {'playing', 'igdb playing'}, 121, 'igdb-playing-lists'),
    'igdb_steam_most_played': ('Pic de joueurs Steam sur 24 h', {'24hr peak players', 'steam 24hr peak players'}, 1, 'steam-24h-peak-players'),
    'igdb_steam_top_sellers': ('Meilleures ventes Steam', {'global top sellers', 'steam global top sellers'}, 1, 'steam-global-top-sellers'),
    'igdb_wishlisted_upcoming': ('À venir — listes de souhaits Steam', {'most wishlisted upcoming'}, 1, 'steam-upcoming-wishlists'),
    'igdb_twitch_watched': ('Regardés sur Twitch sur 24 h', {'24hr hours watched'}, 14, 'twitch-24h-hours-watched'),
}
GAME_FEEDS = {
    'igdb_top_rated': ('Mieux notés sur IGDB', 'igdb-total-rating-minimum-50-votes'),
    'igdb_recent_hits': ('Sorties récentes appréciées', 'igdb-last-90-days-minimum-10-votes'),
    'igdb_upcoming': ('À venir sur PC', 'release-date-next-365-days'),
}


def _path() -> Path:
    return state_root() / 'data/discovery/rankings.json'


def settings() -> dict[str, Any]:
    try:
        stored = db.get_app_config(SETTINGS_KEY, {}) or {}
    except (sqlite3.Error, OSError):
        stored = {}
    if not isinstance(stored, dict): stored = {}
    try: hours = max(6, min(168, int(stored.get('refreshHours', 24))))
    except (ValueError, TypeError, OverflowError): hours = 24
    return {'enabled': stored.get('enabled', True) is True,
            'refreshHours': hours}


def save_settings(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) - {'enabled', 'refreshHours'}:
        raise ValueError('Réglages attendus : enabled, refreshHours')
    current = settings()
    if 'enabled' in value:
        if not isinstance(value['enabled'], bool):
            raise ValueError('enabled : booléen attendu')
        current['enabled'] = value['enabled']
    if 'refreshHours' in value:
        hours = value['refreshHours']
        if isinstance(hours, bool) or not isinstance(hours, int) or not 6 <= hours <= 168:
            raise ValueError('refreshHours : entier entre 6 et 168')
        current['refreshHours'] = hours
    db.set_app_config(SETTINGS_KEY, current)
    return current


def _credentials():
    from app.services.identity import _igdb_credentials
    return _igdb_credentials()


def snapshot() -> dict[str, Any]:
    payload = _payload()
    return deepcopy(payload) if payload else {}


def shared() -> dict[str, Any]:
    """0.1.445: the cached payload itself, for readers that never change it.

    Home, cards, metadata and collections deep-copied about 300,000 to 460,000 objects on
    every request (0.2 s locally) only to read them. Mutating callers keep snapshot()."""
    return _payload() or {}


def _header() -> dict[str, Any]:
    """0.1.309: status() only needs the generation stamps. snapshot() deep-copied the
    whole rankings payload (~460k objects) for that, three times per bootstrap."""
    payload = _payload()
    return {k: payload.get(k) for k in ('generatedUnix', 'generatedAt')} if payload else {}


def _payload() -> dict[str, Any]:
    """Cached payload, shared and read-only: callers that mutate use snapshot()."""
    path = _path()
    try:
        info = path.stat()
        stamp = (str(path), info.st_mtime_ns, info.st_size)
        if info.st_size > MAX_CACHE_BYTES:
            return {}
        with _STATE_LOCK:
            if _MEMORY['stamp'] != stamp:
                payload = json.loads(path.read_text())
                from app.services.rankings_validation import sanitize
                payload=sanitize(payload,version=CACHE_VERSION,feed_definitions={**PRIMITIVES,**GAME_FEEDS})
                if not payload:return {}
                _MEMORY.update(stamp=stamp, payload=payload)
            return _MEMORY['payload']
    except (OSError, ValueError, TypeError, RecursionError, OverflowError):
        return {}


def status(*, admin: bool = False, _cached: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = settings(); cached = _header() if _cached is None else _cached; now = time.time()
    age = max(0, now - float(cached.get('generatedUnix') or 0)) if cached else None
    configured = all(_credentials()) if admin else None
    result = {'enabled': cfg['enabled'], 'available': bool(cached) and age < MAX_STALE_SECONDS and cfg['enabled'],
              'updatedAt': cached.get('generatedAt'), 'ageSeconds': round(age) if age is not None else None,
              'stale': age is not None and age >= cfg['refreshHours'] * 3600,
              'expired': age is not None and age >= MAX_STALE_SECONDS,
              'refreshHours': cfg['refreshHours'], 'provider': 'IGDB', 'readsContactProvider': False,
              'attribution': {'name': 'IGDB', 'url': 'https://www.igdb.com/'},
              'state': 'disabled' if not cfg['enabled'] else ('ready' if cached else 'not_refreshed')}
    if admin:
        with _STATE_LOCK:
            result.update(deepcopy(_STATE))
        result['configured'] = bool(configured)
    return result


def _query(endpoint: str, query: str, credentials: tuple[str, str]) -> list[dict[str, Any]]:
    from app.services.identity import _igdb_access_token, _igdb_rate_wait
    import requests
    client, secret = credentials
    token = _igdb_access_token(client, secret)
    if not token:
        raise RuntimeError('provider_authentication_failed')
    _igdb_rate_wait()
    # Fixed endpoint and generated numeric-only queries. Bounded response and timeout.
    with requests.post('https://api.igdb.com/v4/' + endpoint, data=query.encode(),
                       headers={'Client-ID': client, 'Authorization': 'Bearer ' + token, 'Accept': 'application/json'},
                       timeout=(8, 20), stream=True, allow_redirects=False) as response:
        if response.status_code != 200:
            raise RuntimeError('provider_rate_limited' if response.status_code == 429 else 'provider_http_' + str(response.status_code))
        raw = bytearray()
        for chunk in response.iter_content(65536):
            raw.extend(chunk)
            if len(raw) > 6 * 1024 * 1024:
                raise RuntimeError('provider_response_too_large')
    payload = json.loads(raw)
    if not isinstance(payload, list) or len(payload) > 500:
        raise RuntimeError('provider_invalid_response')
    return [row for row in payload if isinstance(row, dict)]


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and 0 < value < 2**63:
        return value
    return None


def _provider_game(row: dict[str, Any]) -> dict[str, Any] | None:
    gid = _positive_int(row.get('id'))
    if not gid or not isinstance(row.get('name'), str) or not row['name'].strip():
        return None
    game_type = row.get('game_type')
    if isinstance(game_type, dict) and str(game_type.get('type', '')).casefold().replace('_', ' ') not in {'main game', 'remake', 'remaster', 'standalone expansion'}:
        return None
    platforms = row.get('platforms') or []
    if 6 not in [p.get('id') if isinstance(p, dict) else p for p in platforms]:
        return None
    cover = row.get('cover') if isinstance(row.get('cover'), dict) else {}
    image_id = cover.get('image_id')
    art = 'https://images.igdb.com/igdb/image/upload/t_cover_big/' + image_id + '.jpg' if isinstance(image_id, str) and re.fullmatch('[A-Za-z0-9_-]{1,100}', image_id) else None
    released = row.get('first_release_date')
    date = None
    if isinstance(released, int) and not isinstance(released, bool):
        try: date = dt.datetime.fromtimestamp(released, dt.timezone.utc).date().isoformat()
        except (ValueError, OSError, OverflowError): pass
    rating = sf._number(row.get('total_rating'))
    result = {'canonical_game_id': f'pc:igdb:{gid}', 'igdb_id': str(gid), 'display_title': sf._text(row['name'], 320),
            'description': sf._text(row.get('summary'), 6000) or None,
            'genres': sf._strings(row.get('genres')), 'themes': sf._strings(row.get('themes')),
            'game_modes': sf._strings(row.get('game_modes')), 'platforms': sf._strings(platforms),
            'rating': round(rating, 1) if 0 < rating <= 100 else None,
            'rating_count': max(0, int(sf._number(row.get('total_rating_count')))),
            'release_date': date, 'artwork': {'cover': art}, 'external_ids': {'igdb_id': str(gid)},
            'metadata_source': 'igdb-curated-cache'}
    result['screenshots'] = []
    for image in (row.get('screenshots') or [])[:12]:
        image_id = image.get('image_id') if isinstance(image, dict) else None
        if isinstance(image_id, str) and re.fullmatch('[A-Za-z0-9_-]{1,100}', image_id):
            result['screenshots'].append('https://images.igdb.com/igdb/image/upload/t_screenshot_big/'+image_id+'.jpg')
    result['videos'] = [{'video_id': v['video_id'], 'name': sf._text(v.get('name'), 160)}
                        for v in (row.get('videos') or [])[:8] if isinstance(v, dict)
                        and isinstance(v.get('video_id'), str) and re.fullmatch('[A-Za-z0-9_-]{11}', v['video_id'])]
    companies = row.get('involved_companies') or []
    for role in ('developer', 'publisher'):
        result[role+'s'] = sf._strings([c.get('company', {}).get('name') for c in companies if isinstance(c, dict) and c.get(role) and isinstance(c.get('company'), dict)], limit=8)
    return result


def _atomic_save(payload: dict[str, Any]):
    path = _path(); path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False).encode()
    if len(raw) > MAX_CACHE_BYTES:
        raise RuntimeError('curated_cache_too_large')
    fd, name = tempfile.mkstemp(prefix='rankings-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw); stream.flush(); os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def refresh(*, force: bool = False) -> dict[str, Any]:
    if not _LOCK.acquire(blocking=False):
        return {'started': False, 'reason': 'already_running'}
    try:
        cfg = settings(); creds = _credentials()
        if not cfg['enabled'] or not all(creds):
            return {'started': False, 'reason': 'disabled' if not cfg['enabled'] else 'not_configured'}
        previous = snapshot()
        if not force and previous and time.time() - previous.get('generatedUnix', 0) < cfg['refreshHours'] * 3600:
            return {'started': False, 'reason': 'fresh'}
        with _STATE_LOCK:
            _STATE.update(running=True, lastAttempt=time.time(), lastError=None)
        try:
            types = _query('popularity_types', 'fields name,external_popularity_source; limit 100;', creds)
            feeds = {}; games_by_id = {}; errors = {}
            fields = 'id,name,summary,first_release_date,platforms.name,genres.name,themes.name,game_modes.name,cover.image_id,total_rating,total_rating_count,game_type.type,screenshots.image_id,videos.video_id,videos.name,involved_companies.company.name,involved_companies.developer,involved_companies.publisher'
            for key, (title, names, source, metric) in PRIMITIVES.items():
                candidates = [r for r in types if str(r.get('name', '')).casefold() in names and r.get('external_popularity_source') == source]
                primitive_id = _positive_int(candidates[0].get('id')) if len(candidates) == 1 else None
                if not primitive_id:
                    errors[key] = 'metric_unavailable'; continue
                try:
                    values = _query('popularity_primitives', 'fields game_id,value,calculated_at; where popularity_type = ' + str(primitive_id) + '; sort value desc; limit 100;', creds)
                    rows = [{'igdbId': gid, 'value': sf._number(r.get('value')), 'calculatedAt': r.get('calculated_at') if isinstance(r.get('calculated_at'), int) else None}
                            for r in values if (gid := _positive_int(r.get('game_id')))]
                    feeds[key] = {'id': key, 'title': title, 'metric': metric, 'rows': rows[:100], 'source': 'IGDB PopScore', 'heuristic': False}
                except Exception:
                    errors[key] = 'provider_unavailable'
            now = int(time.time()); pc = 'platforms = (6)'
            queries = {
                'igdb_top_rated': f'{pc} & total_rating_count >= 50 & total_rating != null & first_release_date <= {now}; sort total_rating desc',
                'igdb_recent_hits': f'{pc} & first_release_date >= {now-90*86400} & first_release_date <= {now} & total_rating_count >= 10; sort total_rating desc',
                'igdb_upcoming': f'{pc} & first_release_date > {now} & first_release_date <= {now+365*86400}; sort first_release_date asc',
            }
            for key, where_sort in queries.items():
                try:
                    raw = _query('games', f'fields {fields}; where {where_sort}; limit 200;', creds)
                    rows = []
                    for row in raw:
                        game = _provider_game(row)
                        if game:
                            games_by_id[str(row['id'])] = game; rows.append({'igdbId': row['id'], 'value': game['rating'], 'calculatedAt': None})
                            if len(rows) >= 50: break
                    title, metric = GAME_FEEDS[key]
                    feeds[key] = {'id': key, 'title': title, 'metric': metric, 'rows': rows, 'source': 'IGDB', 'heuristic': False, 'sampleLimit':200}
                except Exception: errors[key] = 'provider_unavailable'
            wanted = sorted({r['igdbId'] for feed in feeds.values() for r in feed['rows']} - {int(i) for i in games_by_id})
            for offset in range(0, len(wanted), 200):
                chunk = wanted[offset:offset+200]
                raw = _query('games', f'fields {fields}; where id = ({",".join(map(str,chunk))}) & platforms = (6); limit 500;', creds)
                for row in raw:
                    game = _provider_game(row)
                    if game: games_by_id[str(row['id'])] = game
            # Partial failures keep the previous successful feed with its original age.
            for key, feed in feeds.items():
                feed['updatedUnix'] = time.time()
            for key in errors:
                old = previous.get('feeds', {}).get(key)
                if old and time.time() - old.get('updatedUnix', 0) < MAX_STALE_SECONDS:
                    feeds[key] = old
                    for row in old['rows']:
                        gid = str(row['igdbId'])
                        if gid in previous.get('games', {}): games_by_id.setdefault(gid, previous['games'][gid])
            if not feeds:
                raise RuntimeError('no_rankings_available')
            payload = {'cacheVersion': CACHE_VERSION, 'generatedUnix': time.time(),
                       'generatedAt': dt.datetime.now(dt.timezone.utc).isoformat(), 'feeds': feeds, 'games': games_by_id, 'errors': errors}
            _atomic_save(payload)
            with _STATE_LOCK: _STATE.update(lastSuccess=payload['generatedAt'], lastError=None)
            return {'started': True, 'refreshed': True, 'feedCount': len(feeds), 'partial': bool(errors)}
        except Exception as exc:
            # Never persist request exceptions: OAuth URLs may contain credentials.
            safe = str(exc) if type(exc) is RuntimeError and re.fullmatch('[a-z0-9_]+', str(exc)) else 'provider_unavailable'
            with _STATE_LOCK: _STATE['lastError'] = safe
            return {'started': True, 'refreshed': False, 'reason': safe}
        finally:
            with _STATE_LOCK: _STATE['running'] = False
    finally:
        _LOCK.release()


def request_refresh() -> dict[str, Any]:
    global _REFRESH_PENDING
    with _STATE_LOCK:
        if _STATE['running'] or _REFRESH_PENDING:
            return {'accepted': False, 'reason': 'already_running'}
    if not settings()['enabled'] or not all(_credentials()):
        return {'accepted': False, 'reason': 'disabled_or_not_configured'}
    with _STATE_LOCK:
        if _STATE['running'] or _REFRESH_PENDING:
            return {'accepted': False, 'reason': 'already_running'}
        _REFRESH_PENDING = True
    def run():
        global _REFRESH_PENDING
        try:
            refresh(force=True)
        finally:
            with _STATE_LOCK: _REFRESH_PENDING = False
    threading.Thread(target=run, daemon=True, name='discovery-rankings-refresh').start()
    return {'accepted': True}


def start():
    global _THREAD
    if os.getenv('GSH_DISCOVERY_RANKINGS_BACKGROUND', '1').lower() in {'0', 'false', 'off'}:
        return
    if _THREAD and _THREAD.is_alive():
        return
    _STOP.clear()
    def loop():
        if _STOP.wait(45): return
        while not _STOP.is_set():
            refresh()
            if _STOP.wait(300): break
    _THREAD = threading.Thread(target=loop, daemon=True, name='discovery-rankings')
    _THREAD.start()


def stop():
    _STOP.set()
