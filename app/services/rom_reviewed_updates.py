"""Reviewed full cartridge replacements, with exact base and result identities.

A provider-trusted origin alone never authorizes a replacement or a DLC import.
The only adapter here replaces one managed NES cartridge; save data is separate.
"""
from copy import deepcopy
from functools import lru_cache
import json
from pathlib import Path

@lru_cache(maxsize=1)
def _bundle():return json.loads(Path(__file__).with_suffix('.json').read_text())

def manifests():return deepcopy(_bundle()['manifests'])

def supplement_artifact():
    from app.services.rom_certification import SOURCE_NAME
    target=manifests()[1]
    return {'url':target['url'],'filename':target['filename'],'source':SOURCE_NAME,
            'package_type':'update','kind':'direct','transport':'https','direct':True,
            'requires_resolution':False,'size_bytes':target['sizeBytes'],'size_verified':True}

def reviewed_pair(payload,artifact):
    from app.services.rom_certification import game_manifest,SOURCE_NAME
    base,target=manifests();match=game_manifest(payload)
    if (not match or match['id']!=base['id'] or artifact.get('package_type')!='update'
            or artifact.get('source')!=SOURCE_NAME or artifact.get('url')!=target['url']
            or artifact.get('direct') is not True or artifact.get('requires_resolution')):return None
    return base,target

def certify_update(result,base_payload):
    from app.services import rom_certification as cert
    artifact=result['artifacts'][0];pair=reviewed_pair(base_payload,artifact)
    if not pair:return result
    base,target=pair
    from app.services.rom_discovery import _facet_id
    source_id=_facet_id('source',cert.SOURCE_NAME)
    if (result.get('source_id')!=source_id or
            result.get('baseSourceIdentity',{}).get('id')!=source_id):return result
    # Recheck both actual distributions; a stale successful cache never lasts
    # longer than the same bounded certification lease used for base games.
    evidence=cert.verify(base)
    if evidence['verified']:evidence=cert.verify(target)
    result['payloadCertification']={'manifestId':'nova-nes-update-1.0.5-to-1.0.6a',
        **evidence,'scope':'exact_base_and_complete_replacement_payload',
        'sourceUrl':target['sourceUrl'],'licenseUrl':target['licenseUrl']}
    if not evidence['verified']:
        result['installability'].update(reason=evidence['code'],retryable=evidence['retryable'])
        result['blockers']=[{'code':evidence['code'],'owner':'gamesourcehub','retryable':evidence['retryable']}]
        return result
    artifact.update(filename=base['filename'],direct=True,requires_resolution=False,
        size_bytes=target['sizeBytes'],size_verified=True,
        integrity={'sha256':target['sha256'],'sizeBytes':target['sizeBytes'],
            'payloadVerified':True,'verification':evidence['verification'],'checkedAt':evidence['checkedAt']},
        redirectPolicy={'contractVersion':1,'allowedHosts':target['allowedHosts'],'httpsOnly':True,
            'forwardCredentials':False,'maxRedirects':3,'verification':'reviewed_manifest_allowlist'})
    result.update(content_type='game',artifactKind='update',title=target['title'],
        displayTitle=target['title'],content_verified=True,downloadReady=True,
        downloadReadinessChecked=True,automaticInstallSupported=True,
        installAdapter='whole_file_replace_v1',resultVersion=target['version'],
        systemAssetRequirements=[],systemAssetAlternativeGroups=[],
        systemAssetRequirementsComplete=True,systemAssetDependencySelectionCertified=True,
        acquisitionEvidence={'acquisition_status':'verified','redistribution_status':'open_source',
            'license':target['license'],'license_url':target['licenseUrl'],'source_url':target['sourceUrl'],
            'verified_at':evidence['checkedAt'],'reason':'reviewed_author_release_and_verified_payload'},
        installability={'allowed':True,'reason':None,'owner':'gamesourcehub','retryable':False,
            'verification':'exact_base_and_replacement_payload'},blockers=[])
    result['baseRequirement'].update(installedVersion=base['version'],sha256=base['sha256'],
        sizeBytes=base['sizeBytes'],filename=base['filename'],sourceId=source_id)
    result['validation'].update(archiveInspectionRequired=False,
        preserveSaveData=True,atomicReplacementRequired=True,rollbackFileRequired=True,
        baseMustBeManagedFile=True,baseMustBeUnique=True,
        clientBaseSha256RevalidationRequired=True,partialPatchSupported=False)
    # No runtime is executed on behalf of the client. It must independently bind
    # its installed base, destination, adapter and payload before replacing.
    return result
