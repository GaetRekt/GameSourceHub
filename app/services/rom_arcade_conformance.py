"""Arcade romset conformance against the DATs of the published cores (0.1.316, ROMDeck GSH-ROM-60).

ROMDeck acquired « 1941 » from the Store and FinalBurn Neo refused it: four ROMs of the
current FBNeo set were absent. A romset is only usable by an emulator whose DAT describes
the same files. GameSourceHub ships the official DATs of the two arcade cores it publishes
(FinalBurn Neo, header version = core version; MAME 2003-Plus) and compares the CRC32 values
read from the archive's ZIP central directory. Nothing is decompressed or downloaded beyond
the bounded directory read, and no ROM is renamed or rewritten.

Matching is by CRC32+size, never by file name: older sets rename files that are byte-identical.
A conformant result is metadata evidence for that core, not a launch certification.
"""
from __future__ import annotations

import gzip
import json
from functools import lru_cache
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

CONTRACT_VERSION = 1
ARCADE_PLATFORMS = frozenset({'arcade', 'neogeo', 'mame', 'fbneo', 'cps1', 'cps2', 'cps3'})
CORE_ORDER = ('fbneo', 'mame2003_plus')


@lru_cache(maxsize=1)
def _dats() -> dict:
    return json.loads(gzip.decompress((Path(__file__).parent / 'rom_arcade_dats.json.gz').read_bytes()))


def summary() -> dict:
    cores = _dats()['cores']
    return {'contractVersion': CONTRACT_VERSION, 'matching': 'crc32_and_size',
            'cores': [{'coreId': c, 'datVersion': cores[c]['datVersion'], 'repository': cores[c]['repository'],
                       'commit': cores[c]['commit'], 'files': cores[c]['files'], 'setCount': cores[c]['setCount']}
                      for c in CORE_ORDER]}


def set_name(artifact: dict) -> str | None:
    filename = artifact.get('filename') or unquote(urlsplit(artifact.get('url') or '').path.rsplit('/', 1)[-1])
    name = PurePosixPath(str(filename)).name
    if PurePosixPath(name).suffix.casefold() not in {'.zip', '.7z'}:
        return None
    return name.rsplit('.', 1)[0].casefold() or None


def _own(entry: dict) -> list:
    return [r for r in entry.get('r', []) if not r[3]]


def known(artifact: dict, platform: str) -> dict | None:
    """Static part, without network: which published arcade cores know this set name."""
    if platform not in ARCADE_PLATFORMS:
        return None
    name = set_name(artifact)
    if not name:
        return None
    cores = _dats()['cores']
    per_core = []
    for core in CORE_ORDER:
        entry = cores[core]['sets'].get(name)
        row = {'coreId': core, 'datVersion': cores[core]['datVersion'], 'setKnown': bool(entry)}
        if entry:
            row.update(parentSet=entry.get('p'), biosSet=entry.get('b'), romCount=len(entry.get('r', [])),
                       ownRomCount=len(_own(entry)))
            if entry.get('k'):
                row['setKind'] = entry['k']
            if entry.get('s'):
                row['driverStatus'] = entry['s']
        per_core.append(row)
    return {'contractVersion': CONTRACT_VERSION, 'setName': name, 'status': 'not_inspected', 'cores': per_core,
            'knownByCores': [r['coreId'] for r in per_core if r['setKnown']],
            'inspectionRequired': True, 'matching': 'crc32_and_size', 'payloadVerified': False,
            'launchVerified': False}


def evaluate(artifact: dict, platform: str, members: list | None) -> dict | None:
    """Compare archive members (name, size, crc) with each core DAT; None when not arcade."""
    base = known(artifact, platform)
    if base is None:
        return None
    if not members or not all(isinstance(m, dict) and m.get('crc') for m in members):
        return base
    present = {(str(m['crc']).lower(), int(m.get('size') or 0)) for m in members}
    present_crc = {c for c, _ in present}
    cores = _dats()['cores']
    for row in base['cores']:
        entry = cores[row['coreId']]['sets'].get(base['setName'])
        if not entry:
            row['conformance'] = 'set_unknown_to_core'
            continue
        own = _own(entry)
        merged = [r for r in entry.get('r', []) if r[3]]
        missing = [r for r in own if (r[1], r[2]) not in present and not (r[2] == 0 and r[1] in present_crc)]
        row['missingFiles'] = [{'name': r[0], 'crc32': r[1], 'size': r[2]} for r in missing[:32]]
        row['missingFileCount'] = len(missing)
        parent_missing = [r for r in merged if (r[1], r[2]) not in present]
        row['parentFilesRequired'] = bool(entry.get('p') and parent_missing)
        row['conformance'] = 'missing_files' if missing else 'conformant'
    usable = [r['coreId'] for r in base['cores'] if r.get('conformance') == 'conformant']
    base.update(status='conformant' if usable else 'not_conformant', conformantCores=usable,
                recommendedCore=usable[0] if usable else None, inspectionRequired=False,
                verification='zip_central_directory_crc32', memberCount=len(members))
    return base
