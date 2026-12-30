"""Curated public BIOS metadata; no payloads, installers or session forwarding.

Retrostic archives and RetroBIOS emulator requirements are separate records.
Source declarations never certify an installed client, file or redistribution.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import PurePosixPath
import re
import time

from bs4 import BeautifulSoup

RETROSTIC = 'https://www.retrostic.com/fr/bios'
RETRO_API = 'https://abdess.github.io/retrobios/api/v1/'
PROFILES = ('duckstation', 'pcsx2', 'xemu', 'dolphin', 'rpcs3', 'melonds',
            'mgba', 'gambatte', 'flycast', 'genesis_plus_gx', 'picodrive',
            'beetle_saturn', 'puae', 'opera', 'atari800', 'prosystem', 'handy',
            'virtualjaguar', 'bsnes', 'mesen', 'fceumm', 'desmume', 'ryujinx',
            'ppsspp', 'basiliskii')
RETROSTIC_SYSTEMS = dict(zip((
    'pcsx2-playstation-2', 'pcsx-playstation', 'fsadfsdfas', 'gameboy-advance',
    'sega-dreamcast', 'nintendo-gamecube', 'neo-geo', 'sega-saturn', 'mame-0133',
    'gameboy-color', 'gameboy', 'snes', 'sega-cd', 'sega-genesis', '3do', 'amiga',
    'sega-32x', 'famicom', 'nes-to-snes-adapter', 'sega-master-system',
    'atari-5200', 'sega-gamegear', 'atari-7800', 'atari-lynx',
    'atari-jaguar-bios', 'atari-jaguar-console', 'atari-jaguar-boot-cd', 'mac-quadra'),
    ('ps2', 'psx', 'nds', 'gba', 'dreamcast', 'gamecube', 'neogeo', 'saturn',
     'arcade', 'gbc', 'gb', 'snes', 'segacd', 'genesis', '3do', 'amiga',
     'sega32x', 'fds', 'nes-snes-adapter', 'mastersystem', 'atari5200', 'gamegear',
     'atari7800', 'atarilynx', 'atarijaguar', 'atarijaguar', 'atarijaguarcd', 'macintosh')))
SYSTEMS = {
    'intellivision':'intellivision', 'mattel-intellivision':'intellivision',
    'sony-playstation':'psx', 'sony-playstation-2':'ps2', 'sony-playstation-3':'ps3',
    'sony-psp':'psp', 'nintendo-ds':'nds', 'nintendo-dsi':'dsi',
    'nintendo-gamecube':'gamecube', 'nintendo-wii':'wii', 'nintendo-gba':'gba',
    'nintendo-gb':'gb', 'nintendo-gbc':'gbc', 'nintendo-sgb':'sgb',
    'nintendo-snes':'snes', 'nintendo-satellaview':'satellaview',
    'nintendo-nes':'nes', 'nintendo-fds':'fds', 'nintendo-switch':'switch',
    'microsoft-xbox':'xbox', 'sega-dreamcast':'dreamcast', 'sega-naomi':'arcade',
    'sega-naomi2':'arcade', 'sammy-atomiswave':'arcade', 'sega-atomiswave':'arcade', 'sega-systemsp':'arcade',
    'sega-megadrive':'genesis', 'sega-megacd':'segacd', 'sega-master-system':'mastersystem', 'sega-mastersystem':'mastersystem',
    'sega-gamegear':'gamegear', 'sega-32x':'sega32x', 'sega-saturn':'saturn',
    'sega-stv':'arcade', 'commodore-amiga':'amiga', 'commodore-amiga-cd32':'amigacd32',
    'commodore-cdtv':'cdtv', '3do':'3do', 'atari-5200':'atari5200',
    'atari-400-800':'atari800', 'atari-xegs':'atari800', 'atari-7800':'atari7800',
    'atari-lynx':'atarilynx', 'atari-jaguar':'atarijaguar',
    'apple-macintosh':'macintosh', 'macintosh-ii':'macintosh',
}
SYSTEMS.update({'nintendo-wiiu':'wiiu','nintendo-3ds':'3ds','sony-playstation-vita':'psvita','microsoft-xbox-360':'xbox360',
 'nec-pc-engine':'pcengine','nec-pc-engine-cd':'pcenginecd','nec-pc-fx':'pcfx','nec-pcfx':'pcfx','sharp-x68000':'x68000','sharp-x1':'x1',
 'nec-pc-98':'pc98','sinclair-zx-spectrum':'zxspectrum','commodore-c64':'c64','commodore-vic20':'vic20','amstrad-cpc':'amstradcpc',
 'atari-st':'atarist','snk-neogeo-aes':'neogeo','snk-neogeo-mvs':'neogeo','snk-neogeo-cd':'neogeocd',
 'sony-playstation-4':'ps4','ps4':'ps4','sony-pocketstation':'pocketstation','snk-ngp':'ngp','snk-ngpc':'ngpc','nintendo-virtualboy':'virtualboy','arcade':'arcade','panasonic-3do':'3do','apple-macintosh-ii':'macintosh','nintendo-64':'n64','nintendo-64dd':'n64dd','microsoft-msx':'msx','microsoft-msx2':'msx2','msx':'msx','msx2':'msx2','philips-cdi':'cdi'})
# Exact platform IDs used by the client and the pinned historical profiles.
SYSTEMS.update({'nintendo-sufami-turbo': 'sufamiturbo', 'sega-naomi': 'naomi', 'sega-naomi2': 'naomi2', 'sega-atomiswave': 'atomiswave', 'sammy-atomiswave': 'atomiswave', 'sega-systemsp': 'segasp', 'colecovision': 'colecovision', 'coleco-colecovision': 'colecovision', 'coleco-adam': 'colecoadam', 'fairchild-channelf': 'channelf', 'odyssey2': 'odyssey2', 'videopac': 'odyssey2', 'cdi': 'cdi'})
HASH_LENGTHS = {'md5':32, 'sha1':40, 'sha256':64, 'crc32':8}
SKIP_NAMES = {'sk.bin', 'sk2chip.bin', 'carthw.cfg', 'WHDLoad.prefs'}
SKIP_SUFFIXES = {'.yaml','.yml','.cfg','.ini','.json','.xml','.pal','.wav','.mp3',
                 '.png','.jpg','.so','.dll','.exe','.sh','.py'}


def text(value, length=500):
    return ''.join(c for c in str(value or '') if c >= ' ' and c != '\x7f')[:length]


def relative_path(value):
    if not isinstance(value,str) or not value or len(value)>256:
        raise ValueError('invalid system file path')
    if '\\' in value or ':' in value or any(ord(c)<32 for c in value):
        raise ValueError('unsafe system file path')
    if PurePosixPath(value).is_absolute() or any(p in ('','.','..') for p in value.split('/')):
        raise ValueError('unsafe system file path')
    return value


def hashes(value, scope='file'):
    result=[]
    for algorithm,length in HASH_LENGTHS.items():
        h=value.get(algorithm)
        if h is None:continue
        values=h if isinstance(h,list) else [h]
        if not values or len(values)>64:raise ValueError('invalid hash alternatives')
        for h in values:
            if not isinstance(h,str) or not re.fullmatch('[a-fA-F0-9]{'+str(length)+'}',h):
                raise ValueError('invalid declared file hash')
            result.append({'algorithm':algorithm,'value':h.lower(),'scope':scope,
                           'provenance':'upstream_metadata','verified':False})
    return result


def listing(html):
    soup=BeautifulSoup(html,'html.parser')
    found={}
    for a in soup.select('a[href]'):
        url=a['href']
        prefix='/fr/bios/'
        if not url.startswith(prefix):continue
        slug=url[len(prefix):]
        if slug in RETROSTIC_SYSTEMS and '/' not in slug:
            found[slug]=text(a.get_text(' ',strip=True),180)
    if not found or len(found)>64:
        raise ValueError('Retrostic BIOS listing unavailable')
    return found


def parse_retrostic(slug, title, html, record):
    if slug not in RETROSTIC_SYSTEMS:raise ValueError('unknown Retrostic entry')
    soup=BeautifulSoup(html,'html.parser');table=soup.select_one('table#biosData')
    if table is None:raise ValueError('Retrostic detail changed')
    fields={}
    for row in table.select('tr'):
        cells=row.find_all(['td','th'])
        if len(cells)>=2:fields[cells[0].get_text(' ',strip=True).rstrip(':').strip()]=text(cells[1].get_text(' ',strip=True),256)
    filename=fields.get('Nom de fichier','');size=fields.get('Taille du fichier','')
    if not filename or not re.search(r'\.(zip|rar|7z)$',filename,re.I):
        raise ValueError('Retrostic archive information missing')
    # This is the size of the offered archive, never a raw BIOS member.
    m=re.fullmatch(r'([0-9]+(?:[.,][0-9]+)?)\s*(B|KB|MB|GB)',size,re.I)
    size_bytes=int(float(m[1].replace(',','.'))*{'B':1,'KB':1024,'MB':1024**2,'GB':1024**3}[m[2].upper()]) if m else None
    url=RETROSTIC+'/'+slug
    return record('retrostic',RETROSTIC_SYSTEMS[slug],'unverified',None,title or slug,
                  kind='support_files' if slug=='nes-to-snes-adapter' else 'bios',role=slug,
                  representation='system_archive_reference',metadataUrl=url,sourcePageUrl=url,
                  acquisition='source_page_browser',expectedPathBase=None,
                  archiveFile={'filename':filename,'declaredSizeBytes':size_bytes,
                               'sizeText':size,'sizePrecision':'approximate','fileHashes':[],
                               'membersKnown':False},
                  browserDownload={'method':'POST','requiresUserAction':True,'sessionTransfer':False,
                                   'directDownloadUrlAvailable':False},
                  archiveContentsVerified=False,compatibleEmulators=[],
                  compatibilityStatus='unverified_archive_contents',
                  note='Archive référencée par le site. Contenu, région et compatibilité à vérifier après extraction ; la taille affichée concerne l’archive.')


def envelope(raw, kind, commit=None):
    if not isinstance(raw,dict) or raw.get('schema_version')!=1 or raw.get('kind')!=kind:
        raise ValueError('RetroBIOS metadata schema changed')
    revision=raw.get('commit','')
    if not re.fullmatch('[a-f0-9]{40}',revision) or commit and revision!=commit:
        raise ValueError('mixed RetroBIOS metadata revisions')
    items=raw.get('items')
    if not isinstance(items,list) or raw.get('count')!=len(items):
        raise ValueError('invalid RetroBIOS metadata count')
    return items,revision


def database_index(database):
    files=database.get('files')
    if database.get('schema_version')!=1 or not isinstance(files,dict) or len(files)>50000:
        raise ValueError('invalid RetroBIOS content metadata')
    index={}
    for entry in files.values():
        if not isinstance(entry,dict):raise ValueError('invalid content metadata entry')
        for h in hashes(entry):index.setdefault((h['algorithm'],h['value']),[]).append(entry)
    return index


def enrich_hashes(file,index):
    declared=hashes(file)
    # Filename is intentionally not an identity. CRC-only collisions are insufficient.
    strong=[h for h in declared if h['algorithm'] in ('md5','sha1','sha256')]
    matches=[]
    if strong:
        candidates=[entry for h in strong if h['algorithm']==strong[0]['algorithm'] for entry in index.get((h['algorithm'],h['value']),[])]
        for entry in candidates:
            if any(entry.get(a,'').lower() not in {h['value'] for h in declared if h['algorithm']==a} for a in {h['algorithm'] for h in declared}):continue
            sizes=file.get('size')
            if sizes is not None and entry.get('size') not in (sizes if isinstance(sizes,list) else [sizes]):continue
            matches.append(entry)
    distinct={tuple((h['algorithm'],h['value']) for h in hashes(e)):e for e in matches}
    if len(distinct)==1:
        entry=next(iter(distinct.values()))
        return hashes(entry),entry.get('size'),True
    return declared,file.get('size') if isinstance(file.get('size'),int) else None,False


def profile_platform(pid,profile,file):
    system=file.get('system')
    if system:return SYSTEMS.get(system)
    if pid=='xemu' and file.get('name') in ('mcpx_1.0.bin','Complex_4627.bin','xbox_eeprom.bin','xbox_hdd.qcow2'):
        return 'xbox'  # Curated Xbox files; explicit Chihiro entries remain separate.
    if pid=='atari800':
        return 'atari5200' if '5200' in str(file.get('config_key','')) else 'atari800'
    systems=profile.get('systems',[])
    # Shared entries of a multi-system profile have no proven per-console scope.
    mapped={SYSTEMS.get(s) for s in systems}
    if len(mapped)!=1:return None
    return mapped.pop()


def parse_profile(pid,raw,commit,index,record):
    rows,_=envelope(raw,'emulators',commit)
    if len(rows)!=1 or rows[0].get('id')!=pid or not re.fullmatch(r'[a-z0-9_][a-z0-9_.+-]{0,79}',pid):
        raise ValueError('wrong RetroBIOS emulator profile')
    p=rows[0].get('profile',{});files=p.get('files',[])
    if not isinstance(files,list) or len(files)>500:raise ValueError('invalid emulator file count')
    url=RETRO_API+'emulators/'+pid+'.json'
    items=[]
    for f in files:
        if not isinstance(f,dict):raise ValueError('invalid emulator file')
        if f.get('bundled') is True or f.get('category') in ('game_data','game','assets'):continue
        name=relative_path(f.get('name',''))
        if PurePosixPath(name).name in SKIP_NAMES or PurePosixPath(name).suffix.lower() in SKIP_SUFFIXES:continue
        platform=profile_platform(pid,p,f)
        if not platform:continue
        mode=f.get('mode')
        if mode is None:mode='standalone' if p.get('type')=='standalone' else 'libretro' if p.get('type')=='libretro' else 'standalone_and_libretro'
        if mode not in ('standalone','libretro','standalone_and_libretro'):raise ValueError('unknown emulator mode')
        emulator=('libretro:' if mode=='libretro' else '')+pid
        path=relative_path(f.get('standalone_path',f.get('path',name)) if mode=='standalone' else f.get('path',name))
        declared,size,joined=enrich_hashes(f,index)
        archive=PurePosixPath(name).suffix.lower() in ('.zip','.rar','.7z')
        if archive:
            for h in declared:h['scope']='archive'
        if size is not None and (not isinstance(size,int) or isinstance(size,bool) or not 0<size<64*1024**3):raise ValueError('invalid declared system size')
        lower=name.lower()
        kind='support_files' if pid=='ppsspp' or pid.startswith('ppsspp-') else 'decryption_keys' if lower.endswith(('.key','.keys')) or (PurePosixPath(lower).name=='keys.txt' or PurePosixPath(lower).name.endswith(('_keys.txt','_keys.bin','_key.bin'))) or platform=='switch' and 'key' in lower or lower.endswith('_key.aes') else 'firmware' if 'firmware' in lower or 'nand' in lower or lower.endswith('.pup') else 'support_files' if any(x in lower for x in ('qcow2','eeprom','.nvm','.mec','areplay','ggenie','dsi_sd')) or lower.endswith(('.ttf','.otf','.der','.rpl','.pack','.zar')) else 'bios'
        writable=kind=='support_files' and any(x in lower for x in ('qcow2','eeprom','.nvm','.mec','dsi_sd'))
        version=p.get('core_version');version=version.get(mode) if isinstance(version,dict) else version
        source_commit=p.get('source_commit');source_commit=source_commit.get(mode) if isinstance(source_commit,dict) else source_commit
        regions=f.get('region',[]);regions=[regions] if isinstance(regions,str) else regions
        regions=[text(x,64) for x in regions[:20]] if isinstance(regions,list) else []
        group=text(f.get('group'),80) or ('regional_bios_alternatives' if pid=='pcsx2' and kind=='bios' else None)
        role=hashlib.sha256(json.dumps([name,path,mode,regions,[(h['algorithm'],h['value']) for h in hashes(f)]],sort_keys=True).encode()).hexdigest()[:20]
        item=record('retrobios',platform,emulator,path,text(f.get('description') or name,256),kind=kind,
                    role=role,requirementContractVersion=1,metadataLicense='MIT',emulatorProfileId=pid,emulatorDisplayName=text(p.get('emulator'),80),
                    representation='system_archive_reference' if archive else 'system_file_requirement',
                    metadataUrl=url,metadataRevision=commit,profiledVersion=text(version,120) or None,
                    profiledAt=text(p.get('profiled_date'),40) or None,emulatorSourceCommit=text(source_commit,80) or None,
                    emulatorMode=mode,installedRuntimeCompatibilityVerified=False,
                    sourceReference=text(json.dumps(f.get('source_ref'),ensure_ascii=False) if isinstance(f.get('source_ref'),dict) else f.get('source_ref'),700),
                    regions=regions,requiredBySource=f.get('required') if isinstance(f.get('required'),bool) else None,
                    optional=not f['required'] if isinstance(f.get('required'),bool) else None,
                    hleFallback=f.get('hle_fallback') if isinstance(f.get('hle_fallback'),bool) else None,
                    alternativeGroup=group,alternativeSelection='one_matching_region_and_mode' if group else None,
                    sizeBytes=size,fileHashes=declared,hashDatabaseMatched=joined,hashSelection='any_value_per_algorithm',
                    sizeAlternatives=[v for v in f.get('size',[]) if isinstance(v,int) and 0<v<64*1024**3] if isinstance(f.get('size'),list) else [],
                    sizeConstraints={k:f[k] for k in ('min_size','max_size','size_multiple') if isinstance(f.get(k),int) and 0<f[k]<64*1024**3},
                    aliases=[relative_path(x) for x in f.get('aliases',[])[:30]],
                    expectedPathBase='emulator_writable_data' if writable else 'emulator_firmware_import' if platform=='ps3' else 'emulator_system_directory',
                    writable=writable,acquisition='user_import',
                    pathVariants={k:relative_path(f[k]) for k in ('path','standalone_path') if f.get(k)},
                    pathRequiresPackagingResolution=True,
                    localHashComparisonSupported=any(h['algorithm']=='sha256' for h in declared),
                    note=text(f.get('note') or f.get('notes'),700))
        if joined and not archive:
            from app.services.system_asset_versions import catalog_declarations
            sha_values={h['value'] for h in declared if h['algorithm']=='sha256' and h['scope']=='file'}
            if len(sha_values)==1:
                item['assetCatalogDeclarations']=[declaration for entry in index.get(('sha256',next(iter(sha_values))),[]) if entry.get('size')==size for declaration in catalog_declarations(entry)][:8]
        if archive:
            item['archiveContentsVerified']=False
        items.append(item)
    return items


def related_archives(items,requirements):
    for item in items:
        related=[r for r in requirements if r['platform']==item['platform'] and r['contentType'] in ('bios','firmware')]
        item['compatibleEmulators']=sorted({r['emulator'] for r in related})
        item['relatedRequirementIds']=sorted({r['id'] for r in related})[:100]
        item['emulatorAssociationEvidence']='same_system_only_archive_contents_unknown'
    return items


def collect_retrostic(fetch,record,requirements):
    entries=listing(fetch(RETROSTIC));started=time.monotonic()
    def one(pair):
        if time.monotonic()-started>65:raise ValueError('Retrostic metadata deadline exceeded')
        slug,title=pair
        return parse_retrostic(slug,title,fetch(RETROSTIC+'/'+slug),record)
    with ThreadPoolExecutor(max_workers=2) as pool:items=list(pool.map(one,sorted(entries.items())))
    return related_archives(items,requirements),{'observation':'metadata_read'}


def collect_retrobios(fetch,record):
    started=time.monotonic();catalog,commit=envelope(json.loads(fetch(RETRO_API+'catalog.json')),'catalog')
    descriptor=next((x for x in catalog if x.get('url')=='database.json'),None)
    if not descriptor or not isinstance(descriptor.get('bytes'),int) or not 0<descriptor['bytes']<=32*1024**2 or not re.fullmatch('[a-f0-9]{64}',descriptor.get('sha256','')):
        raise ValueError('RetroBIOS database descriptor invalid')
    wire=fetch(RETRO_API+'database.json',max_bytes=32*1024**2).encode('utf-8')
    if len(wire)!=descriptor['bytes'] or hashlib.sha256(wire).hexdigest()!=descriptor['sha256']:
        raise ValueError('RetroBIOS metadata integrity mismatch')
    database=json.loads(wire);index=database_index(database);items=[];coverage=[]
    bulk=next((x for x in catalog if x.get('url')=='emulators.json'),None)
    if bulk:
        if type(bulk.get('bytes')) is not int or not 0<bulk['bytes']<=16*1024**2 or not re.fullmatch('[a-f0-9]{64}',str(bulk.get('sha256'))):raise ValueError('invalid emulator index descriptor')
        data=fetch(RETRO_API+'emulators.json',max_bytes=16*1024**2).encode()
        if len(data)!=bulk['bytes'] or hashlib.sha256(data).hexdigest()!=bulk['sha256']:raise ValueError('emulator metadata integrity mismatch')
        profiles,_=envelope(json.loads(data),'emulators',commit)
        if not 0<len(profiles)<=1024:raise ValueError('emulator profile limit exceeded')
        seen=set()
        for profile in profiles:
            pid=profile.get('id');p=profile.get('profile')
            if not isinstance(pid,str) or not re.fullmatch(r'[a-z0-9_][a-z0-9_.+-]{0,79}',pid) or pid in seen or not isinstance(p,dict):raise ValueError('invalid emulator index identity')
            if time.monotonic()-started>90:raise ValueError('RetroBIOS metadata deadline exceeded')
            # 0.1.428: consoles the profile declares (also when it needs no external file).
            systems=[s for s in (p.get('systems') or []) if isinstance(s,str) and re.fullmatch(r'[A-Za-z0-9_.+-]{1,64}',s)][:64] if isinstance(p.get('systems'),list) else []
            seen.add(pid);entry={'id':pid,'name':text(p.get('display_name') or p.get('emulator') or pid,120),'upstreamFileCount':len(p.get('files',[])),'systems':systems,
                'metadataRevision':commit,'profiledVersion':text(p.get('core_version'),128),'metadataUrl':RETRO_API+'emulators/'+pid+'.json'}
            try:
                files=p.get('files',[])
                if not isinstance(files,list) or len(files)>2000:raise ValueError('profile file budget exceeded')
                rejected=0;parsed=[]
                if pid in PROFILES:
                    parsed=parse_profile(pid,{'schema_version':1,'kind':'emulators','commit':commit,'count':1,'items':[profile]},commit,index,record)
                else:
                    for file in files:
                        try:parsed.extend(parse_profile(pid,{'schema_version':1,'kind':'emulators','commit':commit,'count':1,'items':[{'id':pid,'profile':{**p,'files':[file]}}]},commit,index,record))
                        except (ValueError,TypeError,KeyError):rejected+=1
                unique={};conflicts=set()
                for item in parsed:
                    if item['id'] in unique and unique[item['id']]!=item:conflicts.add(item['id'])
                    unique[item['id']]=item
                if conflicts and pid in PROFILES:raise ValueError('conflicting legacy requirements')
                rejected+=len(conflicts)
                parsed=[v for k,v in unique.items() if k not in conflicts];items.extend(parsed)
                entry.update(status=('partial_requirements' if rejected else 'requirements_documented') if parsed else 'metadata_rejected' if rejected else 'no_applicable_external_requirements',
                    rejectedFileCount=rejected,requirementCount=len(parsed),platforms=sorted({i['platform'] for i in parsed}))
            except (ValueError,TypeError,KeyError):
                if pid in PROFILES:raise ValueError('previously supported emulator profile invalid') from None
                entry.update(status='metadata_rejected',requirementCount=0,platforms=[],reason='profile_schema_or_path_not_supported')
            coverage.append(entry)
    else:
        # Compatibility with the earlier published API and its small fixtures.
        for pid in PROFILES:
            if time.monotonic()-started>80:raise ValueError('RetroBIOS metadata deadline exceeded')
            raw=json.loads(fetch(RETRO_API+'emulators/'+pid+'.json'))
            items.extend(parse_profile(pid,raw,commit,index,record))
    if not items or len(items)>10000:raise ValueError('invalid BIOS requirement count')
    # Reject a branch switch during the multi-profile collection.
    envelope(json.loads(fetch(RETRO_API+'catalog.json')),'catalog',commit)
    from app.services.rom_system_acquisition import retrobios_candidates
    candidates=retrobios_candidates(database,commit,items)
    return items,{'candidates':candidates,'observation':'metadata_read','metadataRevision':commit,
                  'metadataDatabaseSha256':descriptor['sha256'],'metadataLicense':'MIT',
                  'binaryLicense':'not_covered_by_metadata_license','profileCount':len(coverage) if coverage else len(PROFILES),
                  **({'profileCoverageVersion':1,'profileCoverage':coverage,'metadataEmulatorsSha256':bulk['sha256']} if coverage else {})}
