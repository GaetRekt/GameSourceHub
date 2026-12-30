"""Recent resolution outcomes per link family (0.1.311, GameDeck GD-GSH-BO2/WAW).

GameDeck learnt that every DODI method of Black Ops II / World at War ended on a CAPTCHA
(Zovo → up-4ever) only after clicking. GameSourceHub keeps a bounded, anonymous record of
its own runtime resolutions per family (first host, plus the destination host reached) so
the store can say *before* the click how such a method has recently behaved.

No URL, cookie or game identity is stored: only family names, outcome and time.
It is an observation, never a guarantee.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from urllib.parse import urlsplit

from app.paths import state_root

MAX_PER_FAMILY = 30
WINDOW_SECONDS = 7 * 86400
_LOCK = threading.Lock()
_CACHE: dict | None = None


def _path():
    return state_root() / 'data' / 'resolution-outlook.json'


def family(url: str) -> str | None:
    host = (urlsplit(str(url or '')).hostname or '').casefold().removeprefix('www.')
    if not host:
        return None
    from app.services.hoster_registry import entry
    known = entry(host)
    return known['domain'] if known else host


def outcome(result: dict) -> str:
    if result.get('download_ready') or result.get('aria2c_ready'):
        return 'ready'
    if result.get('requiresInteraction') or result.get('challenge') or result.get('status') in {'interactive_required', 'interactive'}:
        return 'interactive'
    # 0.1.316: a dead link (content removed, expired) says nothing about its family;
    # hourly link-health rechecks of dead MultiUp/GoFile links marked every MultiUp
    # link « interactive likely ».
    if result.get('status') in {'known_unusable', 'broken'} or result.get('code') in {'known_unusable_link', 'link_expired'}:
        return 'unusable'
    targets = [t for t in result.get('targets') or [] if isinstance(t, dict)]
    if targets and all(t.get('resolution_status') == 'broken' for t in targets if t.get('resolution_status')) \
            and any(t.get('resolution_status') == 'broken' for t in targets) and not result.get('download_ready'):
        return 'unusable'
    if result.get('code') == 'client_resolution_required' or result.get('status') == 'client_resolution_required':
        return 'client_resolution'
    return 'failed'


def _load() -> dict:
    global _CACHE
    if _CACHE is None:
        try:
            _CACHE = json.loads(_path().read_text())
            if not isinstance(_CACHE, dict):
                _CACHE = {}
        except (OSError, ValueError):
            _CACHE = {}
    return _CACHE


def record(url: str, result: dict) -> None:
    fam = family(url)
    if not fam:
        return
    via = None
    for target in result.get('targets') or []:
        if isinstance(target, dict):
            via = family(target.get('final_url') or target.get('url') or '')
            if via and via != fam:
                break
            via = None
    entry = {'at': int(time.time()), 'outcome': outcome(result)}
    if via:
        entry['via'] = via
    with _LOCK:
        data = _load()
        rows = [r for r in data.get(fam, []) if isinstance(r, dict) and r.get('at', 0) > time.time() - WINDOW_SECONDS]
        rows.append(entry)
        data[fam] = rows[-MAX_PER_FAMILY:]
        try:
            target = _path()
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=target.parent, prefix='.outlook-', suffix='.json')
            with os.fdopen(fd, 'w') as fh:
                json.dump(data, fh, separators=(',', ':'))
            os.chmod(tmp, 0o600)
            os.replace(tmp, target)
        except OSError:
            pass


def outlook(url: str) -> dict | None:
    fam = family(url)
    if not fam:
        return None
    with _LOCK:
        rows = [r for r in _load().get(fam, []) if r.get('at', 0) > time.time() - WINDOW_SECONDS]
    if not rows:
        return {'family': fam, 'state': 'unknown', 'observations': 0, 'scope': 'gamesourcehub_runtime_resolutions_7d'}
    family_rows = [r for r in rows if r.get('outcome') != 'unusable']
    if not family_rows:
        return {'family': fam, 'state': 'unknown', 'observations': 0, 'deadLinkObservations': len(rows),
                'scope': 'gamesourcehub_runtime_resolutions_7d'}
    recent = family_rows[-5:]
    counts: dict[str, int] = {}
    for r in recent:
        counts[r['outcome']] = counts.get(r['outcome'], 0) + 1
    dominant = max(counts, key=counts.get)
    state = {'ready': 'recently_ready', 'interactive': 'recently_interactive', 'client_resolution': 'recently_client_resolution',
             'unusable': 'recently_unusable'}.get(dominant, 'recently_failed')
    vias = sorted({r['via'] for r in recent if r.get('via')})
    return {'family': fam, 'state': state, 'observations': len(family_rows), 'deadLinkObservations': len(rows) - len(family_rows),
            'recentOutcomes': counts,
            'lastObservedAt': rows[-1]['at'], 'destinations': vias, 'scope': 'gamesourcehub_runtime_resolutions_7d',
            'guarantee': False}
