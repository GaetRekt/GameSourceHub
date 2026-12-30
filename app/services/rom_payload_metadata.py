"""ROM representations and reviewed observations; never certify a payload.

Classification uses exact machine filenames in an immutable official DAT, not
fuzzy game titles. HTTP/ZIP observations are scoped to the exact URL and artifact.
"""
from datetime import datetime,timezone
import copy
from functools import lru_cache
import hashlib
import json
import re
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

_ARCHIVES={'.zip','.7z','.rar','.gz','.bz2','.xz'}


@lru_cache(maxsize=2)
def _registry():
    root=Path(__file__).parent
    return (json.loads((root/'rom_arcade_sets.json').read_text()),
            json.loads((root/'rom_payload_observations.json').read_text()))


def machine(artifact):
    filename=artifact.get('filename') or unquote(urlsplit(artifact.get('url') or '').path.rsplit('/',1)[-1])
    name=PurePosixPath(filename).name
    if PurePosixPath(name).suffix.casefold()!='.zip':return None,None
    stem=name[:-4].casefold();registry,_=_registry()
    return stem,registry['sets'].get(stem)


@lru_cache(maxsize=1)
def _sega_model_sets():
    return json.loads((Path(__file__).parent/'rom_sega_model_sets.json').read_text())


def corrected_platform(platform,artifacts):
    """Only positively identified non-Neo-Geo arcade sets leave the Neo-Geo facet.

    0.1.377 (ROMDeck GSH-ROM-20261125-96): an arcade release whose every artifact is a MAME
    set of ``sega/model2.cpp`` or ``sega/model3.cpp`` (MAME 0.289, exact set name) moves to
    the ``model2`` or ``model3`` platform, run by Model 2 Emulator or Supermodel."""
    if platform=='arcade' and artifacts:
        registry=_sega_model_sets()
        systems={registry['sets'].get(machine(a)[0] or '') for a in artifacts}
        if len(systems)==1 and None not in systems:
            target=next(iter(systems))
            return target,{'from':'arcade','to':target,'reason':'mame_sega_'+target+'_romset',
                'mameVersion':registry['mameVersion'],'verification':'exact_romset_filename_in_mame_driver','payloadVerified':False}
        return platform,None
    # 0.1.379: LoLROMs files its Famicom Disk System images under its NES directory;
    # they need the FDS BIOS and go to the existing ``fds`` platform.
    if platform=='nes' and artifacts:
        from app.rom_metadata import lolroms_directory
        directory=lolroms_directory(artifacts) or ''
        if directory=='/Nintendo/Nintendo Entertainment System/Disk System' or directory.startswith('/Nintendo/Nintendo Entertainment System/Disk System/'):
            return 'fds',{'from':'nes','to':'fds','reason':'lolroms_disk_system_directory','verification':'source_directory','payloadVerified':False}
        return platform,None
    if platform!='neogeo' or not artifacts:return platform,None
    if any(a.get('source') not in {'ROM · RomsPedia','edge|emulation'} for a in artifacts):return platform,None
    categories=[machine(a)[1] for a in artifacts]
    if all(c=='arcade' for c in categories):
        return 'arcade',{'from':'neogeo','to':'arcade','reason':'official_arcade_romset_not_neogeo',
            'sourceRevision':_registry()[0]['sourceRevision'],'verification':'exact_romset_filename_metadata','payloadVerified':False}
    return platform,None


def observation(artifact):
    from app.services.rom_payload_inspection import cached_observation
    fresh=cached_observation(artifact)
    if fresh:return fresh
    key=hashlib.sha256((artifact.get('url') or '').encode()).hexdigest()
    bundle=_registry()[1]
    match=next((r for r in bundle['items'] if r['artifactId']==artifact.get('artifact_id') and r['urlHash']==key),None)
    return {**match,'observedAt':bundle['observedAt'],'refreshRequiredBeforeDownload':True} if match else None


_DISC=re.compile(r'(?i)[\s_]*\((?:disc|disk|cd)\s*([0-9]{1,2})(?:\s*(?:of|/)\s*([0-9]{1,2}))?[^)]*\)')


_DISC_LABEL=re.compile(r'(?i)\((?:dis[ck]\s*[a-h]|side\s*[a-z0-9]|opening|data|boot|system|scenario)(?:\s*dis[ck])?(?:\s*\d{1,2})?\)')


def disc_facts(artifact,platform):
    """0.1.324 (ROMDeck GSH-ROM-64): disc number from the published file name, and one key
    shared by the discs of a set so a client can install them together (.m3u)."""
    name=PurePosixPath(artifact.get('filename') or unquote(urlsplit(artifact.get('url') or '').path)).name
    m=_DISC.search(name)
    if not m:return {}
    stem=re.sub(r'(?i)\.(?:7z|zip|rar|chd|iso|bin|cue|ecm|img|pbp|cso)$','',name)
    stem=re.sub(r'(?i)\.bin$','',stem)
    # Per-disc serials ([SLES-01370] / [SLES-11370]) differ inside one set.
    base=' '.join(re.sub(r'\[[^\]]*\]',' ',_DISC.sub(' ',stem)).split()).casefold()
    # 0.1.386: a label next to the disk number (« (Disk 3 of 3)(Opening) », « (Disk A) ») names
    # the disk, not another set: the three Battletech disks share one key.
    base=' '.join(_DISC_LABEL.sub(' ',base).split())
    return {'discNumber':int(m[1]),'discCount':int(m[2]) if m[2] else None,
            'discSetKey':hashlib.sha1((str(platform)+'\0'+base).encode()).hexdigest()[:16],
            'discEvidence':'published_file_name','discSetVerified':False}


def annotate(artifact,platform,emulator=''):
    a=copy.deepcopy(artifact);obs=observation(a)
    original=a.setdefault('sourceTransport',{k:a[k] for k in ('direct','requires_resolution','resolver_type','resolver_endpoint','representation') if k in a})
    if obs:
        for key in ('direct','requires_resolution','resolver_type','resolver_endpoint','representation'):
            if key in original:a[key]=original[key]
            else:a.pop(key,None)
    # 0.1.369 (GSH-ROM-20261122-89): a share page's last path segment (« 3Ri3XTxiAm ») is
    # not a file name. ``filename`` stays only when it was read (an extension is present);
    # otherwise it is null and the segment is kept as ``sourcePathToken``.
    if not a.get('direct') and a.get('filename') and not PurePosixPath(str(a['filename'])).suffix:
        a['sourcePathToken']=str(a['filename'])[:120];a['filename']=None;a['filenameKnown']=False
    ext=PurePosixPath(a.get('filename') or unquote(urlsplit(a.get('url') or '').path)).suffix.casefold()
    a['payloadInspectionRequired']=True
    a.update(disc_facts(a,platform))
    from app.services.release_observations import for_host
    observed=for_host(urlsplit(a.get('url') or '').hostname or '')
    if observed:a['hostObservations']=observed
    if platform in {'atomiswave','naomi','naomi2'}:
        # 0.1.326 (ROMDeck GSH-ROM-67): Flycast/MAME load MAME romsets (a ZIP of several chips).
        a['expectedRepresentation']='native_romset_zip'
    if PurePosixPath(unquote(urlsplit(a.get('url') or '').path)).name.casefold().endswith('.ecm') or str(a.get('filename') or '').casefold().endswith('.ecm'):
        a['containerFormat']='ecm'
    if ext in _ARCHIVES:
        if not a.get('representation'):a['representation']={'.zip':'zip_archive','.7z':'7z_archive','.rar':'rar_archive'}.get(ext,'compressed_archive')
        a['archive']={'containerExtension':ext,'memberExtensions':None,'depthObserved':None,
                      'inspectionRequired':True,'preserveContainer':False,'payloadVerified':False}
    if platform=='atari7800':
        from app.services.rom_archive_members import cartridge_header
        if ext=='.a78' and a.get('size_bytes'):
            header=cartridge_header(platform,size=a.get('size_bytes'))
            if header:a['cartridgeHeader']=header
        if obs and obs.get('kind')=='atari7800_rom':
            a['cartridgeHeader']=cartridge_header(platform,prefix=b' '+(b'ATARI7800' if obs.get('headered') else b'\0'*9))
    stem,category=machine(a)
    if platform in {'arcade','neogeo'} and category and a.get('source') in {'ROM · RomsPedia','edge|emulation'}:
        a['representation']='native_romset_zip'
        a['archive']={'containerExtension':'.zip','memberExtensions':None,'depthObserved':1,
                      'inspectionRequired':True,'preserveContainer':True,'payloadVerified':False}
        a['representationEvidence']={'kind':'official_romset_filename','machine':stem,
                                    'sourceRevision':_registry()[0]['sourceRevision'],'payloadVerified':False}
    from app.services.rom_arcade_conformance import evaluate as romset_conformance
    members=(obs or {}).get('members') if (obs or {}).get('kind')=='zip_directory' else None
    kept=None
    from app.services.rom_arcade_conformance import ARCADE_PLATFORMS
    if members is None and a.get('direct') is True and platform in ARCADE_PLATFORMS:
        # 0.1.364 (ROMDeck GSH-ROM-85): directory read once by the arcade job and kept.
        from app.services.rom_arcade_directories import stored
        kept=stored(a.get('url'))
        members=kept['members'] if kept else None
    conformance=romset_conformance(a,platform,members)
    if conformance:
        if kept and conformance.get('status') in {'conformant','not_conformant'}:
            conformance.update(directorySource='stored_directory_read',
                               directoryReadAt=datetime.fromtimestamp(kept['checkedAt'],timezone.utc).isoformat(),
                               directorySizeBytes=kept.get('sizeBytes'))
        a['romsetConformance']=conformance
        if conformance.get('status')=='not_conformant' and not a.get('availability'):
            # Complete for none of the published cores: not offered as acquirable.
            a['availability']={'state':'romset_not_conformant','reason':'missing_files_for_published_cores',
                               'verification':'zip_central_directory_crc32','cores':[r['coreId'] for r in conformance['cores']]}
    if obs:
        a['payloadInspection']={k:v for k,v in obs.items() if k not in {'urlHash','artifactId','members'}}
        if obs['kind']=='html_response':
            a.update(direct=False,requires_resolution=True,resolver_type='browser',
                     resolver_endpoint='/api/download-resolver/resolve',representation='source_page',
                     availability={'state':'interaction_required','reason':'html_response_instead_of_payload','verification':'observed_http_magic'})
        if obs['kind'] in {'rar_archive','7z_archive','7z_directory'}:
            actual='.rar' if obs['kind']=='rar_archive' else '.7z'
            a['representation']='7z_archive' if obs['kind']=='7z_directory' else obs['kind']
            a['archive']={'containerExtension':actual,'memberExtensions':None,'depthObserved':None,
                          'inspectionRequired':True,'preserveContainer':False,'payloadVerified':False,
                          'formatEvidence':'observed_magic','filenameExtensionMismatch':bool(ext and ext!=actual)}
        if obs['kind'] in {'zip_directory','7z_directory'}:
            members=obs.get('memberExtensions',[]);nested=sorted(set(members)&_ARCHIVES)
            archive=a.setdefault('archive',{})
            archive.update(memberExtensions=members,memberCount=obs.get('memberCount'),
                           members=obs.get('members'),membersTruncated=bool(obs.get('membersTruncated')),
                           nestedArchiveExtensions=nested,depthObserved=2 if nested else 1,
                           nestedContentsInspected=False if nested else None,
                           inspectionScope='7z_directory_only' if obs['kind']=='7z_directory' else 'zip_central_directory_only',payloadVerified=False)
            if nested:a['representation']='nested_archive'
            if platform in {'atomiswave','naomi','naomi2'} and (obs.get('memberCount') or len(obs.get('members') or []))==1:
                a['representation']='single_chip_dump'
                a['availability']={'state':'unusable_romset_format','reason':'single_chip_dump_not_a_romset',
                                   'verification':'archive_directory_member_count','retryable':False}
            if '.ecm' in members and not set(members)&{'.cue','.iso','.chd','.bin','.img'}-{'.ecm'}:
                # 0.1.324: ECM images must be decoded (unecm) before any emulator reads them.
                a['containerFormat']='ecm'
            from app.services.rom_archive_members import preferred_member,media_consistency
            chosen=preferred_member(obs.get('members'))
            if chosen:archive['preferredMember']=chosen
            from app.services.rom_archive_members import cartridge_header
            header=cartridge_header(platform,obs.get('members'))
            if header:a['cartridgeHeader']=header
            consistency=media_consistency(platform,obs.get('members'))
            if consistency:
                a['mediaConsistency']=consistency
                if consistency['platformMismatchSuspected']:
                    a['availability']={'state':'platform_mismatch_suspected','reason':'member_exceeds_platform_media_capacity',
                                       'verification':'archive_directory_sizes','retryable':False}
            if emulator in {'fuse','libretro:fuse'} and members and not any(e in {'.tap','.tzx','.z80','.rzx','.scl','.trd'} for e in members):
                a['adapterCompatibility']={'status':'unsupported_member_format','emulator':emulator,
                    'memberExtensions':members,'acceptedExtensions':['.tap','.tzx','.z80','.rzx','.scl','.trd'],
                    'documentationUrl':'https://docs.libretro.com/library/fuse/','runtimeVerified':False}
    if a.get('containerFormat')=='ecm':
        a['adapterCompatibility']={**a.get('adapterCompatibility',{}),'status':'requires_conversion','format':'ecm',
            'conversion':'unecm_to_bin_and_cue','runtimeVerified':False}
    from app.services.rom_artifact_routes import page_host
    known_page=page_host(a.get('url')) if a.get('direct') is True else None
    if known_page:
        # 0.1.343 (ROMDeck GSH-ROM-78): MultiUp, FileDitch or ddownload links marked direct
        # by a source are pages, not files; the source flag stays in sourceTransport.
        a.update(direct=False,requires_resolution=True,resolver_type='browser',resolver_endpoint='/api/download-resolver/resolve')
        a['directFlagCorrection']={'contractVersion':1,'reason':'known_hoster_page','host':known_page['domain'],
                                   'strategy':known_page['strategy'],'sourceDirect':True}
    if not a.get('direct'):
        # 0.1.332 (ROMDeck GSH-ROM-75): same hoster verdict as PC methods (VikingFile asks
        # a person to tick a box), so a ROM client does not send it to another resolver.
        from app.services.release_automation import classify_uri
        verdict=classify_uri({'url':a.get('url'),'direct':False,'kind':'resolver'})
        if verdict.get('humanStep',{}).get('basis') or verdict.get('level')!='unknown':
            a['automation']={k:verdict[k] for k in ('level','reason','humanStep') if k in verdict}
            a['humanStepExpected']=bool(verdict['humanStep'].get('expected'))
    from app.services.rom_artifact_routes import acquisition_route,hoster_contract
    route=acquisition_route(a);a['acquisitionRoute']=route
    if route.get('mode')=='hoster' and not a.get('resolution_contract'):
        # 0.1.342 (ROMDeck GSH-ROM-78): a hoster GameSourceHub resolves itself gets a
        # qualified contract, like ROMSFUN; the client still validates the payload.
        a['resolution_contract']=hoster_contract(a,route)
    layout=_xbox_disc_layout(a,platform,obs)
    if layout:a['discLayout']=layout
    a2r=_a2r_evidence(a,platform,obs)
    if a2r:
        # 0.1.330 (ROMDeck GSH-ROM-72): Applesauce flux captures (.a2r) are not a MAME
        # floppy format; they must become .woz (or .dsk/.nib) before MAME can mount them.
        a['containerFormat']='a2r'
        a['adapterCompatibility']={**a.get('adapterCompatibility',{}),'status':'requires_conversion','format':'a2r',
            'conversion':'a2r_to_woz','context':'mame','emulator':emulator or None,
            'acceptedExtensions':list(_MAME_APPLE2_MEDIA),'verification':a2r,
            'documentationUrl':'https://applesaucefdc.com/a2r/','runtimeVerified':False}
    return a


# 0.1.335 (ROMDeck GSH-ROM-20261117-76): a full Redump Xbox DVD image starts with the
# video partition; xemu reads only the game partition (XDVDFS at 0x18310000).
_XBOX_REDUMP_BYTES=7825162240
_XBOX_GAME_PARTITION_OFFSET=0x18300000


def _xbox_disc_layout(a,platform,obs):
    if platform!='xbox':return None
    members=(obs or {}).get('members') if (obs or {}).get('kind') in {'zip_directory','7z_directory'} else None
    isos=[m for m in members or [] if str(m.get('name','')).casefold().endswith('.iso')]
    if isos:
        if not all(m.get('size')==_XBOX_REDUMP_BYTES for m in isos):
            return {'contractVersion':1,'layout':'unknown','verification':'observed_member_size','isoBytes':[m.get('size') for m in isos][:8]}
        evidence='observed_member_size'
    else:
        parts=urlsplit(a.get('url') or '')
        if not (parts.hostname=='lolroms.com' and PurePosixPath(unquote(parts.path)).parent.as_posix()=='/Microsoft/Xbox'):return None
        # Sampled 17 November 2026: every inspected LoLROMs Xbox archive held one
        # 7 825 162 240-byte Redump image (ROMDeck observed the same).
        evidence='source_directory_convention'
    return {'contractVersion':1,'layout':'redump_full_disc','verification':evidence,
            'fullImageBytes':_XBOX_REDUMP_BYTES,'gamePartitionOffset':_XBOX_GAME_PARTITION_OFFSET,
            'xdvdfsSignatureOffset':_XBOX_GAME_PARTITION_OFFSET+0x10000,
            'gamePartitionBytes':_XBOX_REDUMP_BYTES-_XBOX_GAME_PARTITION_OFFSET,
            'conversion':'extract_game_partition_to_xiso','conversionRequiredFor':['xemu'],
            'peakDiskBytesDuringConversion':2*_XBOX_REDUMP_BYTES-_XBOX_GAME_PARTITION_OFFSET,
            'note':'Video partition first; xemu reads the game partition only.'}


# MAME 0.289 `apple2e -listmedia` floppy formats, as observed by ROMDeck (GSH-ROM-72).
_MAME_APPLE2_MEDIA=('.mfi','.dfi','.d13','.dsk','.do','.po','.edd','.woz','.nib')


def _a2r_evidence(a,platform,obs):
    if platform not in {'apple2','apple2gs'}:return None
    members=(obs or {}).get('memberExtensions') if (obs or {}).get('kind') in {'zip_directory','7z_directory'} else None
    if members:return 'observed_archive_members' if set(members)=={'.a2r'} else None
    if PurePosixPath(unquote(urlsplit(a.get('url') or '').path)).suffix.casefold()=='.a2r':return 'published_file_name'
    parts=urlsplit(a.get('url') or '')
    # LoLROMs keeps Apple II flux captures at the root of /Apple/II/ (WOZ and Waveform
    # are separate folders); every archive sampled there held only one .a2r.
    if platform=='apple2' and parts.hostname=='lolroms.com' and PurePosixPath(unquote(parts.path)).parent.as_posix()=='/Apple/II':
        return 'source_directory_convention'
    return None


def rank(artifact):
    if artifact.get('representation')=='source_page':return 0
    if artifact.get('containerFormat') in {'ecm','a2r'}:return 1
    if artifact.get('representation')=='single_chip_dump':return 0
    if artifact.get('hostObservations'):return 2
    if artifact.get('adapterCompatibility',{}).get('status')=='unsupported_member_format':return 1
    if artifact.get('representation')=='nested_archive':return 2
    if artifact.get('archive',{}).get('memberExtensions'):return 4
    if artifact.get('representation')=='native_romset_zip':return 4
    if artifact.get('direct') is True and not artifact.get('archive'):return 5
    return 3
