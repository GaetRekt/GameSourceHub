"""Curated publisher snapshots, separate from game catalogues and local recipes."""
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
import hashlib,json

@lru_cache(maxsize=1)
def _snapshot():
    raw=Path(__file__).with_name('launcher_registry_v1.json').read_bytes()
    return json.loads(raw),hashlib.sha256(raw).hexdigest()[:24]

def contract():
    return {'communityLauncherPrerequisitesMetadataContractVersion':1,'communityLauncherInputMetadataContractVersion':1,'communityLauncherInputMetadataRuntimeVerified':False,
            'communityLaunchersCatalogSupported':True,'communityLaunchersContractVersion':1,
            'communityLaunchersInstallSupported':False,'communityLaunchersCatalogPath':'/api/launchers/v1/catalog',
            'communityLaunchersDetailPathTemplate':'/api/launchers/v1/launchers/{launcher_id}',
            'communityLaunchersExecutionPolicy':'audited_local_recipes_only_no_server_commands',
            'communityLaunchersMetadataRefresh':'curated_release_snapshot_no_upstream_on_browse',
            'communityLaunchersAccess':'existing_server_authentication'}

def catalog(*,limit=24,offset=0,base_game_id='',catalog_revision=''):
    data,revision=_snapshot()
    if catalog_revision and catalog_revision!=revision:
        from app.services.discovery_errors import SelectionContextMismatch
        raise SelectionContextMismatch('launcher_catalog_revision_mismatch')
    rows=data['items']
    if base_game_id:rows=[r for r in rows if any(g.get('canonical_game_id')==base_game_id for g in r['base_game_refs'])]
    limit=max(1,min(60,int(limit)));offset=max(0,int(offset));items=deepcopy(rows[offset:offset+limit])
    return {'prerequisite_metadata_contract_version':1,'input_metadata_contract_version':1,'contract_version':1,'catalog_revision':revision,'updated_at':data['updated_at'],'items':items,'total':len(rows),'limit':limit,'offset':offset,'next_offset':offset+len(items) if offset+len(items)<len(rows) else None,'requires_full_game_catalog':False,'automatic_install_supported':False}

def detail(launcher_id):
    data,revision=_snapshot()
    row=next((r for r in data['items'] if r['launcher_id']==launcher_id),None)
    if row is None:raise KeyError(launcher_id)
    return {'prerequisite_metadata_contract_version':1,'input_metadata_contract_version':1,'contract_version':1,'catalog_revision':revision,**deepcopy(row)}
