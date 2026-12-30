"""Links of a console game's page (0.1.405, ROMDeck GSH-ROM-20261129-101).

ROMDeck shows them in the « Community » tab of a game, as text and a QR code, and never opens
them itself. The links are the public ones IGDB publishes for the game the catalogue entry is
matched to, plus the Wikipedia article in the asked language that Wikidata links to the same
IGDB game (already kept for the descriptions, 0.1.387):

    IGDB game → websites (official site, wikis, Subreddit, Discord)
    IGDB game → Wikidata item (P5794) → Wikipedia article per language

Nothing is guessed from a title: a game without an IGDB match has no links. Kinds form a closed
set; ``manual`` and ``gsh_page`` are part of ROMDeck's set but have no source here (IGDB does not
publish manuals, GameSourceHub has no public page per game) and are never emitted. Store pages
and social networks are left out. Only HTTPS addresses are published, as IGDB gives them.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

CONTRACT_VERSION = 1
KINDS = ('gsh_page', 'official', 'manual', 'wiki', 'community')
KINDS_PROVIDED = ('official', 'wiki', 'community')
# IGDB website_types ids, read on 29 November 2026.
_IGDB_TYPES = {1: ('official', 'Site officiel'), 2: ('wiki', 'Wiki de la communauté'), 3: ('wiki', 'Wikipédia'),
               14: ('community', 'Reddit'), 18: ('community', 'Discord')}
_ORDER = {'official': 0, 'wiki': 1, 'community': 2}
_TTL = 30 * 86400
_BATCH = 500
_MAX_LINKS = 8
_LOCK = threading.Lock()
_CANCEL = threading.Event()
_THREAD = None
_STATE = {'status': 'idle'}


def _path():
    from app.paths import state_root
    return state_root() / 'data/identity/rom/links.sqlite3'


def _connect(readonly=False):
    path = _path()
    if readonly:
        return sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=30)
    con.executescript('CREATE TABLE IF NOT EXISTS links(igdb_id INTEGER, type_id INTEGER, url TEXT, trusted INTEGER,'
                      ' PRIMARY KEY(igdb_id, url));'
                      'CREATE TABLE IF NOT EXISTS checked(igdb_id INTEGER PRIMARY KEY, checked_at REAL);')
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return con


def safe_url(value) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if len(value) > 500 or any(ord(c) < 33 or ord(c) == 127 for c in value):
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    host = (parts.hostname or '').casefold()
    if parts.scheme != 'https' or not host or '.' not in host or parts.username or parts.password:
        return None
    return value


def _wikipedia(igdb_id: int, lang: str) -> list[dict]:
    """Wikipedia articles of the game in ``lang`` and in English, from the descriptions store."""
    from app.services import rom_descriptions
    wanted = [code for code in dict.fromkeys([lang, 'en']) if code]
    try:
        with closing(rom_descriptions._connect(readonly=True)) as con:
            rows = con.execute('SELECT s.lang,s.title FROM slugs g JOIN items i ON i.slug=g.slug JOIN sitelinks s ON s.qid=i.qid '
                               'WHERE g.igdb_id=?', (igdb_id,)).fetchall()
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return []
    out = []
    for code, title in rows:
        if code in wanted and isinstance(title, str) and title.strip():
            url = f'https://{code}.wikipedia.org/wiki/' + quote(title.strip().replace(' ', '_'), safe='()_,:\'!-.')
            out.append({'kind': 'wiki', 'label': f'Wikipédia ({code})', 'url': url, 'language': code,
                        'provenance': 'wikidata', 'trusted': True, '_rank': wanted.index(code)})
    return out


def for_game(metadata, lang='') -> dict:
    """``links`` of one game detail, best first; empty when the game has no IGDB match."""
    igdb = (metadata or {}).get('external_ids', {}).get('igdb_id') if isinstance(metadata, dict) else None
    lang = str(lang or '').strip().lower().split('-')[0]
    lang = lang if lang.isalpha() and 2 <= len(lang) <= 3 else ''
    links: list[dict] = []
    if isinstance(igdb, int) or (isinstance(igdb, str) and igdb.isdigit()):
        igdb = int(igdb)
        links.extend(_wikipedia(igdb, lang))
        try:
            with closing(_connect(readonly=True)) as con:
                rows = con.execute('SELECT type_id,url,trusted FROM links WHERE igdb_id=?', (igdb,)).fetchall()
        except (sqlite3.Error, OSError):
            rows = []
        for type_id, url, trusted in rows:
            kind, label = _IGDB_TYPES.get(type_id, (None, None))
            url = safe_url(url)
            if not kind or not url:
                continue
            language = None
            host = (urlsplit(url).hostname or '').casefold()
            if type_id == 3 and host.endswith('.wikipedia.org'):
                language = host.split('.')[0]
                label = f'Wikipédia ({language})'
            links.append({'kind': kind, 'label': label, 'url': url, 'language': language, 'provenance': 'igdb',
                          'trusted': None if trusted is None else bool(trusted), '_rank': 2 if type_id == 3 else 3})
    seen, out = set(), []
    for link in sorted(links, key=lambda l: (_ORDER[l['kind']], l['_rank'], l['label'], l['url'])):
        host = (urlsplit(link['url']).hostname or '').casefold()
        # One Wikipedia article per language: the Wikidata one first, IGDB's copy dropped.
        key = ('wikipedia', link.get('language')) if host.endswith('.wikipedia.org') else link['url'].rstrip('/').casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append({k: v for k, v in link.items() if k != '_rank'})
        if len(out) >= _MAX_LINKS:
            break
    return {'gameLinksContractVersion': CONTRACT_VERSION, 'links': out, 'linksDisplayAllowed': True,
            'linksOpenedByGameSourceHub': False}


def capabilities() -> dict:
    return {'gameLinksContractVersion': CONTRACT_VERSION, 'gameLinkKinds': list(KINDS),
            'gameLinkKindsProvided': list(KINDS_PROVIDED), 'gameLinksDisplayAllowed': True,
            'gameLinksMeaning': 'public_links_published_by_igdb_and_wikidata_for_the_matched_game_https_only'}


# Collection ---------------------------------------------------------------------------

def _state(**values):
    _STATE.update(values)


def status() -> dict:
    out = dict(_STATE)
    try:
        with closing(_connect(readonly=True)) as con:
            out['games'] = con.execute('SELECT COUNT(*) FROM checked').fetchone()[0]
            out['gamesWithLinks'] = con.execute('SELECT COUNT(DISTINCT igdb_id) FROM links').fetchone()[0]
    except (sqlite3.Error, OSError):
        out.update(games=0, gamesWithLinks=0)
    return out


def collect(*, max_requests=400, now=None, post=None, ids=None) -> dict:
    """Read the websites of every matched IGDB game, 500 games per request. Synchronous."""
    from app.services import rom_descriptions, rom_identity
    now = time.time() if now is None else now
    ids = rom_descriptions._matched_ids() if ids is None else sorted(set(ids))
    with closing(_connect()) as con:
        fresh = {i for (i,) in con.execute('SELECT igdb_id FROM checked WHERE checked_at>?', (now - _TTL,))}
    needed = [i for i in ids if i not in fresh]
    headers = None
    if post is None:
        headers = rom_identity._headers()
        post = lambda query: rom_identity._post('games', query, headers)
    done = requests = 0
    for offset in range(0, len(needed), _BATCH):
        if _CANCEL.is_set() or requests >= max_requests:
            break
        chunk = needed[offset:offset + _BATCH]
        _state(phase='websites', done=done, wanted=len(needed))
        rows = post(f'fields id,websites.url,websites.trusted,websites.type; where id = ({",".join(map(str, chunk))}); limit {_BATCH};')
        requests += 1
        found = {}
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and row.get('id') in chunk:
                found[row['id']] = [w for w in row.get('websites') or [] if isinstance(w, dict)]
        with closing(_connect()) as con:
            for gid in chunk:
                if gid not in found:
                    continue  # Not answered: asked again at the next collection.
                con.execute('DELETE FROM links WHERE igdb_id=?', (gid,))
                for site in found[gid]:
                    kind = site.get('type')
                    kind = kind.get('id') if isinstance(kind, dict) else kind
                    url = safe_url(site.get('url'))
                    if type(kind) is int and kind in _IGDB_TYPES and url:
                        trusted = site.get('trusted')
                        con.execute('INSERT OR REPLACE INTO links VALUES(?,?,?,?)',
                                    (gid, kind, url, None if trusted is None else int(bool(trusted))))
                con.execute('INSERT OR REPLACE INTO checked VALUES(?,?)', (gid, now))
            con.commit()
        done += len(chunk)
    return {'matched': len(ids), 'checked': done, 'requests': requests, 'remaining': max(0, len(needed) - done)}


def request_refresh(*, max_requests=400) -> dict:
    global _THREAD
    if not _LOCK.acquire(blocking=False):
        raise RuntimeError('rom_links_busy')
    _CANCEL.clear()
    _state(status='running', phase='starting', startedAt=datetime.now(timezone.utc).isoformat(), error=None)

    def worker():
        try:
            result = collect(max_requests=max_requests)
            _state(status='cancelled' if _CANCEL.is_set() else 'succeeded', phase='done', result=result,
                   finishedAt=datetime.now(timezone.utc).isoformat())
        except Exception as exc:  # Provider details stay out of the API.
            _state(status='failed', phase='done', error=type(exc).__name__)
        finally:
            _LOCK.release()

    _THREAD = threading.Thread(target=worker, name='rom-links', daemon=True)
    _THREAD.start()
    return status()


def cancel() -> dict:
    _CANCEL.set()
    return status()
