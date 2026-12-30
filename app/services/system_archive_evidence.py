"""Pinned observations of public archive bytes. Never holds key-file contents."""
from pathlib import Path
from functools import lru_cache
import copy
import json
import re


@lru_cache(maxsize=1)
def _load():
    path=Path(__file__).with_name('system_archive_manifests.json')
    if path.stat().st_size>512*1024:raise ValueError('oversized archive metadata')
    data=json.loads(path.read_text());rows=data.get('entries')
    if data.get('schemaVersion')!=1 or not isinstance(rows,dict) or len(rows)>256:raise ValueError('invalid archive manifest')
    from app.services.rom_system_acquisition import allowed_download
    for url,row in rows.items():
        if not allowed_download(url,'prodkeys','switch') or not isinstance(row,dict):raise ValueError('unqualified archive origin')
        if not re.fullmatch('[a-f0-9]{64}',str(row.get('sha256',''))) or type(row.get('sizeBytes')) is not int or not 0<row['sizeBytes']<=16*1024**2:raise ValueError('invalid archive identity')
        if row.get('format') not in {'zip','7z'} or not isinstance(row.get('members'),list) or len(row['members'])>128:raise ValueError('invalid archive inspection')
    return rows


def annotate(candidate):
    row=_load().get(candidate.get('url')) if candidate.get('sourceId')=='prodkeys' else None
    if not row:return candidate
    candidate.update(sizeBytes=row['sizeBytes'],sizeProvenance='provider_observed_archive_bytes',
        expectedFileHashes=[{'algorithm':'sha256','value':row['sha256'],'scope':'archive',
            'provenance':'provider_observed_archive_bytes','verified':True,'observedAt':row['observedAt']}],
        archiveBytesVerified=True,archiveContentId='system-archive:sha256:'+row['sha256'],
        archiveEvidence={'observedAt':row['observedAt'],'format':row['format'],'sizeBytes':row['sizeBytes'],
            'sha256':row['sha256'],'members':copy.deepcopy(row['members']),
            'memberMetadataOnly':True,'memberContentsInspected':False,'runtimeCompatibilityVerified':False},
        immutableIdentity={'scheme':'sha256_archive','value':row['sha256'],'sizeBytes':row['sizeBytes'],
            'downloadUrlMayChange':True,'revalidateBytesBeforeImport':True},
        keyGeneration=None,compatibleFirmwareVersions=None,testedEmulatorVersions=[],
        compatibilityEvidence='client_key_generation_and_runtime_validation_required')
    # Archive verification is not verification of the requested member or runtime.
    candidate['verified']=False
    return candidate
