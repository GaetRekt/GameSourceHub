"""Provider-authorized acquisition, independent of certified automatic install.

Only describes the already selected release; no network, credentials or new URLs.
The client resolves and validates actual files before importing or launching them.
"""
from urllib.parse import urlsplit,urlencode


def capabilities():
    return {
        'gameAcquisitionContractVersion': 1,
        'supportsProviderAuthorizedGameAcquisition': True,
        'gameAcquisitionPathTemplate': '/api/rom-store-downloads/releases/{release_id}',
        'gameAcquisitionRequiresCertifiedInstall': False,
        'gameBrowsePresets': {
            'catalogue': {'available_only': False, 'has_candidates': False},
            'with_candidates': {'available_only': False, 'has_candidates': True},
            'reviewed_manifests': {'available_only': True, 'has_candidates': False},
        },
    }


def describe(unit):
    actions = []
    for index, artifact in enumerate(unit.get('artifacts', [])):
        scheme = urlsplit(artifact.get('url') or '').scheme.lower()
        needs_resolution = artifact.get('requires_resolution') is True
        direct = artifact.get('direct') is True and not needs_resolution and scheme in ('http', 'https')
        mode = 'direct_candidate' if direct else 'resolve_candidate'
        inspection_path=artifact.get('inspectionPath')
        if inspection_path:
            inspection_path+='?'+urlencode({'canonical_game_id':unit['canonical_game_id'],'catalog_revision':unit['catalogRevision'],
                **({'source':unit['selectedSourceId']} if unit.get('selectedSourceId') else {})})
        # This is a route to preparation, never a download readiness assertion.
        actions.append({'artifactId': artifact.get('artifact_id'), 'artifactIndex': index, 'mode': mode,
                        'representation':artifact.get('representation'),
                        'archive':artifact.get('archive'),'adapterCompatibility':artifact.get('adapterCompatibility'),
                        'inspectionPath':inspection_path,
                        'acquisitionRoute':artifact.get('acquisitionRoute'),
                        'reference': 'artifacts', 'resolutionContractReference': 'resolution_contract',
                        'networkTargetValidationRequired': True,
                        'payloadValidationRequired': True})
    return {
        'contractVersion': 1, 'executionOwner': 'romdeck',
        'canonicalGameId': unit['canonical_game_id'], 'releaseId': unit['release_id'],
        'catalogRevision': unit['catalogRevision'], 'selectedSourceId': unit.get('selectedSourceId'),
        'providerAuthorized': True, 'authorizationBasis': 'owner_designated_legitimate_provider',
        'acquisitionAllowed': bool(actions), 'downloadAllowed': bool(actions),
        'downloadAllowedMeaning': 'provider_permission_not_network_readiness', 'downloadConsentRequired': True,
        'startsDownload': False, 'downloadReady': False,
        'serverPayloadCertificationRequired': False, 'serverRuntimeCertificationRequired': False,
        'certifiedAutomaticInstallRequired': False, 'clientVerificationBeforeImportRequired': True,
        'artifacts': actions, 'artifactSelectionRequired': True,
        'supplementalArtifactsAutomatic': False,
        'validation': {
            'networkPolicyOwner': 'client', 'redirectsMustBeValidated': True,
            'expectedHashesMustMatchWhenPresent': True,
            'exactExpectedSizesMustMatchWhenPresent': True,
            'approximateSizesAreNotExactExpectations': True,
            'missingExpectedHashMeaning': 'unknown_not_provider_refusal',
            'localSha256Required': True, 'localHashAloneProvesAuthenticity': False,
            'archiveInspectionRequiredWhenApplicable': True,
            'archiveMemberSelectionOwner': 'client', 'archiveMemberInferred': False,
            'unsafePathsLinksAndOverwriteForbidden': True,
            'formatPlatformAndAdapterValidationRequired': True,
        },
        'systemDependenciesReference': 'systemAssetRequirements',
        'systemPreparationReference': 'systemAssetPreparation',
        'systemReadinessRequiredBeforeLaunch': True, 'runtimeVerified': False,
        'installationAuthorizedByThisPlan': True,
        'installationAuthorizationScope': 'provider_authority',
        'installationVerifiedByThisPlan': False,
    }
