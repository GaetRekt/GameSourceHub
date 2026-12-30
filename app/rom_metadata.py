"""Conservative ROM metadata shared by collection, export and Discovery."""
from __future__ import annotations
import copy
import re
from urllib.parse import urlsplit, unquote
from app.rom_catalog import _parse_rom_variant_v1, _REGION_NAMES, _LANG_CODES, platform_alias, ALIASES

REGIONS={**_REGION_NAMES,'us':'USA','u':'USA','eu':'Europe','e':'Europe','jp':'Japan','j':'Japan','kr':'Korea','k':'Korea','uk':'UK','br':'Brazil','au':'Australia'}
LABELS={'model2':'Sega Model 2','model3':'Sega Model 3','psx':'PlayStation','ps2':'PlayStation 2','ps3':'PlayStation 3','ps4':'PlayStation 4','ps5':'PlayStation 5','psp':'PlayStation Portable','psvita':'PlayStation Vita',
 'nes':'Nintendo Entertainment System','fds':'Famicom Disk System','snes':'Super Nintendo','n64':'Nintendo 64','nds':'Nintendo DS','dsi':'Nintendo DSi','3ds':'Nintendo 3DS',
 'gb':'Game Boy','gbc':'Game Boy Color','gba':'Game Boy Advance','gamecube':'Nintendo GameCube','wii':'Nintendo Wii','wiiu':'Nintendo Wii U','switch':'Nintendo Switch','switch2':'Nintendo Switch 2',
 'mastersystem':'Sega Master System','genesis':'Sega Mega Drive / Genesis','segacd':'Sega CD','sega32x':'Sega 32X','gamegear':'Sega Game Gear','saturn':'Sega Saturn','dreamcast':'Sega Dreamcast',
 '3do':'3DO Interactive Multiplayer','arcade':'Arcade','dos':'DOS','c64':'Commodore 64','amiga':'Amiga','msx':'MSX','msx2':'MSX2',
 'atari2600':'Atari 2600','atari5200':'Atari 5200','atari7800':'Atari 7800','atarilynx':'Atari Lynx','atarijaguar':'Atari Jaguar',
 'pcengine':'PC Engine / TurboGrafx-16','pcenginecd':'PC Engine CD','neogeo':'Neo Geo','ngp':'Neo Geo Pocket','ngpc':'Neo Geo Pocket Color','zxspectrum':'ZX Spectrum','scummvm':'ScummVM',
 # 0.1.406: names of the consoles and computers whose label was rebuilt from an alias
 # (« Apple 2 », « Bbc Micro », « Pc 88 », « Ti 99 4A »).
 'abc800':'Luxor ABC 800','amigacd32':'Amiga CD32','amstradcpc':'Amstrad CPC','amstradpcw':'Amstrad PCW','apple1':'Apple I',
 'apple2':'Apple II','apple2gs':'Apple IIGS','atari800':'Atari 8-bit','atarijaguarcd':'Atari Jaguar CD','atarist':'Atari ST',
 'bbcmicro':'BBC Micro','bk':'Elektronika BK','cdi':'Philips CD-i','coco':'TRS-80 Color Computer','colecovision':'ColecoVision',
 'creativision':'VTech CreatiVision','dragon32':'Dragon 32/64','fm7':'Fujitsu FM-7','fmtowns':'Fujitsu FM Towns','gamecom':'Tiger Game.com',
 'gp32':'GamePark GP32','gx4000':'Amstrad GX4000','kaypro2':'Kaypro II','laserdisc':'LaserDisc','mtx512':'Memotech MTX512',
 'neogeocd':'Neo Geo CD','ngage':'Nokia N-Gage','odyssey2':'Magnavox Odyssey 2','orao':'PEL Varaždin Orao','pc88':'NEC PC-8801',
 'pc98':'NEC PC-9801','pcfx':'NEC PC-FX','pet':'Commodore PET','plus4':'Commodore Plus/4','pokemini':'Pokémon Mini',
 'pv1000':'Casio PV-1000','pv2000':'Casio PV-2000','samcoupe':'SAM Coupé','scv':'Epoch Super Cassette Vision','sg1000':'Sega SG-1000',
 'sharpmz700':'Sharp MZ-700','sinclairql':'Sinclair QL','studio2':'RCA Studio II','superacan':"Super A'Can",'supergrafx':'PC Engine SuperGrafx',
 'ti99':'TI-99/4A','trs80':'Tandy TRS-80','vectrex':'GCE Vectrex','vic20':'Commodore VIC-20','vz200':'VTech Laser VZ200','wangvs':'Wang VS',
 'wonderswan':'Bandai WonderSwan','wonderswancolor':'Bandai WonderSwan Color','virtualboy':'Nintendo Virtual Boy','z1013':'Robotron Z 1013',
 'zmachine':'Z-machine (Infocom)','zx81':'Sinclair ZX81','xbox360':'Microsoft Xbox 360','xboxone':'Microsoft Xbox One','casio_loopy':'Casio Loopy'}


def platform_label(value):
    aliases=[key for key,slug in ALIASES.items() if slug==value and ' ' in key]
    return LABELS.get(str(value),aliases[0].title() if aliases else str(value).replace('_',' ').replace('-',' ').title())


def page_kind(url):
    parts=[unquote(p) for p in urlsplit(str(url or '')).path.split('/') if p]
    if not parts or parts[0].casefold()!='roms':return 'other',None
    if len(parts)==1:return 'category',None
    platform=platform_alias(parts[1])
    tail=parts[2:]
    if not tail or len(tail)==2 and tail[0].casefold()=='page' and tail[1].isdigit():return 'category',platform
    if tail[-1].casefold()=='download':return 'download',platform
    return ('game' if len(tail)==1 else 'other'),platform


def category_row(row):
    extra=row.get('extra') or {};url=extra.get('page_url') or ''
    host=(urlsplit(str(url)).hostname or '').removeprefix('www.').casefold()
    return host=='romspedia.com' and page_kind(url)[0]=='category'


def usable_cover(value):
    if not isinstance(value,str):return None
    path=unquote(urlsplit(value).path).casefold()
    if '/img/consoles/' in path or re.search(r'(?:^|/)(?:no-image|image-unavailable|placeholder|default-cover)[^/]*\.(?:png|jpe?g|webp|gif)$',path):return None
    return value or None


def _group(raw):
    low=raw.casefold().strip()
    parts=[x.strip() for x in re.split(r'\s*[,/]\s*',low) if x.strip()]
    if parts and all(p in REGIONS for p in parts):return 'regions',[REGIONS[p] for p in parts]
    if parts and all(p in _LANG_CODES for p in parts):return 'languages',[_LANG_CODES[p] for p in parts]
    m=re.fullmatch(r'(?i)(?:rev(?:ision)?\s*)([0-9][\w.\-+]*|[a-z])|v([0-9][\w.\-+]*)',raw)
    if m:return 'revision',m[1] or m[2]
    m=re.fullmatch(r'(?i)(?:disc|disk|cd)\s*([0-9]+|[a-z])(?:\s*(?:of|/)\s*([0-9]+))?(?:\s*[-:]\s*(.*))?',raw)
    if m:return 'disc',{'number':int(m[1]) if m[1].isdigit() else m[1].upper(),'total':int(m[2]) if m[2] else None,'label':m[3] or None}
    if re.fullmatch(r'(?i)(?:beta|proto(?:type)?|demo|kiosk|sample|preview|alt(?: \d+)?|unl|pirate|homebrew)',raw):return 'flags',[low.split()[0]]
    if re.fullmatch(r'(?i)(?:!|[bhoptfa](?:[0-9]+|[a-z]{0,2})?|t-[a-z]{2}(?:.*)?)',raw):return 'flags',[low]
    # 0.1.324: placeholder region of some DATs and the No-Intro « (Program) » marker.
    if low in {'unknown','unk'}:return 'regions',[]
    if low=='program':return 'flags',['program']
    if low in {'i','n'}:return 'flags',[low]
    if re.fullmatch(r'20\d{2}[-./]\d{2}[-./]\d{2}',raw):return 'dump_date',raw.replace('/','-').replace('.','-')
    return None,None


CONTENT_TYPES=('game','bios','firmware','demo','utility')
SYSTEM_TYPES={'bios','firmware','utility'}
CONTENT_LABELS={'game':'Jeu','bios':'BIOS','firmware':'Firmware / logiciel système','demo':'Démo','utility':'Utilitaire système'}


# 0.1.455: numbered and named demos (« (Demo 2) », « (Taikenban) », « (Trial) »,
# « (demo-playable) », « (Trade Demo) ») were 1,227 console « games ». The label stays in the
# title: « Demo 1 » and « Demo 2 » are two demos. « (With Demo Option) » (a game) and
# « (Demo Eizou) » (a video disc) are not demo labels.
_DEMO_LABEL=re.compile(
    r'(?i)(?:(?:trade|auto|tech|tentou(?:-you)?|english|one level|movie)\s+)?demo(?:\s+(?:v?\d+(?:\.\d+)*|version|disc|disk))?'
    r'|demo-playable|(?:(?:tentou(?:-you)?|hatsu)\s+)?taikenban(?:\s+\d+)?|(?:full\s+)?trial(?:\s+(?:version|edition|disk))?')


def classify_content(title, declared=None, flags=()):
    """Source/title evidence only; never a claim about inspected payload bytes."""
    value=str(title or '').strip()
    if declared in CONTENT_TYPES and declared!='game':
        return declared, 'source_metadata'
    if re.search(r'(?i)\bbios\b|\bboot[ -]?rom\b|\binitial program loader\b|^\s*\[IPL\]',value):
        return 'bios','title_marker'
    if re.search(r'(?i)\bfirmware\b(?=\s*(?:$|[\[(]|v?\d|version\b|update\b))|^\s*(?:system software|system menu)(?:\s|$)|^\s*\[(?:system|firmware)\]',value):
        return 'firmware','title_marker'
    if re.search(r'(?i)^\s*\[(?:utility|diagnostic)\]|^\s*(?:system diagnostic|diagnostic cartridge|diagnostic disk|diagnostic disc)(?:\s|$)',value):
        return 'utility','title_marker'
    if any(x in flags for x in ('demo','kiosk')):return 'demo','title_marker'
    # 0.1.324 (ROMDeck GSH-ROM-66): No-Intro programs and retail service/test discs
    # (« 0100870 - DISC, CAT-I RTL NOV ») are not games.
    if 'program' in flags or re.search(r'(?i)\(program\)',value):return 'utility','title_marker'
    if re.match(r'^\s*\d{7} - DISC,',value):return 'utility','title_marker'
    # 0.1.332 (ROMDeck GSH-ROM-75): audio packs and soundtrack discs are not games.
    if re.search(r'(?i)^\s*\((?:soundpack|sound pack)\)|^\s*\[custom soundtrack\]|\b(?:original|enhanced|digital) soundtrack\b|\bsoundtrack (?:cd|disc)\b',value):
        return 'utility','title_marker'
    return 'game','default_unverified'


# 0.1.324: file names published as titles by some listings (« … (1989) .dsk »,
# « Cannon Fodder_Disk1 »). Only known disk/tape/cartridge image extensions.
_TITLE_FILE_SUFFIX=re.compile(r'(?i)\s*\.(?:dsk|ccc|cas|tap|tzx|cdt|adf|adz|ipf|dms|d64|d71|d81|t64|prg|crt|st|stx|msa|atr|xex|sna|z80|trd|scl|mx1|mx2|rom|wav)$')
_TITLE_DISK_SUFFIX=re.compile(r'(?i)_(dis[ck])\s*([0-9]{1,2})$')


def clean_title_text(title):
    text=_TITLE_FILE_SUFFIX.sub('',re.sub(r'\s+',' ',str(title or '')).strip()).strip()
    return _TITLE_DISK_SUFFIX.sub(lambda m:' ('+m[1].capitalize()+' '+m[2]+')',text)


def parse_title(title):
    original=re.sub(r'\s+',' ',str(title or '')).strip();old=_parse_rom_variant_v1(original)
    result={**old,'regions':[],'languages':[],'flags':[],'disc':None,'dump_tags':[],'metadata_version':2}
    work=re.sub(r'(?i)^\s*\[BIOS\]\s*','',clean_title_text(original)).strip();groups=[]
    while m:=re.search(r'\s*(\([^()]*\)|\[[^\[\]]*\])\s*$',work):
        groups.insert(0,(m[1][1:-1].strip(),m[1][0]));work=work[:m.start()].rstrip()
    classified=[_group(raw) for raw,_ in groups]
    # TOSEC year + publisher + region is contextual evidence; unknown substantive
    # parentheses are otherwise kept, so a game's subtitle cannot disappear.
    tosec=any(k=='regions' for k,_ in classified) and any(re.fullmatch(r'(?:19|20)[0-9xX?]{2}',g[0]) for g in groups)
    kept=[]
    for index,((raw,bracket),(kind,value)) in enumerate(zip(groups,classified)):
        if kind in {'regions','languages','flags'}:result[kind].extend(value)
        elif kind:result[kind]=value
        elif tosec and re.fullmatch(r'(?:19|20)[0-9xX?]{2}',raw):result['year_label']=raw
        elif tosec and index>0 and re.fullmatch(r'(?:19|20)[0-9xX?]{2}',groups[index-1][0]) and bracket=='(':
            result['publisher_label']=raw
        elif tosec and bracket=='[' and re.fullmatch(r'(?i)[a-z0-9][a-z0-9 ._/-]{2,60}',raw) and any(c.isdigit() for c in raw):result['dump_tags'].append(raw)
        else:
            if bracket=='(' and raw.casefold()!='demo' and _DEMO_LABEL.fullmatch(raw):result['flags'].append('demo')
            # TOSEC writes several languages joined by « - » (« (en-de) », « (fr-de-es) »). They
            # are declared languages; the group stays in the title so game identities do not move.
            codes=raw.casefold().split('-')
            if bracket=='(' and len(codes)>=2 and all(c in _LANG_CODES and len(c)==2 for c in codes):
                result['languages'].extend(_LANG_CODES[c] for c in codes)
            kept.append(('('+raw+')') if bracket=='(' else '['+raw+']')
    result['canonical_title']=(' '.join([work,*kept])).strip(' .-_') or original
    for field in ('regions','languages','flags'):result[field]=list(dict.fromkeys(result[field]))
    result['content_type'],result['content_type_provenance']=classify_content(original,flags=result['flags'])
    result['is_bios']=result['content_type']=='bios'
    result['is_system_asset']=result['content_type'] in SYSTEM_TYPES
    result['content_classification_version']=1
    result['content_verified']=False
    return result


def lolroms_directory(artifacts):
    """The LoLROMs directory shared by every artifact of a row, else None."""
    from urllib.parse import unquote
    dirs=set()
    for artifact in artifacts or []:
        parts=urlsplit(str((artifact or {}).get('url') or ''))
        if parts.hostname not in {'lolroms.com','www.lolroms.com'}:return None
        dirs.add(unquote(parts.path).rsplit('/',1)[0])
    return next(iter(dirs)) if len(dirs)==1 else None


# 0.1.455: what makes a ROMSFUN file another build than the game its page names. The page
# title only names the plain dumps of the page: a translation, hack, beta, prototype, demo,
# DLC or add-on file keeps its own title and stays a separate entry.
_ROMSFUN_BUILD_FLAG=re.compile(r'(?i)^(?:beta|proto(?:type)?|demo|kiosk|sample|preview|pirate|program|translation|hack|[hpt](?:\d+[a-z]{0,2})?|t-.*)$')
_ROMSFUN_BUILD_LABEL=re.compile(r'(?i)translat|\btrans\b|\bhack|\bpatch|\bpal to ntsc\b|\bntsc to pal\b|\bundub|\bmod(?:ded)?\b|\bromhack|\bdemo\b|\bbeta\b|\bproto')


_ROMSFUN_OTHER_SYSTEM=re.compile(r'(?i)^amiga\s*cd(?:32|tv)?$')


def strip_representation(title,representation):
    """The DAT name of a ROMSFUN file: its title without the « [Format] » the collector
    appended, only when that bracket is exactly the declared representation."""
    title=re.sub(r'\s+',' ',str(title or '')).strip()
    if not isinstance(representation,str):return None
    suffix=' ['+re.sub(r'\s+',' ',representation).strip()+']'
    if not title.endswith(suffix) or len(title)<=len(suffix):return None
    return title[:-len(suffix)].rstrip()


def romsfun_plain_file(row,identity):
    """True when a ROMSFUN file is a plain dump of the game its page names."""
    from app.services import rom_merge
    extra=row.get('extra') or {}
    label=str(extra.get('source_representation') or '')
    if extra.get('source_representation_kind') or _ROMSFUN_BUILD_LABEL.search(label):return False
    # A file for another system listed on the page (« Commando [Commodore 64] » on an Amiga
    # page, « [Amiga CD32] ») is not a dump of this console's game.
    system=re.sub(r'\([^()]*\)','',label).strip()
    other=platform_alias(system) if system else None
    if (other and other!=row.get('platform')) or _ROMSFUN_OTHER_SYSTEM.search(system):return False
    if any(_ROMSFUN_BUILD_FLAG.match(str(f)) for f in identity.get('flags') or []):return False
    dat=strip_representation(row.get('title'),extra.get('source_representation'))
    if dat is None:return False
    parsed=parse_title(dat)
    if any(_ROMSFUN_BUILD_FLAG.match(str(f)) for f in parsed.get('flags') or []):return False
    return not rom_merge.builds_apart(parsed['canonical_title'])


def normalize_game(row,*,inplace=False):
    """Projection only; original source manifests and all opaque IDs stay intact.

    0.1.380: ``inplace`` skips the defensive deep copy when the caller owns a row it will
    not reuse (the ROM snapshot build reads each row fresh from the file: 51 s of copies)."""
    row=row if inplace else copy.deepcopy(row);extra=row.setdefault('extra',{});old=extra.get('rom_identity') or {}
    current=parse_title(row.get('title') or '')
    if old.get('canonical_title') and old.get('canonical_title')!=current['canonical_title']:
        current['legacy_canonical_title']=old.get('legacy_canonical_title') or old['canonical_title']
    elif old.get('legacy_canonical_title'):current['legacy_canonical_title']=old['legacy_canonical_title']
    for field in ('regions','languages','flags'):
        current[field]=list(dict.fromkeys([*(old.get(field) or []),*(current.get(field) or [])]))
    for field in ('revision','disc','dump_date','translation'):
        if not current.get(field) and old.get(field):current[field]=old[field]
    current['content_type'],current['content_type_provenance']=classify_content(row.get('title'),old.get('content_type'),current['flags'])
    # 0.1.379: LoLROMs « Nintendo/amiibo » holds amiibo figurine/card data dumps (NFC),
    # not games; they were listed as NES games (947 entries).
    if current['content_type']=='game' and lolroms_directory(row.get('artifacts'))=='/Nintendo/amiibo':
        current['content_type'],current['content_type_provenance']='utility','source_directory_amiibo_data'
    file_identity=extra.get('source_file_identity') if isinstance(extra.get('source_file_identity'),dict) else {}
    if extra.get('source')=='ROMSFUN' and file_identity.get('kind')=='romsfun_game_detail':
        source_title=file_identity.get('canonical_title');page=urlsplit(str(file_identity.get('page_url') or ''))
        parts=page.path.strip('/').split('/')
        from app import source_packages
        plain=romsfun_plain_file(row,current)
        if (plain and isinstance(source_title,str) and 0<len(source_title)<=512 and page.scheme=='https' and page.hostname in {'romsfun.com','www.romsfun.com'}
                and len(parts)==3 and parts[0]=='roms' and platform_alias(parts[1])==row.get('platform')
                and parts[2].endswith('.html') and source_packages.any_hook('source_file_page',file_identity.get('file_url',''))):
            current['canonical_title']=source_title
            current.pop('legacy_canonical_title',None)
        elif plain:
            # Without the page check, a plain file still drops the format its title ends with
            # (« Galerians [Redump] » is « Galerians »), never another word of its DAT name.
            dat=strip_representation(row.get('title'),extra.get('source_representation'))
            if dat is not None:
                current['canonical_title']=parse_title(dat)['canonical_title']
    evidence=extra.get('regionEvidence') if isinstance(extra.get('regionEvidence'),dict) else {}
    if not evidence.get('conflict'):
        for field in ('regions','languages'):
            values=file_identity.get(field)
            if isinstance(values,list):current[field]=list(dict.fromkeys([*current[field],*[x for x in values[:16] if isinstance(x,str)]]))
    # Correct old Axekin share-page flags in the projection without rewriting any URL/ID.
    if extra.get('source')=='Axekin':
        for art in row.get('artifacts') or []:
            if not isinstance(art,dict):continue
            path=urlsplit(str(art.get('url') or '')).path.lower()
            if art.get('direct') is True and not re.search(r'\.(?:zip|7z|rar|iso|nsp|xci|chd|rvz|wbfs|pkg)$',path):
                art.update(direct=False,requires_resolution=True,resolver_type='browser',resolver_endpoint='/api/download-resolver/resolve')
    # Independent complete archives from different sources are alternatives, never all required.
    arts=[a for a in row.get('artifacts') or [] if isinstance(a,dict)]
    sources=[str(a.get('source') or '') for a in arts]
    if len(arts)>1 and all(sources) and len(set(sources))==len(arts) and all(re.search(r'\.(?:zip|7z|rar|chd|rvz|iso)$',urlsplit(str(a.get('url') or '')).path,re.I) and not re.search(r'(?i)(?:part[ ._-]?\d+|\.r\d{2})',str(a.get('filename') or '')) for a in arts):
        extra['base_selection']='one_mirror'
        extra['artifact_selection_evidence']={'reason':'independent_source_candidates','equivalentBytesVerified':False,'requiresExplicitChoice':True}
        extra['catalog_size']=None
    current['is_bios']=current['content_type']=='bios'
    current['is_system_asset']=current['content_type'] in SYSTEM_TYPES
    if old.get('canonical_title') and not old.get('metadata_version') and old['canonical_title']!=_parse_rom_variant_v1(row.get('title') or '')['canonical_title']:
        current['canonical_title']=old['canonical_title']
    current['variant_id']=old.get('variant_id')
    extra['rom_identity']=current
    if not row.get('publisher') and current.get('publisher_label'):row['publisher']=current['publisher_label']
    images=row.setdefault('images',{});cover=images.get('cover');images['cover']=usable_cover(cover)
    issues=[]
    if category_row(row):current['content_type']='category';issues.append('platform_category')
    if cover and not images['cover']:issues.append('generic_cover')
    if not row.get('artifacts'):issues.append('no_download_links')
    if cover:
        path=urlsplit(cover).path.casefold()
        match=re.search(r'(?:-cover-(gamecube|n64|nds|gba|snes|ps2|psx)|-(gamecube|n64|nds|gba|snes|ps2|psx)-cover)\.',path)
        if match and (match[1] or match[2])!=row.get('platform'):
            images['cover']=None;issues.append('cover_platform_conflict')
    description=str(row.get('description') or '').strip()
    if re.match(r'(?i)^Download .+ ROM for .+ and play it on ',description):
        row['description']='';issues.append('boilerplate_description')
    extra['quality_issues']=list(dict.fromkeys([*(extra.get('quality_issues') or []),*issues]))
    return row
