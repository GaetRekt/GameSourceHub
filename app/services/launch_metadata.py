"""Client-observed launch hints; no executable recipes or runtime guarantees."""
from copy import deepcopy

PROFILE='cod2-dodi-540f1de90ba019b9'
GAME='pc:steam:2630'
RELEASE='rel:715908eb01f7015066e4'
URI='btih:a36289314b0aa74fb6d0d59fbf916aa70d753209'
SETUP_SHA256='540f1de90ba019b9e46f32faf03a0bd85865d7dd347db86f4649409a722d1077'
REPORT_SHA256='f5d14a2499429c16621c54edfef3be5a0677bb4abd9de6e546e739b2a35909fe'

def contract():
    return {'launchMetadataContractVersion':1,'launchMetadataClientObservationContractVersion':1,'launchMetadataScope':'exact_release_method_and_client_checked_setup_fingerprint',
            'launchMetadataExecutionOwner':'gamedeck','launchMetadataContainsServerCommands':False,
            'launchMetadataRuntimeVerificationRequired':True}


def describe(release):
    result={**contract(),'status':'unknown','profiles':[],
            'nativeControllerSupport':'unknown','verifiedControllerMappingAvailable':False,
            'onlineSessionVerified':False,'startsExecution':False}
    if (release.get('canonical_game_id')!=GAME or release.get('release_id')!=RELEASE
            or release.get('source_id')!='dodi' or release.get('version') is not None
            or release.get('sourceIdentity',{}).get('state')!='known'
            or release.get('sourceIdentity',{}).get('id')!='dodi'
            or release.get('uri_ids')!=[URI]):return result
    options=[]
    for option in release.get('download_options',{}).get('options',[]):
        groups=option.get('groups') or []
        if (option.get('package_type')=='full_game' and not option.get('selection_blocked')
                and option.get('completeness','complete')=='complete'
                and len(groups)==1 and groups[0].get('uri_ids')==[URI]
                and groups[0].get('required') is True and groups[0].get('selection')=='one'):options.append(option)
    if len(options)!=1:return result
    provenance={'kind':'client_runtime_feedback','reportedBy':'gamedeck','observedAt':'2026-11-14',
                'reference':'GSH-LAUNCHER-INPUT-MODES-20261114','documentSha256':REPORT_SHA256,
                'serverIndependentlyVerified':False,
                'supportingDocuments':[
                    {'reference':'GD-MODES-CONTROLS-537','sha256':'b7dedd3e142044ab22548804465164f0523c19ae925adeda11c24ed7fecafd40'},
                    {'reference':'GD-ZOVO-279-MODES-539','sha256':'b5bc362dcd9667e75142a8fa23e2bca6876cfb8f733d7d01a6ab321a65b05595'},
                    {'reference':'RC542_COD2_RETEST_20261114','sha256':'f047afdf27f5d36bab16981f36d6eb2ff9db541a5074399d1c7206b1fd8fdac3'}]}
    profile={'id':PROFILE,'canonicalGameId':GAME,'releaseId':RELEASE,'sourceId':'dodi',
             'version':None,'edition':None,'serverOptionId':options[0]['id'],'uriIds':[URI],
             'reportedClientMethodId':'pkg-eedfe92f94-rev-fbacb2d8c2ae2fda',
             'setupFingerprint':{'sha256':SETUP_SHA256,'sizeBytes':6788830,'scope':'extracted_installer_file_not_outer_archive',
                                 'provenance':'client_runtime_feedback','verifiedByServer':False},
             'applicability':{'requiresSetupFingerprintMatch':True,'requiresInstalledFileValidation':True,
                              'requiresExactReleaseAndMethod':True,'applyAutomatically':False},
             'runtime':{'payloadPlatform':'windows','hostPlatform':'linux','runner':'proton','runnerVersion':None,'clientVersions':['GameDeck rc539','GameDeck rc542'],
                        'allVersionsVerified':False},
             'provenance':provenance,'modes':[],
             'controllerObservation':{'status':'not_verified','menus':'failed_in_reported_trial',
                'gameplay':'not_tested','networkSession':'not_tested','mappingRecipe':None,
                'testedMapping':'client_reported_Valve_keyboard_mouse_template','provenance':deepcopy(provenance)},
             'communityClient':None,'onlineSessionVerified':False}
    for mode,path,label in (('singleplayer','CoD2SP_s.exe','Solo'),('multiplayer','CoD2MP_s.exe','Multijoueur')):
        profile['modes'].append({'id':PROFILE+':'+mode,'mode':mode,'label':{'fr':label},
            'relativeExecutableHint':path,'hintOnly':True,'requiresLocalFileValidation':True,
            'menuLaunchReported':True,'reportedClientVersion':'GameDeck rc542' if mode=='singleplayer' else 'GameDeck rc539','gameplayVerified':False,'onlineSessionVerified':False})
    # Keep the setup-bound542 result as history:548 did not supply a setup hash.
    profile['controllerObservation'].update(historical=True,reportedClientVersion='GameDeck rc542',
        newerReleaseObservationAvailable=True)
    result['releaseRuntimeObservations']=[{
        'id':'cod2-dodi-rc548-20261114','canonicalGameId':GAME,'releaseId':RELEASE,'sourceId':'dodi',
        'reportedClientMethodId':'pkg-eedfe92f94-rev-fbacb2d8c2ae2fda',
        'clientVersion':'GameDeck rc548','observedAt':'2026-11-14','status':'partial',
        'scope':'same_catalogue_release_and_client_method_setup_fingerprint_not_supplied',
        'setupFingerprint':None,'runner':'GE-Proton11-12-x86_64','host':'CachyOS (AMD)',
        'mode':'singleplayer','executableHint':'CoD2SP_s.exe','assistanceRequired':True,
        'keyboardAndMouse':'profile_selection_and_main_menu_reached',
        'controller':'intro_start_and_right_stick_cursor_observed_navigation_irregular',
        'controllerGameplayVerified':False,'multiplayerTested':False,'communityClientTested':False,
        'onlineSessionVerified':False,'mappingRecipe':None,'applyAutomatically':False,
        'wrapperExitCode':0,'cleanGameExitVerified':False,
        'followingLaunchReportedUncleanExitWarning':True,
        'multipleVariablesChanged':True,'causalFixAttribution':'not_established',
        'userInputSettingsRestoredByClient':True,
        'provenance':{'kind':'client_runtime_feedback','reportedBy':'gamedeck',
            'reference':'GD-COD2-INPUT-548-20261114','documentSha256':'82bda55869cbf65d46663474bbc7c173e26441c5ddb268b33cce052420fadd0f',
            'serverIndependentlyVerified':False}}]
    result.update(status='client_observed_candidate',profiles=[profile])
    return result


def enrich(release):
    value=describe(release);release['launchMetadata']=value
    for option in release.get('download_options',{}).get('options',[]):
        matching=[p for p in value['profiles'] if p['serverOptionId']==option['id']]
        if matching:option['launchMetadata']={**deepcopy(value),'profiles':deepcopy(matching)}
    return release
