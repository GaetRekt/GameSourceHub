"""Platform-scoped ROM identification. Provider calls only in an explicit admin job.

Complete platform indexes are required before accepting a unique exact title/alias.
The overlay enriches display metadata, never canonical IDs, DAT titles or artifacts.
"""
from __future__ import annotations
from collections import defaultdict, Counter
from contextlib import closing
from datetime import datetime, timezone
import json
import re
import sqlite3
import threading
import time
import unicodedata
from app.paths import state_root

# Exact IGDB platform names, resolved/checked against /platforms at refresh time.
# No family fallback: GB != GBC, PS1 != PS2, MSX != MSX2, Switch != Switch 2.
PLATFORM_NAMES = {
 'psx':'PlayStation','ps2':'PlayStation 2','ps3':'PlayStation 3','ps4':'PlayStation 4','ps5':'PlayStation 5',
 'psp':'PlayStation Portable','psvita':'PlayStation Vita','nes':'Nintendo Entertainment System',
 'fds':'Family Computer Disk System','snes':'Super Nintendo Entertainment System','n64':'Nintendo 64',
 'nds':'Nintendo DS','dsi':'Nintendo DSi','3ds':'Nintendo 3DS','gb':'Game Boy','gbc':'Game Boy Color',
 'gba':'Game Boy Advance','gamecube':'Nintendo GameCube','wii':'Wii','wiiu':'Wii U',
 'switch':'Nintendo Switch','switch2':'Nintendo Switch 2','mastersystem':'Sega Master System/Mark III',
 'genesis':'Sega Mega Drive/Genesis','segacd':'Sega CD','sega32x':'Sega 32X','gamegear':'Sega Game Gear',
 'saturn':'Sega Saturn','dreamcast':'Dreamcast','3do':'3DO Interactive Multiplayer','arcade':'Arcade','model2':'Arcade','model3':'Arcade',
 'dos':'DOS','c64':'Commodore C64/128/MAX','amiga':'Amiga','msx':'MSX','msx2':'MSX2',
 'atari2600':'Atari 2600','atari5200':'Atari 5200','atari7800':'Atari 7800','atarilynx':'Atari Lynx',
 'atarijaguar':'Atari Jaguar','atarijaguarcd':'Atari Jaguar CD','atarist':'Atari ST/STE',
 'pcengine':'TurboGrafx-16/PC Engine','pcenginecd':'Turbografx-16/PC Engine CD','neogeo':'Neo Geo AES',
 'neogeocd':'Neo Geo CD','ngp':'Neo Geo Pocket','ngpc':'Neo Geo Pocket Color','zxspectrum':'ZX Spectrum',
 'wonderswan':'WonderSwan','wonderswancolor':'WonderSwan Color','amigacd32':'Amiga CD32',
 'colecovision':'ColecoVision','vic20':'Commodore VIC-20','cdi':'Philips CD-i','sg1000':'SG-1000',
 'vectrex':'Vectrex','odyssey2':'Odyssey 2 / Videopac G7000','amstradcpc':'Amstrad CPC',
 'atari800':'Atari 8-bit','bbcmicro':'BBC Microcomputer System','apple2':'Apple II','apple2gs':'Apple IIGS',
 'intellivision':'Intellivision','x68000':'Sharp X68000','ngage':'N-Gage','virtualboy':'Virtual Boy',
 'xbox':'Xbox','xboxone':'Xbox One','xbox360':'Xbox 360','archimedes':'Acorn Archimedes',
 'pcfx':'PC-FX','supergrafx':'PC Engine SuperGrafx','pokemini':'Pokémon mini','pico':'Sega Pico',
 'satellaview':'Satellaview','supervision':'Watara/QuickShot Supervision','gx4000':'Amstrad GX4000',
 'channelf':'Fairchild Channel F','ti99':'Texas Instruments TI-99','zx81':'Sinclair ZX81',
 'astrocade':'Bally Astrocade','amstradpcw':'Amstrad PCW','arcadia2001':'Arcadia 2001',
 'electron':'Acorn Electron','pc98':'PC-9800 Series','pc88':'PC-8800 Series','fmtowns':'FM Towns',
 'fm7':'FM-7','gamecom':'Game.com','casio_loopy':'Casio Loopy','gamate':'Gamate',
 'coco':'TRS-80 Color Computer','sinclairql':'Sinclair QL','superacan':"Super A'Can",
 'trs80':'TRS-80','pet':'Commodore PET','scv':'Epoch Super Cassette Vision','dragon32':'Dragon 32/64',
 # 0.1.455: arcade boards listed like Model 2/3, and three names present in the cached
 # IGDB platform data (« Game & Watch », « Tatung Einstein », « Commodore Plus/4 »).
 'naomi':'Arcade','atomiswave':'Arcade','gameandwatch':'Game & Watch','einstein':'Tatung Einstein','plus4':'Commodore Plus/4',
}
_SCHEMA=1
_LOCK=threading.Lock()
_CANCEL=threading.Event()
_THREAD=None
_STATE_LOCK=threading.Lock()
_STATE={'status':'idle'}
_TTL=30*86400
_MAX_FILE=256*1024*1024
_COUNTS_CACHE=None


def _root():return state_root()/'data/identity/rom'
def overlay_path():return _root()/'enrichment.json'
def _read(path,default):
    try:
        if path.stat().st_size>_MAX_FILE:return default
        return json.loads(path.read_text())
    except (OSError,ValueError):return default


def _write(path,value):
    if len(json.dumps(value,ensure_ascii=False).encode())>_MAX_FILE:raise ValueError('rom_metadata_size_limit')
    _provider()._write_json_atomic(path,value)


def load_overlay():
    data=_read(overlay_path(),{})
    return data.get('games',{}) if data.get('schemaVersion')==_SCHEMA and isinstance(data.get('games'),dict) else {}


def overlay_stamp():
    try:
        s=overlay_path().stat();return f'{s.st_mtime_ns}:{s.st_size}'
    except OSError:return 'none'


def title_keys(title,exact_only=False):
    """Typography and the unambiguous DAT trailing article; no fuzzy/year removal."""
    # 0.1.455: trademark signs are not part of a name (NFKD writes ™ as « TM »).
    title=re.sub('[\u2122\u2120\u00ae\u00a9]','',str(title or ''))
    text=' '.join(str(title or '').split())
    text=re.sub(r'(?i)^(.+?),\s*(The|A|An)\s*([-:])\s*(.+)$',r'\2 \1 \3 \4',text)
    # 0.1.392: « 007 - Living Daylights, The »: the trailing article may belong to the
    # subtitle; that reading is an extra key, the whole-title reading stays.
    subtitled=re.sub(r'(?i)^(.+?\s-\s)(.+),\s*(The|A|An)$',r'\1\3 \2',text)
    text=re.sub(r'(?i)^(.+),\s*(The|A|An)$',r'\2 \1',text)
    text=re.sub(r'(?i)^Legend of Zelda The\b','The Legend of Zelda',text)
    text=unicodedata.normalize('NFKD',text).casefold().replace('&',' and ')
    text=''.join(c for c in text if not unicodedata.combining(c))
    key=''.join(c for c in text if c.isalnum())
    keys={key} if key else set()
    if subtitled!=' '.join(str(title or '').split()):
        sub=unicodedata.normalize('NFKD',subtitled).casefold().replace('&',' and ')
        sub=''.join(c for c in ''.join(c for c in sub if not unicodedata.combining(c)) if c.isalnum())
        if sub:keys.add(sub)
    # Two documented spellings of the Bond franchise prefix, not a general
    # number/subtitle removal. Distinct 007 games still have distinct keys.
    if key.startswith('jamesbond007'):keys.add('007'+key[len('jamesbond007'):])
    if exact_only:return keys
    # 0.1.316: sequel numerals written in Roman or Arabic form are the same title
    # (« Hunchback II » / « Hunchback 2 »). V and X stay as written: they are often
    # part of a name (« Mega Man X », « Captain Tsubasa V »).
    words=re.findall(r'[0-9a-z]+',text)
    if any(w in _ROMAN for w in words):
        numeric=''.join(_ROMAN.get(w,w) for w in words)
        if numeric:keys.add(numeric)
    # A licensor possessive printed on some boxes only (« Disney's DuckTales »).
    # Matching still requires one unique game on the same platform.
    for prefix in _LICENSOR_PREFIXES:
        for value in list(keys):
            if value.startswith(prefix) and len(value)>len(prefix)+3:keys.add(value[len(prefix):])
    return keys


_ROMAN={'ii':'2','iii':'3','iv':'4','vi':'6','vii':'7','viii':'8','ix':'9'}
_LICENSOR_PREFIXES=('disneypixars','disneys','tomclancys','sidmeiers','marvels')
# Distribution / dump annotations appended by DAT groups. They describe one copy of a
# game (re-release, collection, alternate dump), never another game, so the lookup may
# drop them; the original DAT title and release tags are kept. Aftermarket/unlicensed,
# demo, beta and prototype releases are deliberately not stripped (0.1.255/0.1.261
# decisions): a homebrew may reuse a name and a prototype may differ from the final game.
_DISTRIBUTION=(r'(?:(?:Alt)(?:\s*-?\s*[0-9A-Za-z]+)?|Earlier|Later|Final|'
               r'Arcade Audio|Single Sided|Double Sided|Evercade|Retro-Bit|Limited Run Games|Sega Channel|Sega Reactor|'
               r'Switch Online|NP|DSi?|(?:(?:Mega Drive|Genesis) Mini(?: 2)?)(?:,\s*(?:Mega Drive|Genesis) Mini(?: 2)?)*|'
               r'Namco Museum[^()]*|[^()]*\bCollection(?:,\s*The)?|[^()]*\bCompilation|'
               r'\d{4}-\d{2}-(?:\d{2}|xx)|v\d[0-9A-Za-z.]*(?:\s+[0-9.]+)?|'
               r'Hong Kong|Taiwan|Argentina|Brazil|Korea|Asia|China|Russia|Australia|Canada|Latin America)')


# 0.1.318: IGDB files most Japan-only cartridges under the Famicom platforms, not under
# NES/SNES. The same DAT console therefore also looks there. A game is still matched
# only when one IGDB game carries the title on one of these exact platforms.
COMPANION_PLATFORMS={'nes':('Family Computer',),'snes':('Super Famicom',)}


def candidate_index(rows,platform_id):
    index=defaultdict(dict)
    for row in rows:
        if not isinstance(row,dict) or type(row.get('id')) is not int:continue
        allowed=platform_id if isinstance(platform_id,(set,frozenset,tuple,list)) else (platform_id,)
        if not set(allowed).intersection(row.get('platforms',[])):continue
        names=[row.get('name')]+[x.get('name') for x in row.get('alternative_names',[]) if isinstance(x,dict)]
        for name in names:
            exact=title_keys(name,True)
            for key in exact:index[key][row['id']]=row
            # Spelling variants live under a separate prefix: they never compete with
            # another game's title as written (« Kane 2 » vs « Kane II »).
            for key in title_keys(name)-exact:index['~'+key][row['id']]=row
    return index


def _lookup(index,title,exact_only):
    found={}
    for key in title_keys(title,exact_only):
        found.update(index.get(key,{}))
        if not exact_only:found.update(index.get('~'+key,{}))
    return found


def _packaging_title(title):
 value=str(title).strip()
 value=re.sub(r'\.(?:dsk|iso|bin|cue|chd|rom|nes|fds|sfc|smc|gb|gbc|gba|n64|z64|v64|nds|3ds|nsp|xci|adf|tap|tzx|sna|z80|d64|d81|t64|prg|a26|a52|a78|lnx|j64)$','',value,flags=re.I)
 serial=r'(?:SCUS|SLUS|SCES|SLES|SLPS|SLPM|SIPS|SCPS)-?\d{5}'
 disc=r'(?:dis[ck]\s*\d+(?:\s*(?:of|/)\s*\d+)?(?:\s*side\s*[AB])?|side\s*[AB])'
 marker=r'(?:'+serial+r'|NTSC[- ][UJ]|PAL|'+disc+r')'
 if re.search(r'[\[(](?:'+marker+r')[\])]',value.replace('_',' '),re.I):value=value.replace('_',' ')
 while True:
  updated=re.sub(r'\s*(?:\['+marker+r'\]|\('+disc+r'\))\s*$','',value,flags=re.I).strip()
  if updated==value:break
  value=updated
 return value


def _tosec_identity(title):
 m=re.fullmatch(r'(.+?)\s*\(((?:19|20)\d{2})\)\s*\(([^()]+)\)((?:\s*(?:\([^()]*\)|\[[^\[\]]*\]))*)',str(title).strip())
 if not m:return
 tail=m[4]
 safe=r'(?:US|EU|JP|FR|DE|GB|UK|USA|Europe|Japan|En|Fr|De|Es|It|Ja|Nl|Sv|Pt|dis[ck]\s*\d+(?:\s*(?:of|/)\s*\d+)?(?:\s*side\s*[AB])?|side\s*[AB]|(?:16|32|48|64|128|256|512)(?:-(?:16|32|48|64|128|256|512))?\s*K|(?:cr|a|b|f|o)\d*|!)'
 from app.services.rom_merge import is_copy_tag,is_part_tag,names_other_build
 for tag in re.findall(r'\(([^()]*)\)|\[([^\[\]]*)\]',tail):
  text=(tag[0] or tag[1]).strip();bracket='(' if tag[0] else '['
  # 0.1.455: the copy and part tags ``rom_merge`` joins (« [re-release] », « [cr Elite] »,
  # « (Side A) », « [bootfile] ») describe one copy of the same release. The publisher
  # (« (T&E Soft) ») is not a tag: only the groups after it are checked.
  if re.fullmatch(safe,text,re.I) or is_part_tag(text):continue
  if names_other_build(text,bracket) or not is_copy_tag(text,bracket):return
 if m[3].strip() in {'-','?','Unknown'}:return
 return m[1].strip(),int(m[2]),m[3].strip()


_COMPANY_FOLD=str.maketrans({'ø':'o','Ø':'o','æ':'ae','Æ':'ae','œ':'oe','ß':'ss','đ':'d','ł':'l','Ł':'l'})
_COMPANY_WORDS=frozenset({'software','soft','ltd','limited','inc','corp','corporation','co','company','games','game',
    'entertainment','interactive','plc','gmbh','sa','srl','bv','llc','studios','studio','productions','publishing',
    'international','int','the','and','of','uk','usa','europe','japan'})


def company_words(name):
    text=unicodedata.normalize('NFKD',str(name or '').translate(_COMPANY_FOLD)).casefold()
    text=''.join(c for c in text if not unicodedata.combining(c))
    return frozenset(w for w in re.findall(r'[0-9a-z]+',text) if w not in _COMPANY_WORDS and len(w)>1)


def same_company(company,meta):
    """0.1.455: « Ocean » / « Ocean Software », « Broderbund » / « Brøderbund Software »: every
    distinctive word of one name is in the other. A company the TOSEC title names alone."""
    source=company_words(company)
    if not source:return False
    for field in (meta.get('developer'),meta.get('publisher')):
        for name in str(field or '').split(', '):
            other=company_words(name)
            if other and (source<=other or other<=source):return True
    return False


def tosec_candidate(title,index):
    """The one IGDB row a TOSEC title names on the platform, whose year and company still
    need checking (0.1.455), or None."""
    lookup=re.sub(r'(?i)\s*\[(?:SCUS|SLUS|SCES|SLES|SLPS|SLPM|SIPS|SCPS)-?\d{5}\]\s*$','',str(title or '')).strip()
    parsed=_tosec_identity(_packaging_title(lookup))
    if not parsed:return None
    found=_lookup(index,parsed[0],True)
    return next(iter(found.values())) if len(found)==1 else None


def lookup_titles(title):
    """DAT packaging annotations are lookup evidence, never new canonical IDs."""
    title=str(title or '').strip();values=[title]
    # Truncated dump checksum tails must have a complete TOSEC year/publisher/region prefix.
    clean=re.sub(r'\s*\((?:19|20)\d{2}\)\([^()]+\)\((?:US|EU|JP|FR|DE|GB|USA|Europe|Japan)\)(?:\[[^\]]*\])*\[[^\]]*$', '',title,flags=re.I)
    annotation=r'(?:\d{4}-\d{2}-\d{2}|(?:SGB|NDSi) Enhanced|GB Compatible|Rumble Version|(?:Wii U |Wii |3DS )?Virtual Console|NTSC Version|PAL Version|RE-?\d+|Not for Resale|Compilation - [^()]+|Budget(?: - [^()]+)?)'
    while True:
        new=re.sub(r'\s*\('+annotation+r'\)\s*$','',clean,flags=re.I).strip()
        if new==clean:break
        clean=new
    # 0.1.339 (ROMDeck GSH-ROM-20261117-77): « AcroJet (Floppy) », « … (Harddisk + CD image) »,
    # « … [CD version] » name the medium of a computer release, not the game.
    media=r'(?:\((?:Floppy|Harddisk|Hard Disk|HDD|CD|CD image|Floppy \+ CD image|Harddisk \+ CD image)\)|\[CD version\])'
    while True:
        new=re.sub(r'\s*'+media+r'\s*$','',clean,flags=re.I).strip()
        if new==clean or not new:break
        clean=new
    if clean and clean!=title:values.append(clean)
    stripped=clean
    while True:
        new=re.sub(r'\s*\('+_DISTRIBUTION+r'\)\s*$','',stripped,flags=re.I).strip()
        if new==stripped or not new:break
        stripped=new
    if stripped and stripped!=clean:
        values.append(stripped);clean=stripped
    # « Super Mario Advance 2 - Super Mario World » / « Super Mario World: Super Mario Advance 2 »
    parts=re.split(r'\s+[-\u2013:]\s+',clean)
    if len(parts)==2 and all(len(x)>2 for x in parts):values.append(parts[1]+' - '+parts[0])
    if ' ~ ' in clean and len(clean.split(' ~ '))<=3:values.extend(x.strip() for x in clean.split(' ~ ') if x.strip())
    packaged=_packaging_title(title)
    if packaged and packaged!=title:values.extend(lookup_titles(packaged))
    # 0.1.386: store, dump and part marks (« [Jtag/RGH] », « (XenoPhobia) », « (Side A) »,
    # « - Full Game Files ») name one copy or one part, not the game. Another build (hack,
    # beta, translation…) is never looked up under the plain title.
    from app.services.rom_merge import lookup_base
    based=lookup_base(title)
    if based and based!=title:values.append(based)
    # 0.1.455: file names published as titles (ROMSFUN): « … (Europe) (En,Fr,De).cia »,
    # « … (PCSE00793) (NTSC) », « Mortal Kombat 11-V0100 CUSA11395 », « Legend of Kage The ».
    # Lookup only: the DAT title, its regions and the merge keys do not change.
    for value in (based,title):
        named=file_name_title(value) if value else None
        if not named:continue
        if named!=value:values.append(named)
        article=_DROPPED_ARTICLE.sub(r'\1, The\2',named)
        if article!=named:values.append(article)
    return list(dict.fromkeys(values))


_FILE_EXTENSION=re.compile(r'(?i)\.(?:cia|3ds|cxi|nds|dsi|gba|gbc|gb|smc|sfc|z64|n64|v64|ws|wsc|vpk|nsp|xci|iso|cso|pkg|chd|rvz|wbfs|wud|wux|fdd|hfe|scp|dim|d88|hdm|fdi)$')
_FILE_SERIAL=re.compile(r'\s*\(?\b(?:CUSA|PCS[A-HE]|PCSB|BLUS|BLES|BLJM|BCUS|BCES|BCJS|BCAS|NPUB|NPEB|NPJB|NPUA|NPEA|NPJA|NPUZ|ULUS|ULES|ULJM|ULJS|UCUS|UCES|UCJS)\d{5}\)?$')
_FILE_VERSION=re.compile(r'(?i)-V\d{4}$')
_FILE_COPY=re.compile(r'\)_\d{1,2}$')
_REGION_WORD=r'(?:USA|Europe|Japan|World|Asia|Korea|China|Taiwan|Hong Kong|Australia|Germany|France|Spain|Italy|UK|Netherlands|Sweden|Brazil|Canada|Russia)'
_LANGUAGE=r'(?:En|Fr|De|Es|It|Ja|Sv|No|Ru|Tr|Nl|Pt|Da|Fi|Pl|Ko|Zh|Zh-Hans|Zh-Hant)'
_FILE_TAIL=re.compile(r'\s*\((?:'+_REGION_WORD+r'(?:,\s*'+_REGION_WORD+r')*|'+_LANGUAGE+r'(?:,'+_LANGUAGE+r')+|NTSC|PAL|Rev \d+|v\d[\d.]*)\)$')
# « Legend of Kage The », « Legend of Heroes The - Trails of Cold Steel »: the DAT comma before
# a trailing article, dropped by file names. Only « The »: « A »/« An » end real titles.
_DROPPED_ARTICLE=re.compile(r'^(.*[^,\s])\s+The((?:\s+-\s.*)?)$')


def file_name_title(title):
    """0.1.455: title without the file-name leftovers of one dump, None for another build."""
    from app.services.rom_merge import builds_apart
    value=' '.join(str(title or '').split())
    while True:
        new=_FILE_EXTENSION.sub('',value).strip()
        new=_FILE_COPY.sub(')',new)
        new=_FILE_SERIAL.sub('',new).strip()
        new=_FILE_VERSION.sub('',new).strip()
        new=_FILE_TAIL.sub('',new).strip()
        if new==value or not new:break
        value=new
    return None if not value or builds_apart(value) else value


def match_title(title,index,*,metadata=None,platform_id=None):
    found={}
    lookup=re.sub(r'(?i)\s*\[(?:SCUS|SLUS|SCES|SLES|SLPS|SLPM|SIPS|SCPS)-?\d{5}\]\s*$','',str(title or '')).strip()
    # 0.1.316: spelling variants (numerals, licensor prefix) only when the title as
    # written finds nothing, so « Kane II » never collides with a distinct « Kane 2 ».
    for exact_only in (True,False):
        found.update(_lookup(index,lookup,exact_only))
        candidates=sorted(found.values(),key=lambda r:r['id'])
        if len(candidates)==1:return candidates[0], 'exact_title_or_alias_and_platform',candidates
        if candidates:return None,'ambiguous_title',candidates[:8]
    values=lookup_titles(lookup)[1:]
    for exact_only in (True,False):
        for value in values:found.update(_lookup(index,value,exact_only))
        candidates=sorted(found.values(),key=lambda r:r['id'])
        if len(candidates)==1:return candidates[0],'unique_exact_dat_lookup_and_platform',candidates
        if candidates:return None,'ambiguous_title',candidates[:8]
    parsed=_tosec_identity(_packaging_title(lookup))
    if parsed and metadata is not None and platform_id is not None:
        base,year,company=parsed;found=_lookup(index,base,True)
        candidates=sorted(found.values(),key=lambda r:r['id'])
        if len(candidates)>1:return None,'ambiguous_title',candidates[:8]
        if len(candidates)==1:
            row=candidates[0];meta=(metadata.get(str(row['id'])) or {}).get('metadata',{})
            evidence=meta.get('metadataEvidence',{})
            companies=set().union(*(title_keys(v) for v in (meta.get('developer'),meta.get('publisher')) if v))
            if (meta.get('release_year')==year and evidence.get('platform_id')==platform_id
                and evidence.get('releaseDatePlatformScoped') is True
                and (companies.intersection(title_keys(company)) or same_company(company,meta))):
                return row,'unique_exact_tosec_year_company_and_platform',candidates
            return None,'tosec_evidence_not_verified',[]
    return None,'no_exact_title',[]


def _provider():
    # identity installs the compatibility facade before importing its provider.
    from app.services import identity_providers
    return identity_providers


def _post(endpoint,query,headers):
    p=_provider()
    response=p._igdb_post_with_retry('https://api.igdb.com/v4/'+endpoint,data=query.encode(),headers=headers,timeout=(8,45))
    if response is None or response.status_code!=200:raise RuntimeError('provider_unavailable')
    payload=response.json()
    if not isinstance(payload,list):raise RuntimeError('invalid_provider_response')
    return payload


def _headers():
    p=_provider();client,secret=p._igdb_credentials()
    if not client or not secret:raise RuntimeError('igdb_not_configured')
    token=p._igdb_access_token(client,secret)
    if not token:raise RuntimeError('igdb_auth_unavailable')
    return {'Client-ID':client,'Authorization':'Bearer '+token,'Accept':'application/json'}


def _catalog_rows():
    from app.services import rom_discovery as rd
    rd.ensure_ready()
    with closing(sqlite3.connect(rd._path().as_uri()+'?mode=ro',uri=True)) as con:
        return [{'id':gid,'title':title,'platform':platform} for gid,title,platform in con.execute("SELECT id,title,platform FROM games WHERE json_extract(meta,'$.content_type')='game' ORDER BY platform,title,id")]


def _alias_ids():
    from app.services import rom_discovery as rd
    try:
        with closing(sqlite3.connect(rd._path().as_uri()+'?mode=ro',uri=True)) as con:
            return {row[0] for row in con.execute("SELECT id FROM aliases WHERE game_id<>''")}
    except sqlite3.Error:
        return set()


def _state(**values):
    with _STATE_LOCK:
        _STATE.update(values)
        _write(_root()/'job.json',_STATE)


IDENTITY_COUNTS_SQL="SELECT COALESCE(json_extract(meta,'$.identity_status'),'pending'),COUNT(*) FROM games WHERE json_extract(meta,'$.content_type')='game' GROUP BY 1"


def _active_counts():
    global _COUNTS_CACHE
    from app.services import rom_discovery as rd
    path=rd._path();st=path.stat();stamp=(str(path),st.st_ino,st.st_size,st.st_mtime_ns)
    with _STATE_LOCK:
        if _COUNTS_CACHE is not None and _COUNTS_CACHE[0]==stamp:return dict(_COUNTS_CACHE[1])
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=2)) as con:
        # 0.1.395: the snapshot carries these counts (written at its build). Reading
        # every game row for them took 13 s in production at the first request.
        stored=con.execute("SELECT value FROM metadata WHERE key='identity_counts'").fetchone()
        counts=None
        if stored:
            try:counts={str(k):int(v) for k,v in json.loads(stored[0]).items()}
            except (ValueError,TypeError,AttributeError):counts=None
        if counts is None:counts=dict(con.execute(IDENTITY_COUNTS_SQL))
    with _STATE_LOCK:_COUNTS_CACHE=(stamp,counts)
    return dict(counts)


def status():
    with _STATE_LOCK:
        job=dict(_STATE) if _THREAD and _THREAD.is_alive() else _read(_root()/'job.json',{'status':'idle'})
    if job.get('status')=='running' and not (_THREAD and _THREAD.is_alive()):job['status']='interrupted'
    overlay=_read(_root()/'summary.json',{})
    if not overlay.get('counts'):
        try:overlay['counts']={'pending':len(_catalog_rows())}
        except (OSError,RuntimeError,ValueError,sqlite3.Error):overlay['counts']={}
    last_counts=overlay.get('counts',{})
    try:counts=_active_counts();current=True
    except (OSError,sqlite3.Error):counts=last_counts;current=False
    return {'job':job,'updatedAt':overlay.get('updatedAt'),'counts':counts,
            'countsScope':'active_catalog_game_identities' if current else 'last_enrichment_run',
            'countsCurrent':current,'lastRunCounts':last_counts,
            'provider':'igdb','matching':'unique_exact_title_or_alias_and_platform',
            'startsDownloads':False,'networkOnBrowse':False,'cacheTtlDays':30,'schemaVersion':_SCHEMA,'matchingVersion':11,
            'companionPlatforms':{k:list(v) for k,v in COMPANION_PLATFORMS.items()},
            'boxArtFallback':_read(_root()/'libretro-thumbnails'/'summary.json',{})}


def review(*,q='',platform='',match_status='unmatched',limit=24,offset=0):
    rows=_catalog_rows();overlay=load_overlay();items=[];counts=Counter()
    for row in rows:
        entry=overlay.get(row['id'],{});status=entry.get('status','pending');counts[status]+=1
        if platform and platform!=row['platform']:continue
        if q and q.casefold() not in row['title'].casefold():continue
        if match_status=='unmatched' and status=='matched':continue
        if match_status not in ('all','unmatched') and status!=match_status:continue
        items.append({**row,'status':status,'reason':entry.get('reason','not_enriched'),
                      'candidates':entry.get('candidates',[]),'igdb_id':entry.get('igdb_id'),
                      'detailPath':'/api/rom-discovery/games/'+row['id']})
    return {'items':items[offset:offset+limit],'total':len(items),'limit':limit,'offset':offset,
            'counts':dict(counts),'updatedAt':_read(_root()/'summary.json',{}).get('updatedAt')}


def platform_metadata(raw,platform_id):
    """Filter player limits/dates to the actual console before PC's shared parser."""
    from copy import deepcopy
    raw=deepcopy(raw)
    raw['multiplayer_modes']=[m for m in raw.get('multiplayer_modes',[]) if isinstance(m,dict) and (m.get('platform',{}).get('id') if isinstance(m.get('platform'),dict) else m.get('platform'))==platform_id]
    dates=[d.get('date') for d in raw.get('release_dates',[]) if isinstance(d,dict) and (d.get('platform',{}).get('id') if isinstance(d.get('platform'),dict) else d.get('platform'))==platform_id and type(d.get('date')) is int]
    raw['first_release_date']=min(dates) if dates else None
    meta=_provider()._igdb_metadata_from_row(raw)
    mp=meta.get('multiplayer_details') or {}
    max_local=max([mp.get(k,0) for k in ('offlinemax','offlinecoopmax')]+[0]) or None
    date=meta.get('release_date')
    cover=raw.get('cover') if isinstance(raw.get('cover'),dict) else {}
    return {'description':meta.get('description'),'developer':', '.join(meta.get('developers') or []) or None,
            'publisher':', '.join(meta.get('publishers') or []) or None,'genres':meta.get('genres') or [],
            'release_date':date,'release_year':int(date[:4]) if date else None,
            'external_ids':{'igdb_id':raw['id']},'officialTitle':meta.get('name'),
            'displayTitle':meta.get('name'),'sortTitle':str(meta.get('name') or '').casefold(),
            'aliases':meta.get('alternative_names') or [],'localizedTitles':{},
            'titleProvenance':{'official':'igdb','display':'igdb','verified':True,'verification':'exact_title_and_platform'},
            'metadata_source':'igdb','multiplayer_details':mp,'max_local_players':max_local,
            'game_modes':meta.get('game_modes') or [],'themes':meta.get('themes') or [],
            'franchises':meta.get('franchises') or [],'collections':meta.get('collections') or [],
            'player_perspectives':meta.get('player_perspectives') or [],
            'rating':meta.get('rating'),'rating_count':meta.get('rating_count'),
            '_screenshots':meta.get('screenshots') or [],'_cover':meta.get('cover'),
            '_cover_width':None,'_cover_height':None,
            'artworkSourceDimensions':{'width':cover.get('width'),'height':cover.get('height'),'scope':'provider_original'},
            'metadataEvidence':{'provider':'igdb','igdb_id':raw['id'],'platform_id':platform_id,
                                'regionVerified':False,'multiplayerPlatformScoped':True,'releaseDatePlatformScoped':True}}


_FIELDS=('id,name,summary,storyline,platforms.id,platforms.name,alternative_names.name,'
         'cover.image_id,cover.width,cover.height,screenshots.image_id,genres.name,'
         'involved_companies.company.name,involved_companies.developer,involved_companies.publisher,'
         'game_modes.name,themes.name,franchises.name,collections.name,player_perspectives.name,rating,rating_count,'
         'release_dates.platform,release_dates.date,multiplayer_modes.platform.id,multiplayer_modes.platform.name,'
         'multiplayer_modes.offlinemax,multiplayer_modes.offlinecoopmax,multiplayer_modes.onlinemax,'
         'multiplayer_modes.onlinecoopmax,multiplayer_modes.offlinecoop,multiplayer_modes.splitscreen')


def _platform_candidates(slug,pid,headers,budget,force=False):
    path=_root()/('platform-'+slug+'.json');data=_read(path,{})
    if data.get('platformId')!=pid or data.get('schemaVersion')!=_SCHEMA:data={}
    if data.get('complete') and time.time()-data.get('checkedAt',0)<_TTL and not force:return data
    if data.get('complete'):data={}
    rows=data.get('rows',[]);cursor=data.get('cursor',0)
    while budget[0]>0 and not _CANCEL.is_set():
        payload=_post('games',f'fields id,name,alternative_names.name,platforms; where platforms = ({pid}) & id > {cursor}; sort id asc; limit 500;',headers)
        budget[0]-=1
        if any(type(r.get('id')) is not int or r['id']<=cursor or pid not in r.get('platforms',[]) for r in payload):raise RuntimeError('invalid_platform_page')
        if payload:cursor=max(r['id'] for r in payload);rows.extend(payload)
        data={'schemaVersion':_SCHEMA,'platformId':pid,'rows':rows,'cursor':cursor,'complete':len(payload)<500,'checkedAt':time.time()}
        _write(path,data)
        _state(phase='platform_index',platform=slug,candidateCount=len(rows),requestsRemaining=budget[0])
        if data['complete']:break
    return data


def cross_platform_evidence(rows,output):
    """0.1.316 (ROMDeck GSH-ROM-60): an unmatched title found only on other consoles.

    « 007 Nightfire » listed as a 3DO game is absent from the complete IGDB 3DO list but
    present for PS2/GameCube/Xbox/PC. Built from the platform lists already cached (no
    provider call); it is evidence that the listing may belong to another console, not a
    proof: the release is kept and flagged, never moved or deleted.
    """
    slugs={};global_index=defaultdict(set)
    for path in sorted(_root().glob('platform-*.json')):
        data=_read(path,{})
        if not data.get('complete') or data.get('schemaVersion')!=_SCHEMA:continue
        slug=path.stem.removeprefix('platform-').split('@')[0];slugs.setdefault(slug,data.get('platformId'))
        for row in data.get('rows',[]):
            if not isinstance(row,dict):continue
            names=[row.get('name')]+[x.get('name') for x in row.get('alternative_names',[]) if isinstance(x,dict)]
            for name in names:
                for key in title_keys(name,True):global_index[key].add(slug)
    for row in rows:
        entry=output.get(row['id'])
        if not entry:continue
        entry.pop('platformEvidence',None)
        if entry.get('status')!='unmatched' or row['platform'] not in slugs:continue
        found=set()
        for value in [row['title']]+lookup_titles(row['title'])[1:]:
            for key in title_keys(value,True):found|=global_index.get(key,set())
        others=sorted(found-{row['platform']})
        if others and row['platform'] not in found:
            entry['platformEvidence']={'status':'title_known_only_on_other_platforms','otherPlatforms':others[:12],
                'checkedPlatform':row['platform'],'provider':'igdb','scope':'cached_complete_platform_lists',
                'verification':'exact_title_or_alias','payloadVerified':False}


def enrich(*,platform='',max_requests=500,force=False):
    """Synchronous worker entry, also usable by isolated tests. Never called by GET."""
    headers=_headers();platforms=_post('platforms','fields id,name; limit 500;',headers)
    names={p['name']:p['id'] for p in platforms if isinstance(p,dict) and type(p.get('id')) is int}
    rows=_catalog_rows();groups=defaultdict(list)
    for row in rows:
        if not platform or row['platform']==platform:groups[row['platform']].append(row)
    output=load_overlay();budget=[max_requests];started=time.monotonic()
    for slug,games in groups.items():
        if _CANCEL.is_set() or time.monotonic()-started>1200:break
        pid=names.get(PLATFORM_NAMES.get(slug))
        if not pid:
            for game in games:output[game['id']]={'status':'unsupported','reason':'platform_not_mapped'}
            continue
        _state(phase='platform_index',platform=slug)
        data=_platform_candidates(slug,pid,headers,budget,force)
        if not data.get('complete'):continue  # A truncated candidate set cannot prove uniqueness.
        pids=[pid];rows_all=list(data['rows']);truncated=False
        for companion in COMPANION_PLATFORMS.get(slug,()):
            cpid=names.get(companion)
            if not cpid:continue
            extra=_platform_candidates(slug+'@'+re.sub(r'[^a-z0-9]','',companion.casefold()),cpid,headers,budget,force)
            if not extra.get('complete'):truncated=True;break
            pids.append(cpid);rows_all.extend(extra['rows'])
        if truncated:continue  # A truncated companion list cannot prove uniqueness either.
        # 0.1.390: official names per language from Wikidata, linked to the IGDB game by its
        # « IGDB game ID » (P5794), recognise translated DAT titles (« 007 - Alles oder Nichts »).
        # 0.1.392: only for a title that IGDB names alone do not find. Mixed into the IGDB
        # names (0.1.390), a Wikidata alias equal to another game's title turned 424
        # unique matches into ambiguities.
        from app.services.rom_descriptions import names_by_igdb
        extra=names_by_igdb({r['id'] for r in rows_all if isinstance(r,dict)})
        named_rows=[{**r,'name':None,'alternative_names':[{'name':n} for n in extra[r['id']]]}
                    for r in rows_all if isinstance(r,dict) and r.get('id') in extra]
        named_index=candidate_index(named_rows,tuple(pids)) if named_rows else None
        index=candidate_index(rows_all,tuple(pids));pending={};updates={};titles={g['id']:g['title'] for g in games}
        rich_path=_root()/('metadata-'+slug+'.json');rich=_read(rich_path,{})
        if rich.get('schemaVersion')!=_SCHEMA:rich={'schemaVersion':_SCHEMA,'games':{}}
        cached=rich.setdefault('games',{})
        for game in games:
            match,reason,candidates=match_title(game['title'],index,metadata=cached,platform_id=pid)
            if not match and not candidates and named_index is not None:
                named,_,named_candidates=match_title(game['title'],named_index)
                if named:
                    # Return the IGDB row itself, not its Wikidata-only copy.
                    match=next((r for r in rows_all if isinstance(r,dict) and r.get('id')==named['id']),named)
                    reason='unique_exact_wikidata_name_and_platform';candidates=[match]
            if match and pid not in match.get('platforms',[]):reason='exact_title_on_companion_platform'
            entry={'status':'matched' if match else 'ambiguous' if candidates else 'unmatched','reason':reason,
                   'candidates':[{'id':r['id'],'name':str(r.get('name') or '')[:512]} for r in candidates[:8]]}
            if match:
                entry['igdb_id']=match['id'];pending.setdefault(match['id'],[]).append(game['id'])
            updates[game['id']]=entry
        needed=[gid for gid in pending if force or not cached.get(str(gid)) or time.time()-cached[str(gid)].get('checkedAt',0)>=_TTL]
        # 0.1.455: a TOSEC title (« Jetpac (1983) (Ultimate) ») is matched only once the
        # platform-scoped year and company of its one candidate are known. Those were fetched
        # for already matched games only, so the check could almost never pass (2,130 titles
        # « tosec_evidence_not_verified » on 28 November 2026). Fetched in the same requests.
        tosec={gid:row for gid,entry in updates.items() if entry['reason']=='tosec_evidence_not_verified'
               for row in [tosec_candidate(titles[gid],index)] if row}
        needed+=[i for i in dict.fromkeys(r['id'] for r in tosec.values()) if i not in pending
                 and (force or not cached.get(str(i)) or time.time()-cached[str(i)].get('checkedAt',0)>=_TTL)]
        for offset in range(0,len(needed),100):
            if budget[0]<=0 or _CANCEL.is_set():break
            chunk=needed[offset:offset+100]
            _state(phase='metadata',platform=slug,matched=len(pending),metadataOffset=offset)
            payload=_post('games',f'fields {_FIELDS}; where id = ({",".join(map(str,chunk))}) & platforms = ({",".join(map(str,pids))}); limit 100;',headers);budget[0]-=1
            for raw in payload:
                present=[p.get('id') for p in raw.get('platforms',[]) if isinstance(p,dict)]
                scoped=next((x for x in pids if x in present),None)
                if raw.get('id') in chunk and scoped is not None:
                    metadata=platform_metadata(raw,scoped)
                    if scoped!=pid:metadata['metadataEvidence']['companionPlatform']=True
                    cached[str(raw['id'])]={'checkedAt':time.time(),'metadata':metadata}
            _write(rich_path,rich)
        for gid in tosec:
            match,reason,candidates=match_title(titles[gid],index,metadata=cached,platform_id=pid)
            if match:
                updates[gid]={'status':'matched','reason':reason,'igdb_id':match['id'],
                              'candidates':[{'id':r['id'],'name':str(r.get('name') or '')[:512]} for r in candidates[:8]]}
        for gid,entry in updates.items():
            if entry['status']=='matched':
                metadata=(cached.get(str(entry['igdb_id'])) or {}).get('metadata')
                if not metadata:
                    if output.get(gid,{}).get('igdb_id')==entry['igdb_id']:continue
                    entry.update(status='pending',reason='metadata_pending');entry.pop('igdb_id',None)
                else:entry['metadata']=metadata
            output[gid]=entry
    cross_platform_evidence(rows,output)
    # Only active catalog identities: no stale game resurrected by the overlay.
    # 0.1.363: titles merged into another game keep their entry (alias id): the merge
    # plan reads their IGDB identity at the next build.
    active={r['id'] for r in rows}|_alias_ids();output={k:v for k,v in output.items() if k in active}
    counts=dict(Counter(output.get(r['id'],{}).get('status','pending') for r in rows))
    result={'schemaVersion':_SCHEMA,'matchingVersion':11,'updatedAt':datetime.now(timezone.utc).isoformat(),'counts':counts,'games':output}
    _write(overlay_path(),result)
    _write(_root()/'summary.json',{k:v for k,v in result.items() if k!='games'})
    if not platform:
        try:
            from app.services import rom_libretro_thumbnails as thumbnails
            _state(phase='thumbnails');thumbnails.refresh(sorted({r['platform'] for r in rows}),force=force,cancel=_CANCEL.is_set)
        except Exception:
            pass  # Box art index is optional; the previous list stays in use.
    from app.services import rom_discovery as rd
    _state(phase='snapshot')
    try:
        rd.ensure_ready();_state(snapshot='current')
    except Exception:
        # 0.1.394: the overlay is written. A snapshot build refused or failed here is
        # retried by the catalogue itself; it reported the whole enrichment as « failed »
        # (28 November 2026) although every result had been kept.
        _state(snapshot='retry_pending')
    return counts


def request_refresh(*,platform='',max_requests=500,force=False):
    global _THREAD
    if platform and platform not in PLATFORM_NAMES:raise ValueError('unsupported_platform')
    if not _LOCK.acquire(blocking=False):raise RuntimeError('rom_identity_busy')
    # Avoid running alongside scans/reindex jobs which can replace the catalogue.
    try:
        from app import db
        if any(r.get('status') in {'queued','running'} for r in db.list_jobs(limit=100)):
            raise RuntimeError('catalog_job_busy')
        _headers()  # Fail before acknowledging if credentials cannot be used.
    except Exception:
        _LOCK.release();raise
    _CANCEL.clear()
    try:_state(status='running',phase='starting',startedAt=datetime.now(timezone.utc).isoformat(),error=None,platform=platform or None,snapshot=None)
    except Exception:
        _LOCK.release();raise
    def worker():
        try:
            counts=enrich(platform=platform,max_requests=max_requests,force=force)
            _state(status='cancelled' if _CANCEL.is_set() else 'partial' if counts.get('pending') else 'succeeded',phase='done',counts=counts)
            # 0.1.405: the public links follow the matches (only games not read for 30 days).
            if not _CANCEL.is_set():
                try:
                    from app.services import rom_links
                    rom_links.request_refresh()
                except Exception:
                    pass  # Already running, or IGDB unavailable: the previous links stay.
        except Exception:
            # Keep provider messages, request headers and credentials out of logs/API.
            _state(status='failed',phase='done',error='enrichment_unavailable',snapshotPreserved=True)
        finally:
            _LOCK.release()
            # 0.1.394: the candidate lists and the overlay of a pass are several hundred MiB.
            try:
                from app.services.memory_cleanup import release_unused_memory
                release_unused_memory()
            except Exception:
                pass
    try:
        _THREAD=threading.Thread(target=worker,name='rom-identity',daemon=True);_THREAD.start()
    except Exception:
        _LOCK.release();raise
    return status()


def cancel():
    _CANCEL.set();return {'cancellationRequested':True,'startsDownloads':False}
