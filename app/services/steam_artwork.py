"""Steam store art for PC games that have no cover at all (0.1.318).

Some PC games carry an exact Steam app id but no IGDB cover and no source image (adult
or very small titles mostly). Steam publishes a portrait library capsule for most apps
and a landscape header for nearly all of them. They are used only:

* when the release has neither a source cover nor an IGDB cover;
* for the exact Steam app id already bound to the release (no title search);
* after a HEAD request proved the image exists. Results are cached 30 days (positive)
  or 7 days (missing), so an export makes at most a bounded number of requests.

A landscape header is never presented as a portrait cover: it becomes the background.

0.1.415: Steam no longer serves recent apps' art at the fixed ``steam/apps/<appid>/<name>``
address (404): it lives in a hashed folder (``<appid>/<hash>/library_capsule_2x.jpg``) that only
the store API names. ``IStoreBrowseService/GetItems`` (public, no key) gives these names, 50 apps
per request; the chosen address is still proven by a HEAD request. When the API cannot be read,
the old fixed address is tried as before. Old cache entries without an address are checked again.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from urllib.parse import quote

from app.paths import state_root

_CDN = 'https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{appid}/{name}'
_KINDS = {'cover': 'library_600x900_2x.jpg', 'background': 'header.jpg'}
_ASSETS = 'https://shared.akamai.steamstatic.com/store_item_assets/'
_STORE_API = 'https://api.steampowered.com/IStoreBrowseService/GetItems/v1/?input_json='
_STORE_BATCH = 50
# The asset names Steam gives for each kind, best first.
_STORE_KEYS = {'cover': ('library_capsule_2x', 'library_capsule'), 'background': ('header', 'header_2x')}
_SAFE_FORMAT = re.compile(r'^steam/apps/(\d+)/\$\{FILENAME\}(\?t=\d+)?$')
_SAFE_NAME = re.compile(r'^(?:[0-9a-f]{40}/)?[A-Za-z0-9_.\-]+\.(?:jpg|jpeg|png|webp)$')
_TTL_FOUND = 30 * 86400
_TTL_MISSING = 7 * 86400
_MAX_CHECKS = 400
_TIME_BUDGET = 120.0
_LOCK = threading.Lock()


def _path():
    return state_root() / 'data/identity-cache/steam-artwork.json'


def url(appid: int, kind: str) -> str:
    """The old fixed address, still valid for older apps."""
    return _CDN.format(appid=int(appid), name=_KINDS[kind])


def store_urls(appids, *, session=None) -> dict[int, dict[str, str]]:
    """Official asset addresses from Steam's store API: {appid: {kind: url}}.

    Raises on a network or format failure, so the caller can fall back to the fixed address.
    Only names that look like Steam's own (an optional 40-hex folder and an image name) are kept.
    """
    import requests
    out: dict[int, dict[str, str]] = {}
    ids = [int(a) for a in appids]
    for start in range(0, len(ids), _STORE_BATCH):
        chunk = ids[start:start + _STORE_BATCH]
        body = {'ids': [{'appid': a} for a in chunk], 'context': {'language': 'english', 'country_code': 'US'},
                'data_request': {'include_assets': True}}
        r = (session or requests).get(_STORE_API + quote(json.dumps(body, separators=(',', ':'))), timeout=(5, 20),
                                      headers={'User-Agent': 'GameSourceHub artwork check'})
        r.raise_for_status()
        for entry in (r.json().get('response') or {}).get('store_items') or []:
            appid = entry.get('appid')
            assets = entry.get('assets') if isinstance(entry.get('assets'), dict) else {}
            fmt = str(assets.get('asset_url_format') or '')
            m = _SAFE_FORMAT.match(fmt)
            if not isinstance(appid, int) or appid not in chunk or not m or int(m.group(1)) != appid:
                continue
            kinds = {}
            for kind, keys in _STORE_KEYS.items():
                name = next((str(assets[k]) for k in keys if isinstance(assets.get(k), str) and _SAFE_NAME.match(assets[k])), '')
                if name:
                    kinds[kind] = _ASSETS + fmt.replace('${FILENAME}', name)
            out[appid] = kinds
    return out


def _load() -> dict:
    try:
        data = json.loads(_path().read_text())
        return data if isinstance(data.get('apps'), dict) else {'apps': {}}
    except (OSError, ValueError):
        return {'apps': {}}


def _save(data: dict) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, separators=(',', ':')))
    tmp.replace(path)


def _head(target: str, session=None) -> bool | None:
    import requests
    try:
        r = (session or requests).head(target, timeout=(5, 10), allow_redirects=True,
                                       headers={'User-Agent': 'GameSourceHub artwork check'})
    except requests.RequestException:
        return None
    if r.status_code == 200 and str(r.headers.get('Content-Type', '')).startswith('image/'):
        return True
    if r.status_code in {403, 404, 410}:
        return False
    return None


def _appid(item) -> int | None:
    from app.services.identity import strong_ids
    value = strong_ids(item).get('steam_appid')
    try:
        appid = int(str(value))
    except (TypeError, ValueError):
        return None
    return appid if 0 < appid < 10**9 else None


def apply(items, *, head=None, now=None, store=None) -> dict:
    stats = {'items_without_cover': 0, 'steam_apps': 0, 'checks': 0, 'covers_added': 0, 'backgrounds_added': 0,
             'store_lookups': 0, 'store_fallback': False}
    needing: dict[int, list] = {}
    for item in items:
        artwork = item.artwork if isinstance(getattr(item, 'artwork', None), dict) else {}
        if artwork.get('cover') or artwork.get('igdb_cover'):
            continue
        stats['items_without_cover'] += 1
        appid = _appid(item)
        if appid:
            needing.setdefault(appid, []).append(item)
    stats['steam_apps'] = len(needing)
    if not needing:
        return stats
    now = time.time() if now is None else now
    started = time.monotonic()
    # Test runs and GSH_STEAM_ARTWORK_CHECKS=0 read the cache only (no network).
    network = head is not None or not (os.environ.get('PYTEST_CURRENT_TEST') or os.environ.get('GSH_STEAM_ARTWORK_CHECKS') == '0')
    # 0.1.445: one connection for the whole pass (up to 400 checks in 120 s) instead of a new
    # TCP+TLS handshake per request; only when nothing replaced the requests functions.
    from app.services import http_pool
    pooled = http_pool.new_session() if network and http_pool.genuine('get', 'head') and (head is None or store is None) else None
    if pooled is not None:
        from functools import partial
        head = head or partial(_head, session=pooled)
        store = store or partial(store_urls, session=pooled)
    try:
        return _apply(needing, stats, apps_now=now, started=started, network=network, head=head, store=store)
    finally:
        if pooled is not None:
            pooled.close()


def _apply(needing, stats, *, apps_now, started, network, head, store):
    now = apps_now

    def is_fresh(state) -> bool:
        # 0.1.415: an entry without its address predates the store API: check it again.
        return (isinstance(state, dict) and 'url' in state
                and now - float(state.get('at') or 0) < (_TTL_FOUND if state.get('ok') else _TTL_MISSING))

    with _LOCK:
        data = _load()
        apps = data['apps']
        changed = False
        stale = [a for a in sorted(needing) if not all(is_fresh((apps.get(str(a)) or {}).get(k)) for k in _KINDS)]
        official: dict[int, dict[str, str]] = {}
        if network and stale:
            todo = stale[:_MAX_CHECKS]
            try:
                official = (store or store_urls)(todo)
                stats['store_lookups'] = len(todo)
            except Exception:
                official = {}
                stats['store_fallback'] = True
        for appid in stale:
            entry = apps.get(str(appid)) or {}
            for kind in _KINDS:
                if is_fresh(entry.get(kind)):
                    continue
                if not network or stats['checks'] >= _MAX_CHECKS or time.monotonic() - started > _TIME_BUDGET:
                    break
                if stats['store_fallback'] or appid not in official:
                    target = url(appid, kind)  # API unreadable, or app not returned: old fixed address
                else:
                    target = official[appid].get(kind, '')
                if not target:
                    entry[kind] = {'ok': False, 'at': now, 'url': ''}  # Steam names no such asset
                    changed = True
                    continue
                ok = (head or _head)(target)
                stats['checks'] += 1
                if ok is None:
                    continue  # transient: neither proven present nor missing
                entry[kind] = {'ok': ok, 'at': now, 'url': target}
                changed = True
            if entry:
                apps[str(appid)] = entry
        if changed:
            _save(data)
    for appid, rows in needing.items():
        entry = apps.get(str(appid)) or {}
        for item in rows:
            art = dict(item.artwork or {})
            added = False
            if (entry.get('cover') or {}).get('ok'):
                art['cover'] = (entry.get('cover') or {}).get('url') or url(appid, 'cover')
                stats['covers_added'] += 1
                added = True
            if (entry.get('background') or {}).get('ok') and not (art.get('background') or art.get('hero')):
                art['background'] = (entry.get('background') or {}).get('url') or url(appid, 'background')
                stats['backgrounds_added'] += 1
                added = True
            if added:
                item.artwork = art
                item.extra = dict(item.extra or {})
                item.extra['artwork_provenance'] = {'provider': 'steam_store', 'steam_appid': appid,
                                                    'verification': 'http_head_200_image', 'scope': 'exact_steam_appid'}
    return stats
