"""Bind advisory requirements to an explicit client context, never certify it."""
import re
from urllib.parse import urlencode
from app.services import rom_system_assets as system
from app.services.rom_context_vocabulary import PACKAGING,emulator_id,packaging_id,known_emulators
from app.services.discovery_errors import SelectionContextMismatch


# 0.1.303: game regions come from DAT labels (``USA``, ``Europe``…) while system
# profiles use slugs (``north-america``, ``europe``, ``world``). The old mapping
# produced ``north america`` (space) and could never match ``north-america``.
_REGION_ALIASES={'usa':'north-america','us':'north-america','north america':'north-america','canada':'north-america',
    'ntsc u':'north-america','america':'north-america','europe':'europe','eu':'europe','uk':'europe','united kingdom':'europe',
    'france':'europe','germany':'europe','spain':'europe','italy':'europe','netherlands':'europe','sweden':'europe',
    'scandinavia':'europe','japan':'japan','jp':'japan','ntsc j':'japan','australia':'oceania','new zealand':'oceania',
    'brazil':'latin-america','latin america':'latin-america','mexico':'latin-america'}


def region_key(value):
    key=' '.join(str(value).casefold().replace('_',' ').replace('-',' ').split())
    return _REGION_ALIASES.get(key,key.replace(' ','-'))


def region_match(game_regions,offered):
    """Return ``exact``/``world``/``False``; ``None`` when either side is unknown."""
    wanted={region_key(v) for v in game_regions};have={region_key(v) for v in offered or []}
    if not wanted or not have:return None
    if wanted&have:return 'exact'
    return 'world' if 'world' in have else False


# Reviewed conditional files: the pinned source loads them only for a narrow case.
# handy lynx/system.cpp:197-238 loads howard.o only for headerless cartridges.
_REVIEWED_CONDITIONS={('handy','howard.o'):'headerless_cartridge_only'}


def documented_condition(requirement):
    profile=str(requirement.get('emulatorProfileId') or requirement.get('emulator') or '').removeprefix('libretro:')
    return requirement.get('requiredWhen') or _REVIEWED_CONDITIONS.get((profile,requirement.get('expectedPath')))


# 0.1.461: the Sony product-code table lives in ``rom_merge`` (also used to clean titles);
# GameCube/Wii game IDs are read only for those two consoles and only inside a tag.
from app.services.rom_merge import SONY_SERIAL_REGIONS as _SONY_SERIAL_REGIONS, CONTENT_ID_REGIONS as _CONTENT_ID_REGIONS

# Four letters then five digits, written « SLUS-01234 », « SLUS_012.34 » (PS2 disc file) or
# « BLES01234 ». The letters before must not be glued to another word (« ESCUS-12345 »).
_SONY_CODE=re.compile(r'(?<![A-Za-z0-9])([A-Za-z]{4})[-_ ]?(\d{3})\.?(\d{2})(?!\d)')
_CONTENT_ID=re.compile(r'(?<![A-Za-z0-9])([UEJHK])P\d{4}-[A-Z]{4}\d{5}_\d{2}-[A-Z0-9]{16}(?![A-Za-z0-9])')
# Nintendo GameCube/Wii disc ID: system letter (G GameCube, R/S Wii, D demo, P promotional),
# two game letters, the region letter, then the two-character publisher code (« GALE01 »).
# Upper case, in a tag, with at least one digit: an all-letter tag like « (SAMPLE) » is a word,
# not an ID, so IDs whose code is all letters stay without a region rather than a guessed one.
_NINTENDO_DISC_ID=re.compile(r'[\[(]([GRSDP][A-Z0-9]{2}([A-Z])[A-Z0-9]{2})[\])]')
_NINTENDO_DISC_REGIONS={'E':'north-america','N':'north-america','J':'japan','K':'korea','Q':'korea','T':'korea',
    'W':'asia',**{c:'europe' for c in 'PDFHILMSUVXYZR'}}
_NINTENDO_DISC_PLATFORMS=('gamecube','wii')


def serial_regions(title, platform=None):
    """Regions named by a disc or download product code in the title, for BIOS region
    matching only: Sony codes (SCUS/SLES/SLPS, BLUS, ULES, NPEB, PCSB…), a PlayStation Store
    content ID, and for GameCube/Wii the bracketed six-character game ID. A bare PS4/PS5
    « CUSA » number names no region."""
    text=str(title or '');found=[]
    def add(region):
        if region and region not in found:found.append(region)
    for match in _SONY_CODE.finditer(text):
        add(_SONY_SERIAL_REGIONS.get(match[1].upper()))
    for match in _CONTENT_ID.finditer(text):
        add(_CONTENT_ID_REGIONS.get(match[1]))
    if platform in _NINTENDO_DISC_PLATFORMS:
        for match in _NINTENDO_DISC_ID.finditer(text):
            if any(c.isdigit() for c in match[1]):add(_NINTENDO_DISC_REGIONS.get(match[2]))
    return found


def optional_reason(requirement):
    """Why a source-optional file does not block launch, from the pinned profile only."""
    if requirement.get('optional') is not True or requirement.get('requiredBySource') is True:return None
    if requirement.get('coveredByRequirementIds'):return 'covered_by_archive_requirement'
    if requirement.get('hleFallback') is True:return 'emulator_internal_hle_fallback'
    if documented_condition(requirement):return 'conditional_on_documented_case'
    if requirement.get('note') or requirement.get('sourceReference'):return 'documented_optional_in_source_profile'
    return 'source_declared_optional'


# 0.1.373 (ROMDeck GSH-ROM-20261123-93): a PC Engine CD system card is the default of the
# core's CD BIOS option (pce_cdbios / pce_fast_cdbios); Mednafen only opens it to boot a CD.
# A HuCard game (pcengine, supergrafx) does not need it.
_HUCARD_PLATFORMS=('pcengine','supergrafx')
_CD_SYSTEM_CARD=re.compile(r'(?:syscard[0-9]u?|gexpress)\.pce',re.I)
_CD_CARD_CONDITION={'rule':'content_subsystem','platform':'pcenginecd','contentFormats':['.cue','.chd','.ccd'],
    'notRequiredForPlatforms':list(_HUCARD_PLATFORMS),'basis':'cd_bios_option_default_hucard_does_not_open_it'}


def hucard_cd_card(platform, requirement):
    """The CD system card asked by a PC Engine core, for a HuCard game: conditional, not required."""
    if platform not in _HUCARD_PLATFORMS or not _CD_SYSTEM_CARD.fullmatch(str(requirement.get('expectedPath') or '').rsplit('/',1)[-1]):
        return requirement
    return dict(requirement,required=None,requiredBySource=False,optional=True,requiredWhen=dict(_CD_CARD_CONDITION),
                requiredBasis='cd_system_card_not_opened_for_hucard')


def drop_generic_duplicates(rows):
    """0.1.373: a core-info declaration (no profile, no region) next to a profiled declaration of
    the same file with the same or more hashes adds nothing; keeping both required each region
    BIOS twice (Beetle Saturn sega_101.bin / mpr-17933.bin)."""
    profiled={}
    for r in rows:
        if r.get('emulatorProfileId'):
            profiled.setdefault(r.get('expectedPath'),set()).update(str(h.get('value','')).casefold() for h in r.get('fileHashes') or [])
    def covered(r):
        if r.get('emulatorProfileId') or r.get('expectedPath') not in profiled:return False
        values={str(h.get('value','')).casefold() for h in r.get('fileHashes') or []}
        return values<=profiled[r.get('expectedPath')]
    return [r for r in rows if not covered(r)]


def region_bios_groups(platform, profile, rows):
    """0.1.373: required BIOS files that each declare a disjoint set of regions are loaded one at a
    time, for the region of the game (Beetle Saturn, Mednafen PSX, Sega CD, 64DD…). They become
    one required group of which the client installs the member for the game region."""
    region_rows=[r for r in rows if r.get('requiredBySource') is True and not r.get('alternativeGroup') and r.get('regions')]
    paths={}
    for r in region_rows:paths.setdefault(r.get('expectedPath'),set()).update(r['regions'])
    if len(paths)<2:return rows
    sets=list(paths.values())
    if any(sets[i]&sets[j] for i in range(len(sets)) for j in range(i+1,len(sets))):return rows
    group='region-bios:'+platform+':'+(profile or 'generic')
    ids={id(r) for r in region_rows}
    return [dict(r,alternativeGroup=group,alternativeGroupRequired=True,alternativeSelection='one_for_game_region',
                 groupRequirementBasis='disjoint_region_declarations_one_loaded_per_game_region') if id(r) in ids else r for r in rows]


_AMIGA_MODEL_TAGS=(('A1200',r'\((?:[^)]*\b)?(?:AGA|A1200|A4000)\b'),('A600',r'\((?:[^)]*\b)?A600\b'))


def content_conditions(entries, artifacts):
    """0.1.348 (ROMDeck GSH-ROM-81): conditions on the game content (IPF images need
    capsimg under PUAE), only from extensions already known for the release artifacts."""
    known=set()
    for a in artifacts or []:
        name=str(a.get('filename') or a.get('url') or '').split('?',1)[0].casefold()
        if '.' in name.rsplit('/',1)[-1]:known.add('.'+name.rsplit('.',1)[-1])
        known.update(str(x).casefold() for x in ((a.get('archive') or {}).get('memberExtensions') or []))
    out=[]
    for e in entries:
        rule=e.get('requiredWhen') if isinstance(e.get('requiredWhen'),dict) else {}
        if rule.get('rule')!='content_format':continue
        hit=sorted(known & {str(f).casefold() for f in rule.get('formats') or []})
        e['requiredWhenMet']=True if hit else None
        out.append({'requirementId':e['requirementId'],'rule':'content_format','formats':rule.get('formats'),
                    'met':True if hit else None,'evidence':hit or None,
                    'evidenceScope':'artifact_names_and_inspected_archive_members','blocking':False})
    return out


def amiga_model(title):
    """0.1.347: the Amiga model a release names (« (AGA) », « (A1200) », « (A600) »), else A500."""
    for model,pattern in _AMIGA_MODEL_TAGS:
        if re.search(pattern,str(title or ''),re.I):return model,'release_title_tag'
    return 'A500','default_ocs_model'


def describe(platform, *, emulator='', emulator_version='', adapter_id='', packaging='', system_revision='', regions=None, game_requirements=None, title=''):
    if any(not isinstance(x,str) or len(x)>128 or any(ord(c)<32 for c in x) for x in (emulator,emulator_version,adapter_id,packaging,system_revision)):
        raise ValueError('invalid system dependency context')
    requested={'emulator':emulator,'packaging':packaging}
    emulator=emulator_id(emulator);packaging=packaging_id(packaging)
    if packaging and packaging not in PACKAGING:
        raise SelectionContextMismatch('system_packaging_context_unknown')
    if adapter_id and not re.fullmatch(r'[a-zA-Z0-9_.:-]{1,96}',adapter_id):
        raise ValueError('invalid adapter identity')
    mode='libretro' if emulator.startswith('libretro:') else 'standalone'
    profile=emulator.removeprefix('libretro:')
    if emulator and profile not in known_emulators():raise SelectionContextMismatch('system_emulator_context_unknown')
    first=system.requirements(platform=platform,emulator=emulator,limit=60)
    revision=first['systemCatalogRevision']
    if system_revision and system_revision!=revision:raise SelectionContextMismatch('system_catalog_revision_mismatch')
    context={'platform':platform,'emulator':emulator or None,'emulatorVersion':emulator_version or None,
             'adapterId':adapter_id or None,'packaging':packaging or None,'adapterBindingVerified':False,'contextProvenance':'client_declared','requestedContext':requested,'vocabularyVersion':1}
    rows=list(first['items']);offset=first['nextOffset']
    while emulator and offset is not None:
        page=system.requirements(platform=platform,emulator=emulator,limit=60,offset=offset)
        if page['systemCatalogRevision']!=revision:raise SelectionContextMismatch('system_catalog_revision_mismatch')
        rows.extend(page['items']);offset=page['nextOffset']
    selected=[r for r in rows if ((r.get('emulatorProfileId')==profile and r.get('emulatorMode') in (mode,'standalone_and_libretro')) or (not r.get('emulatorProfileId') and system.emulator_matches(r,emulator,for_context=True)))] if emulator else []
    selected=[r for r in selected if r.get('representation')!='source_page_reference']
    from app.services.rom_reference_profiles import prefer_reference
    selected=prefer_reference(selected)
    selected=region_bios_groups(platform,profile,drop_generic_duplicates([hucard_cd_card(platform,r) for r in selected]))
    regions=[x for x in (regions or []) if isinstance(x,str) and len(x)<=64][:16]
    region_source='release_regions' if regions else None
    if not regions and (derived:=serial_regions(title,platform)):regions,region_source=derived,'disc_serial_prefix'
    status='adapter_context_required' if not emulator else 'metadata_only' if selected else 'no_contract_for_context'
    from app.services.system_asset_versions import game_version_contract,version_match
    version_requirements=game_version_contract(game_requirements or [])
    entries=[]
    import_contracts={}
    for r in selected:
        condition=r.get('requiredWhen') if isinstance(r.get('requiredWhen'),dict) else {}
        if condition.get('rule')=='content_subsystem' and condition.get('platform')==platform and r.get('optional') is True:
            # 0.1.324 (ROMDeck GSH-ROM-66): the documented case is the requested console
            # itself (Satellaview .bs content needs BS-X.bin in Snes9x).
            r=dict(r,optional=False,requiredBySource=True,requiredBasis='documented_condition_met_for_platform')
        query=urlencode({k:v for k,v in {'platform':platform,'emulator':emulator or r['emulator'],'system_revision':revision,'emulator_version':emulator_version,'adapter_id':adapter_id,'packaging':packaging}.items() if v})
        matched_region=region_match(regions,r.get('regions',[]))
        if r.get('importContractAvailable'):
            from app.services.rom_emulator_contracts import import_contract
            contract=import_contract(dict(r),emulator=emulator,emulator_version=emulator_version,adapter_id=adapter_id,packaging=packaging)
            contract['systemCatalogRevision']=revision
            if contract.get('acquisitionArchiveReferencesPath'):
                contract['acquisitionArchiveReferencesPath']+='?'+query
            import_contracts[r['id']]=contract
        entries.append({'requirementId':r['id'],'platform':platform,'emulator':emulator,
            'authorization':r.get('authorization'),'providerAcquisitionAuthorized':True,
            'adapterId':adapter_id or None,'packaging':packaging or None,
            'required':r.get('requiredBySource',r.get('required')) if not r.get('alternativeGroup') else None,
            'optional':r.get('optional'),'hleFallback':r.get('hleFallback'),'expectedPath':r.get('expectedPath'),
            'title':r.get('title') or None,'note':r.get('note') or None,'sourceReference':r.get('sourceReference') or None,
            'emulatorDisplayName':r.get('emulatorDisplayName') or None,'optionalReason':optional_reason(r),
            'writable':r.get('writable',False),'regionMatchesGame':None if matched_region is None else bool(matched_region),
            'regionMatch':matched_region or None,
            'acquisitionCandidateCount':r.get('acquisitionCandidateCount',0),'hasAcquisitionCandidates':r.get('hasAcquisitionCandidates',False),
            'downloadUnitPath':r.get('downloadUnitPath'),'contentVerified':r.get('contentVerified',False),
            # 0.1.307 (GSH-ROM-55): readable by ID, and an explicit acquisition verdict so a client
            # does not call the system preflight just to learn there is no qualified source.
            'detailPath':'/api/rom-discovery/system-assets/'+r['id'],
            'acquisitionAvailability':{'state':'candidates' if r.get('hasAcquisitionCandidates') else 'unavailable',
                'reason':None if r.get('hasAcquisitionCandidates') else 'no_qualified_acquisition_source',
                'preflightCode':None if r.get('hasAcquisitionCandidates') else 'system_acquisition_unavailable',
                'userImportPossible':bool(r.get('importContractAvailable')) or r.get('upstreamAcquisition',r.get('acquisition'))=='user_import'},
            # 0.1.373 (GSH-ROM-93): the same verdict as two flat fields, so a client offers the
            # player's own file instead of refusing a required BIOS without a source.
            'acquisitionState':'candidates' if r.get('hasAcquisitionCandidates') else 'unavailable',
            'importAllowed':bool((r.get('authorization') or {}).get('localImportAuthorized',True)) and (bool(r.get('importContractAvailable')) or r.get('upstreamAcquisition',r.get('acquisition'))=='user_import'),
            'acquisitionAllowed':r.get('acquisitionAllowed',False),'downloadAllowed':r.get('downloadAllowed',False),
            'contentType':r['contentType'],'representation':r.get('representation'),'archivePolicy':r.get('archivePolicy'),'systemAssetVersionContractVersion':1,
            # 0.1.329 (GSH-ROM-71): members compared with the MAME driver ROM definitions.
            'mameVersionTarget':r.get('mameVersionTarget'),'mameRomCheck':r.get('mameRomCheck'),'mameVersionVerified':r.get('mameVersionVerified'),
            # 0.1.332 (ROMDeck GSH-ROM-74/75): archive coverage and split assembly.
            'coveredByRequirementIds':r.get('coveredByRequirementIds'),'assembly':r.get('assembly'),
            'assetVersion':r.get('assetVersion'),'assetDates':r.get('assetDates',{}),
            'gameVersionCompatibility':version_match(r,version_requirements['requirements']),
            'fileHashes':r.get('fileHashes',[]),'sizeBytes':r.get('sizeBytes'),
            'acquisitionRevision':r.get('acquisitionRevision'),'downloadAvailable':r.get('download_available',False),
            'importProtocol':('user_keyfile_import:'+profile+':v1') if r['contentType']=='decryption_keys' else ('emulator_firmware_import:'+profile+':v1') if platform in ('ps3','switch') and r['contentType']=='firmware' else 'user_dump_verified_import:v1' if r.get('importContractAvailable') else None,
            'importContractPath':(r['importContractPath']+'?'+query) if r.get('importContractPath') else None,'requiredWhen':documented_condition(r),
            'acquisitionReferencesPath':r.get('acquisitionReferencesPath'),
            'acquisitionArchiveReferencesPath':(r['acquisitionArchiveReferencesPath']+'?'+query) if r.get('acquisitionArchiveReferencesPath') else None,
            'requiredBySource':None if r.get('alternativeGroup') else r.get('requiredBySource'),
            'sourceRequiredDeclaration':r.get('requiredBySource'),'alternativeMemberSelected':False,
            'alternativeGroup':r.get('alternativeGroup'),
            'alternativeGroupRequired':r.get('alternativeGroupRequired'),
            'requirementRole':r.get('requirementRole'),'amigaModel':r.get('amigaModel'),
            # 0.1.348 (ROMDeck GSH-ROM-81): a file published inside a release archive.
            'archiveMemberReference':r.get('archiveMemberReference'),
            'groupRequirementBasis':r.get('groupRequirementBasis'),
            'alternativeSelection':r.get('alternativeSelection'),'regions':r.get('regions',[]),
            'profiledVersion':r.get('profiledVersion'),'emulatorVersionRange':None,
            'profileVersionMatches':emulator_version==r.get('profiledVersion') if emulator_version and r.get('profiledVersion') else None,
            'installedRuntimeCompatibilityVerified':False,'destinationCertified':False,'adapterBindingVerified':False,
            'expectedPathBase':r.get('expectedPathBase'),'acquisition':r['acquisition'],
            'redistribution':r['redistribution'],'sourceId':r['sourceId'],
            # 0.1.324 (GSH-ROM-63): « allowed » is the owner-designated provider access policy.
            'redistributionMeaning':r.get('redistributionMeaning'),'upstreamRedistribution':r.get('upstreamRedistribution'),
            'redistributionBasis':'owner_designated_provider_authority','requiredBasis':r.get('requiredBasis'),
            'metadataRevision':r.get('metadataRevision'),'systemCatalogRevision':revision,
            'preflightPath':r['preflightPath']+'?'+query,'automaticInstallSupported':False})
    if emulator and system.requirements(limit=1)['systemCatalogRevision']!=revision:
        raise SelectionContextMismatch('system_catalog_revision_mismatch')
    groups={}
    for entry in entries:
        if entry.get('alternativeGroup'):
            group=groups.setdefault(entry['alternativeGroup'],{'id':entry['alternativeGroup'],'selection':'one','requirementIds':[],'matchingRegionRequirementIds':[],'worldRegionRequirementIds':[],'selectedRequirementId':None,'required':None})
            group['requirementIds'].append(entry['requirementId'])
            if entry.get('alternativeGroupRequired') is True or entry.get('sourceRequiredDeclaration') is True:group['required']=True
            if entry.get('regionMatch')=='exact':group['matchingRegionRequirementIds'].append(entry['requirementId'])
            elif entry.get('regionMatch')=='world':group['worldRegionRequirementIds'].append(entry['requirementId'])
    for group in groups.values():
        # A world dump fits every game but must not hide an exact regional match.
        group['regionMatchBasis']='exact_region' if group['matchingRegionRequirementIds'] else 'world_region' if group['worldRegionRequirementIds'] else None
        if not group['matchingRegionRequirementIds']:group['matchingRegionRequirementIds']=list(group['worldRegionRequirementIds'])
        models={e['requirementId']:e['amigaModel'] for e in entries if e.get('alternativeGroup')==group['id'] and e.get('amigaModel')}
        if models:
            # 0.1.347 (ROMDeck GSH-ROM-80): one Kickstart, the one of the model the game
            # declares in its name; the client may still choose another member.
            model,basis=amiga_model(title)
            group.update(amigaModel=model,modelMatchBasis=basis,
                         matchingModelRequirementIds=[rid for rid,m in models.items() if m==model])
    selection=selection_plan(entries,list(groups.values()))
    all_optional=bool(entries) and all(e.get('optional') is True and e.get('sourceRequiredDeclaration') is False and not e.get('alternativeGroup') for e in entries) and not version_requirements['requirements']
    optional_base=all_optional and platform=='atari7800' and emulator=='libretro:prosystem'
    # 0.1.303: same empty required set when every file is optional in a pinned
    # emulator-source profile with a documented reason (HLE boot, headerless
    # carts…). Completeness comes from the profile; it is not a runtime test.
    profile_optional=all_optional and not optional_base and all(e.get('optionalReason') in ('emulator_internal_hle_fallback','conditional_on_documented_case') and e.get('sourceReference') for e in entries)
    if optional_base:
        status='no_required_external_assets'
        selection.update(status='not_required',certified=True,certificationScope='empty_required_set_from_documented_base_profile')
    elif profile_optional:
        status='no_required_external_assets'
        selection.update(status='not_required',certified=False,certificationScope='empty_required_set_from_pinned_source_profile')
    empty_required=optional_base or profile_optional

    from app.services.standalone_emulators import pointers
    return {'standaloneEmulators':pointers(platform),'systemAssetMissingContextContractVersion':1,'systemAssetContextRequired':not bool(emulator),
        'systemAssetContextErrors':[] if emulator else [{'code':'system_adapter_context_required','missingParameters':['emulator'],
            'recommendedParameters':['adapter_id','packaging','emulator_version'],'owner':'client',
            'action':'select_emulator_and_refresh_download_plan','emptyRequirementsMeaning':'unresolved_not_no_external_assets'}],
        'systemGameVersionRequirements':version_requirements,'systemGameVersionRequirementsContractVersion':1,'systemAssetSelection':selection,'systemAssetSelectionContractVersion':1,
        'systemAssetPreparationContractVersion':1,
        'systemAssetPreparation':{'executionOwner':'romdeck','providerAuthorized':True,
            'serverPayloadCertificationRequired':False,'serverRuntimeCertificationRequired':False,
            'clientPayloadVerificationRequired':True,'clientRuntimeValidationRequired':True,
            'preserveUncertifiedDependencies':True,'selection':selection,
            'slots':[{'requirementId':e['requirementId'],'alternativeGroup':e.get('alternativeGroup'),
                     'downloadPlanPath':e['preflightPath'] if e['hasAcquisitionCandidates'] else None,
                     'importContractPath':e.get('importContractPath'),
                     'importContract':import_contracts.get(e['requirementId']),
                     'localImportAvailable':e['requirementId'] in import_contracts,
                     'acquisitionState':e['acquisitionState'],'importAllowed':e['importAllowed'],
                     'fileSelectionOwner':'romdeck',
                     'fileContentsMayBeTransmittedToProvider':False,
                     'acquisitionReferencesPath':e.get('acquisitionReferencesPath'),
                     'acquisitionArchiveReferencesPath':e.get('acquisitionArchiveReferencesPath'),
                     'action':'acquire_and_verify' if e['hasAcquisitionCandidates'] else 'choose_archive_or_import' if e.get('acquisitionReferencesPath') else 'import_local_or_select_alternative',
                     'required':e.get('required'),'requiredWhen':e.get('requiredWhen'),
                     'optional':e.get('optional'),'hleFallback':e.get('hleFallback'),
                     'optionalReason':e.get('optionalReason'),'title':e.get('title'),'regionMatch':e.get('regionMatch'),
                     'assetVersion':e.get('assetVersion'),'assetDates':e.get('assetDates',{}),
                     'gameVersionCompatibility':e.get('gameVersionCompatibility')}
                    for e in entries]},
        'systemAssetAlternativeGroups':list(groups.values()),'systemAssetGameRegions':regions,'systemAssetGameRegionsSource':region_source,'systemAssetGameRegionKeys':sorted({region_key(v) for v in regions}),'systemAssetRequirementDetailsContractVersion':1,'systemAssetDependenciesContractVersion':1,'systemCatalogRevision':revision,
        'systemAssetContext':context,'systemAssetRequirements':entries,'systemAssetRequirementsStatus':status,
        'profileVersionMatchesMeaning':'literal_label_only','systemAssetRequirementsComplete':empty_required,'systemAssetDependencySelectionCertified':optional_base,
        'systemAssetRequirementsCompletenessScope':'required_external_assets_for_documented_base_profile' if optional_base else 'required_external_assets_from_pinned_source_profile' if profile_optional else None,
        'optionalReferencesDoNotBlockLaunch':empty_required,
        'systemAssetRequirementsMeaning':'advisory_profile_metadata_not_runtime_or_packaging_certification',
        'systemAssetDependencyBlockers':[] if empty_required else [{'code':status if status!='metadata_only' else 'system_dependency_certification_unavailable',
            'owner':'gamesourcehub','retryable':False}],
        'systemAssetsInstallSupported':False}


def selection_plan(entries, groups):
    """Select only a unique metadata match. Never choose newest firmware or first BIOS."""
    selected=[];choices=[]
    for entry in entries:
        if not entry.get('alternativeGroup') and entry.get('required') is True:
            if entry.get('gameVersionCompatibility',{}).get('status')=='metadata_mismatch':
                choices.append({'groupId':None,'requirementId':entry['requirementId'],'candidateRequirementIds':[],
                    'selectedRequirementId':None,'basis':'explicit_game_version_requirement_mismatch','runtimeCompatibilityVerified':False})
                continue
            selected.append({'requirementId':entry['requirementId'],'basis':'source_required_declaration',
                             'importContractPath':entry.get('importContractPath'),
                             'acquisitionAllowed':entry.get('acquisitionAllowed',False)})
    for group in groups:
        rejected={e['requirementId'] for e in entries if e.get('gameVersionCompatibility',{}).get('status')=='metadata_mismatch'}
        eligible=set(group['requirementIds'])-rejected
        matched=[rid for rid in group['matchingRegionRequirementIds'] if rid in eligible]
        by_model=[rid for rid in group.get('matchingModelRequirementIds') or [] if rid in eligible] if not matched else []
        candidates=matched or by_model or [rid for rid in group['requirementIds'] if rid in eligible]
        unique=len(candidates)==1
        choice={'groupId':group['id'],'required':group.get('required'),'candidateRequirementIds':list(candidates),
                'selectedRequirementId':candidates[0] if unique else None,
                'excludedRequirementIds':[rid for rid in group['requirementIds'] if rid not in eligible],
                'basis':'documented_version_requirement_mismatch' if not candidates else 'unique_region_metadata_match' if unique and matched else 'unique_model_metadata_match' if unique and by_model else 'unique_profile_metadata_member' if unique else 'explicit_client_choice_required',
                'runtimeCompatibilityVerified':False}
        choices.append(choice)
        if unique:selected.append({'requirementId':candidates[0],'basis':choice['basis']})
    return {'contractVersion':1,'status':'choice_required' if any(c['selectedRequirementId'] is None for c in choices) else 'metadata_selection_available',
            'requirements':selected,'alternativeGroups':choices,'certified':False,
            'allAlternativesRequired':False,'runtimeCompatibilityVerified':False,
            'firmwareVersionSelection':'explicit_game_and_runtime_compatibility_required',
            'keysSelection':'prod_keys_for_initialization_title_keys_content_specific',
            'doesNotStartDownloads':True}
