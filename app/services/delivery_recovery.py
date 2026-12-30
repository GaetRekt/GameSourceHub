"""Restore client candidates from the durable projection when no URL is excluded.

No identity matching, network or changes to source manifests. This is intentionally
unavailable when a filtered rebuild is necessary.
"""
from contextlib import closing
import json
import time
from app.paths import state_root
from app.services import link_health as health


def _unrestricted():
    from app.services.rom_payload_metadata import _registry
    if any(r.get('kind')=='unsafe_archive_directory' for r in _registry()[1]['items']):return False
    if not health.path().exists():return True
    with closing(health._write()) as con:
        # 0.1.445: every reason that excludes a link from the exports (link_health.HARD_REASONS,
        # which gained the dead-link reports in 0.1.403), not only the first two.
        reasons=sorted(health.HARD_REASONS)
        return not con.execute("SELECT 1 FROM links WHERE state='blocked' AND reason IN ("+','.join('?'*len(reasons))+") AND until_ts>? LIMIT 1",(*reasons,time.time())).fetchone()


def restore_pc_candidates():
    from app.services import exporter
    from app.services.catalog_audit import iter_catalog_items
    from app.catalog import item_from_manifest_dict
    from app.services.catalog_integrity import fingerprint
    root=state_root();exports=root/'exports';raw=root/'data/unified/catalog.json'
    catalog=exports/'unified/catalog.json';index=exports/'unified/catalog.index.json';hydra=exports/'unified/hydra.json'
    if not _unrestricted():raise RuntimeError('filtered_rebuild_required')
    revision=health.revision();raw_stamp=fingerprint(raw);index_stamp=fingerprint(index);hydra_stamp=fingerprint(hydra)
    header,rows=iter_catalog_items(raw,validate_tail=True)
    index_header,_=iter_catalog_items(index)
    if (header.get('schema')!='gamesourcehub-manifest-v1' or index_header.get('schema')!='gamesourcehub-index-v1'
        or not header.get('generatedAt') or header.get('generatedAt')!=index_header.get('generatedAt')
        or header.get('sourceStats')!=index_header.get('sourceStats')):raise RuntimeError('catalogue_lineage_mismatch')
    # The compact index has no download URLs and was not filtered. Require its
    # exact last validated file stamp before carrying its validation forward.
    with closing(health._write()) as con:
        prior=con.execute('SELECT value FROM settings WHERE key=?',(health._export_key(index),)).fetchone()
    if not prior or json.loads(prior[0]).get('stamp')!=health._export_stamp(index):raise RuntimeError('index_validation_missing')
    with closing(health._write()) as con:
        prior_hydra=con.execute('SELECT value FROM settings WHERE key=?',(health._export_key(hydra),)).fetchone()
    if not prior_hydra or json.loads(prior_hydra[0]).get('stamp')!=health._export_stamp(hydra):raise RuntimeError('hydra_validation_missing')
    if hydra.stat().st_size>64*1024**2:raise RuntimeError('hydra_metadata_budget')
    metadata=json.loads(hydra.read_text());baseline=metadata.pop('downloads',None)
    if not isinstance(baseline,list) or not all(isinstance(x,dict) for x in baseline):raise RuntimeError('invalid_hydra_baseline')
    def urls(value):
        return set(value.get('uris') or [])|{u for group in value.get('uriGroups') or [] for u in group}
    known={u for value in baseline for u in urls(value)}
    count=0;added=0
    def downloads():
        nonlocal count,added
        # Manifest round-tripping can lose Hydra-only URLs or source dates.
        # Retain every validated baseline row and its metadata verbatim.
        for value in baseline:
            count+=1;yield value
        for row in rows:
            value=item_from_manifest_dict(row).hydra_dict(False)
            new=urls(value)-known
            if not new:continue
            value['uris']=[u for u in value.get('uris',[]) if u in new]
            # Never cut required parts from an added multipart method.
            groups=[g for g in value.get('uriGroups',[]) if new.intersection(g)]
            if groups:value['uriGroups']=groups
            else:value.pop('uriGroups',None)
            if value['uris'] or groups:
                known.update(urls(value));count+=1;added+=1;yield value
    # Consume/validate the complete durable catalogue before exposing any copy.
    if fingerprint(hydra)!=hydra_stamp:raise RuntimeError('hydra_changed_during_projection')
    exporter._atomic_stream_json_object_unfiltered(hydra,[*metadata.items(),('downloads',exporter._stream_array(downloads(),quality=False))])
    exporter._atomic_copy_file(raw,catalog)
    if fingerprint(raw)!=raw_stamp or fingerprint(index)!=index_stamp:raise RuntimeError('source_changed_during_projection')
    if health.revision()!=revision or not _unrestricted():raise RuntimeError('links_changed_during_export_retry')
    health.mark_exports(revision,[catalog,index,hydra])
    return {'restored':True,'downloads':count,'baselineRows':len(baseline),'addedRows':added,'baselinePreserved':True,'policy':'no_terminal_exclusions','networkRequests':0,'identityMatching':False}
