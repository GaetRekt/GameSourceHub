"""Console box art from libretro-thumbnails when IGDB has none (0.1.318).

RetroArch's thumbnail collection names every box art after the exact No-Intro/Redump
(or TOSEC) entry, with ``&*/:`<>?\\|"`` replaced by ``_``. Most ROM listings served by
GameSourceHub carry those same DAT names in their titles or file names, so a cover can be
attached by exact name, without any title guessing.

* The list of available names is read once per console from thumbnails.libretro.com
  (one directory listing per console) during the ROM identity refresh, then cached on
  disk for 30 days. Building or browsing the catalogue never calls the network.
* ``exact_dat_name``: one of the release's DAT names is a box art name.
* ``base_title_unique``: the title without its DAT tags has box art for one game only
  (plain region/language/revision tags), preferred by region. The art may show
  another region's box; ``regionVerified`` is then false.

Nothing here changes an identity, a title or a download.
"""
from __future__ import annotations

import html
import json
import re
import threading
import time
import urllib.parse
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

from app.paths import state_root

CONTRACT_VERSION = 1
BASE_URL = 'https://thumbnails.libretro.com/'
_TTL = 30 * 86400
_MAX_LISTING = 24 * 1024 * 1024
_MAX_NAMES = 60000

# GameSourceHub platform id -> libretro playlist/system name.
SYSTEMS = {
    'nes': 'Nintendo - Nintendo Entertainment System', 'snes': 'Nintendo - Super Nintendo Entertainment System',
    'fds': 'Nintendo - Family Computer Disk System', 'n64': 'Nintendo - Nintendo 64', 'gb': 'Nintendo - Game Boy',
    'gbc': 'Nintendo - Game Boy Color', 'gba': 'Nintendo - Game Boy Advance', 'nds': 'Nintendo - Nintendo DS',
    '3ds': 'Nintendo - Nintendo 3DS', 'gamecube': 'Nintendo - GameCube', 'wii': 'Nintendo - Wii', 'wiiu': 'Nintendo - Wii U',
    'virtualboy': 'Nintendo - Virtual Boy', 'pokemini': 'Nintendo - Pokemon Mini', 'satellaview': 'Nintendo - Satellaview',
    'sufamiturbo': 'Nintendo - Sufami Turbo',
    'genesis': 'Sega - Mega Drive - Genesis', 'mastersystem': 'Sega - Master System - Mark III', 'gamegear': 'Sega - Game Gear',
    'segacd': 'Sega - Mega-CD - Sega CD', 'sega32x': 'Sega - 32X', 'saturn': 'Sega - Saturn', 'dreamcast': 'Sega - Dreamcast',
    'sg1000': 'Sega - SG-1000', 'pico': 'Sega - PICO', 'naomi': 'Sega - Naomi',
    'psx': 'Sony - PlayStation', 'ps2': 'Sony - PlayStation 2', 'ps3': 'Sony - PlayStation 3', 'ps4': 'Sony - PlayStation 4',
    'psp': 'Sony - PlayStation Portable', 'psvita': 'Sony - PlayStation Vita',
    'xbox': 'Microsoft - Xbox', 'xbox360': 'Microsoft - Xbox 360', 'msx': 'Microsoft - MSX', 'msx2': 'Microsoft - MSX2',
    'pcengine': 'NEC - PC Engine - TurboGrafx 16', 'pcenginecd': 'NEC - PC Engine CD - TurboGrafx-CD',
    'supergrafx': 'NEC - PC Engine SuperGrafx', 'pcfx': 'NEC - PC-FX',
    'neogeo': 'SNK - Neo Geo', 'neogeocd': 'SNK - Neo Geo CD', 'ngp': 'SNK - Neo Geo Pocket', 'ngpc': 'SNK - Neo Geo Pocket Color',
    'atari2600': 'Atari - 2600', 'atari5200': 'Atari - 5200', 'atari7800': 'Atari - 7800', 'atarilynx': 'Atari - Lynx',
    'atarijaguar': 'Atari - Jaguar', 'atarist': 'Atari - ST', 'atari800': 'Atari - 8-bit',
    'amiga': 'Commodore - Amiga', 'amigacd32': 'Commodore - CD32', 'c64': 'Commodore - 64', 'vic20': 'Commodore - VIC-20',
    'plus4': 'Commodore - Plus-4',
    'wonderswan': 'Bandai - WonderSwan', 'wonderswancolor': 'Bandai - WonderSwan Color',
    'colecovision': 'Coleco - ColecoVision', 'intellivision': 'Mattel - Intellivision', 'vectrex': 'GCE - Vectrex',
    'odyssey2': 'Magnavox - Odyssey2', 'channelf': 'Fairchild - Channel F', 'cdi': 'Philips - CD-i',
    '3do': 'The 3DO Company - 3DO', 'amstradcpc': 'Amstrad - CPC', 'gx4000': 'Amstrad - GX4000',
    'zxspectrum': 'Sinclair - ZX Spectrum', 'zx81': 'Sinclair - ZX 81', 'x68000': 'Sharp - X68000',
    'supervision': 'Watara - Supervision', 'studio2': 'RCA - Studio II', 'pc98': 'NEC - PC-98', 'arcadia2001': 'Emerson - Arcadia 2001',
    'scv': 'Epoch - Super Cassette Vision', 'creativision': 'VTech - CreatiVision', 'gamecom': 'Tiger - Game.com',
    'gp32': 'GamePark - GP32', 'gamemaster': 'Hartung - Game Master', 'superacan': 'Funtech - Super Acan',
    'casio_loopy': 'Casio - Loopy', 'pv1000': 'Casio - PV-1000', 'adventurevision': 'Entex - Adventure Vision',
    'scummvm': 'ScummVM', 'dos': 'DOS',
}

_UNSAFE = re.compile(r'[&*/:`<>?\\|"]')
_FILE_SUFFIX = re.compile(r'\.(?:zip|7z|rar|nes|unf|unif|fds|sfc|smc|swc|fig|bs|st|gb|gbc|sgb|gba|nds|dsi|3ds|cia|n64|z64|v64|ndd|'
                          r'md|gen|smd|bin|sms|gg|sg|sc|32x|pco|cue|iso|chd|cso|pbp|gdi|cdi|rvz|gcz|wbfs|wad|'
                          r'a26|a52|a78|lnx|j64|jag|st|stx|msa|adf|adz|ipf|dms|d64|t64|tap|prg|crt|tzx|z80|sna|dsk|'
                          r'pce|sgx|ngp|ngc|ws|wsc|col|int|vec|min|vb|rom|mx1|mx2|cas|sv|tgc)$', re.I)
# Tags that may vary while the box art stays the one of the same game.
_PLAIN_TAG = re.compile(r'\((?:(?:USA|Europe|Japan|World|Asia|Australia|Brazil|Canada|China|France|Germany|Hong Kong|Italy|'
                        r'Korea|Netherlands|Spain|Sweden|Taiwan|UK|Russia|Scandinavia|Latin America)(?:, ?)?)+\)|'
                        r'\((?:[A-Z][a-z](?:,[A-Z][a-z])*)\)|\(Rev [0-9A-Z.]+\)|\(v[0-9.]+\)', re.I)
_REGION_ORDER = ('USA', 'World', 'Europe', 'Japan')
_LOCK = threading.Lock()


def _root() -> Path:
    return state_root() / 'data/identity/rom/libretro-thumbnails'


def _path(platform: str) -> Path:
    return _root() / (re.sub(r'[^a-z0-9_]', '_', platform) + '.json')


def sanitize(name: str) -> str:
    return _UNSAFE.sub('_', str(name or '').strip())


def _base(name: str) -> str:
    return re.sub(r'\s*[(\[].*$', '', str(name or '')).strip().casefold()


def _plain(name: str) -> bool:
    rest = str(name)[len(re.sub(r'\s*[(\[].*$', '', str(name)).rstrip()):]
    rest = _PLAIN_TAG.sub('', rest).strip()
    return not rest


# 0.1.337 (ROMDeck GSH-ROM-20261117-77): TOSEC names, « Title (1994)(Publisher)(Disk 01 of 13) ».
# One game is several disk images; they share year and publisher.
_TOSEC = re.compile(r'^\s*\(((?:19|20)[0-9x?]{2}(?:-[0-9x?]{2}){0,2})\)\(([^()]{1,80})\)((?:\((?:Disk|Side|Disc) [^()]{1,20}\))*)'
                    r'(?:\((?:System Disk|Disk [A-Z]|[A-Z][a-z](?:-[A-Z][a-z])*)\))*$', re.I)


def _tosec_key(name: str):
    rest = str(name)[len(re.sub(r'\s*[(\[].*$', '', str(name)).rstrip()):]
    m = _TOSEC.match(rest)
    return (m.group(1), m.group(2).casefold()) if m else None


def _disk_rank(name: str) -> int:
    m = re.search(r'\((?:Disk|Disc|Side) 0*(\d+)\b', str(name), re.I)
    return int(m.group(1)) if m else 0


def parse_listing(body: str) -> list[str]:
    names = []
    for href in re.findall(r'href="([^"?/]+\.png)"', body):
        name = html.unescape(urllib.parse.unquote(href))[:-4]
        if name and len(name) <= 300:
            names.append(name)
    return sorted(set(names))[:_MAX_NAMES]


def stamp() -> str:
    """Changes when a console list is refreshed, so the ROM snapshot is rebuilt."""
    try:
        s = (_root() / 'summary.json').stat()
        return f'{s.st_mtime_ns}:{s.st_size}'
    except OSError:
        return 'none'


def refresh(platforms=None, *, force: bool = False, fetch=None, log=None, cancel=None) -> dict:
    """Read the directory listing of each console, at most once per 30 days."""
    root = _root()
    root.mkdir(parents=True, exist_ok=True)
    wanted = [p for p in (platforms or SYSTEMS) if p in SYSTEMS]
    counts = {'refreshed': 0, 'fresh': 0, 'failed': 0}
    for platform in wanted:
        if cancel is not None and cancel():
            break
        path = _path(platform)
        try:
            current = json.loads(path.read_text())
            if not force and time.time() - float(current.get('checkedAt') or 0) < _TTL and current.get('names'):
                counts['fresh'] += 1
                continue
        except (OSError, ValueError):
            pass
        url = BASE_URL + urllib.parse.quote(SYSTEMS[platform]) + '/Named_Boxarts/'
        try:
            body = (fetch or _fetch)(url)
            names = parse_listing(body)
            if not names:
                raise ValueError('empty_listing')
            tmp = path.with_suffix('.tmp')
            tmp.write_text(json.dumps({'system': SYSTEMS[platform], 'checkedAt': time.time(), 'names': names}, ensure_ascii=False))
            tmp.replace(path)
            counts['refreshed'] += 1
        except Exception:
            # A failed listing keeps the previous one; never written as empty.
            counts['failed'] += 1
    summary = {'contractVersion': CONTRACT_VERSION, 'updatedAt': time.time(), **counts,
               'platforms': sorted(p.stem for p in root.glob('*.json') if p.stem != 'summary')}
    if counts['refreshed']:
        (root / 'summary.json').write_text(json.dumps(summary))
        _names_at.cache_clear()
    if log:
        log(summary)
    return summary


def _fetch(url: str) -> str:
    import requests
    with requests.get(url, timeout=(15, 90), stream=True,
                      headers={'User-Agent': 'GameSourceHub thumbnails index'}) as r:
        r.raise_for_status()
        data = bytearray()
        for chunk in r.iter_content(65536):
            data.extend(chunk)
            if len(data) > _MAX_LISTING:
                raise ValueError('listing_too_large')
    return data.decode('utf-8', 'replace')


def _names(platform: str):
    # 0.1.338: keyed by the list file's stat, so a list written by another process
    # (or created after a first miss) is read again instead of a cached « no list ».
    try:
        st = _path(platform).stat()
    except OSError:
        return None
    return _names_at(platform, st.st_mtime_ns, st.st_size)


@lru_cache(maxsize=160)
def _names_at(platform: str, mtime_ns: int, size: int):
    try:
        data = json.loads(_path(platform).read_text())
    except (OSError, ValueError):
        return None
    names = set(n for n in data.get('names') or [] if isinstance(n, str))
    by_base = defaultdict(list)
    for name in names:
        if _plain(name) or _tosec_key(name):
            by_base[_base(name)].append(name)
    return names, dict(by_base)


def candidate_names(title: str, artifacts=()) -> list[str]:
    values = [str(title or '')]
    for artifact in artifacts or []:
        if not isinstance(artifact, dict):
            continue
        for key in ('filename', 'name'):
            if artifact.get(key):
                values.append(str(artifact[key]))
        path = urllib.parse.urlsplit(str(artifact.get('url') or '')).path
        if path:
            values.append(urllib.parse.unquote(path.rsplit('/', 1)[-1]))
    out = []
    for value in values:
        value = _FILE_SUFFIX.sub('', value.strip())
        if value and value not in out:
            out.append(value)
    return out[:24]


def _url(platform: str, name: str) -> str:
    return BASE_URL + urllib.parse.quote(SYSTEMS[platform]) + '/Named_Boxarts/' + urllib.parse.quote(name) + '.png'


def lookup(platform: str, title: str, artifacts=(), regions=()) -> dict | None:
    if platform not in SYSTEMS:
        return None
    index = _names(platform)
    if not index:
        return None
    names, by_base = index
    candidates = candidate_names(title, artifacts)
    for value in candidates:
        name = sanitize(value)
        if name in names:
            return {'url': _url(platform, name), 'name': name, 'matching': 'exact_dat_name', 'regionVerified': True}
    bases = {_base(sanitize(v)) for v in candidates}
    bases.discard('')
    hits = set()
    for base in bases:
        if len(base) >= 3:
            hits.update(by_base.get(base, ()))
    if not hits or len({_base(h) for h in hits}) != 1:
        return None
    tosec = {_tosec_key(h) for h in hits}
    if len(tosec) > 1:
        # Same title from different years or publishers (remakes, ports): ambiguous.
        return None
    order = [r for r in regions or () if isinstance(r, str)] + list(_REGION_ORDER)

    def rank(name):
        for i, region in enumerate(order):
            if re.search(r'\((?:[^()]*\b)?' + re.escape(region) + r'(?:\b[^()]*)?\)', name, re.I):
                return (i, len(name), name)
        return (len(order), len(name), name)
    name = sorted(hits, key=lambda n: (_disk_rank(n) > 1,) + rank(n))[0]
    return {'url': _url(platform, name), 'name': name, 'matching': 'base_title_unique', 'regionVerified': False}


def evidence(hit: dict) -> dict:
    return {'provider': 'libretro-thumbnails', 'role': 'cover', 'scope': 'dat_name', 'matching': hit['matching'],
            'thumbnailName': hit['name'][:300], 'platformIdentityVerified': True, 'regionVerified': hit['regionVerified'],
            'consoleEditionArtworkVerified': hit['matching'] == 'exact_dat_name', 'width': None, 'height': None,
            'contractVersion': CONTRACT_VERSION}
