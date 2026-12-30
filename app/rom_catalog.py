from __future__ import annotations

import hashlib
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

# Stable platform ids intentionally follow the ids already used by ROMDeck/EmuDeck
# where there is a clear equivalent. Unknown directory names are not guessed.
ALIASES = {
    'nes':'nes','famicom':'nes','family computer':'nes','nintendo entertainment system':'nes',
    'fds':'fds','famicom disk system':'fds',
    'snes':'snes','super nintendo entertainment system':'snes','super nintendo':'snes','super famicom':'snes','super nes':'snes',
    'n64':'n64','nintendo 64':'n64','nintendo-64':'n64',
    'gb':'gb','game boy':'gb','gameboy':'gb',
    'gbc':'gbc','game boy color':'gbc','gameboy color':'gbc',
    'gba':'gba','game boy advance':'gba','gameboy advance':'gba',
    'nds':'nds','nintendo ds':'nds','nintendo-ds':'nds','ds':'nds',
    '3ds':'3ds','nintendo 3ds':'3ds','nintendo-3ds':'3ds',
    'gamecube':'gamecube','nintendo gamecube':'gamecube','nintendo game cube':'gamecube','nintendo-gamecube':'gamecube',
    'wii':'wii','nintendo wii':'wii','nintendo-wii':'wii',
    'wii u':'wiiu','wiiu':'wiiu','nintendo wii u':'wiiu','nintendo-wii-u':'wiiu',
    'virtual boy':'virtualboy','nintendo virtual boy':'virtualboy',
    'pokemon mini':'pokemini','pokémon mini':'pokemini','nintendo pokemon mini':'pokemini',
    'game & watch':'gameandwatch','game and watch':'gameandwatch',
    'ps1':'psx','psx':'psx','playstation':'psx','sony playstation':'psx','playstation 1':'psx',
    'ps2':'ps2','playstation 2':'ps2','sony playstation 2':'ps2',
    'psp':'psp','playstation portable':'psp','sony psp':'psp',
    'ps3':'ps3','playstation 3':'ps3','sony playstation 3':'ps3',
    'dreamcast':'dreamcast','sega dreamcast':'dreamcast',
    'saturn':'saturn','sega saturn':'saturn',
    'master system':'mastersystem','sega master system':'mastersystem',
    'game gear':'gamegear','sega game gear':'gamegear',
    'genesis':'genesis','mega drive':'genesis','megadrive':'genesis','sega genesis':'genesis','sega mega drive':'genesis',
    'sega cd':'segacd','mega cd':'segacd','sega mega cd':'segacd',
    '32x':'sega32x','sega 32x':'sega32x',
    'sg-1000':'sg1000','sg1000':'sg1000','sega sg-1000':'sg1000',
    'naomi':'naomi','sega naomi':'naomi','atomiswave':'atomiswave','sammy atomiswave':'atomiswave',
    'sega model 2':'model2','model 2':'model2','model2':'model2','sega model 3':'model3','model 3':'model3','model3':'model3',
    'arcade':'arcade','mame':'arcade','multiple arcade machine emulator':'arcade',
    'atari 2600':'atari2600','atari 5200':'atari5200','atari 7800':'atari7800',
    'atari lynx':'atarilynx','atari jaguar':'atarijaguar','atari jaguar cd':'atarijaguarcd',
    'pc engine':'pcengine','turbografx 16':'pcengine','turbografx-16':'pcengine',
    'pc engine cd':'pcenginecd','turbografx cd':'pcenginecd',
    'pc-fx':'pcfx','pc fx':'pcfx',
    'neo geo':'neogeo','neogeo':'neogeo','neo geo cd':'neogeocd','neogeo cd':'neogeocd',
    'neo geo pocket':'ngp','neogeo pocket':'ngp','neo geo pocket color':'ngpc','neogeo pocket color':'ngpc',
    'wonderswan':'wonderswan','bandai wonderswan':'wonderswan',
    'wonderswan color':'wonderswancolor','bandai wonderswan color':'wonderswancolor',
    '3do':'3do','panasonic 3do':'3do','3do interactive multiplayer':'3do',
    'fm towns':'fmtowns','fmtowns':'fmtowns','fujitsu fm towns':'fmtowns',
    'x68000':'x68000','sharp x68000':'x68000',
    'pc 98':'pc98','pc98':'pc98','nec pc 98':'pc98',
    'pc 88':'pc88','pc88':'pc88','nec pc 88':'pc88',
    'amiga cd32':'amigacd32','commodore amiga cd32':'amigacd32',
    'cd i':'cdi','philips cd i':'cdi','cdi':'cdi',
    'msx':'msx','msx2':'msx2','amiga':'amiga','commodore amiga':'amiga',
    'c64':'c64','commodore 64':'c64','commodore64':'c64',
    'amstrad cpc':'amstradcpc','cpc':'amstradcpc',
    'zx spectrum':'zxspectrum','sinclair zx spectrum':'zxspectrum',
    'colecovision':'colecovision','coleco vision':'colecovision',
    'intellivision':'intellivision','mattel intellivision':'intellivision',
    'vectrex':'vectrex','gce vectrex':'vectrex',
    'odyssey 2':'odyssey2','odyssey2':'odyssey2','magnavox odyssey 2':'odyssey2','videopac':'odyssey2',
    'xbox':'xbox','microsoft xbox':'xbox','xbox 360':'xbox360','microsoft xbox 360':'xbox360',
    'nintendo':'nes','nintendo switch':'switch','switch':'switch','nintendo switch 2':'switch2','switch 2':'switch2','switch2':'switch2',
    'dos':'dos','new geo':'neogeo','atari st':'atarist','turbografx16':'pcengine','turbografx 16':'pcengine',
    'msx 2':'msx2','apple 2':'apple2','apple ii':'apple2','apple 2 gs':'apple2gs','apple iigs':'apple2gs',
    'sinclair zx81':'zx81','zx81':'zx81','capcom play system 1':'arcade','capcom play system 2':'arcade','capcom play system 3':'arcade',
    'atari 8 bit':'atari800','bbc micro':'bbcmicro','tangerine oric':'oric','tandy trs 80':'trs80',
    'xbox one':'xboxone','satellaview':'satellaview','n gage':'ngage','sega pico':'pico',
    'robotron z1013':'z1013','scummvm':'scummvm','playstation 4':'ps4','sony playstation 4':'ps4','ps4':'ps4','ps5':'ps5','playstation 5':'ps5','sony playstation 5':'ps5',
    'playstation vita':'psvita','sony playstation vita':'psvita','fm 7':'fm7',
    'commodore 64 preservation':'c64','commodore 64 tapes':'c64','commodore vic 20':'vic20','vic 20':'vic20',
    'dragon data':'dragon32','acorn archimedes':'archimedes','sam coupe':'samcoupe',
    'magnavox odissey 2':'odyssey2','coleco adam':'adam','amstrad gx4000':'gx4000',
    'tiger game com':'gamecom','sg 1000':'sg1000','trs 80 color computer':'coco',
    'watara supervision':'supervision','gamate':'gamate','turbo duo':'pcenginecd','videopac g7400':'odyssey2',
    'z machine':'zmachine','action max':'actionmax','acorn atom':'acornatom','tatung einstein':'einstein',
    'super cassette vision':'scv','bally astrocade':'astrocade','gamepark 32':'gp32','vtech creativision':'creativision',
    'emerson arcadia 2001':'arcadia2001','amstrad pcw':'amstradpcw','sharp mz 700':'sharpmz700','enterprise':'enterprise',
    'casio pv 2000':'pv2000','sufami turbo':'sufamiturbo','sinclair ql':'sinclairql','super acan':'superacan',
    'fairchild channel f':'channelf','commodore pet':'pet','pel varazdin orao':'orao','mattel aquarius':'aquarius',
    'acorn electron':'electron','memotech mtx512':'mtx512','interact family computer':'interact',
    'camputers lynx':'camputerslynx','electronika bk':'bk','hartung game master':'gamemaster',
    'entext adventure vision':'adventurevision','laserdisc':'laserdisc','super control station':'supercontrolstation',
    'ti 99 4a':'ti99','casio loopy':'casio_loopy','casio pv 1000':'pv1000','exidy sorcerer':'sorcerer',
    'kaypro ii':'kaypro2','apple 1':'apple1','vtech laser vz 200':'vz200','rca studio ii':'studio2',
    'luxor abc 800':'abc800','commodore max machine':'maxmachine','timex sinclair 1000':'timex1000',
    'wang vs':'wangvs','wondermega':'genesis','galaksija':'galaksija',
    'ps vita':'psvita','vita':'psvita','turbografx':'pcengine','pc 9801':'pc98','neo geo aes':'neogeo',
    'fm towns marty':'fmtowns','gp32':'gp32',
}

_REGION_NAMES = {
    'usa':'USA','europe':'Europe','japan':'Japan','world':'World','korea':'Korea','china':'China','taiwan':'Taiwan',
    'france':'France','germany':'Germany','spain':'Spain','italy':'Italy','australia':'Australia','brazil':'Brazil',
    'netherlands':'Netherlands','canada':'Canada','asia':'Asia','uk':'UK','united kingdom':'UK','russia':'Russia',
}
_LANG_CODES = {
    'en':'en','fr':'fr','de':'de','es':'es','it':'it','nl':'nl','pt':'pt','sv':'sv','no':'no','da':'da','fi':'fi',
    'ja':'ja','jp':'ja','ko':'ko','zh':'zh','ru':'ru','pl':'pl','cs':'cs','ca':'ca','el':'el','tr':'tr','hu':'hu',
}
_TRAILING_GROUP = re.compile(r'\s*(\([^()]+\)|\[[^\[\]]+\])\s*$')
_REV_RE = re.compile(r'(?i)^(?:rev(?:ision)?\s*|v)([0-9][\w.\-+]*)$')
_DATE_RE = re.compile(r'^20\d{2}[-./]\d{2}[-./]\d{2}$')


def norm(value: object) -> str:
    return re.sub(r'\s+',' ',str(value or '').casefold().replace('_',' ').replace('-',' ')).strip()


def platform_alias(value: object) -> str|None:
    n = norm(value)
    if n in ALIASES:
        return ALIASES[n]
    # Directory-style names such as "Nintendo - DS" / "SONY - PlayStation 2".
    n = re.sub(r'\b(?:nintendo|sony|sega|atari|bandai|panasonic|microsoft|nec|snk|commodore)\b', ' ', n)
    n = re.sub(r'\s+',' ',n).strip()
    return ALIASES.get(n)


def stable_id(*parts: object) -> str:
    return hashlib.sha256('\0'.join(str(x or '') for x in parts).encode()).hexdigest()[:24]


def canonical_url(url: str) -> str:
    """Encode unsafe path characters without double-encoding existing escapes."""
    p = urllib.parse.urlsplit(str(url or '').strip())
    if p.scheme not in {'http','https'} or not p.netloc:
        return str(url or '').strip()
    path = urllib.parse.quote(urllib.parse.unquote(p.path), safe="/!$&'*+,;=:@-._~")
    query = urllib.parse.quote(urllib.parse.unquote(p.query), safe="=&;%:+,/?@-._~")
    return urllib.parse.urlunsplit((p.scheme.lower(), p.netloc.lower(), path, query, ''))


def rom_artifact(url: str, *, source: str, page_url: str|None = None, size_bytes: int|None = None, kind: str = 'rom') -> dict[str, Any]:
    canonical = canonical_url(url)
    # Keep the historical human-readable parentheses in fresh artifact URLs while
    # normalising unsafe spaces and using the fully canonical URL for identity.
    # This preserves the v0.1.53 consumer contract without reintroducing malformed URLs.
    display_url = canonical.replace('%28', '(').replace('%29', ')')
    p = urllib.parse.urlsplit(display_url)
    filename = urllib.parse.unquote(p.path.rsplit('/',1)[-1])
    return {
        'artifact_id': stable_id(kind, canonical),
        'kind': kind,
        'transport': p.scheme or 'https',
        'url': display_url,
        'host': (p.hostname or '').lower() or None,
        'filename': filename or None,
        'size_bytes': int(size_bytes) if size_bytes is not None else None,
        'direct': True,
        'source': source,
        'page_url': canonical_url(page_url) if page_url else None,
    }


def _parse_rom_variant_v1(title: str) -> dict[str, Any]:
    """Parse common No-Intro/Redump style suffixes without changing the source title.

    Only recognised metadata groups are stripped from canonical_title; unknown brackets stay
    part of the title to avoid accidental cross-game merging.
    """
    original = re.sub(r'\s+',' ',str(title or '')).strip()
    work = original
    is_bios = bool(re.search(r'(?i)^\s*\[BIOS\]\s*|\bBIOS\b', work))
    work = re.sub(r'(?i)^\s*\[BIOS\]\s*', '', work).strip()
    regions: list[str] = []
    languages: list[str] = []
    flags: list[str] = []
    revision: str|None = None
    dump_date: str|None = None
    translation: str|None = None

    # Peel only recognised trailing groups. This preserves substantive parentheses in names.
    while True:
        m = _TRAILING_GROUP.search(work)
        if not m:
            break
        raw = m.group(1)[1:-1].strip()
        low = raw.casefold()
        recognized = False
        if low in _REGION_NAMES:
            regions.append(_REGION_NAMES[low]); recognized = True
        else:
            pieces = [x.strip() for x in raw.split(',') if x.strip()]
            if pieces and all(x.casefold() in _LANG_CODES for x in pieces):
                languages.extend(_LANG_CODES[x.casefold()] for x in pieces); recognized = True
            rev = _REV_RE.match(raw)
            if rev:
                revision = rev.group(1); recognized = True
            if _DATE_RE.match(raw):
                dump_date = raw.replace('/','-').replace('.','-'); recognized = True
            if re.fullmatch(r'(?i)(?:beta|proto(?:type)?|demo|kiosk|sample|preview|alt(?: \d+)?|unl|pirate|homebrew)', raw):
                flags.append(low.split()[0]); recognized = True
            if re.match(r'(?i)^T-[A-Z]{2}\b', raw):
                translation = raw; flags.append('translation'); recognized = True
        if not recognized:
            break
        work = work[:m.start()].rstrip()

    # Handle recognised bracket tags that commonly precede/terminate dump names.
    if re.search(r'(?i)\[(?:b|h|o|p|t|!)[^\]]*\]$', work):
        tag = re.search(r'(?i)\[([^\]]+)\]$', work)
        if tag:
            flags.append(tag.group(1).casefold())
            work = work[:tag.start()].rstrip()

    # Region/language ordering should not affect stable consumer logic.
    regions = list(dict.fromkeys(reversed(regions)))
    languages = list(dict.fromkeys(languages))
    flags = list(dict.fromkeys(flags))
    canonical = re.sub(r'\s+',' ',work).strip(' .-_') or original
    content_type = 'bios' if is_bios else ('demo' if 'demo' in flags or 'kiosk' in flags else 'game')
    return {
        'canonical_title': canonical,
        'regions': regions,
        'languages': languages,
        'revision': revision,
        'dump_date': dump_date,
        'flags': flags,
        'translation': translation,
        'content_type': content_type,
        'is_bios': is_bios,
    }


def parse_rom_variant(title: str) -> dict[str, Any]:
    from app.rom_metadata import parse_title
    return parse_title(title)


@dataclass
class RomCatalogItem:
    source: str
    title: str
    platform: str
    page_url: str|None = None
    description: str = ''
    release_date: str|None = None
    developer: str|None = None
    publisher: str|None = None
    genres: list[str] = field(default_factory=list)
    cover_url: str|None = None
    catalog_date: str|None = None
    catalog_size: int|None = None
    artifacts: list[dict[str,Any]] = field(default_factory=list)
    extra: dict[str,Any] = field(default_factory=dict)

    def key(self) -> str:
        return stable_id(self.platform, norm(self.title), self.source)

    def game_dict(self) -> dict[str,Any]:
        variant = parse_rom_variant(self.title)
        legacy=_parse_rom_variant_v1(self.title)['canonical_title']
        if legacy!=variant['canonical_title']:variant['legacy_canonical_title']=legacy
        artifacts = []
        seen = set()
        for raw in self.artifacts or []:
            if not isinstance(raw, dict) or not raw.get('url'):
                continue
            art = dict(raw)
            canonical = canonical_url(str(art['url']))
            # Preserve the v0.1.53 display form for fresh URLs while keeping a canonical
            # identity. Spaces and unsafe characters are still normalised.
            art['url'] = canonical.replace('%28', '(').replace('%29', ')')
            art.setdefault('artifact_id', stable_id(art.get('kind') or 'rom', canonical))
            if self.source=='ROMSFUN':
                match=re.fullmatch(r'/download/[a-z0-9-]+-(\d+)/(\d+)/?',urllib.parse.urlsplit(canonical).path)
                if match:
                    art['source_entry_id']=match[1];art['source_file_id']=match[2]
                    base_label=str(art.get('source_filename_label') or self.title)[:400]
                    art['label']=base_label+' · ROMSFUN '+match[1]+'/'+match[2]
            if art['artifact_id'] in seen:
                continue
            seen.add(art['artifact_id']); artifacts.append(art)
        extra = {
            'source': self.source,
            'source_domain': 'rom',
            'page_url': canonical_url(self.page_url) if self.page_url else None,
            'catalog_date': self.catalog_date,
            'catalog_size': self.catalog_size,
            'rom_identity': {
                **variant,
                'variant_id': stable_id(self.platform, _parse_rom_variant_v1(self.title)['canonical_title'], self.title),
            },
            **self.extra,
        }
        extra['download_links'] = len(artifacts)
        return {
            'schema':'romdeck-game-v1','title':self.title,'platform':self.platform,
            'description':self.description or '', 'release_date':self.release_date,
            'developer':self.developer,'publisher':self.publisher,'genres':self.genres,
            'images':{'cover':self.cover_url,'hero':None,'logo':None},
            'artifacts':artifacts,
            'extra':extra,
        }
