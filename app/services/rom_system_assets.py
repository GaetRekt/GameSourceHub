"""Bounded, independent system prerequisites. Browsing never contacts providers.

Only provider metadata is collected: never BIOS/firmware bytes, keys or scripts.
These records are advisory requirements, not installable game releases.
"""
from __future__ import annotations

import copy
from functools import lru_cache
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import os
import tempfile
import threading
import time
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

from app import __version__
from app.paths import state_root
from app.rom_metadata import platform_label

SCHEMA = 'gamesourcehub-rom-system-assets-v1'
_MAX_BYTES = 16 * 1024 * 1024
_MAX_ITEMS = 10000
_LOCK = threading.Lock()
_BUNDLE = Path(__file__).with_name('rom_system_assets.json')
CORE_PROFILES = {
    'mednafen_psx_hw': ('psx', 'beetle_psx_hw'),
    'flycast': ('dreamcast', 'flycast'),
    'melonds': ('nds', 'melonds'),
    'mgba': ('gba', 'mgba'),
    'genesis_plus_gx': ('segacd', 'genesis_plus_gx'),
    'mednafen_saturn': ('saturn', 'beetle_saturn'),
    'puae': ('amiga', 'puae'),
    'ppsspp': ('psp', 'ppsspp'),
}
_ALIASES = {'gc': 'gamecube', 'sms': 'mastersystem', 'gg': 'gamegear', 'vita': 'psvita'}


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


@lru_cache(maxsize=2)
def _bundle_cached(path,mtime,size):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def _bundle():
    from app.services.rom_certification import system_source
    from app.services.rom_reference_profiles import source as reference_source
    stat=_BUNDLE.stat();value=_bundle_cached(str(_BUNDLE),stat.st_mtime_ns,stat.st_size)
    return {**value,'sources':[*value['sources'],system_source(_record),reference_source()]}


def _source(source_id):
    for source in _bundle()['sources']:
        if source['id'] == source_id:
            return source
    raise KeyError(source_id)


def _cache_path(source_id):
    _source(source_id)  # Registry identity, never a caller-controlled filename.
    return state_root() / 'data/rom-system-assets' / (source_id + '.json')


def _snapshot(source):
    if source['id'] in ('gsh-certified','libretro-reference'):return copy.deepcopy(source['snapshot'])
    path = _cache_path(source['id'])
    try:
        if path.stat().st_size > _MAX_BYTES:
            raise ValueError('oversized system metadata')
        value = json.loads(path.read_text(encoding='utf-8'))
        _validate_snapshot(source['id'], value)
        if source['id']=='retrobios' and source['snapshot'].get('profileCoverageVersion')==1 and value.get('profileCoverageVersion')!=1:
            return copy.deepcopy(source['snapshot'])
        if source['id'] in ('fatbear','retrobios') and 'candidates' not in value:
            return copy.deepcopy(source['snapshot'])  # 250 cached only an access probe.
        return value
    except (OSError, ValueError, TypeError, KeyError):
        return copy.deepcopy(source['snapshot'])


def _validate_snapshot(source_id, value):
    if not isinstance(value, dict) or value.get('sourceId') != source_id:
        raise ValueError('invalid system metadata identity')
    items = value.get('items')
    if not isinstance(items, list) or len(items) > _MAX_ITEMS:
        raise ValueError('invalid system metadata count')
    seen = set()
    for item in items:
        if not isinstance(item, dict) or item.get('sourceId') != source_id:
            raise ValueError('invalid requirement source')
        if not isinstance(item.get('id'), str) or item['id'] in seen:
            raise ValueError('duplicate system requirement')
        seen.add(item['id'])
        if item.get('contentType') not in ('bios', 'firmware', 'support_files', 'decryption_keys', 'utility'):
            raise ValueError('invalid system asset type')
        if not isinstance(item.get('platform'), str) or not isinstance(item.get('emulator'), str):
            raise ValueError('invalid system requirement context')
        from app.services.rom_system_acquisition import allowed_download
        if item.get('downloadUrl') and not (_official_file_url(item['downloadUrl'], item['platform']) or allowed_download(item['downloadUrl'], source_id, item['platform'])):
            raise ValueError('untrusted firmware download')
    if 'profileCoverageVersion' in value:
        coverage=value.get('profileCoverage')
        if value['profileCoverageVersion']!=1 or not isinstance(coverage,list) or not 0<len(coverage)<=1024 or value.get('profileCount')!=len(coverage):raise ValueError('invalid profile coverage')
        ids=set()
        for row in coverage:
            if (not isinstance(row,dict) or not isinstance(row.get('id'),str) or not re.fullmatch(r'[a-z0-9_][a-z0-9_.+-]{0,79}',row['id']) or row['id'] in ids
                or row.get('status') not in {'requirements_documented','partial_requirements','metadata_rejected','no_applicable_external_requirements'}
                or type(row.get('requirementCount')) is not int or not 0<=row['requirementCount']<=2000
                or row.get('metadataRevision')!=value.get('metadataRevision')):raise ValueError('invalid profile coverage row')
            ids.add(row['id'])
    if 'candidates' in value:
        from app.services.rom_system_acquisition import validate_candidates
        validate_candidates('retrobios' if source_id=='libretro-reference' else source_id, value['candidates'])


def delivery_contract():
    """Describe transport separately from provider permission and verified payloads."""
    return {'systemAssetDeliveryContractVersion': 1,
            'systemAssetContentTypes': ['bios', 'firmware', 'support_files', 'decryption_keys'],
            'systemAssetAcceptedContentTypeFilters': ['bios', 'firmware', 'support_files', 'decryption_keys', 'utility'],
            'systemAssetLegacyEmptyContentTypeFilters': ['utility'],
            'systemAssetDelivery': {
                'providesBinaryFilesMeaning': 'binary_bytes_served_directly_by_this_metadata_endpoint',
                'providesBinaryFilesFalseDoesNotDisableExternalAcquisition': True,
                'externalAcquisitionRequiresSelectedPreflight': True,
                'externalAcquisitionAction': 'download_stage_verify_then_client_import',
                'permissionIsNotPayloadOrRuntimeVerification': True,
                'localValidationRequired': True,
                'startsDownloads': False}}


def _envelope(items):
    revision_items = [{k:v for k,v in item.items() if k not in {'downloadUrl','metadataCheckedAt','checkedAt'}} for item in items]
    revision = hashlib.sha256(json.dumps(revision_items, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]
    from app.services.provider_certification import certificate
    return {**certificate(),**delivery_contract(),'schema': SCHEMA, 'domain': 'rom-system', 'contractVersion': 1,
            'version': __version__, 'serverVersion': __version__, 'systemCatalogRevision': revision,
            'requiresFullCatalogFetch': False, 'requiresLibraryImport': False,
            'systemAssetVersionContractVersion':1,'systemGameVersionRequirementsContractVersion':1,'systemPreflightBlockersVersion':1,'downloadAvailableMeaning':'certified_installable_acquisition','preflightAllowedMayBeFalse':True,
            'startsDownloads': False, 'providesBinaryFiles': False,
            'supportsSystemAssetInstall': True, 'supportsReadinessCertification': True,
            'certificationScope':'reviewed_manifest_subset_only',
            'gameInstallSupported': False,'providerCertificateIncludesSystemAssets':True,'systemImportContractVersion':1,
            'systemEmulatorCoveragePath':'/api/rom-discovery/system-emulators',
            'systemImportContractPathTemplate':'/api/rom-discovery/system-assets/{requirement_id}/import-contract'}


_SOURCES_MEMO = {'key': None, 'value': None}


def sources():
    # 0.1.394: this answer re-read and parsed every source snapshot (thousands of
    # requirements) to count them, 0.85 s per call, and the BIOS page waited for it before
    # asking for its list. It is kept until a snapshot file or the bundle changes.
    key = (_projection_key(), os.getenv('GSH_SYSTEM_METADATA_BACKGROUND', '1'))
    if _SOURCES_MEMO['key'] == key and _SOURCES_MEMO['value'] is not None:
        return copy.deepcopy(_SOURCES_MEMO['value'])
    value = _sources()
    _SOURCES_MEMO.update(key=key, value=copy.deepcopy(value))
    return value


def _sources():
    items = []
    for source in _bundle()['sources']:
        snap = _snapshot(source)
        items.append({k: v for k, v in source.items() if k != 'snapshot'} | {
            'checkedAt': snap.get('checkedAt'), 'observation': snap.get('observation'),
            'metadataRevision': snap.get('metadataRevision'), 'profileCount':snap.get('profileCount'),
            'recordCount': len(snap['items']), 'candidateCount': len(snap.get('candidates', [])), 'metadataOnly': source['id']!='gsh-certified',
            'providesBinaryFiles':source['id']=='gsh-certified',
            'backgroundRefresh':{'enabled':os.getenv('GSH_SYSTEM_METADATA_BACKGROUND','1').casefold() not in {'0','false','off','no'},'intervalSeconds':21600,'startupDelaySeconds':600,'conditionalRequests':True,'preservesLastValidSnapshot':True} if source['id']=='retrobios' else None,
            'refreshPath': '/api/rom-system-assets/sources/' + source['id'] + '/refresh',
        })
    return {**_envelope(items), 'items': items, 'total': len(items)}


_PROJECTION_LOCK=threading.Lock()


def _projection_key():
    stat=_BUNDLE.stat();directory=state_root()/'data/rom-system-assets'
    files=[]
    for source in _bundle()['sources']:
        path=directory/(source['id']+'.json')
        try:s=path.stat();files.append((source['id'],s.st_mtime_ns,s.st_size))
        except OSError:files.append((source['id'],None,None))
    from app.services import rom_system_acquisition as acquire
    return (str(_BUNDLE),stat.st_mtime_ns,stat.st_size,str(state_root()),tuple(files),
            os.getenv('PYTEST_CURRENT_TEST'),id(_bundle),id(_snapshot),id(acquire.candidate_index))


@lru_cache(maxsize=2)
def _cached_projection(key):
    from app.services.rom_system_acquisition import candidate_index, candidates_for, install_blockers
    download_index = candidate_index()
    all_items = [];coverage_rows=[]
    for source in _bundle()['sources']:
        snap = _snapshot(source)
        if source['id']=='retrobios':coverage_rows=snap.get('profileCoverage',[])
        for raw in snap['items']:
            item = copy.deepcopy(raw)
            from app.services.system_asset_kinds import refine
            item = refine(item)
            item.update(metadataCheckedAt=snap.get('checkedAt'), contentVerified=False,
                        gameInstallSupported=False, automaticInstallSupported=False,
                        platformLabel=platform_label(item['platform']))
            from app.services.rom_certification import is_system_item
            certified=is_system_item(item)
            if certified:item.update(contentVerified=True,automaticInstallSupported=True,automaticReadyEvaluationSupported=True)
            from app.services.rom_emulator_contracts import annotate_requirement
            item=annotate_requirement(item)
            options = candidates_for(item, download_index)
            item['upstreamAcquisition']=item['acquisition']
            if options:
                item['acquisition']='direct_download'
                item['acquisitionMeaning']='qualified_source_urls_representation_and_client_import_checked_separately'
            item['acquisitionRevision'] = hashlib.sha256(json.dumps(options, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]
            item.update(download_available=False,install_supported=False,
                        acquisitionAllowed=bool(options),downloadAllowed=bool(options),
                        acquisitionAuthorizationBasis='provider_authority',
                        preflightPath='/api/rom-store-downloads/system-assets/'+item['id'],
                        installBlockers=install_blockers(bool(options)),
                        acquisitionCandidateCount=len(options), hasAcquisitionCandidates=bool(options),
                        downloadUnitPath='/api/rom-store-downloads/system-assets/'+item['id'] if options else None)
            if certified:
                item.update(download_available=True,install_supported=True,installBlockers=[],downloadReadinessChecked=False,
                            certificationScope='reviewed_payload_explicit_mgba_context_preflight_required',
                            requiredPreflightContext={'emulator_version':'0.10.5','adapter_id':'mgba','packaging':'native'})
            all_items.append(item)
    from app.services.rom_reference_profiles import coverage
    return all_items,coverage(coverage_rows),_envelope(all_items)


def _projection():
    for _ in range(2):
        key=_projection_key()
        with _PROJECTION_LOCK:value=_cached_projection(key)
        if key==_projection_key():return value
    raise RuntimeError('system_metadata_preparing')


def requirements(platform='', emulator='', source_id='', q='', content_type='', limit=24, offset=0, *, _include_downloads=False):
    platform = _ALIASES.get(platform, platform)
    from app.services.rom_context_vocabulary import emulator_id
    emulator=emulator_id(emulator)
    if content_type and content_type not in ('bios', 'firmware', 'support_files', 'decryption_keys', 'utility'):
        raise ValueError('invalid system asset type')
    if source_id:
        _source(source_id)
    all_items,coverage_rows,info=_projection()
    items = [i for i in all_items if (not platform or i['platform'] == platform)
             and (not emulator or emulator_matches(i,emulator))
             and (not source_id or i['sourceId'] == source_id)
             and (not content_type or i['contentType'] == content_type)
             and (not q or q.casefold() in json.dumps([i.get('title'), i.get('expectedPath'), i['platform'], i['emulator'], i.get('emulatorDisplayName'), i.get('archiveFile'),i.get('compatibleEmulators'),i.get('assetVersion'),i.get('assetDates')], ensure_ascii=False).casefold())]
    items.sort(key=lambda i: (i['platform'], i['emulator'], i['id']))
    from app.services.link_health import system_item
    from app.services.system_user_summary import decorate
    page = [decorate(system_item(item)) for item in items[offset:offset + limit]]
    if not _include_downloads:
        for item in page:
            if item['sourceId']=='nx-firmware':item.pop('downloadUrl',None)
    from app.services.standalone_emulators import pointers
    return {**info, 'standaloneEmulators': pointers(platform), 'items': page, 'total': len(items), 'pageCount': len(page),
            'limit': limit, 'offset': offset, 'nextOffset': offset + len(page) if offset + len(page) < len(items) else None,
            'filters': {'platform': platform, 'emulator': emulator, 'source_id': source_id, 'q': q, 'content_type': content_type},
            'platforms': [{'id': p, 'label': platform_label(p)} for p in sorted({i['platform'] for i in all_items})],
            'emulators': sorted({i['emulator'] for i in all_items} | {e for i in all_items for e in i.get('compatibleEmulators',[])}),
            'archiveEmulatorAssociationsAreAdvisory': True,
            'emulatorProfileCoverage':{'inspected':len(coverage_rows),'documented':sum(r.get('requirementCount',0)>0 for r in coverage_rows),'rejected':sum(r.get('status')=='metadata_rejected' for r in coverage_rows),'path':'/api/rom-discovery/system-emulators'},
            'metadataSourcesContractVersion': 1,
            'requirementsAreEmulatorSpecific': True, 'regionAndVersionMustBeChecked': True}


def requirement_detail(requirement_id):
    item,_=requirement_by_id(requirement_id)
    _,_,info=_projection()
    return {**info,'item':item,'requirementId':requirement_id}


def requirements_by_ids(ids):
    items,_,info=_projection();wanted=set(ids)
    from app.services.link_health import system_item
    from app.services.system_user_summary import decorate
    found=[decorate(system_item(i)) for i in items if i['id'] in wanted]
    for item in found:
        if item['sourceId']=='nx-firmware':item.pop('downloadUrl',None)
    found.sort(key=lambda i:ids.index(i['id']))
    return {**info,'items':found,'total':len(found),'pageCount':len(found),'limit':len(ids),'offset':0,'nextOffset':None,
            'filters':{'ids':list(ids)},'missingIds':[i for i in ids if i not in {x['id'] for x in found}]}


def requirement_by_id(requirement_id,*,include_downloads=False):
    items,_,info=_projection()
    found=next((r for r in items if r['id']==requirement_id),None)
    if found is None:raise KeyError(requirement_id)
    from app.services.link_health import system_item
    from app.services.system_user_summary import decorate
    result=decorate(system_item(found))
    if not include_downloads and result['sourceId']=='nx-firmware':result.pop('downloadUrl',None)
    return result,info['systemCatalogRevision']


def emulator_matches(item,emulator,*,for_context=False):
    if item['emulator']==emulator:return True
    if for_context and item.get('emulatorAssociationEvidence')=='source_archive_inspection_required' and emulator in item.get('inspectionEmulators',[]):return True
    if emulator in item.get('compatibleEmulators',[]) and (not for_context or item.get('emulatorAssociationEvidence') in {'same_platform_import_adapter_required','source_archive_inspection_required'}):return True
    return (emulator.startswith('libretro:') and item.get('emulatorProfileId')==emulator.removeprefix('libretro:')
            and item.get('emulatorMode')=='standalone_and_libretro')


def _record(source_id, platform, emulator, path, title, kind='bios', **extra):
    identity = hashlib.sha256(json.dumps([source_id, platform, emulator, path, extra.get('role')], separators=(',', ':')).encode()).hexdigest()[:24]
    return {'id': 'sys:' + identity, 'sourceId': source_id, 'platform': platform,
            'emulator': emulator, 'contentType': kind, 'title': title,
            'expectedPath': path, 'expectedPathBase': 'emulator_system_directory',
            'sizeBytes': None, 'version': None, 'fileHashes': [], 'downloadUrl': None,
            'acquisition': 'user_import', 'redistribution': 'not_established',
            'required': None, 'automaticReadyEvaluationSupported': False,
            'requirementLogic': 'emulator_region_version_dependent', **extra}


def parse_core_info(text, core, metadata_url):
    """Read .info data, never evaluate it or interpret upstream paths as local paths."""
    if len(text.encode()) > 128 * 1024 or core not in CORE_PROFILES:
        raise ValueError('invalid core metadata')
    values = {}
    for line in text.splitlines():
        match = re.fullmatch(r'\s*([a-zA-Z0-9_]+)\s*=\s*(?:"([^"\r\n]*)"|(\d+))\s*', line)
        if match:
            values[match[1]] = match[2] if match[2] is not None else match[3]
    count = int(values.get('firmware_count', '0'))
    if not 0 <= count <= 128:
        raise ValueError('invalid firmware count')
    platform, emulator = CORE_PROFILES[core]
    items = []
    for index in range(count):
        prefix = 'firmware' + str(index)
        path = values.get(prefix + '_path', '')
        pure = PurePosixPath(path)
        if not path or len(path) > 200 or '\\' in path or pure.is_absolute() or any(p in ('..', '') for p in path.split('/')) or ':' in path:
            raise ValueError('unsafe upstream firmware path')
        # Multi-system cores also list arcade/other-system assets: do not attach
        # those to Dreamcast or Mega Drive prerequisites by core name alone.
        actual_platform = platform
        if core == 'flycast' and path != 'dc/dc_boot.bin':
            actual_platform = 'arcade'
        if core == 'mgba':
            actual_platform = {'gb_bios.bin': 'gb', 'gbc_bios.bin': 'gbc', 'gba_bios.bin': 'gba'}.get(path, platform)
        if core == 'genesis_plus_gx':
            actual_platform = 'segacd' if pure.name.startswith('bios_CD_') else 'gamegear' if pure.name == 'bios.gg' else 'mastersystem' if pure.suffix == '.sms' else 'genesis'
        if core == 'melonds' and pure.name.startswith('dsi_'):
            actual_platform = 'dsi'
        if core == 'genesis_plus_gx' and pure.name in ('sk.bin', 'sk2chip.bin'):
            continue  # Game ROMs used for lock-on are not system requirements.
        kind = 'support_files' if core == 'ppsspp' or pure.name in ('areplay.bin', 'ggenie.bin', 'dsi_sd_card.bin') else 'firmware' if 'firmware' in path or 'nand' in path else 'bios'
        notes = values.get('notes', '')
        hashes = re.findall(r'(?i)(?:^|[|\s])' + re.escape(pure.name) + r'\s*\(md5\):\s*([0-9a-f]{32})(?=$|[|\s])', notes)
        item = _record('libretro', actual_platform, 'libretro:' + emulator, path,
                       values.get(prefix + '_desc', path)[:256],
                       kind=kind, clientEmulatorId='retroarch',
                       optional=values.get(prefix + '_opt') == 'true' if values.get(prefix + '_opt') in ('true', 'false') else None,
                       requiredBySource=values.get(prefix + '_opt') == 'false' if values.get(prefix + '_opt') in ('true', 'false') else None,
                       metadataUrl=metadata_url, core=core,
                       fileHashes=[{'algorithm': 'md5', 'value': h.lower(), 'scope': 'file',
                                    'provenance': 'upstream_metadata', 'verified': False} for h in sorted(set(hashes))],
                       note='Déclaration du core ; région, mode et version à confirmer. Ne pas exiger tous les fichiers régionaux simultanément.')
        items.append(item)
    if len({i['id'] for i in items}) != len(items):
        raise ValueError('duplicate firmware paths')
    return items


def _official_file_url(url, platform):
    if not isinstance(url, str):
        return False
    parts = urlsplit(url)
    hosts = {'ps3': ('dus01.ps3.update.playstation.net', 'PS3UPDAT.PUP'),
             'psvita': ('dus01.psv.update.playstation.net', 'PSVUPDAT.PUP'),
             'ps4': ('pc.ps4.update.playstation.net', 'PS4UPDATE.PUP')}
    expected = hosts.get(platform)
    return bool(expected and parts.scheme == 'https' and parts.hostname == expected[0]
                and not parts.username and not parts.password and parts.port in (None, 443)
                and not parts.query and not parts.fragment and parts.path.startswith('/update/')
                and parts.path.endswith('/' + expected[1]))


def parse_sony(text, source_id, page_url, platform, emulator):
    items = []
    for anchor in BeautifulSoup(text, 'html.parser').select('a[href]'):
        original = urljoin(page_url, anchor['href'])
        # Sony currently publishes HTTP anchors. Keep them as evidence but never
        # silently upgrade to an untested HTTPS download URL or permit plaintext.
        if not original.lower().split('?', 1)[0].endswith('.pup'):
            continue
        parts = urlsplit(original)
        probe = parts._replace(scheme='https').geturl()
        if not _official_file_url(probe, platform):
            continue
        role = 'reinstallation' if re.search(r'/rec(?:_|/)', parts.path) else 'update'
        if any(i['role'] == role for i in items):
            continue
        item = _record(source_id, platform, emulator, PurePosixPath(parts.path).name,
                       platform_label(platform) + ' — ' + ('réinstallation' if role == 'reinstallation' else 'logiciel système'),
                       'firmware', role=role, expectedPathBase='emulator_firmware_import',
                       acquisition='official_download' if parts.scheme == 'https' else 'official_page',
                       downloadUrl=original if parts.scheme == 'https' else None,
                       officialPageUrl=page_url, metadataUrl=page_url,
                       upstreamTransport=parts.scheme, redistribution='publisher_terms',
                       note='Utiliser le flux officiel puis l’import propre à l’émulateur. Un firmware récent ne garantit pas la compatibilité de chaque jeu.')
        items.append(item)
    if not items:
        raise ValueError('official firmware links unavailable')
    return items


def _fetch(url, *, max_bytes=2*1024*1024):
    """Fixed registry metadata only; no redirects, caller URLs, cookies or binaries."""
    with requests.get(url, timeout=(5, 12), stream=True, allow_redirects=False,
                      headers={'User-Agent': 'GameSourceHub/' + __version__ + ' system-metadata', 'Accept': 'text/plain, text/html, application/json'}) as response:
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError('unexpected metadata response')
        content_type = response.headers.get('Content-Type', '').lower()
        if not any(t in content_type for t in ('text/', 'application/json')):
            raise ValueError('metadata content type required')
        data = bytearray()
        for chunk in response.iter_content(32768):
            data.extend(chunk)
            if len(data) > max_bytes:
                raise ValueError('metadata size exceeded')
        return data.decode('utf-8', errors='replace')


def _write_snapshot(source_id, value):
    _validate_snapshot(source_id, value)
    wire = json.dumps(value, ensure_ascii=False, indent=2).encode()
    if len(wire) > _MAX_BYTES:
        raise ValueError('system metadata snapshot too large')
    path = _cache_path(source_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.system-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(wire)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def refresh(source_id):
    source = _source(source_id)
    if not _LOCK.acquire(blocking=False):
        raise RuntimeError('system_metadata_busy')
    try:
        started = time.monotonic()
        candidates = None
        extra = {}
        observation = 'metadata_read'
        if source_id == 'gsh-certified':
            from app.services.rom_certification import verify,BIOS
            evidence=verify(BIOS)
            if not evidence['verified']:raise ValueError('certified payload unavailable or changed')
            items=source['snapshot']['items'];observation='certified_payload_reverified'
        elif source_id == 'prodkeys':
            from app.services.switch_source_metadata import collect
            items,extra=collect(_fetch,_record)
        elif source_id == 'retrostic':
            from app.services.bios_metadata_sources import collect_retrostic
            items,extra=collect_retrostic(_fetch,_record,_snapshot(_source('retrobios'))['items'])
        elif source_id == 'retrobios':
            from app.services.bios_metadata_sources import collect_retrobios
            items,extra=collect_retrobios(_fetch,_record)
            candidates=extra.pop('candidates',[])
        elif source_id == 'libretro':
            # Resolve one immutable commit first, preventing a mixed-generation
            # refresh when master moves halfway through the eight core files.
            head = json.loads(_fetch('https://api.github.com/repos/libretro/libretro-core-info/commits/master'))
            commit = head.get('sha', '')
            if not re.fullmatch('[0-9a-f]{40}', commit):
                raise ValueError('invalid upstream revision')
            items = []
            for core in CORE_PROFILES:
                if time.monotonic() - started > 45:
                    raise ValueError('metadata refresh deadline exceeded')
                url = 'https://raw.githubusercontent.com/libretro/libretro-core-info/' + commit + '/' + core + '_libretro.info'
                items.extend(parse_core_info(_fetch(url), core, url))
            if not items:
                raise ValueError('empty firmware metadata')
        elif source_id == 'fatbear':
            from app.services.rom_system_acquisition import refresh_bios
            requirements = _snapshot(_source('libretro'))['items']
            candidates = refresh_bios(_fetch, requirements)
            items = []
        elif source_id == 'nx-firmware':
            from app.services.rom_system_acquisition import parse_nx_releases
            items = parse_nx_releases(json.loads(_fetch('https://api.github.com/repos/THZoria/NX_Firmware/releases?per_page=10')))
        elif source_id == 'emuparadise':
            text = _fetch(source['url'])
            plain = BeautifulSoup(text, 'html.parser').get_text(' ', strip=True).casefold()
            if 'all links to bios files have been removed' not in plain:
                raise ValueError('BIOS listing changed; review actual links before enabling retrieval')
            items = []
            observation = 'downloads_removed'
        elif source_id in ('sony-ps3', 'sony-psvita', 'sony-ps4'):
            items = parse_sony(_fetch(source['url']), source_id, source['url'], source['platform'], source['emulator'])
        else:
            # A successful reference probe is not a functional BIOS downloader.
            _fetch(source.get('checkUrl', source['url']))
            items = source['snapshot']['items']
        value = {'sourceId': source_id, 'checkedAt': _now(), 'observation': observation, 'items': items, **extra}
        if candidates is not None:
            value['candidates'] = candidates
        _write_snapshot(source_id, value)
        return {**_envelope(items), 'sourceId': source_id, 'checkedAt': value['checkedAt'],
                'recordCount': len(items), 'candidateCount': len(candidates or []), 'observation': value['observation'], 'snapshotPreservedOnFailure': True}
    finally:
        _LOCK.release()
