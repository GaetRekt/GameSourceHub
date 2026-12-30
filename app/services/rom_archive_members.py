"""Archive member evidence from a bounded directory read (0.1.316, ROMDeck GSH-ROM-60).

Two facts ROMDeck could only discover after downloading:

* GoodTools archives (NGP « Cool Cool Jam.7z ») hold the verified dump ``[!]`` next to bad
  dumps ``[b1]``, hacks, trainers and a ``SAMPLE``. The member to import is announced when
  the GoodTools flags designate exactly one.
* A 3DO listing (« 007 Nightfire ») contained an image of another console. A disc image
  larger than the console's medium cannot belong to it; the release is flagged, never
  rewritten or deleted.

Only names and sizes from the archive directory are used; no payload is read.
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath

CONTRACT_VERSION = 1
_MiB = 1024 * 1024
# Largest legitimate single image per medium, with margin for raw 2352-byte sectors
# (an 80-minute CD as BIN is ~846 MiB). Cartridge systems are not listed: their
# sizes vary too much for a ceiling to mean anything.
MEDIA_CAPACITY = {
    **{p: ('cd', 900 * _MiB) for p in ('3do', 'segacd', 'pcenginecd', 'cdi', 'neogeocd', 'psx', 'saturn',
                                         'amigacd32', 'pcfx', 'atarijaguarcd', 'fmtowns')},
    'dreamcast': ('gd-rom', 1300 * _MiB),
}
_NOT_GAME = {'.txt', '.nfo', '.diz', '.jpg', '.jpeg', '.png', '.gif', '.pdf', '.htm', '.html', '.url', '.sfv', '.md5', '.xml'}
_BAD_FLAG = re.compile(r'\[(?:b|h|t|o|f|p|T[+-])[0-9a-z ._+-]*\]', re.I)
_GOOD_FLAG = re.compile(r'\[!\]')
_ALT_FLAG = re.compile(r'\[a[0-9]*\]', re.I)


def _game_members(members):
    out = []
    for m in members or []:
        name = str(m.get('name') or '')
        base = PurePosixPath(name).name
        if not base or PurePosixPath(base).suffix.casefold() in _NOT_GAME:
            continue
        if re.search(r'(?i)\bsample\b', PurePosixPath(base).stem) and not _GOOD_FLAG.search(base):
            continue
        out.append(m)
    return out


def preferred_member(members) -> dict | None:
    """The single member GoodTools flags designate, or None when it is not decidable."""
    games = _game_members(members)
    if len(games) < 2:
        return None
    flagged = [m for m in games if re.search(r'\[[^\]]+\]', str(m.get('name') or ''))]
    if not flagged:
        return None
    good = [m for m in games if _GOOD_FLAG.search(str(m.get('name') or ''))]
    clean = [m for m in games if not _BAD_FLAG.search(str(m.get('name') or '')) and not _ALT_FLAG.search(str(m.get('name') or ''))]
    excluded = [str(m.get('name')) for m in games if _BAD_FLAG.search(str(m.get('name') or ''))]
    if len(good) == 1:
        chosen, reason = good[0], 'goodtools_verified_dump'
    elif not good and len(clean) == 1:
        chosen, reason = clean[0], 'goodtools_only_unflagged_dump'
    else:
        return None
    out = {'name': chosen.get('name'), 'size': chosen.get('size'), 'reason': reason,
           'excludedMembers': excluded[:32], 'contractVersion': CONTRACT_VERSION,
           'verification': 'archive_directory_names', 'payloadVerified': False}
    if chosen.get('crc'):
        out['crc32'] = chosen['crc']
    return out


def media_consistency(platform: str, members) -> dict | None:
    medium = MEDIA_CAPACITY.get(platform)
    games = _game_members(members)
    if not medium or not games:
        return None
    kind, ceiling = medium
    largest = max(games, key=lambda m: int(m.get('size') or 0))
    size = int(largest.get('size') or 0)
    status = 'exceeds_media_capacity' if size > ceiling else 'within_media_capacity'
    return {'contractVersion': CONTRACT_VERSION, 'status': status, 'platform': platform, 'medium': kind,
            'mediumCapacityBytes': ceiling, 'largestMember': largest.get('name'), 'largestMemberBytes': size,
            'platformMismatchSuspected': status == 'exceeds_media_capacity',
            'verification': 'archive_directory_sizes', 'payloadVerified': False}


# Cartridge headers whose presence changes whether an emulator can load the file.
# ProSystem needs the 128-byte A78 header to know the cartridge type and bank scheme;
# the No-Intro set is headerless. Size alone decides: ROM images are multiples of 1 KiB.
_HEADERS = {'atari7800': ('.a78', 128, 'a78', b'ATARI7800', 1)}


def cartridge_header(platform: str, members=None, *, prefix: bytes | None = None, size: int | None = None) -> dict | None:
    spec = _HEADERS.get(platform)
    if not spec:
        return None
    ext, length, name, magic, offset = spec
    if prefix is not None and len(prefix) >= offset + len(magic):
        present = prefix[offset:offset + len(magic)] == magic
        return {'contractVersion': CONTRACT_VERSION, 'header': name, 'headered': present, 'headerBytes': length,
                'verification': 'file_magic', 'payloadVerified': False}
    sizes = [int(m.get('size') or 0) for m in _game_members(members) if str(m.get('name') or '').casefold().endswith(ext)]
    if not sizes and size:
        sizes = [int(size)]
    if not sizes:
        return None
    states = {('headered' if s % 1024 == length else 'headerless' if s % 1024 == 0 else 'unknown') for s in sizes}
    if len(states) != 1 or 'unknown' in states:
        return {'contractVersion': CONTRACT_VERSION, 'header': name, 'headered': None, 'headerBytes': length,
                'verification': 'file_size_inconclusive', 'payloadVerified': False}
    present = states == {'headered'}
    out = {'contractVersion': CONTRACT_VERSION, 'header': name, 'headered': present, 'headerBytes': length,
           'verification': 'file_size_modulo_1kib', 'payloadVerified': False}
    if not present:
        out['launchRisk'] = 'emulator_needs_header_to_identify_cartridge'
    return out
