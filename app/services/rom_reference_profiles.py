"""Pinned reference profiles for previously missing/ambiguous core requirements."""
from functools import lru_cache
import copy,json
from pathlib import Path


@lru_cache(maxsize=1)
def bundle():return json.loads(Path(__file__).with_suffix('.json').read_text())


def source():
    data=bundle()
    return {'id':'libretro-reference','name':'Libretro — profils de référence vérifiés','url':'https://abdess.github.io/retrobios/api/v1/catalog.json',
            'kind':'pinned_emulator_metadata','snapshot':copy.deepcopy(data)}


def prefer_reference(items):
    """Avoid requiring both an older and a reviewed declaration for one file."""
    keys={(i.get('emulatorProfileId'),i.get('expectedPath')) for i in items if i['sourceId']=='libretro-reference'}
    paths={i.get('expectedPath') for i in items if i['sourceId']=='libretro-reference'}
    # 0.1.326: a generic declaration without profile or hashes for the same file adds
    # nothing next to a pinned reference with hashes and a candidate.
    # 0.1.347 (ROMDeck GSH-ROM-80): the same holds when the generic declaration's hashes
    # are all those of the reference (the libretro core info MD5 of a reviewed Kickstart).
    ref_hashes={}
    for i in items:
        if i['sourceId']=='libretro-reference':
            ref_hashes.setdefault(i.get('expectedPath'),set()).update(str(h.get('value','')).casefold() for h in i.get('fileHashes') or [])
    def same_hashes(i):
        values={str(h.get('value','')).casefold() for h in i.get('fileHashes') or []}
        return bool(values) and values<=ref_hashes.get(i.get('expectedPath'),set())
    return [i for i in items if i['sourceId']=='libretro-reference' or ((i.get('emulatorProfileId'),i.get('expectedPath')) not in keys
            and not (not i.get('emulatorProfileId') and i.get('expectedPath') in paths and (not i.get('fileHashes') or same_hashes(i))))]


def coverage(rows):
    result={r['id']:dict(r) for r in rows}
    for reference in bundle()['profileCoverage']:
        base=result.get(reference['id'],{})
        merged={**base,**reference,'coverageSource':'libretro-reference','runtimeCompatibilityVerified':False}
        if base:
            # 0.1.373: reviewed rows add to the upstream profile, they do not shrink it
            # (fbneo announced neogeocd and one requirement instead of ten platforms and 69).
            merged['platforms']=sorted(set(base.get('platforms') or [])|set(reference.get('platforms') or []))
            if isinstance(base.get('requirementCount'),int):
                merged['requirementCount']=base['requirementCount'];merged['referenceRequirementCount']=reference.get('requirementCount')
        result[reference['id']]=merged
    return list(result.values())


def archive_reference_allowed(path,revision,platform):
    """Only exact immutable archive references reviewed in the packaged bundle."""
    return any(r.get('referenceRepositoryPath')=='bios/'+path
               and r.get('referenceRepositoryRevision')==revision and r['platform']==platform
               and r.get('archivePolicy',{}).get('preserveContainer') is True
               for r in bundle()['items'])
