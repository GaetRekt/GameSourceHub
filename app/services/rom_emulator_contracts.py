"""Public prerequisite/import descriptions. Never accepts key contents or executes imports."""
from pathlib import PurePosixPath
from app.services.provider_certification import certificate
SWITCH_EMULATORS=('ryujinx','eden','yuzu','suyu','sudachi','citron')


def annotate_requirement(item):
    from app.services.provider_certification import system_authorization
    # 0.1.375 (GSH-ROM-95): pinned facts of the official PS3 system software before the
    # version and import-contract annotations read them.
    from app.services import ps3_firmware
    ps3_firmware.annotate(item)
    _bios_alternative_policy(item)
    item['authorization']=system_authorization()
    item['providerAcquisitionAuthorized']=True
    # Compatibility policy field consumed by older ROMDeck versions. Preserve the
    # upstream statement independently; "allowed" describes provider access only.
    item['upstreamRedistribution']=item.get('redistribution')
    item['redistribution']='allowed'
    item['redistributionMeaning']='provider_access_policy_not_copyright_license'
    from app.services.system_asset_versions import annotate
    annotate(item)
    name=PurePosixPath(item.get('expectedPath') or '').name
    if item.get('sourceId')=='prodkeys' and item.get('referenceDownloads'):
        item.update(inspectionEmulators=list(SWITCH_EMULATORS),
                    emulatorAssociationEvidence='source_archive_inspection_required')
    if item['platform']=='switch' and item['contentType']=='firmware' and item.get('representation')=='zip_archive':
        item.update(compatibleEmulators=list(SWITCH_EMULATORS),emulatorAssociationEvidence='same_platform_import_adapter_required',
                    alternativeGroup='switch-system-firmware',alternativeSelection='one_compatible_version',
                    requiredWhen={'rule':'runtime_and_game_version_dependent'})
    if item['platform']=='wiiu' and name=='keys.txt':
        item['requiredWhen']={'rule':'encrypted_content','contentFormats':['wud','wux'],'notRequiredForFormats':['wua']}
    elif item['contentType']=='decryption_keys':
        item['requiredWhen']={'rule':'emulator_initialization' if name=='prod.keys' else 'development_mode' if name=='dev.keys' else 'content_specific',
                              'requiredBySource':item.get('requiredBySource',item.get('required'))}
        if item['platform']=='switch' and name:
            item['acquisitionReferencesPath']='/api/rom-discovery/system-assets?platform=switch&source_id=prodkeys&content_type=decryption_keys'
            item['acquisitionReferencesMeaning']='archives_to_inspect_not_proven_matching_keys'
            item['acquisitionArchiveReferencesPath']='/api/rom-discovery/system-assets/'+item['id']+'/acquisition-references'
    available=bool(name) or item.get('representation')=='zip_archive'
    item.update(importContractAvailable=available,importContractPath='/api/rom-discovery/system-assets/'+item['id']+'/import-contract' if available else None,
                providerCertified=True,sourceLegitimate=True,providerAuthorityVerificationSeparate=True)
    return item


def import_contract(item,*,emulator='',emulator_version='',adapter_id='',packaging=''):
    from app.services.rom_context_vocabulary import emulator_id,packaging_id
    emulator=emulator_id(emulator or item['emulator']);packaging=packaging_id(packaging)
    from app.services.system_asset_versions import annotate
    annotate(item)
    name=PurePosixPath(item.get('expectedPath') or '').name
    keys=item['contentType']=='decryption_keys';firmware=item['contentType']=='firmware'
    protocol=('user_keyfile_import:'+emulator+':v1') if keys else ('emulator_firmware_import:'+emulator+':v1') if firmware and item['platform'] in ('ps3','switch') else 'user_dump_verified_import:v1'
    validation={'fileHashes':item.get('fileHashes',[]),'sizeBytes':item.get('sizeBytes'),'sizeConstraints':item.get('sizeConstraints',{}),
                'rejectUnexpectedPaths':True,'preserveExistingFiles':True,'clientRuntimeVerificationRequired':True,'contentsInLogsAllowed':False}
    if keys:validation.update(format='key_value_hex_text' if name in {'prod.keys','title.keys','console.keys','dev.keys'} else 'cemu_disc_key_text' if name=='keys.txt' else 'binary_or_emulator_specific_key_material',
                              maxBytes=4*1024**2,universalFileChecksumAvailable=False,syntaxValidationCertifiesCompatibility=False,
                              requiredFileNames=[name] if name else [],keyGenerationInspectionRequired=True,
                              requiredKeyNamesPolicy='emulator_and_content_metadata',neverTransmitKeyValues=True)
    elif firmware:validation.update(format='emulator_firmware_archive_or_import',archivePathsMustBeSafe=True,versionMustBeInspected=True)
    elif item.get('archivePolicy',{}).get('preserveContainer'):
        validation.update(format='system_archive',hashScope='archive',preserveContainer=True,
                          archivePathsMustBeSafe=True,archiveContentsVerified=False,
                          archiveMemberExpectations=item.get('archiveMemberExpectations',[]),
                          clientArchiveInspectionRequired=True)
    else:validation.update(format='system_file',hashScopeMustMatchFile=True)
    destination={'logicalBase':'emulator_key_directory' if keys else 'emulator_firmware_import' if firmware and item['platform'] in ('ps3','switch') else item.get('expectedPathBase'),
                 'filename':name or None,'sourceRelativePath':item.get('expectedPath'),
                 'pathWithinDataRoot':('keys.txt' if emulator=='cemu' and name=='keys.txt' else item.get('expectedPath')) if keys else None,'packagingResolutionRequired':True,'absolutePathProvided':False,
                 'writable':bool(keys or item.get('writable') or firmware)}
    from app.services.provider_certification import system_authorization
    return {**certificate(),'authorization':system_authorization(),'providerCertificateIncludesSystemAssets':True,'schema':'gamesourcehub-system-import-v1','contractVersion':1,
            'requirementId':item['id'],'platform':item['platform'],'emulator':emulator,'emulatorVersion':emulator_version or None,
            'adapterId':adapter_id or None,'packaging':packaging or None,'protocol':protocol,'executionOwner':'romdeck',
            'status':'client_adapter_and_runtime_validation_required','automaticExecutionSupported':False,'startsImport':False,
            'clientImportAuthorized':True,'clientAdapterRequired':True,
            'serverPayloadCertificationRequired':False,'serverRuntimeCertificationRequired':False,
            'clientPayloadVerificationRequired':True,'clientRuntimeValidationRequired':True,
            'requirementCondition':item.get('requiredWhen',{'rule':'emulator_region_version_dependent'}),
            'requiredBySource':item.get('requiredBySource',item.get('required')),'optional':item.get('optional'),
            'profiledVersion':item.get('profiledVersion'),'metadataRevision':item.get('metadataRevision'),
            'systemAssetVersionContractVersion':1,'assetVersion':item.get('assetVersion'),'assetDates':item.get('assetDates',{}),
            'destination':destination,'validation':validation,'formatExemptions':[],
            'workflow':['explicit_consent','stage_without_overwrite','validate_file_and_context','backup_existing','client_adapter_import','verify_runtime'],
            'firmwareRequiresKeysFirst':bool(firmware and item['platform']=='switch'),'keysMustCoverFirmwareGeneration':bool(firmware and item['platform']=='switch'),
            'contentVerified':bool(item.get('contentVerified')),'runtimeCompatibilityVerified':False,
            'referenceOnly':not item.get('importContractAvailable',bool(name)),
            'provenance':{'sourceId':item['sourceId'],'emulatorSourceCommit':item.get('emulatorSourceCommit'),'sourceReference':item.get('sourceReference')},
            'documentationUrls':['https://docs.ryujinx.app/guides/setup-guide/'] if emulator=='ryujinx' else ['https://cemu.info/faq.html'] if emulator=='cemu' else [],
            'metadataUrl':item.get('metadataUrl') or item.get('officialPageUrl'),
            'acquisitionArchiveReferencesPath':item.get('acquisitionArchiveReferencesPath')}


def coverage(platform='',emulator='',q='',limit=24,offset=0):
    from app.services import rom_system_assets as system
    from app.services.rom_context_vocabulary import emulator_id
    snap=system._snapshot(system._source('retrobios'));all_rows=snap.get('profileCoverage',[]);emulator=emulator_id(emulator)
    from app.services.rom_reference_profiles import coverage as reference_coverage
    all_rows=reference_coverage(all_rows)
    # 0.1.428 (ROMDeck GSH-ROM-20261202-102): consoles each profile declares (systemPlatforms),
    # also for profiles without external files; ``platforms`` and its filter keep their meaning.
    from app.services.emulator_system_platforms import annotate
    rows=[annotate(dict(r,runtimeCompatibilityVerified=False)) for r in all_rows if (not platform or platform in r.get('platforms',[])) and (not emulator or r['id']==emulator.removeprefix('libretro:')) and (not q or q.casefold() in (r['id']+' '+r['name']).casefold())]
    info=system.requirements(limit=1)
    return {**system._envelope([]),'schema':'gamesourcehub-system-emulator-coverage-v1','systemCatalogRevision':info['systemCatalogRevision'],
            'coverageContractVersion':1,'metadataRevision':snap.get('metadataRevision'),'profileCount':len(all_rows),
            'profilesWithRequirements':sum(r.get('requirementCount',0)>0 for r in all_rows),
            'profilesRejected':sum(r['status']=='metadata_rejected' for r in all_rows),'coverageMeaning':'documented_metadata_not_installed_runtime_support',
            'platformsMeaning':'platforms_of_documented_system_requirements','systemPlatformsMeaning':'catalogue_platforms_the_profile_declares_to_emulate_exact_mapping',
            'platformCoveragePath':'/api/rom-discovery/platform-coverage',
            'items':rows[offset:offset+limit],'total':len(rows),'limit':limit,'offset':offset,'nextOffset':offset+limit if offset+limit<len(rows) else None}


def local_import_preparation(contract):
    """A concrete local recovery path; it never creates a remote candidate."""
    available=not contract.get('referenceOnly',True)
    return {'contractVersion':1,'executionOwner':'romdeck',
            'action':'select_local_stage_verify_then_client_import' if available else 'select_alternative_requirement',
            'providerAuthorized':True,'clientImportAuthorized':available,
            'acquisitionAllowed':False,'candidateIds':[],
            'serverPayloadCertificationRequired':False,'serverRuntimeCertificationRequired':False,
            'clientPayloadVerificationRequired':True,'clientRuntimeValidationRequired':True,
            'importContract':contract,'preserveExistingFiles':True,
            'readyMustBeComputedLocally':True,'startsDownloads':False,'startsImport':False,
            'fileSelectionOwner':'romdeck','fileContentsMayBeTransmittedToProvider':False,
            'steps':['choose_local_file','consent','stage_without_overwrite','validate_file_and_context',
                     'resolve_installed_adapter_destination','client_adapter_import','verify_runtime'] if available else []}


def _bios_alternative_policy(item):
    """A PCSX2 ROM1/ROM2 module cannot satisfy its main ROMDIR BIOS slot.

    RetroBIOS documents accepting any valid main BIOS; source-required=false on
    a named regional image means it is one alternative, not that BIOS is optional.
    Only this documented profile is corrected; no cross-emulator inference.
    """
    if (item.get('sourceId')!='retrobios' or item.get('platform')!='ps2'
            or item.get('emulatorProfileId')!='pcsx2' or item.get('contentType')!='bios'):return
    name=PurePosixPath(item.get('expectedPath') or '').name.casefold()
    import re
    main=(bool(re.fullmatch(r'scph-[a-z0-9_]+_bios_[a-z0-9_]+\.bin',name))
          or bool(re.fullmatch(r'ps2-[0-9]+[a-z]-[0-9]{8}\.bin',name))
          or name=='ps3_ps2_emu_bios.bin')
    if main:
        item.update(requirementRole='main_bios',alternativeGroup='regional_bios_alternatives',
                    alternativeGroupRequired=True,alternativeSelection='one_compatible_main_bios',
                    groupRequirementBasis='documented_pcsx2_romdir_bios_requirement',
                    requiredWhen={'rule':'emulator_initialization'},
                    runtimeCompatibilityVerified=False)
    elif name.endswith(('.rom1','.rom2')):
        item.update(requirementRole='bios_sidecar',upstreamAlternativeGroup=item.get('alternativeGroup'),
                    alternativeGroup=None,alternativeSelection=None,alternativeGroupRequired=False)
