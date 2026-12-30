"""File names seen when a link was resolved (0.1.371, ROMDeck GSH-ROM-20261123-92).

A share link (VikingFile, BuffDrive, MultiUp…) hides the file name until it is resolved.
Once GameSourceHub has resolved it for a client, the name the hoster announced — often a
Switch release name such as « Sniper Elite V2 [0100BB000A3AA800][v327680].nsp » — is kept
here, so the Title ID and the Nintendo version number it carries can be published for that
link without resolving it again. A name is the hoster's statement, never a verified payload.

Bounded private JSON in ``data/identity/rom/observed-filenames.json``: URL hash → name,
latest observations first, 20 000 entries at most.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path

from app.paths import state_root

LIMIT = 20000
_LOCK = threading.Lock()
_CACHE: tuple | None = None
_TAGS = re.compile(r'\[(01[0-9A-Fa-f]{14})\]\s*\[v(\d{1,10})\]')
_TITLE_ID = re.compile(r'(?<![0-9A-Fa-f])(01[0-9A-Fa-f]{14})(?![0-9A-Fa-f])')
_VERSION_NUMBER = re.compile(r'\[v(\d{1,10})\]')


def path() -> Path:
    return state_root() / 'data/identity/rom/observed-filenames.json'


def _key(url: str) -> str:
    return hashlib.sha256(str(url).encode()).hexdigest()


def _load() -> dict:
    global _CACHE
    p = path()
    try:
        stat = p.stat()
    except OSError:
        return {}
    stamp = (stat.st_mtime_ns, stat.st_size)
    if _CACHE and _CACHE[0] == stamp:
        return _CACHE[1]
    try:
        data = json.loads(p.read_text())
        items = data.get('items') if isinstance(data, dict) else None
        items = items if isinstance(items, dict) else {}
    except (OSError, ValueError):
        items = {}
    _CACHE = (stamp, items)
    return items


def record(url: str, filename: str | None, *, source: str = '') -> None:
    """Keep the name a hoster announced for ``url`` (no control character, no path)."""
    if not isinstance(url, str) or not url.startswith('https://') or len(url) > 4096:
        return
    if not isinstance(filename, str):
        return
    name = filename.strip()
    if not name or len(name) > 255 or '/' in name or '\\' in name or any(ord(c) < 32 for c in name):
        return
    global _CACHE
    with _LOCK:
        items = dict(_load())
        items[_key(url)] = {'filename': name, 'observedAt': int(time.time()), 'source': str(source)[:96]}
        if len(items) > LIMIT:
            items = dict(sorted(items.items(), key=lambda kv: kv[1].get('observedAt', 0), reverse=True)[:LIMIT])
        p = path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix('.tmp')
        tmp.write_text(json.dumps({'schema': 'gamesourcehub-observed-filenames-v1', 'items': items}, ensure_ascii=False))
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
        _CACHE = None


def filename_for(url: str) -> str | None:
    if not isinstance(url, str):
        return None
    row = _load().get(_key(url))
    return row.get('filename') if isinstance(row, dict) else None


def switch_tags(text: str | None) -> tuple[str | None, int | None]:
    """(title ID, Nintendo version number) written in a release name, else (None, None)."""
    if not isinstance(text, str) or not text:
        return None, None
    both = _TAGS.search(text)
    if both:
        return both[1].upper(), int(both[2])
    title = _TITLE_ID.search(text)
    number = _VERSION_NUMBER.search(text)
    return (title[1].upper() if title else None), (int(number[1]) if number else None)
