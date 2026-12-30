"""Context-bound public archive references for a key-file requirement. No payload I/O."""
from pathlib import PurePosixPath
from urllib.parse import urlencode
import copy
from app.services import rom_system_assets as system
from app.services.rom_system_acquisition import candidates_for,ContextMismatch
from app.services.provider_certification import certificate,system_authorization


def describe(item, revision, contract):
    expected=PurePosixPath(item.get('expectedPath') or '').name
    applicable=item['platform']=='switch' and item['contentType']=='decryption_keys' and bool(expected)
    refs={}
    if applicable:
        page=system.requirements(platform='switch',source_id='prodkeys',content_type='decryption_keys',limit=60)
        if page['systemCatalogRevision']!=revision:raise ContextMismatch('system_catalog_revision_mismatch',page['systemCatalogRevision'])
        for row in page['items']:
            for candidate in candidates_for(row,{}):
                # Archive context is source-generic; it must NOT inherit the key-slot's
                # emulator binding, which is unproven before inspecting its members.
                query=urlencode({'platform':'switch','system_revision':revision,'candidate_id':candidate['id']})
                path='/api/rom-store-downloads/system-assets/'+row['id']+'?'+query
                current=refs.setdefault(candidate['url'],{**copy.deepcopy(candidate),'downloadPlanPath':path,
                    'referenceRequirementId':row['id'],'referencePlans':[]})
                current['referencePlans'].append({'requirementId':row['id'],'candidateId':candidate['id'],'path':path})
    query=urlencode({k:v for k,v in {'platform':item['platform'],'emulator':contract['emulator'],
        'emulator_version':contract.get('emulatorVersion'),'adapter_id':contract.get('adapterId'),
        'packaging':contract.get('packaging'),'system_revision':revision}.items() if v})
    groups={}
    for archive in refs.values():
        version=archive.get('filenameVersion')
        group=groups.setdefault(version,{'versionLabel':version,'labelMeaning':'source_archive_filename_not_verified_key_generation',
            'archiveIds':[],'canonicalArchiveId':None,'status':'unverified_or_ambiguous'})
        identity=archive.get('archiveContentId') or archive['id'];group['archiveIds'].append(identity)
    for group in groups.values():
        group['archiveIds']=list(dict.fromkeys(group['archiveIds']))
        if group['versionLabel'] and len(group['archiveIds'])==1 and group['archiveIds'][0].startswith('system-archive:sha256:'):
            group.update(canonicalArchiveId=group['archiveIds'][0],status='unique_archive_bytes_for_source_version_label')
    return {**certificate(),'schema':'gamesourcehub-system-acquisition-references-v1','contractVersion':1,
        'authorization':system_authorization(),'requirementId':item['id'],'platform':item['platform'],
        'systemCatalogRevision':revision,'emulator':contract['emulator'],'emulatorVersion':contract.get('emulatorVersion'),
        'adapterId':contract.get('adapterId'),'packaging':contract.get('packaging'),
        'status':'archive_inspection_available' if refs else 'no_reference_archives',
        'versionGroups':list(groups.values()),'canonicalSelectionDoesNotCertifyFirmwareCompatibility':True,
        'items':list(refs.values()),'total':len(refs),'deduplication':'exact_archive_url_all_reference_plans_preserved',
        'downloadAllowed':bool(refs),'installationAllowed':False,'contentVerified':False,
        'importContractPath':'/api/rom-discovery/system-assets/'+item['id']+'/import-contract?'+query,
        'requestedMemberNames':[expected] if applicable else [],'requestedMemberPresenceVerified':False,
        'inspection':{'protocol':'gamesourcehub-key-archive-inspection-v1','executionOwner':'romdeck',
            'formats':['zip','7z'],'maxArchiveBytes':16*1024**2,'maxExpandedBytes':32*1024**2,
            'maxMembers':128,'maxCompressionRatio':200,'rejectAbsolutePaths':True,'rejectTraversal':True,
            'rejectSymlinks':True,'encryptedArchiveRequiresUserAction':True,
            'extractOnlyRequestedMembers':True,'duplicateMatchingMembersRequireChoice':True,
            'keyValuesMayBeLoggedOrTransmitted':False,'keyGenerationInspectionRequired':True,
            'universalKeyFileChecksumAvailable':False,'runtimeValidationRequired':True},
        'steps':['choose_archive_and_consent','revalidate_download_plan','bounded_download_to_staging',
                 'verify_declared_archive_hash_if_available','inspect_members_without_bulk_extraction',
                 'select_requested_member','validate_key_format_and_generation_locally','apply_bound_import_contract','validate_runtime'],
        'archiveLabelDoesNotProveKeyGeneration':True,'archiveReferenceIsNotVerifiedKeyFile':True,
        'serverPayloadCertificationRequired':False,'clientPayloadVerificationRequired':True,
        'startsDownload':False,'startsImport':False,'runtimeCompatibilityVerified':False}
