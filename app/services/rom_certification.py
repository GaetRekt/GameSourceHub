"""Small, reviewed install manifests; never infer certification from source trust.

Browse is local. An explicit preflight rechecks the complete bounded payload over
HTTPS. Clients must still verify its SHA-256/size before an atomic installation.
"""
from __future__ import annotations
import copy
from datetime import datetime, timezone
import hashlib
import threading
import time
from urllib.parse import urlsplit, urljoin
import requests

SOURCE_ID='gsh-certified'
SOURCE_NAME='GameSourceHub · homebrew libre vérifié'
BIOS_REV='a30e9a96df083628b650724b7d4d7112b4070b98'
GAME={
 'id':'thwaite-nes-v0.04','title':'Thwaite','platform':'nes','version':'0.04',
 'url':'https://github.com/pinobatch/thwaite-nes/releases/download/v0.04/thwaite.nes',
 'filename':'thwaite.nes','sizeBytes':24592,
 'sha256':'a2df24d9c9f72e56c2fdc4c703becc47a5700ad0158da8208247635ebeb3779c',
 'license':'GPL-3.0-or-later','licenseUrl':'https://github.com/pinobatch/thwaite-nes/blob/v0.04/README.md',
 'sourceUrl':'https://github.com/pinobatch/thwaite-nes/tree/v0.04',
 'format':'ines_mapper_0','allowedHosts':['github.com','release-assets.githubusercontent.com','objects.githubusercontent.com'],
}
BIOS={
 'id':'cult-gba-bios-'+BIOS_REV,'title':'BIOS GBA libre — Cult of GBA (expérimental)',
 'platform':'gba','emulator':'mgba','version':BIOS_REV,
 'url':'https://raw.githubusercontent.com/Cult-of-GBA/BIOS/'+BIOS_REV+'/bios.bin',
 'filename':'cult-gba-bios.bin','sizeBytes':16384,
 'sha256':'61af6e8c2db6cf24aa6924e8133f6a50833158fca33ff08ea5e11e1a06e132f2',
 'license':'MIT','licenseUrl':'https://github.com/Cult-of-GBA/BIOS/blob/'+BIOS_REV+'/LICENSE',
 'sourceUrl':'https://github.com/Cult-of-GBA/BIOS/tree/'+BIOS_REV,
 'format':'gba_bios','allowedHosts':['raw.githubusercontent.com'],
 'testedEmulatorVersion':'0.10.5','testedPackaging':'native',
 'compatibilityScope':'bios_load_and_180_frames_free_test_rom_not_all_games',
 'note':'Remplacement libre expérimental, facultatif pour mGBA. Des appels BIOS, notamment audio, restent incomplets ; aucune équivalence au BIOS Nintendo ni compatibilité avec tous les jeux. Ne remplace jamais un BIOS existant.',
}
# 0.1.385 (ROMDeck GSH-ROM-20261127-98): a free game whose emulator really needs a system
# file. DuckStation never boots without a PS1 BIOS; OpenBIOS (PCSX-Redux, MIT) is a free one.
# Bytes pinned by commit and measured; runtime compatibility of this pair is NOT tested here.
PS1_BIOS_REV='b1e8de7124f679abc4b8f99168cf7be7907aaa21'
PS1_BIOS_REQUIREMENT_ID='sys:092df6f0b2d4c3313f74e28b'  # OpenBIOS row of DuckStation (0.1.358)
PS1_BIOS={
 'id':'openbios-psx-'+PS1_BIOS_REV,'title':'OpenBIOS (PCSX-Redux) — BIOS PS1 libre',
 'platform':'psx','emulator':'duckstation','version':PS1_BIOS_REV,
 'url':'https://raw.githubusercontent.com/Abdess/retrobios/'+PS1_BIOS_REV+'/bios/Sony/PlayStation/openbios.bin',
 'filename':'openbios.bin','sizeBytes':524288,
 'sha256':'62357c7a9bd88cdccbeb831bd20c4b1f18551e3c13acf466d4e6d636434b348b',
 'license':'MIT','licenseUrl':'https://github.com/grumpycoders/pcsx-redux/blob/main/LICENSE',
 'sourceUrl':'https://github.com/grumpycoders/pcsx-redux/tree/main/src/mips/openbios',
 'format':'ps1_bios','allowedHosts':['raw.githubusercontent.com'],
 'compatibilityScope':'payload_identity_and_license_not_emulator_runtime',
 'note':'BIOS PS1 libre de PCSX-Redux (licence MIT), identité vérifiée dans les octets. Compatibilité avec DuckStation et avec chaque jeu non testée par GameSourceHub. Ne remplace jamais un BIOS existant.',
}
GAME_PS1={
 'id':'240p-test-suite-psx-19122020','title':'240p Test Suite','platform':'psx','version':'19122020',
 'url':'https://github.com/filipalac/240pTestSuite-PS1/releases/download/19122020/240pTestSuitePS1-EMU.zip',
 'filename':'240pTestSuitePS1-EMU.zip','sizeBytes':210975,
 'sha256':'63f64dcd61bd35d277f9164d17563afc2de8e1adcd316a8e0a45ea753bfbf542',
 'license':'GPL-2.0','licenseUrl':'https://github.com/filipalac/240pTestSuite-PS1/blob/777602d818658488e1189d0fad47612441bf9785/LICENSE',
 'sourceUrl':'https://github.com/filipalac/240pTestSuite-PS1/tree/777602d818658488e1189d0fad47612441bf9785',
 'format':'zip_cue_bin','members':[('240pTestSuitePS1-EMU.cue',81,'a8048abb'),('240pTestSuitePS1-EMU.bin',865536,'f23d1f62')],
 'allowedHosts':['github.com','release-assets.githubusercontent.com','objects.githubusercontent.com'],
 'systemAssetPolicy':{'emulator':'duckstation','certifiedRequirementId':PS1_BIOS_REQUIREMENT_ID,
                      'status':'bios_required_by_duckstation_free_certified_alternative_published'},
}
_CACHE={}
_LOCK=threading.Lock()
_GATE=threading.BoundedSemaphore(2)
TTL=60


def now():return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _url_allowed(url, manifest):
    try:
        p=urlsplit(url)
        return (p.scheme=='https' and p.hostname in manifest['allowedHosts']
                and p.port in (None,443) and not p.username and not p.password
                and not p.fragment and not any(ord(c)<33 or ord(c)==127 for c in url))
    except (ValueError,TypeError):return False


def _fetch(manifest):
    """Only a code-reviewed manifest can reach this transport, never user URLs."""
    target=manifest['url'];start=time.monotonic()
    with requests.Session() as session:
        session.trust_env=False
        session.headers.update({'User-Agent':'GameSourceHub certified preflight','Accept-Encoding':'identity'})
        for _ in range(4):
            if not _url_allowed(target,manifest):raise ValueError('certified_redirect_rejected')
            # No cookies or credentials may follow a redirect.
            session.cookies.clear()
            with session.get(target,timeout=(4,4),stream=True,allow_redirects=False) as response:
                if time.monotonic()-start>20:raise ValueError('certified_download_timeout')
                if response.status_code in (301,302,303,307,308):
                    target=urljoin(target,response.headers.get('Location',''));continue
                response.raise_for_status()
                declared=response.headers.get('Content-Length')
                if declared and (not declared.isdigit() or int(declared)!=manifest['sizeBytes']):
                    raise ValueError('certified_size_mismatch')
                chunks=[];total=0
                for part in response.iter_content(16384):
                    total+=len(part)
                    if total>manifest['sizeBytes'] or time.monotonic()-start>20:raise ValueError('certified_size_or_time_limit')
                    chunks.append(part)
                return b''.join(chunks)
    raise ValueError('certified_redirect_limit')


def validate_bytes(manifest, data):
    if len(data)!=manifest['sizeBytes']:raise ValueError('certified_size_mismatch')
    if hashlib.sha256(data).hexdigest()!=manifest['sha256']:raise ValueError('certified_sha256_mismatch')
    if manifest['format']=='ines_mapper_0':
        if (data[:4]!=b'NES\x1a' or data[6]&0xf4 or data[7]!=0
                or len(data)!=16+16384*data[4]+8192*data[5]):raise ValueError('certified_rom_format_mismatch')
    elif manifest['format']=='ines_reviewed_header':
        if data[:16].hex()!=manifest['headerHex'] or data[:4]!=b'NES\x1a':raise ValueError('certified_rom_format_mismatch')
    elif manifest['format']=='gba_bios':
        if len(data)!=16384 or data[3]!=0xea:raise ValueError('certified_bios_format_mismatch')
    elif manifest['format']=='ps1_bios':
        if len(data)!=524288 or b'PCSX-Redux authors' not in data:raise ValueError('certified_bios_format_mismatch')
    elif manifest['format']=='zip_cue_bin':
        import io,zipfile
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                found=sorted((i.filename,i.file_size,'%08x'%i.CRC) for i in archive.infolist())
        except zipfile.BadZipFile:raise ValueError('certified_rom_format_mismatch')
        if found!=sorted(tuple(m) for m in manifest['members']):raise ValueError('certified_rom_format_mismatch')
    else:raise ValueError('certified_format_unknown')


def verify(manifest):
    key=(manifest['url'],manifest['sha256'],manifest['sizeBytes'])
    with _LOCK:
        entry=_CACHE.get(key)
        if entry and time.monotonic()-entry[0]<TTL:return copy.deepcopy(entry[1])
    if not _GATE.acquire(blocking=False):return {'verified':False,'code':'certified_preflight_busy','retryable':True,'checkedAt':now()}
    try:
        data=_fetch(manifest);validate_bytes(manifest,data)
        result={'verified':True,'code':None,'retryable':False,'checkedAt':now(),'verification':'https_payload_sha256_size_and_format','validForSeconds':TTL}
        with _LOCK:_CACHE[key]=(time.monotonic(),copy.deepcopy(result))
        return result
    except (requests.RequestException,OSError,ValueError):
        # No stale-success fallback; no URL/query/credential in diagnostics.
        return {'verified':False,'code':'certified_payload_unavailable_or_changed','retryable':True,'checkedAt':now()}
    finally:_GATE.release()


def capabilities():
    from app.services.provider_certification import certificate
    return {**certificate(),'certifiedInstallSupported':True,'supportsSystemAssetInstall':True,
            'certifiedInstallContractVersion':1,'certifiedInstallScope':'reviewed_manifest_subset_only',
            'certifiedGameManifestCount':len(game_manifests()),'certifiedSystemAssetManifestCount':2,
            'certifiedPreflightRevalidationSeconds':TTL,
            'certifiedSourceId':SOURCE_ID,'supportsReadinessCertification':True,
            'readinessCertificationScope':'payload_and_explicit_adapter_contract_not_client_runtime'}


def game_manifests():
    from app.services.rom_reviewed_updates import manifests
    return [GAME,GAME_PS1,*manifests()]


def game_manifest(payload):
    artifacts=payload.get('artifacts') or []
    if (payload.get('content_type')!='game' or SOURCE_NAME not in payload.get('origins',[])
            or len(artifacts)!=1 or artifacts[0].get('direct') is not True
            or artifacts[0].get('requires_resolution')):return None
    for manifest in game_manifests():
        titles=(manifest['title'],manifest['title']+' (v'+manifest['version']+')')
        if (payload.get('platform')==manifest['platform'] and payload.get('title') in titles
                and artifacts[0].get('url')==manifest['url']):return manifest
    return None


def certify_game(payload):
    manifest=game_manifest(payload)
    if not manifest:return payload
    evidence=verify(manifest)
    payload['payloadCertification']={'manifestId':manifest['id'],**evidence,'scope':'payload_format_and_distribution',
                               'licenseUrl':manifest['licenseUrl'],'sourceUrl':manifest['sourceUrl']}
    if not evidence['verified']:
        payload['installability'].update(reason=evidence['code'],retryable=evidence['retryable'])
        payload['availability'].update(state='unavailable',reason=evidence['code'],checkedAt=evidence['checkedAt'])
        return payload
    artifact=payload['artifacts'][0]
    artifact.update(filename=manifest['filename'],size_bytes=manifest['sizeBytes'],size_verified=True,
                    redirectPolicy={'contractVersion':1,'allowedHosts':list(manifest['allowedHosts']),'httpsOnly':True,
                                    'forwardCredentials':False,'maxRedirects':3,'verification':'reviewed_manifest_allowlist'},
                    integrity={'sha256':manifest['sha256'],'sizeBytes':manifest['sizeBytes'],'payloadVerified':True,
                               'verification':evidence['verification'],'checkedAt':evidence['checkedAt']})
    payload.update(content_verified=True,automaticInstallSupported=True,downloadReadinessChecked=True,
                   installable_count=1,installable_release_count=1,size_bytes=manifest['sizeBytes'],artifact_selection='one',
                   acquisitionEvidence={'acquisition_status':'verified','redistribution_status':'open_source',
                       'license':manifest['license'],'license_url':manifest['licenseUrl'],'source_url':manifest['sourceUrl'],
                       'verified_at':evidence['checkedAt'],'reason':'reviewed_author_release_and_verified_payload'},
                   installability={'allowed':True,'reason':None,'owner':'gamesourcehub','retryable':False,'verification':'certified_payload'},
                   availability={'state':'ready','verification':evidence['verification'],'checkedAt':evidence['checkedAt'],'requiresPreflight':True})
    payload.update(installedVersion=manifest['version'],version=manifest['version'])
    policy=manifest.get('systemAssetPolicy')
    if policy:
        # Keep the requirements computed for the emulator; point at the certified free one.
        payload['certifiedSystemAssetRequirementIds']=[policy['certifiedRequirementId']]
        payload['systemAssetRequirementsStatus']=policy['status']
        payload['systemAssetCertifiedEmulator']=policy['emulator']
        for row in payload.get('systemAssetRequirements') or []:
            if row.get('requirementId')==policy['certifiedRequirementId']:
                row.update(contentVerified=True,certifiedFreeAlternative=True,runtimeCompatibilityVerified=False)
        return payload
    payload['systemAssetRequirements']=[]
    payload['systemAssetRequirementsComplete']=True
    payload['systemAssetRequirementsStatus']='not_required_by_nes_mapper0' if manifest['format']=='ines_mapper_0' else 'not_required_by_reviewed_nes_cartridge'
    payload['systemAssetDependencyBlockers']=[]
    return payload


def system_source(record):
    item=record(SOURCE_ID,'gba','mgba','cult-gba-bios.bin',BIOS['title'],
        version=BIOS_REV,required=False,optional=True,acquisition='direct_download',redistribution='open_source',
        sizeBytes=BIOS['sizeBytes'],license=BIOS['license'],licenseUrl=BIOS['licenseUrl'],metadataUrl=BIOS['sourceUrl'],
        expectedPathBase='emulator_system_directory',fileHashes=[{'algorithm':'sha256','value':BIOS['sha256'],'scope':'file','verified':True,'provenance':'gamesourcehub_measured_payload'}],
        automaticReadyEvaluationSupported=True,note=BIOS['note'],clientEmulatorId='mgba',
        testedEmulatorVersion=BIOS['testedEmulatorVersion'],testedPackaging=BIOS['testedPackaging'],
        compatibilityScope=BIOS['compatibilityScope'],requirementLogic='optional_explicit_free_bios_alternative')
    return {'id':SOURCE_ID,'name':'Cult of GBA — BIOS libre vérifié','url':BIOS['sourceUrl'],
            'description':BIOS['note'],'snapshot':{'sourceId':SOURCE_ID,'checkedAt':'2026-11-13',
            'observation':'reviewed_free_payload_manifest','items':[item]}}


def _is_gba_item(item):return item.get('sourceId')==SOURCE_ID and item.get('platform')=='gba' and item.get('emulator')=='mgba' and item.get('expectedPath')==BIOS['filename']


def _is_ps1_item(item):return item.get('id')==PS1_BIOS_REQUIREMENT_ID and item.get('expectedPath')==PS1_BIOS['filename']


def is_system_item(item):return _is_gba_item(item) or _is_ps1_item(item)


def system_candidate(item):
    if _is_ps1_item(item):
        m=PS1_BIOS
        return [{'id':'sysfile:'+hashlib.sha256(m['id'].encode()).hexdigest()[:24],
                 'sourceId':SOURCE_ID,'requirementSourceId':item.get('sourceId'),'platform':'psx',
                 'url':m['url'],'filename':m['filename'],'sizeBytes':m['sizeBytes'],
                 'version':m['version'],'representation':'bios_image','expectedPath':m['filename'],
                 'expectedFileHashes':[{'algorithm':'sha256','value':m['sha256'],'scope':'file','verified':True,'provenance':'gamesourcehub_measured_payload'}],
                 'verified':False,'payloadVerificationRequired':True,'emulatorCompatibilityVerified':False,
                 'automaticInstallSupported':False,'availability':'requires_preflight',
                 'redirectPolicy':{'allowedHosts':m['allowedHosts'],'httpsOnly':True,'forwardCredentials':False}}]
    if not is_system_item(item):return []
    return [{'id':'sysfile:'+hashlib.sha256(BIOS['id'].encode()).hexdigest()[:24],
             'sourceId':SOURCE_ID,'requirementSourceId':SOURCE_ID,'platform':'gba',
             'url':BIOS['url'],'filename':BIOS['filename'],'sizeBytes':BIOS['sizeBytes'],
             'version':BIOS_REV,'representation':'bios_image','expectedPath':BIOS['filename'],
             'expectedFileHashes':copy.deepcopy(item['fileHashes']),'verified':False,
             'payloadVerificationRequired':True,'emulatorCompatibilityVerified':False,
             'automaticInstallSupported':False,'availability':'requires_preflight',
             'redirectPolicy':{'allowedHosts':BIOS['allowedHosts'],'httpsOnly':True,'forwardCredentials':False}}]


def certify_system(payload, item, *, emulator_version='', adapter_id='', packaging=''):
    if _is_ps1_item(item):
        # Payload certification only: bytes, identity and licence. No tested emulator context.
        payload.update(**{k:v for k,v in capabilities().items() if k in ('supportsSystemAssetInstall','supportsReadinessCertification')})
        payload['certificationScope']=PS1_BIOS['compatibilityScope']
        payload['testedContext']=None
        payload['clientContext']={'emulatorVersion':emulator_version or None,'adapterId':adapter_id or None,'packaging':packaging or None}
        evidence=verify(PS1_BIOS);payload['verificationEvidence']=evidence
        if not evidence['verified']:
            payload['blockers']=[{'code':evidence['code'],'owner':'gamesourcehub','detail':'Le fichier n’a pas pu être revérifié sur sa source ; installation refusée.','retryable':True}]
            payload['retryable']=True;return payload
        for candidate in payload['candidates']:
            candidate.update(verified=True,automaticInstallSupported=True,emulatorCompatibilityVerified=False,availability='ready',
                             verificationEvidence=evidence,compatibilityScope=PS1_BIOS['compatibilityScope'],license=PS1_BIOS['license'])
        payload.update(allowed=True,blockers=[],providesBinaryFiles=True,supportsSystemAssetInstall=True,runtimeCompatibilityVerified=False)
        return payload
    if not is_system_item(item):return payload
    payload.update(**{k:v for k,v in capabilities().items() if k in ('supportsSystemAssetInstall','supportsReadinessCertification')})
    payload['certificationScope']=BIOS['compatibilityScope']
    payload['testedContext']={'emulator':'mgba','emulatorVersion':BIOS['testedEmulatorVersion'],'adapterId':'mgba','packaging':'native'}
    payload['clientContext']={'emulatorVersion':emulator_version or None,'adapterId':adapter_id or None,'packaging':packaging or None}
    if emulator_version!=BIOS['testedEmulatorVersion'] or adapter_id!='mgba' or packaging!='native':
        payload['blockers']=[{'code':'certified_adapter_context_required','owner':'gamesourcehub','detail':'Contrat testé pour mGBA 0.10.5 natif ; fournir emulator_version, adapter_id=mgba et packaging=native. Aucun autre contexte certifié.','retryable':False}]
        return payload
    evidence=verify(BIOS);payload['verificationEvidence']=evidence
    if not evidence['verified']:
        payload['blockers']=[{'code':evidence['code'],'owner':'gamesourcehub','detail':'Le fichier n’a pas pu être revérifié sur sa source ; installation refusée.','retryable':True}]
        payload['retryable']=True;return payload
    for candidate in payload['candidates']:
        candidate.update(verified=True,automaticInstallSupported=True,emulatorCompatibilityVerified=True,availability='ready',
                         verificationEvidence=evidence,compatibilityScope=BIOS['compatibilityScope'])
    payload.update(allowed=True,blockers=[],providesBinaryFiles=True,supportsSystemAssetInstall=True,supportsReadinessCertification=True)
    return payload
