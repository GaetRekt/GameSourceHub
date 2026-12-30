"""Game descriptions in the player's language for the console catalogue (0.1.387, ROMDeck GSH-ROM-20261128-100).

IGDB summaries are English only. A game matched to IGDB is linked to its Wikipedia articles
through Wikidata (« IGDB game ID », P5794, the IGDB slug), and the introduction of each article
is kept with its source and licence:

    IGDB id → IGDB slug → Wikidata item (P5794) → Wikipedia article per language → intro

Nothing is guessed from a title, and nothing is machine-translated. A language without an
article simply has no entry. The texts live in ``data/identity/rom/descriptions.sqlite3``,
outside the ROM snapshot, and are read when a game detail is served.

Wikipedia texts are under CC BY-SA 4.0: each one keeps its article URL and the licence, which
a client must show next to the text.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import urllib.parse
from contextlib import closing
from datetime import datetime, timezone

from app import __version__

CONTRACT_VERSION = 1
LICENSE = 'CC BY-SA 4.0'
LICENSE_URL = 'https://creativecommons.org/licenses/by-sa/4.0/'
_TTL = 30 * 86400
_MAX_CHARS = 2000
# Wikimedia asks for a contact in the User-Agent: the public project page, never a person.
_USER_AGENT = f'GameSourceHub/{__version__} (https://github.com/GaetRekt/GameSourceHub; rom-descriptions)'
_SPARQL = 'https://query.wikidata.org/sparql'
_PAUSE = float(os.environ.get('GSH_ROM_DESCRIPTION_PAUSE_SECONDS', '1.0'))
_SPARQL_PAUSE = float(os.environ.get('GSH_ROM_DESCRIPTION_SPARQL_PAUSE_SECONDS', '5.0'))
_RETRIES = 6
_SPARQL_BATCH = 100  # 0.1.389: 200 slugs with their articles could exceed the 60 s timeout
_MAX_WAIT = 300
_LOCK = threading.Lock()
_CANCEL = threading.Event()
_THREAD = None
_STATE = {'status': 'idle'}


def name_languages():
    raw = os.environ.get('GSH_ROM_NAME_LANGUAGES', 'en,fr,de,es,it,pt,nl,sv,da,fi,no,pl,cs,hu')
    return [c.strip().lower() for c in raw.split(',') if c.strip().isalpha() and 2 <= len(c.strip()) <= 3]


def names_by_igdb(ids):
    """Wikidata names (labels and aliases, Latin-script languages) of IGDB games, for
    title matching. Short or numeric-only names (« 007 ») are left out: they name a series."""
    ids = [int(i) for i in ids if str(i).isdigit()]
    out = {}
    if not ids:
        return out
    try:
        with closing(_connect(readonly=True)) as con:
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                marks = ','.join('?' * len(chunk))
                for igdb, name in con.execute(
                        'SELECT g.igdb_id,n.name FROM slugs g JOIN items i ON i.slug=g.slug JOIN names n ON n.qid=i.qid '
                        'WHERE g.igdb_id IN (' + marks + ')', chunk):
                    if name and len(name) >= 4 and not name.replace(' ', '').isdigit():
                        out.setdefault(igdb, set()).add(name)
    except (sqlite3.Error, OSError):
        return {}
    return {k: sorted(v) for k, v in out.items()}


def languages():
    raw = os.environ.get('GSH_ROM_DESCRIPTION_LANGUAGES', 'fr,de,es,it,pt,en')
    out = []
    for code in raw.split(','):
        code = code.strip().lower()
        if code and code.isalpha() and 2 <= len(code) <= 3 and code not in out:
            out.append(code)
    return out


def _path():
    from app.paths import state_root
    return state_root() / 'data/identity/rom/descriptions.sqlite3'


def _connect(readonly=False):
    path = _path()
    if readonly:
        return sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=30)
    con.executescript(
        'CREATE TABLE IF NOT EXISTS slugs(igdb_id INTEGER PRIMARY KEY, slug TEXT, checked_at REAL);'
        'CREATE TABLE IF NOT EXISTS items(slug TEXT PRIMARY KEY, qid TEXT, checked_at REAL);'
        'CREATE TABLE IF NOT EXISTS sitelinks(qid TEXT, lang TEXT, title TEXT, PRIMARY KEY(qid, lang));'
        'CREATE TABLE IF NOT EXISTS texts(lang TEXT, title TEXT, text TEXT, url TEXT, revision INTEGER, fetched_at REAL,'
        ' PRIMARY KEY(lang, title));'
        # 0.1.390: official names of the game per language (Wikidata labels and aliases).
        'CREATE TABLE IF NOT EXISTS names(qid TEXT, lang TEXT, name TEXT, PRIMARY KEY(qid, lang, name));'
        'CREATE TABLE IF NOT EXISTS names_checked(qid TEXT PRIMARY KEY, checked_at REAL);')
    return con


def for_game(metadata, lang=''):
    """Description fields of one game detail: ``descriptions``, their sources, the language
    of the main ``description`` and, when asked, the text chosen for ``lang``."""
    metadata = metadata or {}
    main = metadata.get('description') or None
    main_lang = 'en' if main and metadata.get('metadata_source') == 'igdb' else None
    descriptions, sources = {}, {}
    if main_lang:
        descriptions['en'] = main
        sources['en'] = {'provider': 'igdb', 'license': None, 'url': None}
    igdb = (metadata.get('external_ids') or {}).get('igdb_id')
    if igdb:
        try:
            with closing(_connect(readonly=True)) as con:
                rows = con.execute(
                    'SELECT s.lang,t.text,t.url,t.revision,t.fetched_at FROM slugs g JOIN items i ON i.slug=g.slug '
                    'JOIN sitelinks s ON s.qid=i.qid JOIN texts t ON t.lang=s.lang AND t.title=s.title '
                    'WHERE g.igdb_id=? AND t.text IS NOT NULL AND t.text<>\'\'', (int(igdb),)).fetchall()
        except (sqlite3.Error, OSError, ValueError, TypeError):
            rows = []
        for code, text, url, revision, fetched in rows:
            if code == 'en' and 'en' in descriptions:
                continue  # The IGDB summary stays the English text when it exists.
            descriptions[code] = text
            sources[code] = {'provider': 'wikipedia', 'license': LICENSE, 'licenseUrl': LICENSE_URL, 'url': url,
                             'revision': revision,
                             'retrievedAt': datetime.fromtimestamp(fetched, timezone.utc).isoformat() if fetched else None}
    out = {'descriptionsContractVersion': CONTRACT_VERSION, 'descriptionLanguage': main_lang,
           'descriptions': descriptions, 'descriptionSources': sources,
           'descriptionFallback': 'requested_language_then_en_then_description'}
    want = str(lang or '').strip().lower().split('-')[0]
    if want:
        chosen = want if want in descriptions else 'en' if 'en' in descriptions else None
        out['requestedLanguage'] = want
        out['localizedDescription'] = descriptions.get(chosen) if chosen else main
        out['localizedDescriptionLanguage'] = chosen if chosen else main_lang
    return out


def capabilities():
    return {'descriptionsContractVersion': CONTRACT_VERSION, 'descriptionLanguages': languages(),
            'descriptionsMeaning': 'igdb_summary_en_and_wikipedia_intro_per_language_via_wikidata_igdb_id_no_machine_translation',
            'descriptionLanguageParameter': 'lang'}


# Collection ---------------------------------------------------------------------------

def _open_json(url, accept):
    import urllib.request
    request = urllib.request.Request(url, headers={'User-Agent': _USER_AGENT, 'Accept': accept})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def _get_json(url, *, accept='application/json'):
    """GET a JSON document; on 429/5xx, a timeout or a dropped connection, wait (``Retry-After``
    when given) and try again (0.1.388, timeouts and 5xx 0.1.389)."""
    import urllib.error
    for attempt in range(_RETRIES):
        try:
            return _open_json(url, accept)
        except urllib.error.HTTPError as exc:
            if exc.code not in (429, 500, 502, 503, 504) or attempt == _RETRIES - 1 or _CANCEL.is_set():
                raise
            try:
                wait = float(exc.headers.get('Retry-After') or 0)
            except (TypeError, ValueError):
                wait = 0
        except (TimeoutError, ConnectionError, urllib.error.URLError):
            if attempt == _RETRIES - 1 or _CANCEL.is_set():
                raise
            wait = 0
        # Every retryable failure waits: never hammer a provider that asked to slow down.
        wait = min(_MAX_WAIT, max(wait, 15 * (attempt + 1)))
        _state(waitingSeconds=wait, throttled=_STATE.get('throttled', 0) + 1)
        _CANCEL.wait(wait)


def _state(**values):
    _STATE.update(values)


def status():
    job = dict(_STATE)
    try:
        with closing(_connect(readonly=True)) as con:
            counts = {code: n for code, n in con.execute(
                "SELECT lang,COUNT(*) FROM texts WHERE text IS NOT NULL AND text<>'' GROUP BY lang")}
            job['gamesWithItem'] = con.execute('SELECT COUNT(*) FROM slugs g JOIN items i ON i.slug=g.slug WHERE i.qid IS NOT NULL').fetchone()[0]
    except (sqlite3.Error, OSError):
        counts = {}
    job['textsByLanguage'] = counts
    job['languages'] = languages()
    return job


def _matched_ids():
    from app.services import rom_discovery as rd
    with closing(sqlite3.connect(rd._path().as_uri() + '?mode=ro', uri=True, timeout=5)) as con:
        return sorted({int(i) for (i,) in con.execute(
            "SELECT DISTINCT json_extract(meta,'$.external_ids.igdb_id') FROM games "
            "WHERE json_extract(meta,'$.external_ids.igdb_id') IS NOT NULL") if str(i).isdigit()})


def _fresh(checked):
    return checked is not None and time.time() - checked < _TTL


def collect(*, max_requests=4000):
    """Fill the description store. Synchronous; run in a background thread."""
    from app.services import rom_identity as identity
    budget = [max_requests]
    langs = languages()
    ids = _matched_ids()
    with closing(_connect()) as con:
        known = {i: c for i, c in con.execute('SELECT igdb_id,checked_at FROM slugs')}
        missing = [i for i in ids if not _fresh(known.get(i))]
        _state(phase='igdb_slugs', igdbIds=len(ids), slugsMissing=len(missing))
        if missing:
            headers = identity._headers()
            for start in range(0, len(missing), 500):
                if budget[0] <= 0 or _CANCEL.is_set():
                    return
                chunk = missing[start:start + 500]
                rows = identity._post('games', f'fields id,slug; where id = ({",".join(map(str, chunk))}); limit 500;', headers)
                budget[0] -= 1
                found = {r['id']: r.get('slug') for r in rows if isinstance(r, dict) and type(r.get('id')) is int}
                now = time.time()
                con.executemany('INSERT OR REPLACE INTO slugs VALUES(?,?,?)', [(i, found.get(i), now) for i in chunk])
                con.commit()
        slugs = [s for (s,) in con.execute('SELECT slug FROM slugs WHERE slug IS NOT NULL')]
        seen = {s: c for s, c in con.execute('SELECT slug,checked_at FROM items')}
        todo = [s for s in slugs if not _fresh(seen.get(s))]
        _state(phase='wikidata', slugsToCheck=len(todo))
        wanted = ' '.join('"' + code + '"' for code in langs)
        for start in range(0, len(todo), _SPARQL_BATCH):
            if budget[0] <= 0 or _CANCEL.is_set():
                return
            chunk = todo[start:start + _SPARQL_BATCH]
            values = ' '.join(json.dumps(s) for s in chunk)
            query = ('SELECT ?slug ?item ?lang ?title WHERE { VALUES ?slug { ' + values + ' } ?item wdt:P5794 ?slug . '
                     'OPTIONAL { ?article schema:about ?item ; schema:inLanguage ?lang ; schema:isPartOf ?wiki ; schema:name ?title . '
                     'FILTER(?lang IN (' + wanted.replace(' ', ',') + ')) FILTER(CONTAINS(STR(?wiki), ".wikipedia.org/")) } }')
            data = _get_json(_SPARQL + '?' + urllib.parse.urlencode({'query': query, 'format': 'json'}),
                             accept='application/sparql-results+json')
            budget[0] -= 1
            items, links = {}, []
            for b in data.get('results', {}).get('bindings', []):
                slug = b['slug']['value']
                qid = b['item']['value'].rsplit('/', 1)[-1]
                # One IGDB slug on two Wikidata items is ambiguous: keep none.
                items[slug] = qid if items.get(slug, qid) == qid else ''
                if 'lang' in b and 'title' in b:
                    links.append((qid, b['lang']['value'], b['title']['value']))
            now = time.time()
            con.executemany('INSERT OR REPLACE INTO items VALUES(?,?,?)', [(s, items.get(s) or None, now) for s in chunk])
            con.executemany('INSERT OR REPLACE INTO sitelinks VALUES(?,?,?)', links)
            con.commit()
            time.sleep(_SPARQL_PAUSE)
        # 0.1.390: labels and aliases of each item, used to recognise translated titles.
        qids = [q for (q,) in con.execute(
            'SELECT DISTINCT i.qid FROM items i LEFT JOIN names_checked c ON c.qid=i.qid '
            'WHERE i.qid IS NOT NULL AND (c.checked_at IS NULL OR c.checked_at<?)', (time.time() - _TTL,))]
        _state(phase='wikidata_names', itemsToName=len(qids))
        wanted_names = '|'.join(name_languages())
        for start in range(0, len(qids), 50):
            if budget[0] <= 0 or _CANCEL.is_set():
                return
            chunk = qids[start:start + 50]
            data = _get_json('https://www.wikidata.org/w/api.php?' + urllib.parse.urlencode(
                {'action': 'wbgetentities', 'ids': '|'.join(chunk), 'props': 'labels|aliases',
                 'languages': wanted_names, 'format': 'json'}))
            budget[0] -= 1
            rows = []
            for qid, entity in (data.get('entities') or {}).items():
                for code, label in (entity.get('labels') or {}).items():
                    rows.append((qid, code, label.get('value')))
                for code, aliases in (entity.get('aliases') or {}).items():
                    rows.extend((qid, code, a.get('value')) for a in aliases)
            now = time.time()
            con.executemany('INSERT OR IGNORE INTO names VALUES(?,?,?)', [r for r in rows if r[2]])
            con.executemany('INSERT OR REPLACE INTO names_checked VALUES(?,?)', [(q, now) for q in chunk])
            con.commit()
            time.sleep(_PAUSE)
        for code in langs:
            titles = [t for (t,) in con.execute(
                'SELECT DISTINCT s.title FROM sitelinks s JOIN items i ON i.qid=s.qid LEFT JOIN texts t ON t.lang=s.lang AND t.title=s.title '
                'WHERE s.lang=? AND (t.fetched_at IS NULL OR t.fetched_at<?)', (code, time.time() - _TTL))]
            _state(phase='wikipedia', language=code, titlesToFetch=len(titles))
            for start in range(0, len(titles), 20):
                if budget[0] <= 0 or _CANCEL.is_set():
                    return
                chunk = titles[start:start + 20]
                params = {'action': 'query', 'prop': 'extracts|info', 'exintro': 1, 'explaintext': 1, 'exlimit': 20,
                          'redirects': 1, 'inprop': 'url', 'titles': '|'.join(chunk), 'format': 'json', 'formatversion': 2}
                data = _get_json(f'https://{code}.wikipedia.org/w/api.php?' + urllib.parse.urlencode(params))
                budget[0] -= 1
                query = data.get('query') or {}
                # A requested title may be normalised or redirected before the page answers.
                back = {}
                for step in (query.get('normalized') or []) + (query.get('redirects') or []):
                    back[step['to']] = back.get(step['from'], step['from'])
                now = time.time()
                rows = []
                answered = set()
                for page in query.get('pages') or []:
                    title = back.get(page.get('title'), page.get('title'))
                    text = ' '.join(str(page.get('extract') or '').split('\n\n')).strip()
                    if len(text) > _MAX_CHARS:
                        text = text[:_MAX_CHARS].rsplit(' ', 1)[0] + '…'
                    rows.append((code, title, text or None, page.get('fullurl'), page.get('lastrevid'), now))
                    answered.add(title)
                rows += [(code, t, None, None, None, now) for t in chunk if t not in answered]
                con.executemany('INSERT OR REPLACE INTO texts VALUES(?,?,?,?,?,?)', rows)
                con.commit()
                time.sleep(_PAUSE)


def request_refresh(*, max_requests=4000):
    global _THREAD
    if not _LOCK.acquire(blocking=False):
        raise RuntimeError('rom_descriptions_busy')
    _CANCEL.clear()
    _state(status='running', phase='starting', startedAt=datetime.now(timezone.utc).isoformat(), error=None)

    def worker():
        try:
            collect(max_requests=max_requests)
            _state(status='cancelled' if _CANCEL.is_set() else 'succeeded', phase='done',
                   finishedAt=datetime.now(timezone.utc).isoformat())
        except Exception as exc:  # Provider details stay out of the API.
            _state(status='failed', phase='done', error=type(exc).__name__)
        finally:
            _LOCK.release()

    _THREAD = threading.Thread(target=worker, name='rom-descriptions', daemon=True)
    _THREAD.start()
    return status()


def cancel():
    _CANCEL.set()
    return status()
