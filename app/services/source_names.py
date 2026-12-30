"""Names chosen in the console, as GameDeck and ROMDeck see them (0.1.411).

Renaming a source changes the name clients show. Its id never changes: the published
``source_id``, the release ids and the clients' selections stay the same, so installed games
keep their source and their updates.

The server's own data keeps each source's original name, because some of its rules read it
(platforms of a version, evidence matched on a source). The chosen name is put in on the way
out only:

* API answers (Discovery PC and ROM, version records, resolver): ``NamesMiddleware``;
* export files, as they are downloaded (``relabel_lines``) or published (``relabeled_copy``).

Only text known to be a source's name is replaced: the ``source`` field of a version, the
``sources`` list of a card, the name of a ``sourceIdentity`` and the labels of source facets.
The technical ``sourceName`` of ROM facets (0.1.306) and every id stay as they are.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterator

TTL_SECONDS = 5.0
API_PREFIXES = ('/api/discovery/', '/api/rom-discovery/', '/api/store-downloads/', '/api/rom-store-downloads/',
                '/api/download-resolver/', '/api/runtime-resolver', '/api/launchers/')
MAX_BODY_BYTES = 16 * 1024 * 1024
TEXT_KEYS = frozenset({'source', 'origin_source', 'sourceLabel'})
NAME_KEYS = frozenset({'label', 'title', 'name'})
NAMED_OBJECTS = frozenset({'sourceIdentity', 'baseSourceIdentity'})
NAMED_LISTS = frozenset({'sources', 'sourceIdentities', 'origins'})
NAME_MAPS = frozenset({'sourcesByClient'})  # 0.1.414: {client: [source names]}
ETAG_MARK = '-n'

_lock = threading.Lock()
_cache: dict[str, Any] = {'at': -1e18, 'names': {}, 'revision': ''}


def invalidate() -> None:
    """Forget the cached names (a source was renamed, an extension or its settings changed)."""
    with _lock:
        _cache['at'] = -1e18


def _build() -> dict[str, str]:
    from app import db, source_packages
    from app.catalog import canonical_source_identity
    from app.plugins import PLUGINS
    configs = db.list_source_configs()
    out: dict[str, str] = {}
    for slug, cls in list(PLUGINS.items()):
        chosen = source_packages.clean_display_name(dict((configs.get(slug) or {}).get('config') or {})
                                                    .get(source_packages.DISPLAY_NAME_KEY))
        original = str(getattr(cls, 'name', '') or '').strip()
        if not chosen or not original:
            continue
        # The data carries the canonical name too (« Online-Fix.me » → « Online-Fix »…).
        for name in {original, canonical_source_identity(original)[1]}:
            if name and name != chosen:
                out[name] = chosen
    return out


def names() -> dict[str, str]:
    """Original source name → name chosen in the console (only the renamed sources)."""
    now = time.monotonic()
    with _lock:
        if now - _cache['at'] < TTL_SECONDS:
            return _cache['names']
    try:
        built = _build()
    except Exception:
        built = {}
    digest = hashlib.sha256(json.dumps(sorted(built.items()), ensure_ascii=False).encode('utf-8')).hexdigest()[:10]
    with _lock:
        _cache.update(at=now, names=built, revision=digest if built else '')
        return built


def original_name(name: str, mapping: dict[str, str] | None = None) -> str:
    """The name the server's data carries for a name a client shows (filters sent back)."""
    mapping = names() if mapping is None else mapping
    if not isinstance(name, str) or not mapping or name in mapping:
        return name
    from app.catalog import canonical_source_identity
    originals = sorted(k for k, v in mapping.items() if v == name)
    if not originals:
        return name
    # Prefer the canonical name: it is the one written in the catalogues.
    canonical = {canonical_source_identity(k)[1] for k in originals}
    return next((k for k in originals if k in canonical), originals[0])


def name_taken(slug: str, name: str) -> bool:
    """Whether another source already uses ``name`` (its own name or a chosen one)."""
    from app import db, source_packages
    from app.plugins import PLUGINS
    wanted = name.casefold()
    configs = db.list_source_configs()
    for other, cls in list(PLUGINS.items()):
        if other == slug:
            continue
        chosen = source_packages.clean_display_name(dict((configs.get(other) or {}).get('config') or {})
                                                    .get(source_packages.DISPLAY_NAME_KEY))
        if wanted in {str(getattr(cls, 'name', '') or '').casefold(), chosen.casefold()} - {''}:
            return True
    return False


def revision() -> str:
    """Short fingerprint of the current names ('' when nothing is renamed)."""
    names()
    return _cache['revision']


def relabel(value: Any, mapping: dict[str, str] | None = None) -> tuple[Any, bool]:
    """Return ``value`` with the renamed sources' names replaced, and whether anything changed."""
    mapping = names() if mapping is None else mapping
    if not mapping:
        return value, False
    changed = False

    def rename_all(items: list) -> list:
        nonlocal changed
        result = []
        for item in items:
            if isinstance(item, str) and item in mapping:
                result.append(mapping[item])
                changed = True
            else:
                result.append(item)
        return result

    def walk(node: Any, key: str | None) -> Any:
        nonlocal changed
        if isinstance(node, dict):
            about_source = node.get('kind') == 'source' or key in NAMED_OBJECTS or key in NAMED_LISTS
            # 0.1.414: a source facet ({"kind": "source", "items": [{"value": …}]}, also under
            # facetsByKind.source) names its entries in ``value``, the filter clients send back.
            source_facet = node.get('kind') == 'source' or (key == 'source' and isinstance(node.get('items'), list))
            out = {}
            for k, v in node.items():
                if isinstance(v, str) and v in mapping and (k in TEXT_KEYS or (about_source and k in NAME_KEYS)):
                    out[k] = mapping[v]
                    changed = True
                elif source_facet and k == 'items' and isinstance(v, list):
                    out[k] = [walk(facet_entry(entry), None) for entry in v]
                elif k in NAME_MAPS and isinstance(v, dict):
                    # {"gamedeck": ["FitGirl", …], "romdeck": […]}: lists of names per client.
                    out[k] = {client: rename_all(names_) if isinstance(names_, list) else walk(names_, client)
                              for client, names_ in v.items()}
                else:
                    out[k] = walk(v, k)
            return out
        if isinstance(node, list):
            result = []
            for item in node:
                if isinstance(item, str) and key in NAMED_LISTS and item in mapping:
                    result.append(mapping[item])
                    changed = True
                else:
                    result.append(walk(item, key))
            return result
        return node

    def facet_entry(entry: Any) -> Any:
        nonlocal changed
        if not isinstance(entry, dict):
            return entry
        renamed = dict(entry)
        for k in ('value', *NAME_KEYS):
            if isinstance(renamed.get(k), str) and renamed[k] in mapping:
                renamed[k] = mapping[renamed[k]]
                changed = True
        return renamed

    out = walk(value, None)
    return (out, True) if changed else (value, False)


def _needles(mapping: dict[str, str]) -> list[bytes]:
    return [json.dumps(name, ensure_ascii=False).encode('utf-8') for name in mapping]


def _body_needles(mapping: dict[str, str]) -> list[bytes]:
    """Both JSON spellings of each renamed name (raw UTF-8 and \\u escapes)."""
    return list(dict.fromkeys(_needles(mapping) + [json.dumps(name, ensure_ascii=True).encode('ascii') for name in mapping]))


def _relabel_line(line: bytes, mapping: dict[str, str], needles: list[bytes]) -> bytes:
    """One line of an export: an item (one compact JSON object per line) or envelope text."""
    if not any(n in line for n in needles):
        return line
    body = line.rstrip(b'\r\n')
    ending = line[len(body):]
    stripped = body.lstrip(b' ')
    indent = body[:len(body) - len(stripped)]
    comma = stripped.endswith(b',')
    text = stripped[:-1] if comma else stripped
    if not text.startswith(b'{'):
        return line
    try:
        item = json.loads(text)
    except ValueError:
        return line
    new, changed = relabel(item, mapping)
    if not changed:
        return line
    encoded = json.dumps(new, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return indent + encoded + (b',' if comma else b'') + ending


def relabel_lines(path: Path, mapping: dict[str, str] | None = None, *, chunk: int = 1024 * 1024) -> Iterator[bytes]:
    """Stream an export file with the renamed sources' names (bounded memory)."""
    mapping = names() if mapping is None else mapping
    needles = _needles(mapping)
    buffer: list[bytes] = []
    size = 0
    with path.open('rb') as fh:
        for line in fh:
            out = _relabel_line(line, mapping, needles) if mapping else line
            buffer.append(out)
            size += len(out)
            if size >= chunk:
                yield b''.join(buffer)
                buffer, size = [], 0
    if buffer:
        yield b''.join(buffer)


def relabeled_copy(path: Path, mapping: dict[str, str] | None = None) -> Path | None:
    """Write a renamed copy next to ``path`` for publication; None when nothing needs renaming."""
    mapping = names() if mapping is None else mapping
    if not mapping:
        return None
    needles = _needles(mapping)
    fd, tmp = tempfile.mkstemp(prefix='.' + path.name + '.names.', suffix='.tmp', dir=str(path.parent))
    changed = False
    try:
        with path.open('rb') as src, os.fdopen(fd, 'wb', buffering=1024 * 1024) as dst:
            for line in src:
                out = _relabel_line(line, mapping, needles)
                changed = changed or out is not line
                dst.write(out)
        if not changed:
            os.unlink(tmp)
            return None
        return Path(tmp)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def tag_etag(etag: str, rev: str) -> str:
    """``"abc"`` → ``"abc-n<rev>"``, keeping a weak marker."""
    weak = etag.startswith('W/')
    raw = etag[2:] if weak else etag
    if raw.endswith('"') and len(raw) >= 2:
        raw = raw[:-1] + ETAG_MARK + rev + '"'
    else:
        raw = raw + ETAG_MARK + rev
    return ('W/' if weak else '') + raw


def untag_if_none_match(value: str, rev: str) -> tuple[str, bool]:
    """Strip the current names' mark from If-None-Match tags; tell whether one was stripped."""
    mark = ETAG_MARK + rev
    stripped = False
    out = []
    for tag in value.split(','):
        tag = tag.strip()
        if tag.endswith(mark + '"'):
            tag = tag[:-len(mark) - 1] + '"'
            stripped = True
        elif tag.endswith(mark):
            tag = tag[:-len(mark)]
            stripped = True
        out.append(tag)
    return ', '.join(t for t in out if t), stripped


class NamesMiddleware:
    """Put the chosen names into the JSON answers of the client APIs (ASGI)."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope.get('type') != 'http' or not str(scope.get('path', '')).startswith(API_PREFIXES):
            await self.inner(scope, receive, send)
            return
        if time.monotonic() - _cache['at'] >= TTL_SECONDS:
            # 0.1.445: the names are read from SQLite every 5 s: off the event loop.
            import anyio
            mapping = await anyio.to_thread.run_sync(names)
        else:
            mapping = names()
        if not mapping:
            await self.inner(scope, receive, send)
            return
        rev = revision()
        stripped = False
        query = scope.get('query_string') or b''
        if b'source' in query:
            # A client may send back the name it shows as a filter: map it to the data's name.
            from urllib.parse import parse_qsl, urlencode
            pairs = parse_qsl(query.decode('latin-1'), keep_blank_values=True)
            mapped = [(k, original_name(v, mapping) if k in ('source', 'sources') else v) for k, v in pairs]
            if mapped != pairs:
                scope = dict(scope, query_string=urlencode(mapped).encode('latin-1'))
        headers = list(scope.get('headers') or [])
        for i, (k, v) in enumerate(headers):
            if k.lower() == b'if-none-match':
                value, was = untag_if_none_match(v.decode('latin-1'), rev)
                stripped = stripped or was
                headers[i] = (k, value.encode('latin-1'))
        scope = dict(scope, headers=headers)
        state: dict[str, Any] = {'start': None, 'body': [], 'size': 0, 'passthrough': False}

        async def capture(message):
            kind = message['type']
            if kind == 'http.response.start':
                hdrs = {k.lower(): v for k, v in message.get('headers') or []}
                ctype = hdrs.get(b'content-type', b'').decode('latin-1').lower()
                encoded = hdrs.get(b'content-encoding', b'identity') not in (b'', b'identity')
                if message.get('status') == 304:
                    if stripped:
                        message = dict(message, headers=[(k, tag_etag(v.decode('latin-1'), rev).encode('latin-1'))
                                                         if k.lower() == b'etag' else (k, v)
                                                         for k, v in message.get('headers') or []])
                    state['passthrough'] = True
                    await send(message)
                    return
                if 'json' not in ctype or encoded:
                    state['passthrough'] = True
                    await send(message)
                    return
                state['start'] = message
                return
            if kind != 'http.response.body' or state['passthrough']:
                await send(message)
                return
            state['body'].append(message.get('body', b''))
            state['size'] += len(message.get('body', b''))
            if state['size'] > MAX_BODY_BYTES:
                # Too large to rewrite: send it as it is.
                state['passthrough'] = True
                await send(state['start'])
                await send({'type': 'http.response.body', 'body': b''.join(state['body']),
                            'more_body': message.get('more_body', False)})
                return
            if message.get('more_body'):
                return
            body = b''.join(state['body'])
            start = state['start']
            new, changed = None, False
            # 0.1.445: a body that does not contain any renamed name (in either JSON spelling)
            # cannot change; it is not decoded and encoded again (about 10 ms for the home).
            if any(n in body for n in _body_needles(mapping)):
                import anyio

                def rewrite():
                    try:
                        renamed, did = relabel(json.loads(body), mapping)
                    except ValueError:
                        return None, False
                    return (json.dumps(renamed, ensure_ascii=False, separators=(',', ':')).encode('utf-8'), True) if did else (None, False)
                new, changed = await anyio.to_thread.run_sync(rewrite)
            out_headers = list(start.get('headers') or [])
            if changed:
                body = new
                out_headers = [(k, v) for k, v in out_headers if k.lower() != b'content-length']
                out_headers.append((b'content-length', str(len(body)).encode('latin-1')))
                out_headers = [(k, tag_etag(v.decode('latin-1'), rev).encode('latin-1')) if k.lower() == b'etag' else (k, v)
                               for k, v in out_headers]
            await send(dict(start, headers=out_headers))
            await send({'type': 'http.response.body', 'body': body, 'more_body': False})

        await self.inner(scope, receive, capture)
