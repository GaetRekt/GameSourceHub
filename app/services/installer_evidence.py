"""Release-bound, non-executable installer observations; never infer from provider.

These observations were supplied by the client's runtime feedback, not produced by
server-side downloads. Hashes identify the *installer*, not the outer archive.
Clients must verify the payload binding before using a format hint. No observation
attests that a customized installer script supports unattended installation.
"""
from copy import deepcopy

SCHEMA = 'gamesourcehub-installer-hints-v1'
_FEEDBACK_SHA256 = '3cbfd8894c08c873a1ca07c6c982b3894fda9a42b7f5a445db0a26515b0b41a1'
_OBSERVATIONS = {
    'rel:6f3e453ec3cc38702466': {
        'canonical_game_id': 'pc:steam:287980', 'source': 'Torrminatorr / LinuxRuleZ', 'version': '85615',
        'uri_id': 'btih:a363a2f65a6258e7cfcb21033cab6c0d812babfe',
        'format': 'gog_mojosetup_makeself', 'formatVersion': None,
        'installerSha256': None, 'installerName': None,
        'unpackedBytes': 356615770, 'archiveEntries': 317,
        'observedDownloadBytes': 229538404, 'outcome': 'client_engine_pending',
    },
    'rel:ce6b8c2fb7a9c2588969': {
        'canonical_game_id': 'pc:steam:413150', 'source': 'FitGirl', 'version': '1.6.0 Build 24079',
        # The feedback does not identify the selected mirror. The installer hash,
        # not a guessed URI/mirror equivalence, is the required applicability test.
        'uri_id': None, 'format': 'inno_setup', 'formatVersion': '5.5.0 (u)',
        'installerSha256': 'fcf979c5f116e4213e825c8582455b0fb7ce1453ccbadcb9158380635b37f402',
        'installerName': 'setup.exe', 'unpackedBytes': None, 'archiveEntries': None,
        'observedDownloadBytes': 389542921, 'outcome': 'client_missing_redistributable',
    },
    'rel:ffdc16bf66ceb79fa313': {
        'canonical_game_id': 'pc:steam:1320140', 'source': 'DODI', 'version': None,
        'uri_id': 'btih:c34a013e5fb5997725f2e97328dfcdb15d7a4936',
        'format': 'inno_setup', 'formatVersion': '5.5.0 (u)',
        'installerSha256': '20107cfa0afd2a93b35d10ed4dd7989c8442850cd6e096e3225a3141214a8dd6',
        'installerName': 'Setup.exe', 'unpackedBytes': None, 'archiveEntries': None,
        'observedDownloadBytes': 401298412, 'outcome': 'client_no_extraction_observed',
    },
    'rel:c94983a9ff532eba61db': {
        'canonical_game_id':'pc:steam:1055540','source':'Torrminatorr / LinuxRuleZ','version':'1.10.1',
        'uri_id':'btih:def3447fe032f85dc800e1f78e8a616122047c1b','format':'gog_package','formatVersion':None,
        'installerSha256':None,'installerName':None,'unpackedBytes':None,'archiveEntries':None,
        'observedDownloadBytes':234610265,'outcome':'client_portable_installation_and_launch_reported',
        'evidenceDocumentSha256':'bafe8f1061287c82cfff64145c8dd9c790d0ebb2aae863d44ef59d8b18cf5991','observedAt':'2026-11-09',
    },
}


_FOLLOWUP_SHA256='bafe8f1061287c82cfff64145c8dd9c790d0ebb2aae863d44ef59d8b18cf5991'
_FOLLOWUPS={
 'rel:c94983a9ff532eba61db': {'outcome':'client_portable_installation_and_launch_reported','installationSucceeded':True,
    'launchSucceeded':True,'controllerTestReported':True,'method':'portable_extraction','installedBytes':343389801,'postInstallation':[]},
 'rel:6f3e453ec3cc38702466': {'outcome':'client_portable_installation_reported','installationSucceeded':True,'launchSucceeded':None,
    'method':'portable_extraction','installedFiles':188,'installedBytes':355845596,'payloadMatched':True,
    'postInstallation':[]},
 'rel:ce6b8c2fb7a9c2588969': {'outcome':'client_installation_and_menu_reported','installationSucceeded':True,'launchSucceeded':True,
    'method':'client_payload_bound_profile','verifiedFiles':3777,'verificationAlgorithm':'md5','exitCode':0,
    'postInstallation':[{'phase':'file_verification','tool':'QuickSFV','requiresInteractionObserved':True,'verifiedFiles':3777}],
    'componentsObserved':['dotnet4full','xna']},
 'rel:ffdc16bf66ceb79fa313': {'outcome':'client_custom_start_gate_observed','installationSucceeded':None,'launchSucceeded':None,
    'method':'client_payload_bound_profile_pending_native_test','customStartGateObserved':True,
    'engineVersionReported':'5.5.0.1','postInstallation':[]},
}


def hints(release):
    """Fail closed on identity/version drift. Never accept fields from the caller."""
    record = _OBSERVATIONS.get(release.get('release_id'))
    if record is None or any(release.get(k) != record[k] for k in ('canonical_game_id', 'source', 'version')):
        return None
    uri_id = record['uri_id']
    if uri_id and uri_id not in release.get('uri_ids', []):
        return None
    result = {
        'schema': SCHEMA, 'contractVersion': 1, 'format': record['format'],
        'formatVersion': record['formatVersion'],
        'formatVersionKind': 'container_signature' if record['formatVersion'] else None, 'verified': False,
        'provenance': 'client_runtime_feedback', 'confidence': 'reported',
        'evidenceDocumentSha256': record.get('evidenceDocumentSha256',_FEEDBACK_SHA256), 'observedAt': record.get('observedAt','2026-11-08'),
        'applicability': {'release_id': release['release_id'], 'canonical_game_id': release['canonical_game_id'],
                          'source': release['source'], 'version': release['version'],
                          'uriIds': [uri_id] if uri_id else None,
                          'installerSha256': record['installerSha256'],
                          'installerName': record['installerName'], 'verifyPayloadRequired': True,
                          'binding': 'installer_sha256' if record['installerSha256'] else 'torrent_infohash'},
        'capabilities': {'silentInstall': None, 'progress': None, 'unattendedVerified': False,
                         'recipeProvided': False, 'launcher': None},
        'components': {'required': None, 'optional': None, 'redistributablePolicy': None},
        'sizes': {'unpackedBytes': record['unpackedBytes'], 'installedBytes': None, 'temporaryBytes': None,
                  'archiveEntries': record['archiveEntries'], 'unit': 'bytes',
                  'unpackedProvenance': 'client_zip_directory_report' if record['unpackedBytes'] else None,
                  'verified': False},
        'observation': {'outcome': record['outcome'], 'downloadBytes': record['observedDownloadBytes'],
                        'downloadBytesScope': 'client_attempt', 'installationSucceeded': None,
                        'packageCorrupt': None, 'interactionRequired': None},
    }
    followup=_FOLLOWUPS.get(release['release_id'])
    if followup:
        result['observation']['previousOutcome']=result['observation']['outcome']
        result['observation'].update(deepcopy(followup))
        result['observation']['observedAt']='2026-11-09'
        result['observation']['evidenceDocumentSha256']=_FOLLOWUP_SHA256
        result['observation']['provenance']='client_runtime_feedback'
        result['observation']['verified']=False
        result['observation']['verifyPayloadRequired']=True
    return result


def enrich(release):
    observation = hints(release)
    release['installerHints'] = observation
    if observation is None:
        return release
    bound_ids = observation['applicability']['uriIds'] or []
    for option in release.get('download_options', {}).get('options', []):
        ids = {uid for group in option.get('groups', []) for uid in group.get('uri_ids', [])}
        # Never apply a report about one torrent to all mirrors of the release.
        if ids and ids.issubset(bound_ids):
            option['installerHints'] = deepcopy(observation)
    return release
