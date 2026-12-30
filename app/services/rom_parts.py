"""Parts of one console or computer game sold on several disks, sides or files (0.1.386).

A game such as « Battletech (1992)(Crossmedia) » comes as three disk images: « (Disk 1 of
3)(Disk A) », « (Disk 2 of 3)(Disk B) » and « (Disk 3 of 3)(Opening) ». An Infocom package
comes as « Battletech 1 - Full Game Files » and « Battletech 1 - Info and Codes ». Until
0.1.385 some of these parts were separate catalogue entries; ``rom_merge`` now joins them to
one game, and each release says which set it belongs to:

``part.setKey``
    Same value for every file of one set (same console, same copy, parts removed).
``part.label`` / ``part.order``
    The part as published (« Disk 3 of 3 · Opening ») and a sort order.
``part.members``
    Release ids of the set in the catalogue, in order, written once the snapshot is built.

Everything comes from the published name: ``evidence: published_name``, ``verified: false``.
A set is not declared complete: the catalogue may hold only some of its parts.
"""
from __future__ import annotations

import hashlib
import re

from app.services.rom_merge import is_part_tag, tail_groups

CONTRACT_VERSION = 1
_EXTENSION = re.compile(r'(?i)\.(?:7z|zip|rar|chd|iso|bin|cue|ecm|img|pbp|cso|dsk|adf|ipf|st|msa|d64|d81|t64|tap|tzx|'
                        r'woz|nib|po|do|2mg|hdm|xdf|dim|d88|fdi|z[1-8]|dat|ssd|dsd|uef)$')
_SUFFIX = re.compile(r'(?i)\s+-\s+(full game files|game files|info and codes|codes|feelies)$')
_SUFFIX_ORDER = {'full game files': 0, 'game files': 0, 'info and codes': 1, 'codes': 1, 'feelies': 2}
# Dump marks that tell two copies apart (crack, alternate, bad dump…) stay in the key;
# notes about one file of the set (« [No Boot] », « [nib] ») do not.
_COPY_MARK = re.compile(r'(?i)^(?:cr|a|b|f|h|m|o|t)\d*(?:\s.*)?$')
_NUMBER = re.compile(r'(?i)(?:dis[ck]|tape|part|file)\s*(\d{1,2})|^(\d{1,2})\s*of')
_LETTER = re.compile(r'(?i)(?:dis[ck]|side)\s*([a-h])\b')
_SIDE_NUMBER = re.compile(r'(?i)side\s*(\d)')
_COUNT = re.compile(r'(?i)(?:of|/)\s*(\d{1,2})')


def _order(labels, suffix):
    if suffix:
        return _SUFFIX_ORDER.get(suffix.casefold(), 5)
    number, side = 0, 0
    for label in labels:
        if (m := _NUMBER.search(label)):
            number = number or int(m[1] or m[2])
        if (m := _LETTER.search(label)):
            letter = ord(m[1].casefold()) - 96
            if m[0].casefold().startswith('side'):
                side = side or letter
            else:
                number = number or letter
        if (m := _SIDE_NUMBER.search(label)):
            side = side or int(m[1]) + 1
    # Unnumbered labelled parts (« Opening », « Data ») after the numbered disks.
    return (number or 90) * 10 + side


def facts(platform, name):
    """Part facts of one published file or release name, or ``{}`` when it is not a part."""
    stem = _EXTENSION.sub('', ' '.join(str(name or '').split()))
    work, groups = tail_groups(stem)
    suffix = None
    if (m := _SUFFIX.search(work)):
        suffix, work = m[1], work[:m.start()]
    labels = [text for text, _ in groups if is_part_tag(text)]
    if not labels and not suffix:
        return {}
    kept = [('(' if b == '(' else '[') + text + (')' if b == '(' else ']') for text, b in groups
            if not is_part_tag(text) and (b == '(' or _COPY_MARK.match(text))]
    base = ' '.join([work, *kept]).casefold()
    count = next((int(m[1]) for text in labels if (m := _COUNT.search(text))), None)
    return {'contractVersion': CONTRACT_VERSION,
            'setKey': hashlib.sha1(f'{platform}\0{base}'.encode()).hexdigest()[:16],
            'label': ' · '.join(labels) if labels else suffix,
            'order': _order(labels, suffix),
            'declaredCount': count,
            'requiredTogether': True,
            'evidence': 'published_name',
            'verified': False}


def link_members(con):
    """Write ``part.members`` on every release of a set, once the snapshot is built."""
    import json
    sets = {}
    rows = con.execute("SELECT id,game_id,payload FROM variants WHERE json_extract(payload,'$.part.setKey') IS NOT NULL").fetchall()
    for vid, gid, wire in rows:
        part = json.loads(wire)['part']
        sets.setdefault((gid, part['setKey']), []).append((part['order'], vid))
    for vid, gid, wire in rows:
        payload = json.loads(wire)
        members = sorted(sets[(gid, payload['part']['setKey'])])
        payload['part']['members'] = [v for _, v in members]
        payload['part']['memberCount'] = len(members)
        con.execute('UPDATE variants SET payload=? WHERE id=? AND game_id=?', (json.dumps(payload, ensure_ascii=False), vid, gid))
    return len(sets)
