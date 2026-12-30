"""Arcade romset directories read once and kept (0.1.364, ROMDeck GSH-ROM-20261122-85).

ROMDeck installed « 1944.zip » from RomsPedia and FinalBurn Neo refused it: the archive is
the older US set and lacks nffe.03, nffe.05 and 1944.key. 0.1.316 already compares a ZIP
directory with the DATs of the published cores, but only when a client asks for an
inspection, and RomsPedia answers each byte range after 15 to 18 s: the on-demand
inspection timed out, the result lived 5 minutes in memory, and every arcade archive stayed
« not inspected » in the catalogue.

This module reads the ZIP central directory of each arcade archive whose set a published
core knows, with one suffix range request (two when the directory is larger), patient
timeouts, two requests at a time. Only the directory is read (names, sizes, CRC32): no
member is decompressed and no payload is downloaded. Results are kept in
``data/identity/rom/arcade-directories.json`` and reused by the catalogue and the
inspection endpoint until the file size or validators change.
"""
from __future__ import annotations

import hashlib
import json
import os
import struct
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

import requests

from app.paths import state_root

SCHEMA = 2  # 0.1.365: results of 0.1.364 (connect timeout too short) are discarded
SUFFIX_BYTES = 16384
MAX_DIRECTORY_BYTES = 262144
MAX_MEMBERS = 4096
RECHECK_SECONDS = 30 * 86400
FAILURE_RETRY_SECONDS = 86400
_LOCK = threading.RLock()
_JOB = {'running': False, 'startedAt': None, 'finishedAt': None, 'checked': 0, 'failed': 0, 'skipped': 0,
        'total': 0, 'lastError': None}
_CANCEL = threading.Event()
_MEMO = {'stamp': None, 'data': None, 'digest': None}


def path():
    return state_root() / 'data/identity/rom/arcade-directories.json'


def url_key(url: str) -> str:
    return hashlib.sha256(str(url or '').encode()).hexdigest()


def load() -> dict:
    target = path()
    try:
        st = target.stat()
    except OSError:
        return {'schemaVersion': SCHEMA, 'items': {}}
    stamp = (str(target), st.st_mtime_ns, st.st_size)
    with _LOCK:
        if _MEMO['stamp'] == stamp and _MEMO['data'] is not None:
            return _MEMO['data']
        try:
            data = json.loads(target.read_text())
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict) or data.get('schemaVersion') != SCHEMA:
            data = {'schemaVersion': SCHEMA, 'items': {}}
        # 0.1.445: the digest of an unchanged file stays valid when its data is read again.
        digest = _MEMO['digest'] if _MEMO['stamp'] == stamp else None
        _MEMO.update(stamp=stamp, data=data, digest=digest)
        return data


def release() -> None:
    """0.1.445: drop the parsed results (about 5 times the file size); the digest stays."""
    with _LOCK:
        _MEMO['data'] = None


def _digest(data: dict) -> str:
    """Digest of what the catalogue reads: the members and size of each directory read."""
    h = hashlib.sha256()
    items = data.get('items') or {}
    for key in sorted(items):
        item = items[key]
        if isinstance(item, dict) and item.get('status') == 'ok' and isinstance(item.get('members'), list):
            h.update(str(key).encode() + b'\0')
            h.update(json.dumps([item['members'], item.get('sizeBytes')], sort_keys=True, separators=(',', ':')).encode())
    return h.hexdigest()[:24]


def stamp() -> str:
    """Part of the ROM snapshot stamp: a new directory result rebuilds the snapshot.

    0.1.394: the stamp follows the stored results, not the file date. The daily pass
    rewrote the file even when it had read nothing (28 November 2026: 0 read, 1 299
    skipped), which rebuilt the whole console snapshot 15 minutes after every start and
    once a day, and refused a build already running (« ROM catalogue changed during
    preparation »). A failed read or a re-read with the same members no longer does."""
    try:
        st = path().stat()
    except OSError:
        return 'ad0'
    stamp = (str(path()), st.st_mtime_ns, st.st_size)
    with _LOCK:
        # 0.1.445: an unchanged file keeps its digest, without its parsed results. Every ROM
        # read asks for this stamp; the results stayed parsed for the life of the process
        # only for it (about 5 times the file size). The snapshot build and the inspection
        # read them again with load().
        if _MEMO['stamp'] == stamp and _MEMO.get('digest'):
            return _MEMO['digest']
        held = _MEMO['stamp'] == stamp and _MEMO['data'] is not None
    data = load()
    with _LOCK:
        if _MEMO['data'] is data and _MEMO.get('digest'):
            return _MEMO['digest']
        digest = 'adc' + _digest(data)
        if _MEMO['data'] is data:
            _MEMO['digest'] = digest
            if not held:
                _MEMO['data'] = None  # parsed here only for the digest
        return digest


def _partial():
    return path().with_name('arcade-directories.partial.json')


def _save(data: dict, *, final: bool = True) -> None:
    """Intermediate saves go to a work file: only the final save changes the snapshot stamp."""
    target = path() if final else _partial()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(',', ':')))
    os.replace(tmp, target)
    if final:
        try:
            _partial().unlink()
        except OSError:
            pass


def stored(url: str) -> dict | None:
    """The directory read for this exact URL, or None."""
    item = (load().get('items') or {}).get(url_key(url))
    if isinstance(item, dict) and item.get('status') == 'ok' and isinstance(item.get('members'), list):
        return item
    return None


def parse_directory(data: bytes) -> list[dict]:
    """Central directory entries (name, size, crc) from bytes starting at the directory."""
    members, i = [], 0
    while i + 46 <= len(data) and data[i:i + 4] == b'PK\x01\x02':
        crc, _csize, usize = struct.unpack('<III', data[i + 16:i + 28])
        n, e, c = struct.unpack('<HHH', data[i + 28:i + 34])
        raw = data[i + 46:i + 46 + n]
        if len(raw) != n:
            raise ValueError('truncated_directory')
        name = raw.decode('utf-8' if struct.unpack('<H', data[i + 8:i + 10])[0] & 0x800 else 'cp437', 'replace')
        if not name or '\\' in name or name.startswith('/') or any(x in ('.', '..') for x in name.rstrip('/').split('/')) \
                or any(ord(ch) < 32 for ch in name) or len(name) > 1024:
            raise ValueError('unsafe_member_name')
        if not name.endswith('/'):
            members.append({'name': name, 'size': usize, 'crc': '%08x' % crc})
        if len(members) > MAX_MEMBERS:
            raise ValueError('member_budget')
        i += 46 + n + e + c
    if not members:
        raise ValueError('empty_directory')
    return members


def _get(session, url, byte_range, timeout):
    from app.services.download_resolution import _probe_target_allowed
    if not _probe_target_allowed(url):
        raise ValueError('target_rejected')
    with session.get(url, headers={'Range': byte_range, 'Accept-Encoding': 'identity',
                                   'User-Agent': 'GameSourceHub ROM metadata'},
                     timeout=timeout, stream=True, allow_redirects=False) as response:
        if response.status_code in (404, 410):
            raise ValueError('http_not_found')
        if response.status_code != 206:
            raise ValueError('range_unavailable' if response.status_code == 200 else f'http_{response.status_code}')
        content_range = response.headers.get('Content-Range', '')
        try:
            span, total = content_range.split(' ', 1)[1].split('/')
            first, last = (int(x) for x in span.split('-'))
            total = int(total)
        except (IndexError, ValueError):
            raise ValueError('range_unavailable') from None
        limit = last - first + 1
        if limit > MAX_DIRECTORY_BYTES + SUFFIX_BYTES:
            raise ValueError('range_too_large')
        data = b''
        for chunk in response.iter_content(8192):
            data += chunk
            if len(data) > limit:
                raise ValueError('range_overflow')
        validators = {k: response.headers.get(k) for k in ('ETag', 'Last-Modified') if response.headers.get(k)}
        return data, first, total, validators


def _new_session():
    session = requests.Session()
    session.trust_env = False
    return session


def read_directory(url: str, *, timeout=(45, 60), session=None) -> dict:
    """Bounded read of one ZIP central directory over HTTPS; never the payload.

    RomsPedia's TLS handshake alone takes 10 to 15 s (22 November 2026): the connect
    timeout is 45 s and the job reuses one kept-alive session per worker."""
    parts = urlsplit(url)
    if parts.scheme != 'https' or parts.port not in (None, 443):
        raise ValueError('target_rejected')
    if session is None:
        with _new_session() as own:
            return read_directory(url, timeout=timeout, session=own)
    if True:
        tail, start, total, validators = _get(session, url, f'bytes=-{SUFFIX_BYTES}', timeout)
        eocd = tail.rfind(b'PK\x05\x06')
        if eocd < 0 or eocd + 22 > len(tail):
            raise ValueError('end_of_directory_missing')
        entries, cd_size, cd_offset = struct.unpack('<xxxxxxxxxxHII', tail[eocd:eocd + 20])
        if cd_offset == 0xFFFFFFFF or entries == 0xFFFF:
            raise ValueError('zip64_unsupported')
        if cd_size > MAX_DIRECTORY_BYTES or cd_offset + cd_size > total:
            raise ValueError('directory_out_of_bounds')
        if cd_offset >= start:
            data = tail[cd_offset - start:cd_offset - start + cd_size]
        else:
            data, _, total2, validators2 = _get(session, url, f'bytes={cd_offset}-{cd_offset + cd_size - 1}', timeout)
            if total2 != total or any(validators.get(k) and validators2.get(k) and validators[k] != validators2[k]
                                      for k in ('ETag', 'Last-Modified')):
                raise ValueError('resource_changed')
        members = parse_directory(data)
        if len(members) != entries and len(members) > entries:
            raise ValueError('directory_count_mismatch')
        return {'status': 'ok', 'members': members, 'sizeBytes': total, 'validators': validators,
                'memberCount': len(members), 'bytesRead': len(tail) + (0 if cd_offset >= start else cd_size)}


def candidates():
    """Arcade artifacts of the current ROM snapshot whose set a published core knows."""
    import sqlite3
    from contextlib import closing
    from app.services import rom_discovery as rd
    from app.services.rom_arcade_conformance import ARCADE_PLATFORMS, known
    seen = set()
    with closing(sqlite3.connect(rd._path().as_uri() + '?mode=ro', uri=True)) as con:
        # 0.1.394: only the arcade rows are read and decoded (the whole catalogue before).
        platforms = sorted(ARCADE_PLATFORMS)
        for platform, payload in con.execute('SELECT g.platform,v.payload FROM games g JOIN variants v ON v.game_id=g.id '
                                             'WHERE g.platform IN (' + ','.join('?' * len(platforms)) + ')', platforms):
            for a in (json.loads(payload).get('artifacts') or []):
                url = str(a.get('url') or '')
                if a.get('direct') is not True or not url.startswith('https://') or url in seen:
                    continue
                k = known(a, platform)
                if k and k['knownByCores']:
                    seen.add(url)
                    yield url


def _due(item, now):
    if not isinstance(item, dict):
        return True
    age = now - float(item.get('checkedAt') or 0)
    return age >= (RECHECK_SECONDS if item.get('status') == 'ok' else FAILURE_RETRY_SECONDS)


def refresh(*, limit: int | None = None, workers: int = 2, force: bool = False) -> dict:
    """Read the directories that are new or due. Saves every 50 results and at the end."""
    from concurrent.futures import ThreadPoolExecutor
    with _LOCK:
        if _JOB['running']:
            return dict(_JOB)
        _JOB.update(running=True, startedAt=datetime.now(timezone.utc).isoformat(), finishedAt=None,
                    checked=0, failed=0, skipped=0, total=0, lastError=None)
        _CANCEL.clear()
    try:
        data = json.loads(json.dumps(load()))
        items = data.setdefault('items', {})
        partial_merged = False
        try:  # results of an interrupted run of the same schema
            partial = json.loads(_partial().read_text())
            if partial.get('schemaVersion') == SCHEMA and partial.get('items'):
                items.update(partial['items'])
                partial_merged = True
        except (OSError, ValueError, AttributeError):
            pass
        now = time.time()
        todo = []
        for url in candidates():
            if force or _due(items.get(url_key(url)), now):
                todo.append(url)
            else:
                _JOB['skipped'] += 1
        if limit is not None:
            todo = todo[:max(0, int(limit))]
        _JOB['total'] = len(todo)

        local = threading.local()

        def one(url):
            if _CANCEL.is_set():
                return url, None
            if getattr(local, 'session', None) is None:
                local.session = _new_session()
            try:
                result = read_directory(url, session=local.session)
            except (requests.RequestException, ValueError, struct.error) as exc:
                reason = 'timeout' if isinstance(exc, requests.Timeout) else str(exc)[:64] if isinstance(exc, ValueError) else type(exc).__name__
                result = {'status': 'failed', 'reason': reason}
            result.update(url=url, checkedAt=time.time())
            return url, result

        with ThreadPoolExecutor(max_workers=max(1, min(4, workers))) as pool:
            for count, (url, result) in enumerate(pool.map(one, todo), 1):
                if result is None:
                    continue
                with _LOCK:
                    items[url_key(url)] = result
                    _JOB['checked' if result['status'] == 'ok' else 'failed'] += 1
                if count % 50 == 0:
                    _save(data, final=False)
        if todo or partial_merged:
            # 0.1.394: a pass with nothing to read leaves the file as it is.
            data['updatedAt'] = datetime.now(timezone.utc).isoformat()
            _save(data)
    except Exception as exc:  # the job never takes the service down
        _JOB['lastError'] = type(exc).__name__
    finally:
        with _LOCK:
            _JOB.update(running=False, finishedAt=datetime.now(timezone.utc).isoformat())
    return dict(_JOB)


def start(**kwargs) -> dict:
    with _LOCK:
        if _JOB['running']:
            return dict(_JOB)
    threading.Thread(target=refresh, kwargs=kwargs, name='arcade-directories', daemon=True).start()
    return {**dict(_JOB), 'started': True}


def cancel() -> None:
    _CANCEL.set()


def status() -> dict:
    items = (load().get('items') or {})
    counts = {'ok': 0, 'failed': 0}
    for item in items.values():
        counts['ok' if item.get('status') == 'ok' else 'failed'] += 1
    return {'contractVersion': 1, 'job': dict(_JOB), 'stored': counts, 'suffixBytes': SUFFIX_BYTES,
            'recheckDays': RECHECK_SECONDS // 86400, 'readsPayload': False}


_DAILY = {'thread': None, 'stop': threading.Event()}


def start_daily(first_delay: float = 900.0, every: float = 86400.0) -> None:
    """Daily pass over new or due archives, first one 15 min after start (snapshot ready)."""
    if os.getenv('PYTEST_CURRENT_TEST') or os.getenv('GSH_ARCADE_DIRECTORIES', '1').strip() in {'0', 'false', 'off'}:
        return
    if _DAILY['thread'] and _DAILY['thread'].is_alive():
        return
    _DAILY['stop'].clear()

    def loop():
        delay = first_delay
        while not _DAILY['stop'].wait(delay):
            refresh()
            delay = every

    _DAILY['thread'] = threading.Thread(target=loop, name='arcade-directories-daily', daemon=True)
    _DAILY['thread'].start()


def stop_daily() -> None:
    _DAILY['stop'].set()
    _CANCEL.set()
