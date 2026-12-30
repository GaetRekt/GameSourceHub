"""Dead links reported by GameDeck and ROMDeck, checked again before anything is removed (0.1.403).

Request of the owner, 29 November 2026: a client that meets a link that is really dead tells
GameSourceHub; GameSourceHub goes back to the source page to see whether the link was
replaced there, and removes the dead one so the catalogue stops carrying it.

A report is a claim, not a verdict. Nothing is removed on the client's word alone:

1. GameSourceHub checks the link itself, the way its hourly recheck does (resolution for a
   hoster or a relay, bounded HTTP inspection for a direct ROM file).
2. It reads the release page on the source site once and looks for the exact address.
3. It decides:

   - link seen working by GameSourceHub: kept (``not_confirmed``); the cause is on the
     client's side (network, region, provenance) or was temporary;
   - link seen dead by GameSourceHub: removed (``removed``), or ``replaced_at_source`` when
     the source page no longer carries it but carries its other links;
   - check inconclusive (challenge, timeout, unfollowed relay): removed only if the source
     page no longer carries it, or if a second independent report confirms it (another
     client, or the same client at least six hours later); otherwise checked again later and
     finally kept (``kept_unconfirmed``).

Removal is the existing link-health exclusion: the exact address is excluded from what the
catalogue serves (a method that loses a required part disappears with it), the source
manifests stay untouched, and an hourly recheck that later sees the link working lifts the
exclusion. A link replaced at the source comes back in its new form with the next scan of
that source, which the status lists as wanted. Only the address, the source name and the
identities of the release travel here; no cookie, header or client network detail.
"""
from __future__ import annotations

import html
import json
import re
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from typing import Any
from urllib.parse import unquote, urlsplit

from app.services import link_health as health

CONTRACT_VERSION = 1
CLIENTS = ('gamedeck', 'romdeck')
CATALOGS = ('pc', 'rom')
# Durable statements only. What a client must not report as dead is listed in the contract.
KINDS = ('host_file_deleted', 'http_not_found', 'link_expired')
NOT_DEAD = ('timeout', 'rate_limited', 'server_error', 'challenge', 'login_required', 'referrer_required',
            'quota_exceeded', 'tls_error', 'forbidden', 'region_blocked', 'unknown')
STATES = ('pending', 'removed', 'replaced_at_source', 'not_confirmed', 'kept_unconfirmed')
FINAL = {'removed', 'replaced_at_source', 'not_confirmed', 'kept_unconfirmed'}
FIRST_CHECK_DELAY = 60
RECHECK_AFTER = 6 * 3600
CORROBORATION_GAP = 6 * 3600
CORROBORATION_WINDOW = 7 * 86400
MAX_ATTEMPTS = 4
MAX_ROWS = 5000
MAX_PER_HOUR = 120
PAGE_MAX_BYTES = 3 * 1024 * 1024
_WORKING_INSPECTIONS = {'zip_directory', '7z_directory', '7z_archive', 'rar_archive', 'atari7800_rom', 'unrecognized_format'}
_RATE: dict[str, list[float]] = {}
_RATE_LOCK = threading.Lock()


class ReportError(Exception):
    def __init__(self, status: int, code: str, **extra: Any):
        super().__init__(code)
        self.status, self.body = status, {'contractVersion': CONTRACT_VERSION, 'code': code, **extra}


def _connect():
    con = health._write()
    con.execute('CREATE TABLE IF NOT EXISTS reports(id TEXT PRIMARY KEY,hash TEXT,url TEXT,source TEXT,catalog TEXT,'
                'release_id TEXT,link_id TEXT,page_url TEXT,siblings TEXT,direct INTEGER,client TEXT,client_version TEXT,'
                'kind TEXT,http_status INTEGER,host_message TEXT,observed_at REAL,received_at REAL,state TEXT,'
                'decision TEXT,attempts INTEGER,next_check REAL,decided_at REAL)')
    con.execute('CREATE INDEX IF NOT EXISTS reports_hash ON reports(hash)')
    con.execute('CREATE INDEX IF NOT EXISTS reports_due ON reports(state,next_check)')
    return con


def _text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ''
    value = ''.join(c for c in value if c.isprintable()).strip()
    return value[:limit]


def _when(value: Any, now: float) -> float:
    if value in (None, ''):
        return now
    if not isinstance(value, str) or len(value) > 40:
        raise ReportError(400, 'invalid_observed_at')
    try:
        moment = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise ReportError(400, 'invalid_observed_at') from None
    if moment.tzinfo is None:
        raise ReportError(400, 'invalid_observed_at')
    stamp = moment.timestamp()
    if stamp > now + 600 or stamp < now - 30 * 86400:
        raise ReportError(400, 'observed_at_out_of_range')
    return stamp


def _iso(stamp: Any) -> str | None:
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec='seconds') if stamp else None


def _rate(client: str, now: float) -> None:
    with _RATE_LOCK:
        recent = [t for t in _RATE.get(client, []) if t > now - 3600]
        if len(recent) >= MAX_PER_HOUR:
            _RATE[client] = recent
            raise ReportError(429, 'link_report_rate_limited', retryable=True, retryAfterSeconds=600)
        recent.append(now)
        _RATE[client] = recent


def _pc_link(release_id: str, link_id: str) -> dict[str, Any]:
    from app.services import store_downloads as sd
    try:
        release = sd.release(release_id, wait=False)
    except KeyError:
        raise ReportError(404, 'release_not_published') from None
    except RuntimeError:
        raise ReportError(503, 'catalog_preparing', retryable=True, retryAfterSeconds=60) from None
    except ValueError:
        raise ReportError(404, 'release_not_published') from None
    urls = [u.get('url') if isinstance(u, dict) else u for u in release.get('uris') or []]
    ids = list(release.get('uri_ids') or [])
    if len(ids) != len(urls) or link_id not in ids:
        raise ReportError(404, 'link_not_published')
    url = urls[ids.index(link_id)]
    page = release.get('sourcePageUrl')
    if not page:
        try:
            with closing(sqlite3.connect(sd._path().as_uri() + '?mode=ro', uri=True, timeout=2)) as con:
                row = con.execute('SELECT payload FROM releases WHERE release_id=?', (release_id,)).fetchone()
            candidate = (sd.decode_payload(row[0]) or {}).get('page_url') if row else None
            page = candidate if isinstance(candidate, str) and candidate.startswith('https://') and sd._safe_url(candidate) else None
        except (OSError, sqlite3.Error, ValueError):
            page = None
    siblings = [u for u in urls if isinstance(u, str) and u != url][:40]
    return {'url': url, 'source': _resolver_source(release.get('source_id') or release.get('source')), 'page_url': page,
            'siblings': siblings, 'direct': False}


def _rom_link(release_id: str, link_id: str) -> dict[str, Any]:
    from app.services import rom_discovery
    try:
        release = rom_discovery.download_release(release_id)
    except KeyError:
        raise ReportError(404, 'release_not_published') from None
    except RuntimeError:
        raise ReportError(503, 'catalog_preparing', retryable=True, retryAfterSeconds=60) from None
    except ValueError:
        raise ReportError(404, 'link_not_published') from None
    artifacts = list(release.get('artifacts') or []) + list(release.get('supplemental_artifacts') or [])
    chosen = [a for a in artifacts if a.get('artifact_id') == link_id]
    if len(chosen) != 1 or not isinstance(chosen[0].get('url'), str):
        raise ReportError(404, 'link_not_published')
    artifact = chosen[0]
    page = artifact.get('page_url')
    page = page if isinstance(page, str) and page.startswith('https://') else None
    siblings = [a['url'] for a in artifacts if isinstance(a.get('url'), str) and a is not artifact and a.get('page_url') == artifact.get('page_url')][:40]
    return {'url': artifact['url'], 'source': str(artifact.get('source') or ''), 'page_url': page, 'siblings': siblings,
            'direct': artifact.get('direct') is True and not artifact.get('requires_resolution')}


def _resolver_source(value: Any) -> str:
    # The resolver names DODI « dodi » (Zovo relays are only accepted for it).
    value = str(value or '').strip()
    return 'dodi' if value.casefold() == 'dodi' else value


def submit(payload: Any, *, now: float | None = None) -> tuple[int, dict[str, Any]]:
    """Validate and store one report; returns (HTTP status, body). Never touches the network."""
    now = time.time() if now is None else now
    try:
        if not isinstance(payload, dict):
            raise ReportError(400, 'invalid_link_report')
        allowed = {'client', 'clientVersion', 'catalog', 'releaseId', 'linkId', 'kind', 'httpStatus', 'hostMessage', 'observedAt'}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ReportError(400, 'unknown_fields', fields=unknown[:10])
        client = payload.get('client')
        if client not in CLIENTS:
            raise ReportError(400, 'invalid_client', acceptedClients=list(CLIENTS))
        catalog = payload.get('catalog')
        if catalog not in CATALOGS:
            raise ReportError(400, 'invalid_catalog', acceptedCatalogs=list(CATALOGS))
        release_id, link_id = _text(payload.get('releaseId'), 128), _text(payload.get('linkId'), 256)
        if not release_id or not link_id or release_id != payload.get('releaseId') or link_id != payload.get('linkId'):
            raise ReportError(400, 'invalid_link_identity')
        kind = payload.get('kind')
        if kind not in KINDS:
            raise ReportError(422, 'not_a_dead_link_observation', acceptedKinds=list(KINDS), notDeadKinds=list(NOT_DEAD))
        status_code = payload.get('httpStatus')
        if status_code is not None and (isinstance(status_code, bool) or not isinstance(status_code, int) or not 100 <= status_code <= 599):
            raise ReportError(400, 'invalid_http_status')
        if kind == 'http_not_found' and status_code not in (404, 410):
            raise ReportError(422, 'not_a_dead_link_observation', detail='http_not_found_requires_404_or_410',
                              acceptedKinds=list(KINDS), notDeadKinds=list(NOT_DEAD))
        observed = _when(payload.get('observedAt'), now)
        _rate(client, now)
        link = (_pc_link if catalog == 'pc' else _rom_link)(release_id, link_id)
        url = link['url']
        digest = health.key(url)
        with health._LOCK, closing(_connect()) as con:
            same = con.execute("SELECT id,state FROM reports WHERE hash=? AND client=? AND received_at>? ORDER BY received_at DESC LIMIT 1",
                               (digest, client, now - 86400)).fetchone()
            if same and same[1] == 'pending':
                return 200, {**_public(con, same[0]), 'duplicate': True}
            report_id = 'lr_' + secrets.token_hex(8)
            con.execute('INSERT INTO reports VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (report_id, digest, url, link['source'][:96], catalog, release_id, link_id, link['page_url'],
                         json.dumps(link['siblings']), int(bool(link['direct'])), client,
                         _text(payload.get('clientVersion'), 64), kind, status_code, _text(payload.get('hostMessage'), 200),
                         observed, now, 'pending', None, 0, now + FIRST_CHECK_DELAY, None))
            con.execute('DELETE FROM reports WHERE id IN (SELECT id FROM reports ORDER BY (state=\'pending\') DESC,received_at DESC LIMIT -1 OFFSET ?)', (MAX_ROWS,))
            con.commit()
            return 202, {**_public(con, report_id), 'duplicate': False}
    except ReportError as error:
        return error.status, error.body


def _public(con, report_id: str) -> dict[str, Any] | None:
    row = con.execute('SELECT id,catalog,release_id,link_id,client,kind,received_at,state,decision,attempts,next_check,decided_at,url '
                      'FROM reports WHERE id=?', (report_id,)).fetchone()
    if not row:
        return None
    decision = json.loads(row[8]) if row[8] else None
    return {'contractVersion': CONTRACT_VERSION, 'reportId': row[0], 'catalog': row[1], 'releaseId': row[2], 'linkId': row[3],
            'client': row[4], 'kind': row[5], 'receivedAt': _iso(row[6]), 'state': row[7], 'final': row[7] in FINAL,
            'decision': decision, 'attempts': row[9], 'nextCheckAt': None if row[7] in FINAL else _iso(row[10]),
            'decidedAt': _iso(row[11]), 'host': (urlsplit(row[12]).hostname or None) if row[12] else None,
            'statusPath': f'/api/link-reports/{row[0]}'}


def get(report_id: str) -> dict[str, Any] | None:
    if not isinstance(report_id, str) or not re.fullmatch(r'lr_[0-9a-f]{16}', report_id) or not health.path().is_file():
        return None
    with closing(_connect()) as con:
        return _public(con, report_id)


def _own_check(row: dict[str, Any]) -> tuple[str, str]:
    """What GameSourceHub sees of the link now: working, dead or unknown (with a short basis)."""
    url, source, started = row['url'], row['source'], time.time()
    token = health.RECHECK.set(True)
    try:
        if row['catalog'] == 'rom' and row['direct']:
            from app.services.rom_payload_inspection import inspect
            result = inspect({'url': url, 'artifact_id': row['hash'], 'source': source, 'direct': True})
            if result.get('kind') in _WORKING_INSPECTIONS:
                return 'working', 'inspection_' + str(result.get('kind'))
        else:
            from app.services.download_resolution import resolve_download
            result = resolve_download({'url': url, 'source': source, 'probe': True})
            # 0.1.448: the same explicit-evidence rule as the hourly recheck. A target that only
            # answered an HTML or JSON error body (a landing page, a throttling notice) is not a
            # confirmation that the file is gone; before, any « broken » verdict was.
            verdict, reason = health.resolver_verdict(result)
            if verdict == 'working':
                return 'working', 'resolution_ready'
            if verdict == 'dead':
                return 'dead', 'resolution_' + str(reason)
    except Exception:
        return 'unknown', 'check_failed'
    finally:
        health.RECHECK.reset(token)
    seen = _recorded(url)
    if seen and seen[2] >= started and seen[0] == 'working':
        return 'working', 'observation_working'
    if seen and seen[2] >= started and seen[1] in (health.DEAD_REASONS | {'http_not_found'}):
        return 'dead', 'observation_' + seen[1]
    return 'unknown', 'not_conclusive'


def _recorded(url: str):
    try:
        with closing(sqlite3.connect(health.path().as_uri() + '?mode=ro', uri=True, timeout=2)) as con:
            return con.execute('SELECT state,reason,checked FROM links WHERE hash=?', (health.key(url),)).fetchone()
    except sqlite3.Error:
        return None


def _forms(url: str) -> set[str]:
    forms = {url, url.replace('&', '&amp;')}
    if url.startswith('magnet:'):
        match = re.search(r'btih:([0-9A-Za-z]{32,40})', url)
        if match:
            forms |= {match.group(1).lower(), match.group(1).upper()}
    else:
        # 0.1.448: the catalogue keeps a normalised address; the page may carry it with the
        # other scheme, « www. », a trailing slash, a fragment, or percent-encoded inside a
        # redirect link. The host and path (path case kept: hoster ids are case-sensitive)
        # are enough to recognise the same link, so a page still listing it is never read as
        # « absent » (which removes the link).
        try:
            parts = urlsplit(url)
        except ValueError:
            parts = None
        host = (parts.hostname or '').casefold().removeprefix('www.') if parts else ''
        path = (parts.path or '').rstrip('/') if parts else ''
        if host and len(path) >= 4:
            forms.add(host + path)
            if parts.query:
                forms.add(host + path + '?' + parts.query)
    return {f for f in forms if len(f) >= 12}


def _page_texts(page_html: str) -> list[str]:
    text = page_html or ''
    plain = html.unescape(text)
    out = [text, plain]
    try:
        decoded = unquote(plain)
    except ValueError:
        decoded = plain
    if decoded != plain:
        out.append(decoded)
    # « host/path » forms are compared on a copy without « www. » after the scheme.
    out += [re.sub(r'(?i)(https?:(?://|%2f%2f))www\.', r'\1', value) for value in out]
    return out


def _listed(texts: list[str], url: str) -> bool:
    return any(form in value for form in _forms(url) for value in texts)


def page_state(page_html: str, url: str, siblings: list[str]) -> str:
    """present / absent / unknown. « absent » needs proof that the page lists links at all:
    another link of the same release, or a link to the same host, must still be there."""
    texts = _page_texts(page_html)
    plain = texts[1]
    if _listed(texts, url):
        return 'present'
    if any(_listed(texts, other) for other in siblings if isinstance(other, str)):
        return 'absent'
    host = (urlsplit(url).hostname or '').casefold().removeprefix('www.') if not url.startswith('magnet:') else ''
    if host and re.search(r'https?://(?:www\.)?' + re.escape(host) + r'[/"\'?#]', plain, re.I):
        return 'absent'
    if url.startswith('magnet:') and re.search(r'magnet:\?xt=urn:btih:', plain, re.I):
        return 'absent'
    return 'unknown'


def _page_check(row: dict[str, Any]) -> str:
    page = row.get('page_url')
    if not page or not page.startswith('https://'):
        return 'unknown'
    from app.services.download_resolution import _DEFAULT_UA, _open_session, _safe_public_http_url
    if not _safe_public_http_url(page):
        return 'unknown'
    opened: list[Any] = []
    try:
        session = _open_session(opened)
        response = session.get(page, headers={'User-Agent': _DEFAULT_UA}, timeout=20, allow_redirects=True, stream=True)
        try:
            if int(response.status_code) != 200:
                return 'unknown'
            body = b''
            for chunk in response.iter_content(65536):
                body += chunk
                if len(body) > PAGE_MAX_BYTES:
                    return 'unknown'
        finally:
            response.close()
        text = body.decode('utf-8', 'replace')
        from app.services.hoster_flows import active_challenge
        if active_challenge(text) or re.search(r'cf-chl-', text, re.I):
            return 'unknown'
        return page_state(text, row['url'], json.loads(row.get('siblings') or '[]'))
    except Exception:
        return 'unknown'
    finally:
        for session in opened:
            try:
                session.close()
            except Exception:
                pass


def _corroborated(con, row: dict[str, Any]) -> bool:
    """Another independent report of the same address, still meaningful now.

    0.1.448: a report that GameSourceHub saw disproved (the link worked: ``not_confirmed``)
    corroborates nothing, and an old report says nothing about the link today: only reports
    received within CORROBORATION_WINDOW count. Before, a report refuted months earlier was
    enough to remove the link on an inconclusive check."""
    others = con.execute("SELECT client,observed_at FROM reports WHERE hash=? AND id!=? AND state!='not_confirmed' AND received_at>?",
                         (row['hash'], row['id'], float(row['received_at'] or 0) - CORROBORATION_WINDOW)).fetchall()
    return any(client != row['client'] or abs(float(observed or 0) - float(row['observed_at'] or 0)) >= CORROBORATION_GAP
               for client, observed in others)


def _decide(row: dict[str, Any], own: tuple[str, str], page: str, corroborated: bool) -> tuple[str, str | None, str]:
    """(state, link-health reason to record or None, basis)."""
    state, basis = own
    if state == 'working':
        return 'not_confirmed', None, basis
    if state == 'dead':
        if page == 'absent':
            return 'replaced_at_source', 'replaced_at_source', basis + '+source_page_changed'
        return 'removed', 'reported_dead', basis + ('+source_page_unchanged' if page == 'present' else '+source_page_unread')
    if page == 'absent':
        return 'replaced_at_source', 'replaced_at_source', 'source_page_changed'
    if corroborated:
        return 'removed', 'reported_dead', 'corroborated_client_reports+' + ('source_page_unchanged' if page == 'present' else 'source_page_unread')
    return 'pending', None, basis


def process(limit: int = 2, *, now: float | None = None) -> dict[str, int]:
    """Check due reports (called by the link-health automation when the server is idle)."""
    if not health.path().is_file():
        return {'checked': 0}
    now = time.time() if now is None else now
    with closing(_connect()) as con:
        con.row_factory = sqlite3.Row
        due = [dict(r) for r in con.execute("SELECT * FROM reports WHERE state='pending' AND next_check<=? ORDER BY received_at LIMIT ?",
                                            (now, max(1, min(int(limit), 10)))).fetchall()]
    counts = {'checked': 0, 'removed': 0, 'replaced_at_source': 0, 'not_confirmed': 0, 'pending': 0, 'kept_unconfirmed': 0}
    for row in due:
        own = _own_check(row)
        page = _page_check(row) if own[0] != 'working' else 'not_read'
        with health._LOCK, closing(_connect()) as con:
            current = con.execute('SELECT state FROM reports WHERE id=?', (row['id'],)).fetchone()
            if not current or current[0] != 'pending':
                continue
            state, reason, basis = _decide(row, own, page, _corroborated(con, row))
            attempts = int(row['attempts'] or 0) + 1
            if state == 'pending' and attempts >= MAX_ATTEMPTS:
                state = 'kept_unconfirmed'
            decision = {'basis': basis, 'gameSourceHubCheck': own[0], 'sourcePage': page,
                        'linkExcluded': bool(reason), 'sourceRefreshWanted': state == 'replaced_at_source'}
            stamp = time.time()
            if state == 'pending':
                con.execute('UPDATE reports SET attempts=?,next_check=?,decision=? WHERE id=?',
                            (attempts, stamp + RECHECK_AFTER, json.dumps(decision), row['id']))
            else:
                # Every open report of the same address gets the same answer.
                con.execute("UPDATE reports SET state=?,decision=?,attempts=?,decided_at=? WHERE hash=? AND state='pending'",
                            (state, json.dumps(decision), attempts, stamp, row['hash']))
            con.commit()
        if reason:
            health.record(row['url'], reason, source=row['source'], kind='rom' if row['catalog'] == 'rom' and row['direct'] else 'pc')
        counts['checked'] += 1
        counts[state] = counts.get(state, 0) + 1
    return counts


def summary(now: float | None = None) -> dict[str, Any]:
    if not health.path().is_file():
        return {'contractVersion': CONTRACT_VERSION, 'pending': 0, 'states': {}, 'sourceRefreshWanted': []}
    now = time.time() if now is None else now
    with closing(_connect()) as con:
        states = dict(con.execute('SELECT state,COUNT(*) FROM reports GROUP BY state').fetchall())
        wanted = con.execute("SELECT source,COUNT(DISTINCT hash) FROM reports WHERE state='replaced_at_source' AND decided_at>? "
                             "GROUP BY source ORDER BY 2 DESC", (now - 30 * 86400,)).fetchall()
    return {'contractVersion': CONTRACT_VERSION, 'pending': states.get('pending', 0), 'states': states,
            'sourceRefreshWanted': [{'source': s, 'replacedLinks': n} for s, n in wanted]}


def contract() -> dict[str, Any]:
    return {'linkReportsSupported': True, 'linkReportContractVersion': CONTRACT_VERSION, 'linkReportPath': '/api/link-reports',
            'linkReportStatusPathTemplate': '/api/link-reports/{report_id}', 'linkReportKinds': list(KINDS),
            'linkReportNotDeadKinds': list(NOT_DEAD), 'linkReportClients': list(CLIENTS),
            'linkReportRemovalRequiresProviderCheck': True}

