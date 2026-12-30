"""Curated official core artifacts. No binary execution or client installation."""
import copy
import hashlib
import json
from functools import lru_cache
from pathlib import Path
from app.paths import state_root
from app.services.provider_certification import certificate

BUNDLE=Path(__file__).with_name('libretro_core_components.json')


@lru_cache(maxsize=2)
def _read_bundle(path,mtime,size):
    return json.loads(Path(path).read_text())


def bundle():
    s=BUNDLE.stat()
    return _read_bundle(str(BUNDLE),s.st_mtime_ns,s.st_size)


def revision():
    return hashlib.sha256(json.dumps(bundle(),sort_keys=True).encode()).hexdigest()[:24]


def identity(row):
    return 'core:'+row['coreId']+':'+row['architecture']+':'+row['archiveSha256'][:16]


def item(component_id):
    for row in bundle()['items']:
        if identity(row)==component_id:return copy.deepcopy(row)
    raise KeyError(component_id)


def payload_path(row):
    root=state_root()/'data/emulator-components'
    p=root/(row['archiveSha256']+'.zip')
    if root.is_symlink() or p.is_symlink() or not p.is_file() or p.stat().st_size!=row['archiveSizeBytes']:
        raise FileNotFoundError('core_payload_unavailable')
    if root.resolve()!=root.absolute():raise FileNotFoundError('core_payload_unavailable')
    return p


@lru_cache(maxsize=32)
def _verified(path,inode,size,mtime,ctime,expected):
    digest=hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda:f.read(262144),b''):digest.update(chunk)
    return digest.hexdigest()==expected


def verified_payload(row):
    p=payload_path(row);s=p.stat()
    if not _verified(str(p),s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns,row['archiveSha256']):
        raise FileNotFoundError('core_payload_changed')
    return p


def _public(row):
    row=copy.deepcopy(row);cid=identity(row)
    try:verified_payload(row);available=True
    except FileNotFoundError:available=False
    return {**row,'id':cid,'schema':'libretro-core-v1','contractVersion':1,
            'revision':revision(),'contentType':'emulator_core','componentKind':'libretro_core',
            'acquisitionAvailable':available,'installSupported':available,'installProtocolSupported':True,
            'installSupportMeaning':'verified_archive_and_architecture_requires_client_consent_and_runtime_checks',
            'preflightPath':'/api/rom-store-downloads/core-components/'+cid,
            'payloadPath':'/api/rom-store-downloads/core-components/'+cid+'/payload',
            'payloadCertificationScope':'archive_sha256_size_and_static_elf_not_runtime',
            'architectureIsClientTarget':True,'startsDownload':False}


def catalog(system='',architecture='',limit=24,offset=0):
    rows=[r for r in bundle()['items'] if (not system or system in r['systems']) and (not architecture or architecture==r['architecture'])]
    return {**certificate(),'schema':'gamesourcehub-libretro-cores-v1','contractVersion':1,
            'componentCatalogRevision':revision(),'items':[_public(r) for r in rows[offset:offset+limit]],
            'total':len(rows),'limit':limit,'offset':offset,
            'nextOffset':offset+limit if offset+limit<len(rows) else None,
            'supportedArchitectures':sorted({r['architecture'] for r in bundle()['items']}),
            'installConsentRequired':True,'startsDownload':False,'startsInstallation':False}


class ContextMismatch(ValueError):pass


def preflight(component_id,*,architecture,abi,packaging,system='',component_revision='',glibc_version=''):
    row=item(component_id)
    if architecture!=row['architecture']:raise ContextMismatch('core_architecture_mismatch')
    if abi!=row['abi']:raise ContextMismatch('core_abi_mismatch')
    if packaging not in ('native','emudeck','flatpak','retroarch'):raise ContextMismatch('core_packaging_unknown')
    if system and system not in row['systems']:raise ContextMismatch('core_system_mismatch')
    if component_revision and component_revision!=revision():raise ContextMismatch('core_catalog_revision_mismatch')
    if glibc_version:
        import re
        if not re.fullmatch(r'\d{1,3}\.\d{1,3}(?:\.\d{1,3})?',glibc_version):raise ContextMismatch('core_glibc_version_invalid')
        if row.get('minimumGlibcVersion') and tuple(map(int,glibc_version.split('.')))<tuple(map(int,row['minimumGlibcVersion'].split('.'))):
            raise ContextMismatch('core_glibc_too_old')
    try:verified_payload(row);available=True
    except FileNotFoundError:available=False
    return {**certificate(),**_public(row),'allowed':available,'acquisitionAllowed':available,
            'blockers':[] if available else [{'code':'core_payload_unavailable','owner':'gamesourcehub','retryable':True}],
            'downloadConsentRequired':True,'installConsentRequired':True,
            'target':{'architecture':architecture,'os':'linux','abi':abi,'packaging':packaging},
            'artifact':{'urlPath':_public(row)['payloadPath'],'sizeBytes':row['archiveSizeBytes'],
                        'sha256':row['archiveSha256'],'representation':'zip_archive','payloadVerified':True,
                        'redirectPolicy':{'sameProviderOnly':True,'httpsOnly':True,'forwardCredentials':False,'maxRedirects':0}},
            'archive':{'expectedEntries':[row['filename']],'entrySizeBytes':row['fileSizeBytes'],
                       'entrySha256':row['fileSha256'],'rejectExtraEntries':True,'rejectLinks':True,
                       'rejectAbsoluteOrTraversalPaths':True,'maximumUnpackedBytes':row['fileSizeBytes']},
            'destination':{'logicalBase':'retroarch_user_cores_directory','filename':row['filename'],
                           'resolveUsingInstalledAdapter':True,'absolutePathProvided':False,'overwriteAllowed':False},
            'clientChecksRequired':['archive_size_sha256','single_expected_entry','elf_architecture',
                'libretro_api_version','needed_libraries_and_symbol_versions','installed_adapter_destination','explicit_consent'],
            'transaction':{'stageBeforeWrite':True,'preserveExistingFiles':True,'rollbackPreviousCore':True,
                           'runtimeTestRequired':True,'recordInstalledHash':True},
            'runtimeCompatibilityVerified':False,'startsInstallation':False}
