"""System-file acquisition plans, separate from game downloads and installation.

Git repository object IDs are revision evidence, never file checksums. Matching
names are candidates only: the client must verify the expected bytes after fetch.
"""
from __future__ import annotations
import copy
import hashlib
import json
from pathlib import PurePosixPath
import re
from urllib.parse import quote, unquote, urlsplit

_REPO = 'FatBearW/retroarch_system'
_PREFIXES = {'psx':'Sony/PlayStation/', 'amiga':'Commodore/Amiga/',
             'gba':'Nintendo/Game Boy Advance/', 'gb':'Nintendo/Game Boy/',
             'gbc':'Nintendo/Game Boy Color/', 'saturn':'Sega/Saturn/',
             'dreamcast':'Sega/Dreamcast/'}


class ContextMismatch(ValueError):
    def __init__(self, code, revision=None):
        self.code = code
        self.revision = revision
        super().__init__(code)


def _safe_path(value):
    return (isinstance(value,str) and 0 < len(value) <= 300
            and not value.startswith('/') and '\\' not in value and ':' not in value
            and not any(ord(c)<32 or ord(c)==127 for c in value)
            and all(p not in ('','.','..') for p in value.split('/')))


def _id(*parts):
    return 'sysfile:' + hashlib.sha256(json.dumps(parts,separators=(',',':')).encode()).hexdigest()[:24]


def parse_bios_tree(data, commit, requirements):
    """Only known, scoped requirements with a declared hash; exclude keys/games."""
    if not re.fullmatch('[0-9a-f]{40}',str(commit)) or not isinstance(data,dict) or data.get('truncated'):
        raise ValueError('incomplete BIOS source tree')
    entries=data.get('tree')
    if not isinstance(entries,list) or len(entries)>20000:
        raise ValueError('BIOS source tree count exceeded')
    candidates={}
    for requirement in requirements:
        platform=requirement.get('platform');prefix=_PREFIXES.get(platform)
        if not prefix or not requirement.get('fileHashes') or not requirement.get('expectedPath'):
            continue
        expected=PurePosixPath(requirement['expectedPath']).name
        for row in entries:
            if not isinstance(row,dict):raise ValueError('invalid BIOS tree entry')
            path=row.get('path','');size=row.get('size')
            if row.get('type')!='blob' or not _safe_path(path) or not path.startswith(prefix):
                continue
            if PurePosixPath(path).name.casefold()!=expected.casefold():
                continue
            if not isinstance(size,int) or isinstance(size,bool) or not 0<size<=16*1024*1024:
                continue
            # Only these exact expected names, never prod.keys/title.keys,
            # executables, source archives or a complete repository ZIP.
            if path.casefold().endswith(('.keys','.pem','.exe','.sh','.zip','.7z','.rar')):
                continue
            cid=_id('fatbear',commit,path)
            candidate=candidates.setdefault(cid,{'id':cid,'sourceId':'fatbear','platform':platform,
                'url':'https://raw.githubusercontent.com/'+_REPO+'/'+commit+'/bios/'+quote(path,safe='/'),
                'repositoryRevision':commit,'repositoryObjectId':row.get('sha'),
                'path':path,'filename':PurePosixPath(path).name,'sizeBytes':size,
                'sizeProvenance':'repository_tree','representation':'raw_file','requirementIds':[],
                'verified':False,'metadataUrl':'https://github.com/'+_REPO+'/tree/'+commit+'/bios'})
            if requirement['id'] not in candidate['requirementIds']:
                candidate['requirementIds'].append(requirement['id'])
    return list(candidates.values())


def refresh_bios(fetch, requirements):
    head=json.loads(fetch('https://api.github.com/repos/'+_REPO+'/branches/libretro'))
    if not isinstance(head,dict) or not isinstance(head.get('commit'),dict):raise ValueError('invalid BIOS branch metadata')
    commit=head['commit'].get('sha','')
    if not re.fullmatch('[0-9a-f]{40}',commit):raise ValueError('invalid BIOS revision')
    root=json.loads(fetch('https://api.github.com/repos/'+_REPO+'/git/trees/'+commit))
    if not isinstance(root,dict) or not isinstance(root.get('tree'),list) or not all(isinstance(r,dict) for r in root['tree']):raise ValueError('invalid BIOS root tree')
    bios=next((r for r in root.get('tree',[]) if r.get('path')=='bios' and r.get('type')=='tree'),None)
    if not bios or not re.fullmatch('[0-9a-f]{40}',bios.get('sha','')):
        raise ValueError('BIOS folder absent')
    tree=json.loads(fetch('https://api.github.com/repos/'+_REPO+'/git/trees/'+bios['sha']+'?recursive=1',max_bytes=4*1024*1024))
    candidates=parse_bios_tree(tree,commit,requirements)
    if not candidates:raise ValueError('no scoped BIOS candidate')
    return candidates


def parse_nx_releases(data):
    from app.services import rom_system_assets as system
    if not isinstance(data,list) or len(data)>10:raise ValueError('invalid Switch firmware releases')
    result=[]
    for release in data:
        if release.get('draft') or release.get('prerelease'):continue
        version=release.get('tag_name','')
        if not re.fullmatch(r'\d{1,3}\.\d{1,3}\.\d{1,3}',version):continue
        name='Firmware.'+version+'.zip'
        for asset in release.get('assets',[]):
            url=asset.get('browser_download_url','');size=asset.get('size');digest=asset.get('digest','')
            if (asset.get('name')!=name or url!='https://github.com/THZoria/NX_Firmware/releases/download/'+version+'/'+name
                    or not isinstance(asset.get('id'),int) or isinstance(asset.get('id'),bool) or asset['id']<=0
                    or not isinstance(size,int) or isinstance(size,bool) or not 0<size<=1024**3
                    or not isinstance(digest,str) or not re.fullmatch('sha256:[0-9a-f]{64}',digest)):
                continue
            item=system._record('nx-firmware','switch','emulator_specific',name,
                'Nintendo Switch 1 — firmware '+version,'firmware',version=version,
                expectedPathBase='emulator_firmware_import',acquisition='remote_archive',
                downloadUrl=url,sizeBytes=size,sizeProvenance='github_release_asset',
                representation='zip_archive',releaseAssetId=asset.get('id'),
                sourcePublishedAt=release.get('published_at'),sourceUpdatedAt=asset.get('updated_at'),fileUploadedAt=asset.get('created_at'),
                metadataUrl='https://github.com/THZoria/NX_Firmware/releases/tag/'+version,
                fileHashes=[{'algorithm':'sha256','value':digest.split(':',1)[1],'scope':'archive',
                             'provenance':'github_release_asset_digest','verified':False}],
                note='Archive Switch 1 uniquement. Vérifier SHA-256 puis structure/version avec l’adaptateur choisi ; aucune compatibilité Switch 2 déduite.')
            result.append(item)
    if not result:raise ValueError('no firmware release with scoped checksum')
    return result


def retrobios_candidates(database,commit,requirements):
    """Join published hashes to exact repository files, never by filename alone."""
    if not re.fullmatch('[0-9a-f]{40}',str(commit)):raise ValueError('invalid RetroBIOS revision')
    from app.services.bios_metadata_sources import database_index
    index=database_index(database);result={}
    for item in requirements:
        if item.get('contentType') not in {'bios','firmware'} or not item.get('expectedPath'):continue
        expected=_valid_hashes(item)
        scope='archive' if item.get('archivePolicy',{}).get('preserveContainer') else 'file'
        sha=next((h['value'] for h in expected if h['algorithm']=='sha256' and h['scope']==scope),None)
        if not sha:continue
        for entry in index.get(('sha256',sha),[]):
            path=entry.get('path','');size=entry.get('size')
            if not _safe_path(path) or not path.startswith('bios/') or type(size) is not int or not 0<size<=32*1024*1024:continue
            if item.get('sizeBytes')!=size:continue
            # All hashes on a requirement describe this same joined file.
            if any(str(entry.get(h['algorithm'],'')).lower()!=h['value'] for h in expected if h['scope']==scope):continue
            tail=path.removeprefix('bios/');url='https://raw.githubusercontent.com/Abdess/retrobios/'+commit+'/bios/'+quote(tail,safe='/')
            if not allowed_download(url,'retrobios',item['platform']):continue
            cid=_id('retrobios',commit,tail,item['platform'])
            c=result.setdefault(cid,{'id':cid,'sourceId':'retrobios','platform':item['platform'],'url':url,
                'path':tail,'filename':PurePosixPath(tail).name,'sizeBytes':size,'sizeProvenance':'hash_matched_metadata_database',
                'repositoryRevision':commit,'representation':'zip_archive' if scope=='archive' else 'raw_file','payloadHashScope':scope,'requirementIds':[],
                'expectedSha256':sha,'verified':False,'metadataUrl':'https://github.com/Abdess/retrobios/tree/'+commit+'/bios',
                'binaryLicense':'not_covered_by_metadata_license'})
            if item['id'] not in c['requirementIds']:c['requirementIds'].append(item['id'])
    return list(result.values())


def allowed_download(url, source_id, platform):
    # 0.1.375 (GSH-ROM-95): Sony's PS3 update servers are HTTP-only; only the pinned exact
    # URLs pass, and their candidates always carry the pinned SHA-256 (ps3_firmware).
    if source_id=='sony-ps3-update':
        from app.services import ps3_firmware
        return platform=='ps3' and isinstance(url,str) and ps3_firmware.allowed(url)
    try:
        p=urlsplit(url)
        if (p.scheme!='https' or p.username is not None or p.password is not None or p.port not in (None,443)
                or p.query or p.fragment or any(ord(c)<33 or ord(c)==127 for c in url)):
            return False
        if source_id=='fatbear':
            prefix='/'+_REPO+'/'
            if p.hostname!='raw.githubusercontent.com' or not p.path.startswith(prefix):return False
            tail=p.path[len(prefix):];revision,sep,path=tail.partition('/bios/')
            return bool(sep and re.fullmatch('[0-9a-f]{40}',revision) and _safe_path(unquote(path))
                        and not unquote(path).casefold().endswith(('.keys','.pem','.exe','.sh','.zip','.rar','.7z'))
                        and platform in _PREFIXES and unquote(path).startswith(_PREFIXES[platform]))
        if source_id=='retrobios':
            prefix='/Abdess/retrobios/'
            if p.hostname!='raw.githubusercontent.com' or not p.path.startswith(prefix):return False
            revision,sep,path=p.path[len(prefix):].partition('/bios/')
            safe=bool(sep and re.fullmatch('[0-9a-f]{40}',revision) and _safe_path(unquote(path))
                and isinstance(platform,str) and platform!='switch2')
            if not safe:return False
            decoded=unquote(path)
            # 0.1.329 (GSH-ROM-71): the repository keeps alternative sets as
            # .variants/<set>.zip.<8 hex>; they are archives like any other ZIP.
            if decoded.casefold().endswith('.zip') or re.search(r'/\.variants/[^/]+\.zip\.[0-9a-f]{8}$',decoded):
                from app.services.rom_reference_profiles import archive_reference_allowed
                return archive_reference_allowed(decoded,revision,platform)
            return not decoded.casefold().endswith(('.keys','.key','.pem','.exe','.sh','.py','.rar','.7z','.json','.yml','.md'))
        if source_id=='nx-firmware':
            return bool(platform=='switch' and p.hostname=='github.com'
                        and re.fullmatch(r'/THZoria/NX_Firmware/releases/download/(\d{1,3}\.\d{1,3}\.\d{1,3})/Firmware\.\1\.zip',p.path))
        if source_id=='prodkeys':
            return bool(platform=='switch' and p.hostname=='prodkeys.io' and
                        re.fullmatch(r'/wp-content/uploads/\d{4}/\d{2}/[A-Za-z0-9_.%+()-]+\.(?:zip|7z)',p.path,re.I))
        return False
    except (ValueError,TypeError):return False


def validate_candidates(source_id, candidates):
    if not isinstance(candidates,list) or len(candidates)>(4096 if source_id=='retrobios' else 256):raise ValueError('invalid system candidate count')
    if source_id=='retrobios':
        ids=set()
        for c in candidates:
            path=c.get('path') if isinstance(c,dict) else None
            if (not isinstance(c,dict) or c.get('sourceId')!='retrobios' or not _safe_path(path)
                or c.get('id') in ids or c.get('id')!=_id('retrobios',c.get('repositoryRevision'),path,c.get('platform'))
                or not allowed_download(c.get('url',''),'retrobios',c.get('platform'))
                or c['url']!='https://raw.githubusercontent.com/Abdess/retrobios/'+str(c.get('repositoryRevision'))+'/bios/'+quote(path,safe='/')
                or c.get('filename')!=PurePosixPath(path).name
                or not re.fullmatch('[0-9a-f]{64}',str(c.get('expectedSha256','')))
                or type(c.get('sizeBytes')) is not int or not 0<c['sizeBytes']<=32*1024*1024
                or not isinstance(c.get('requirementIds'),list) or not 0<len(c['requirementIds'])<=128
                or len(set(c['requirementIds']))!=len(c['requirementIds'])
                or not all(isinstance(r,str) and re.fullmatch('sys:[0-9a-f]{24}',r) for r in c['requirementIds'])):
                raise ValueError('invalid RetroBIOS acquisition candidate')
            ids.add(c['id'])
        return
    ids=set()
    for candidate in candidates:
        if (not isinstance(candidate,dict) or candidate.get('sourceId')!=source_id
                or not isinstance(candidate.get('id'),str) or candidate['id'] in ids
                or not allowed_download(candidate.get('url',''),source_id,candidate.get('platform'))
                or not isinstance(candidate.get('requirementIds'),list) or not candidate['requirementIds']
                or len(candidate['requirementIds'])>128
                or not all(isinstance(r,str) and re.fullmatch('sys:[0-9a-f]{24}',r) for r in candidate['requirementIds'])
                or len(set(candidate['requirementIds']))!=len(candidate['requirementIds'])):
            raise ValueError('invalid system candidate')
        if (not _safe_path(candidate.get('path'))
                or candidate.get('filename')!=PurePosixPath(candidate['path']).name
                or not re.fullmatch('[0-9a-f]{40}',str(candidate.get('repositoryObjectId','')))
                or candidate['id']!=_id('fatbear',candidate.get('repositoryRevision'),candidate['path'])
                or candidate['url']!='https://raw.githubusercontent.com/'+_REPO+'/'+str(candidate.get('repositoryRevision'))+'/bios/'+quote(candidate['path'],safe='/')
                or not isinstance(candidate.get('sizeBytes'),int) or isinstance(candidate.get('sizeBytes'),bool)
                or not 0<candidate['sizeBytes']<=16*1024*1024):
            raise ValueError('invalid BIOS candidate identity')
        ids.add(candidate['id'])


def candidate_index():
    from app.services import rom_system_assets as system
    index={}
    for source_id in ('fatbear','retrobios','libretro-reference'):
        try:snap=system._snapshot(system._source(source_id))
        except KeyError:continue
        for candidate in snap.get('candidates',[]):
            for requirement_id in candidate['requirementIds']:
                index.setdefault(requirement_id,[]).append(candidate)
    return index


def _valid_hashes(item):
    hashes=[]
    for value in item.get('fileHashes',[]):
        if (value.get('scope') in ('file','archive') and value.get('algorithm') in ('md5','sha256')
                and re.fullmatch('[0-9a-f]{'+('32' if value['algorithm']=='md5' else '64')+'}',value.get('value',''))):
            hashes.append(copy.deepcopy(value))
    return hashes


def _raw_candidates_for(item, index):
    from app.services.system_asset_versions import metadata
    result=_candidates_for(item,index)
    for candidate in result:
        if candidate.get('sourceId')=='prodkeys':
            ref=next((r for r in item.get('referenceDownloads',[]) if r.get('url')==candidate.get('url')), {})
            candidate.update({k:copy.deepcopy(ref.get(k)) for k in ('assetVersion','assetDates')})
            if not candidate.get('assetVersion'):
                candidate.update(metadata({'platform':item['platform'],'contentType':item['contentType'],'version':candidate.get('filenameVersion'),'versionConflict':candidate.get('versionConflict')}))
        else:candidate.update(metadata(item))
        from app.services.system_archive_evidence import annotate
        annotate(candidate)
    return result


def _candidates_for(item, index):
    from app.services.rom_certification import is_system_item,system_candidate
    if is_system_item(item):return system_candidate(item)
    if item.get('sourceId') == 'prodkeys' and item.get('contentType') == 'decryption_keys':
        result=[]
        for ref in item.get('referenceDownloads', [])[:40]:
            if not isinstance(ref,dict) or not allowed_download(ref.get('url',''),'prodkeys',item['platform']):continue
            if 'keys' not in str(ref.get('filename','')).casefold() or 'firmware' in str(ref.get('filename','')).casefold():continue
            result.append({'id':_id('prodkeys',item['id'],ref['url']), 'sourceId':'prodkeys',
                'requirementSourceId':'prodkeys','platform':'switch','url':ref['url'],
                'filename':ref['filename'],'representation':'keyfile_archive',
                'sizeBytes':None,'expectedFileHashes':[],'verified':False,
                'declaredVersion':item.get('declaredVersion'),'filenameVersion':ref.get('filenameVersion'),
                'versionConflict':bool(ref.get('versionConflict')),'archiveInspectionRequired':True,
                'payloadVerificationRequired':True,'emulatorCompatibilityVerified':False,
                'automaticInstallSupported':False,'availability':'referenced',
                'redirectPolicy':{'allowedHosts':['prodkeys.io'],'httpsOnly':True,'forwardCredentials':False}})
        return list({c['url']:c for c in result}.values())[:20]
    hashes=_valid_hashes(item)
    if not hashes or item.get('contentType')=='decryption_keys':return []
    result=[]
    for raw in index.get(item['id'],[]):
        if raw['platform']!=item['platform'] or not allowed_download(raw['url'],raw['sourceId'],item['platform']):continue
        expected=PurePosixPath(item.get('expectedPath') or '').name
        if not expected:continue
        if raw['sourceId']=='fatbear' and expected.casefold()!=raw['filename'].casefold():continue
        if raw['sourceId']=='retrobios' and not any(h['algorithm']=='sha256' and h['value']==raw['expectedSha256'] for h in hashes):continue
        candidate=copy.deepcopy(raw)
        scope='archive' if item.get('archivePolicy',{}).get('preserveContainer') else 'file'
        candidate.update(expectedFileHashes=[h for h in hashes if h['scope']==scope],
                         payloadHashScope=scope,archivePolicy=item.get('archivePolicy'),
                         expectedPath=item['expectedPath'],requirementSourceId=item['sourceId'])
        if candidate['expectedFileHashes']:result.append(candidate)
    if item.get('sourceId')=='nx-firmware' and allowed_download(item.get('downloadUrl',''),'nx-firmware',item['platform']):
        result.append({'id':_id('nx-firmware',item.get('releaseAssetId'),item['version']),
            'sourceId':'nx-firmware','platform':'switch','url':item['downloadUrl'],
            'filename':item['expectedPath'],'sizeBytes':item['sizeBytes'],
            'sizeProvenance':item.get('sizeProvenance'),'representation':'zip_archive',
            'version':item['version'],'expectedFileHashes':hashes,'verified':False,
            'requirementSourceId':item['sourceId']})
    from app.services import ps3_firmware
    result.extend(c for c in ps3_firmware.candidates(item,hashes) if allowed_download(c['url'],c['sourceId'],item['platform']))
    for candidate in result:
        if candidate['sourceId']=='sony-ps3-update':
            policy={'allowedHosts':list(ps3_firmware.HOSTS),'httpsOnly':False,'forwardCredentials':False,
                    'followRedirects':False,'integrityRequired':'sha256'}
        else:
            policy={'allowedHosts':['raw.githubusercontent.com'] if candidate['sourceId'] in {'fatbear','retrobios'} else ['github.com','release-assets.githubusercontent.com','objects.githubusercontent.com'],
                    'httpsOnly':True,'forwardCredentials':False}
        candidate.update(payloadVerificationRequired=True,emulatorCompatibilityVerified=False,
                         automaticInstallSupported=False,availability='referenced',redirectPolicy=policy)
    # Exact URLs are one payload, even if a malformed registry repeats its entry.
    return list({c['url']:c for c in result}.values())[:20]


def candidates_for(item,index):
    from app.services.link_health import artifacts as filter_links
    return filter_links(_raw_candidates_for(item,index))


def download_unit(requirement_id, system_revision='', platform='', emulator='', source_id='', candidate_id='', *, emulator_version='', adapter_id='', packaging=''):
    from app.services import rom_system_assets as system
    item,revision=system.requirement_by_id(requirement_id,include_downloads=True)
    page={'systemCatalogRevision':revision}
    if system_revision and system_revision!=page['systemCatalogRevision']:raise ContextMismatch('system_catalog_revision_mismatch',page['systemCatalogRevision'])
    if platform and platform!=item['platform']:raise ContextMismatch('system_platform_mismatch')
    from app.services.rom_context_vocabulary import emulator_id
    emulator=emulator_id(emulator)
    if emulator and not system.emulator_matches(item,emulator,for_context=True):raise ContextMismatch('system_emulator_mismatch')
    candidates=candidates_for(item,candidate_index())
    if source_id and not any(c['sourceId']==source_id for c in candidates):raise ContextMismatch('system_source_mismatch')
    if source_id:candidates=[c for c in candidates if c['sourceId']==source_id]
    if candidate_id:
        candidates=[c for c in candidates if c['id']==candidate_id]
        if not candidates:raise ContextMismatch('system_candidate_mismatch')
    from app.services.link_health import artifacts as filter_links
    candidates=filter_links(candidates)
    if not candidates:raise ContextMismatch('system_acquisition_unavailable',page['systemCatalogRevision'])
    payload={'schema':'gamesourcehub-rom-system-download-v1','domain':'rom-system',
        'contractVersion':1,'allowed':False,'retryable':False,'blockers':install_blockers(bool(candidates)), 'requirementId':requirement_id,'platform':item['platform'],
        'emulator':item['emulator'],'core':item.get('core'),
        'requirementSourceId':item['sourceId'],'contentType':item['contentType'],
        'systemAssetVersionContractVersion':1,'assetVersion':item.get('assetVersion'),'assetDates':item.get('assetDates',{}),
        'systemCatalogRevision':page['systemCatalogRevision'],'candidates':candidates,
        'candidateCount':len(candidates),'downloadConsentRequired':True,
        'payloadVerificationRequired':True,'startsDownloads':False,'providesBinaryFiles':False,
        'acquisitionContractVersion':1,
        'acquisitionAllowed':True,'downloadAllowed':True,'acquisitionAuthorizationBasis':'provider_authority',
        'acquisitionBlockers':[],'clientVerificationBeforeImportRequired':True,
        'supportsSystemAssetInstall':True,'certifiedInstallSupported':True,'supportsReadinessCertification':False,
        'installSupportMeaning':'protocol_support_requires_client_adapter_and_payload_validation',
        'verification':{'rejectMismatchingHash':True,'rejectUnexpectedSize':True,
                        'validateArchivePaths':True,'verifyEmulatorVersionAndRegion':True,
                        'preserveExistingFiles':True}}
    from app.services.provider_certification import certificate
    payload.update(certificate())
    from app.services.provider_certification import system_authorization
    payload['authorization']=system_authorization()
    payload['installationAuthorization']=True
    payload['authorizationBlockers']=[]
    payload['blockersMeaning']='technical_preparation_not_provider_permission'
    payload.update(acquisitionCandidateMeaning='expected_file_metadata_client_verification_required',
                   acquisitionPlanAvailable=True,installationAllowed=False,
                   importProtocol='emulator_firmware_import:rpcs3:v1' if item['platform']=='ps3' else None)
    from app.services.rom_certification import certify_system
    result=certify_system(payload,item,emulator_version=emulator_version,adapter_id=adapter_id,packaging=packaging)
    from app.services.rom_emulator_contracts import import_contract
    result['importContract']=import_contract(item,emulator=emulator or item['emulator'],emulator_version=emulator_version,adapter_id=adapter_id,packaging=packaging)
    result['requestedEmulator']=emulator or item['emulator']
    result['emulatorBindingVerified']=False
    result['installationAllowed']=bool(result['allowed'])
    result['preparation']={'contractVersion':1,'executionOwner':'romdeck',
        'action':'download_stage_verify_then_client_import','providerAuthorized':True,
        'acquisitionAllowed':True,'serverPayloadCertificationRequired':False,
        'serverRuntimeCertificationRequired':False,'clientPayloadVerificationRequired':True,
        'clientRuntimeValidationRequired':True,'candidateIds':[c['id'] for c in candidates],
        'importContract':result['importContract'],'preserveExistingFiles':True,
        'steps':['choose_candidate','consent','download_to_staging','verify_size_and_published_hashes',
                 'inspect_archive_or_key_format','resolve_installed_adapter_destination',
                 'import_without_overwrite','validate_in_emulator'],
        'readyMustBeComputedLocally':True,'startsDownloads':False}
    return result


def install_blockers(has_candidates=False):
    values=[('client_adapter_import_required','Le téléchargement est autorisé ; l’import requiert l’adaptateur et la validation du client.'),
            ('payload_not_verified','Les octets, la taille et le SHA-256 ne sont pas certifiés.'),
            ('emulator_compatibility_not_verified','La compatibilité de cet adaptateur/version reste à vérifier.')]
    if not has_candidates:values.insert(0,('payload_unavailable','Aucun candidat de fichier disponible pour ce besoin.'))
    return [{'code':code,'owner':'gamesourcehub','detail':detail,'retryable':False} for code,detail in values]


def refusal(code,requirement_id,revision=None):
    refresh=code in ('system_catalog_revision_mismatch','system_candidate_mismatch')
    from app.services.provider_certification import certificate,system_authorization
    return {'schema':'gamesourcehub-rom-system-download-v1','contractVersion':1,'domain':'rom-system',
            **certificate(),'authorization':system_authorization(),'authorizationBlockers':[],
            'blockersMeaning':'technical_context_or_file_availability_not_provider_permission',
            'allowed':False,'acquisitionAllowed':False,'downloadAllowed':False,'requirementId':requirement_id,'systemCatalogRevision':revision,
            'code':code,'retryable':False,'refreshRequired':refresh,
            'blockers':[{'code':code,'owner':'gamesourcehub','detail':'Le contexte doit être actualisé.' if refresh else 'Aucune acquisition disponible dans ce contexte.','retryable':False}]+(install_blockers(False) if code=='system_acquisition_unavailable' else []),
            'supportsSystemAssetInstall':False,'supportsReadinessCertification':False,
            'detail':'Récupération non disponible pour ce contexte exact ; aucun fichier sélectionné.'}
