"""Context-bound supplement acquisition; never infer a native installation recipe."""
from contextlib import closing
from copy import deepcopy
import hashlib
import json
from urllib.parse import quote, unquote

from app.services import rom_discovery as rom
from app.services.discovery_errors import SelectionContextMismatch, check_catalog_revision
from app.services.store_downloads import _safe_url

_FIELDS = {'artifact_id','kind','transport','url','host','filename','size_bytes','direct','source',
           'package_type','requires_resolution','resolver_type','resolver_endpoint','size_verified',
           'size_precision','source_size_text','source_checksum','representation',
           'source_label','source_version','source_format','source_base_title_id',
           'source_file_title_id','source_file_version_number','source_url'}


def capabilities():
    return {'romSupplementalDownloadContractVersion': 2,
            'romSupplementalListPathTemplate': '/api/rom-discovery/releases/{release_id}/supplements',
            # 0.1.367: every update and DLC of one game, whatever release carries it (some
            # sources publish only an update or only DLC, without the base file).
            'romSupplementalGameListPathTemplate': '/api/rom-discovery/games/{canonical_game_id}/supplements',
            'romSupplementalVersionFields': ['version','titleId','baseTitleId','sourceLabel','format'],
            'romSupplementalDownloadsPathTemplate': '/api/rom-store-downloads/releases/{release_id}/supplements/{supplement_id}',
            'romSupplementalAcquisitionSupported': True,
            'romSupplementalAutomaticInstallSupported': True,
            'romSupplementalAutomaticInstallScope':'reviewed_manifest_subset_only',
            'romSupplementalInstallAdapters':['whole_file_replace_v1'],
            'romSupplementalReviewedManifestCount':1,
            'romSupplementalContextParameters': ['canonical_game_id','catalog_revision','source'],
            'romSupplementalAcquisitionRequiresBaseReadiness': True}


def _paths(release_id, supplement_id=None):
    rid=quote(release_id,safe='')
    if supplement_id is None:return '/api/rom-discovery/releases/'+rid+'/supplements'
    return '/api/rom-store-downloads/releases/'+rid+'/supplements/'+quote(supplement_id,safe='')


def _identity(payload, artifact):
    # Reference identity only. This digest never claims to hash downloaded bytes.
    parts=[payload['canonical_game_id'],payload['release_id'],artifact.get('package_type'),
           artifact.get('artifact_id'),artifact.get('url'),artifact.get('source')]
    return 'sup:'+hashlib.sha256(json.dumps(parts,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()[:24]


def _groups(payload, source):
    groups={}
    from app.services.link_health import artifacts as filter_links
    for raw in filter_links((payload.get('supplemental_artifacts') or [])[:1000]):
        if not isinstance(raw,dict) or raw.get('package_type') not in ('update','dlc') or not _safe_url(raw.get('url')):continue
        origin=raw.get('source')
        if source and (not isinstance(origin,str) or rom._facet_id('source',origin)!=source):continue
        artifact={k:deepcopy(v) for k,v in raw.items() if k in _FIELDS}
        if not isinstance(artifact.get('artifact_id'),(str,type(None))):artifact.pop('artifact_id',None)
        if not isinstance(artifact.get('resolver_endpoint'),str) or not artifact['resolver_endpoint'].startswith('/api/download-resolver/'):
            artifact.pop('resolver_endpoint',None)
        artifact['size_verified']=artifact.get('size_verified') is True
        checksum=artifact.get('source_checksum')
        if isinstance(checksum,dict):
            artifact['source_checksum']={k:checksum[k] for k in ('algorithm','value','scope') if isinstance(checksum.get(k),str)}
        else:artifact.pop('source_checksum',None)
        kept=artifact.get('source_url')
        if kept is not None and not (isinstance(kept,str) and kept.startswith('https://') and '#' in kept
                                     and _safe_url(kept.split('#',1)[0])):artifact.pop('source_url',None)
        sid=_identity(payload,artifact)
        group=groups.setdefault(sid,{'artifact':artifact,'count':0,'ambiguous':False})
        group['count']+=1
        if group['artifact']!=artifact:group['ambiguous']=True
    return groups


def _read(release_id, canonical_game_id, catalog_revision, source):
    with closing(rom._connect()) as con:
        info=rom._info(con);check_catalog_revision(catalog_revision,info)
        if rom._metadata(con)['revision']!=rom._source_stamp():raise RuntimeError('rom_index_preparing')
        rows=con.execute('SELECT payload FROM variants WHERE id=?',(release_id,)).fetchall()
        if len(rows)!=1:raise KeyError(release_id)
        payload=json.loads(rows[0][0])
        if canonical_game_id:
            try:matched=rom._canonical(con,canonical_game_id)==payload['canonical_game_id']
            except KeyError:matched=False
            if not matched:raise SelectionContextMismatch('release_game_mismatch')
        if payload.get('ambiguous') or payload.get('content_type')!='game':
            raise SelectionContextMismatch('supplement_base_unavailable')
        if source and not con.execute('SELECT 1 FROM variant_sources WHERE game_id=? AND variant_id=? AND source_id=?',
            (payload['canonical_game_id'],release_id,source)).fetchone():
            raise SelectionContextMismatch('release_source_mismatch')
        payload['_supplement_source_ids']={r[0] for r in con.execute('SELECT source_id FROM variant_sources WHERE game_id=? AND variant_id=?',(payload['canonical_game_id'],release_id))}
        from app.services.rom_source_identity import rows_for_game
        payload['_published_source_rows']=rows_for_game(con,payload['canonical_game_id']).get(release_id,[])
        groups=_groups(payload,source)
        if rom._metadata(con)['revision']!=rom._source_stamp():raise RuntimeError('rom_index_preparing')
        return payload,info,groups


def _source_id(payload,artifact):
    value=rom._facet_id('source',artifact['source']) if isinstance(artifact.get('source'),str) else None
    return value if value in payload.get('_supplement_source_ids',set()) else None


def _version_facts(artifact):
    """Version and Switch title IDs a source announces for one update or DLC (0.1.367).

    ``version`` is the version the update brings (« Update v4.0.1 » → 4.0.1), as written by
    the source and never verified against the file. ``baseTitleId`` is the base game the
    file applies to; ``titleId`` is derived for an update (base ending 000 → update ending
    800), left null for a DLC whose own ID the source does not give.
    """
    from app.services.rom_client_metadata import _text
    from app.services import observed_files
    version=_text(artifact.get('source_version'));base=artifact.get('source_base_title_id')
    base=base.upper() if isinstance(base,str) and len(base)==16 and all(c in '0123456789abcdefABCDEF' for c in base) else None
    title=base[:13]+'800' if base and artifact.get('package_type')=='update' and base.endswith('000') else None
    own=artifact.get('source_file_title_id')
    number=artifact.get('source_file_version_number')
    # 0.1.371 (GSH-ROM-92): a release name with « [0100…800][v327680] », read from the
    # file name the source gave, the name the hoster announced when the link was resolved,
    # or the link itself (MultiUp, VikingFile CDN).
    observed=observed_files.filename_for(artifact.get('url'))
    tags_source=None
    for origin,text in (('source_filename',artifact.get('filename')),('hoster_resolution',observed),('link',unquote(str(artifact.get('url') or '')))):
        tid,num=observed_files.switch_tags(text)
        if tid or num is not None:
            own=own if isinstance(own,str) and own else tid
            number=number if isinstance(number,int) else num
            tags_source=tags_source or origin
            if own and isinstance(number,int):break
    if isinstance(own,str) and len(own)==16 and all(c in '0123456789abcdefABCDEF' for c in own):
        own=own.upper()
        kind='update' if own.endswith('800') else 'base' if own.endswith('000') else 'dlc'
        # A tag of another kind (a base ID on an update line) is not this file's identity.
        if kind==('base' if artifact.get('package_type')=='full_game' else artifact.get('package_type')):
            title=own
            if not base:
                from app.plugins.sdk import base_title_id
                base=base_title_id(own)
    return {'version':version[:40] if version else None,'versionSource':'source_label' if version else None,'versionVerified':False,
            # Nintendo's integer version from the hoster's file name (« [v196608] »).
            'versionNumber':number if isinstance(number,int) and 0<=number<2**32 else None,
            'titleId':title,'baseTitleId':base,'identitySource':tags_source,'sourceLabel':(_text(artifact.get('source_label')) or None),
            'format':(_text(artifact.get('source_format')) or None)}


def _summary(payload, sid, group):
    a=group['artifact']
    from app.services.rom_client_metadata import _text
    filename=_text(a.get('filename'));label=_text(a.get('source'))
    if filename and '://' in filename:filename=None
    # 0.1.371 (GSH-ROM-92): a hoster identifier (« a337dad8yybv ») is not a file name.
    from app.services import observed_files
    if filename and '.' not in filename.strip('.'):filename=None
    filename=filename or observed_files.filename_for(a.get('url'))
    if label and '://' in label:label=None
    return {'supplement_id':sid,'base_release_id':payload['release_id'],'package_type':a['package_type'],
            **_version_facts(a),'carrierHasBaseFile':bool(payload.get('artifacts')),
            'filename':filename,'size_bytes':a.get('size_bytes'),'size_verified':a.get('size_verified') is True,
            'source':label,'source_id':_source_id(payload,a),
            'identityScope':'source_reference_not_payload_hash','duplicateReferenceCount':group['count'],
            'ambiguous':group['ambiguous'],'automaticInstallSupported':False,
            'downloadsPath':_paths(payload['release_id'],sid) if not group['ambiguous'] else None,
            'availability':{'state':'unavailable' if group['ambiguous'] else 'candidate',
                'reason':'supplement_identity_ambiguous' if group['ambiguous'] else None,
                'verification':'syntax_only','requiresPreflight':True}}


def list_release(release_id, *, canonical_game_id='',catalog_revision='',source='',kind='all',limit=24,offset=0):
    payload,info,groups=_read(release_id,canonical_game_id,catalog_revision,source)
    if kind not in ('all','update','dlc'):raise ValueError('invalid supplement type')
    rows=[_summary(payload,sid,g) for sid,g in groups.items() if kind=='all' or g['artifact']['package_type']==kind]
    rows.sort(key=lambda row:row['supplement_id'])
    limit=max(1,min(60,int(limit)));offset=max(0,min(200000,int(offset)));items=rows[offset:offset+limit]
    from app.services.rom_source_identity import project as project_source_identity
    return {**capabilities(),**project_source_identity(payload['_published_source_rows'],source),'schema':'gamesourcehub-rom-supplements-v1','contractVersion':1,'domain':'rom',
            'canonical_game_id':payload['canonical_game_id'],'base_release_id':release_id,
            'catalogRevision':info['catalogRevision'],'selectedSourceId':source or None,
            'items':items,'total':len(rows),'limit':limit,'offset':offset,
            'nextOffset':offset+len(items) if offset+len(items)<len(rows) else None,
            'startsDownload':False,'requiresFullCatalogFetch':False,'linksIncluded':False}


def _version_key(value):
    parts=[]
    for piece in str(value or '').replace('-', '.').split('.'):
        parts.append((0,int(piece),'') if piece.isdigit() else (1,0,piece))
    return parts


def list_game(canonical_game_id, *, catalog_revision='',source='',kind='all',limit=24,offset=0):
    """Every update and DLC of one game across its releases (0.1.367).

    A source may publish an update or DLC without the base file (``supplementOnly``
    release): this list lets a client find it from the game page. Each row keeps the
    release that carries it (``base_release_id``, also ``carrierReleaseId``); its
    ``downloadsPath`` is the same per-release route as before.
    """
    if kind not in ('all','update','dlc'):raise ValueError('invalid supplement type')
    rows=[];revision=None
    with closing(rom._connect()) as con:
        info=rom._info(con);check_catalog_revision(catalog_revision,info)
        if rom._metadata(con)['revision']!=rom._source_stamp():raise RuntimeError('rom_index_preparing')
        gid=rom._canonical(con,canonical_game_id)
        from app.services.rom_source_identity import rows_for_game
        published=rows_for_game(con,gid)
        for vid,raw in con.execute("SELECT id,payload FROM variants WHERE game_id=? AND content_type='game' ORDER BY id",(gid,)).fetchall():
            payload=json.loads(raw)
            if payload.get('ambiguous'):continue
            payload['_supplement_source_ids']={r[0] for r in con.execute('SELECT source_id FROM variant_sources WHERE game_id=? AND variant_id=?',(gid,vid))}
            if source and source not in payload['_supplement_source_ids']:continue
            payload['_published_source_rows']=published.get(vid,[])
            for sid,group in _groups(payload,source).items():
                if kind!='all' and group['artifact']['package_type']!=kind:continue
                row=_summary(payload,sid,group);row['carrierReleaseId']=vid;row['carrierSupplementOnly']=bool(payload.get('supplementOnly'))
                rows.append(row)
        revision=info['catalogRevision']
        if rom._metadata(con)['revision']!=rom._source_stamp():raise RuntimeError('rom_index_preparing')
    # 0.1.371 (GSH-ROM-92): the same update or DLC published by several sources. Rows stay
    # separate (each has its own link and route); they share ``equivalence`` so a client can
    # show one choice with several sources. The basis says how strong the match is.
    groups_by_key={}
    for row in rows:
        ident=row.get('titleId') or row.get('baseTitleId')
        if row.get('versionNumber') is not None and row.get('titleId'):
            key=(row['package_type'],row['titleId'],str(row['versionNumber']));basis='title_id_and_version_number'
        elif row.get('version') and row['package_type']=='update':
            key=(row['package_type'],ident or '',str(row['version']).casefold().lstrip('v'));basis='version_label'
        else:
            continue
        groups_by_key.setdefault(key,{'basis':basis,'ids':[]})['ids'].append(row['supplement_id'])
    for key,group in groups_by_key.items():
        if len(group['ids'])<2:continue
        token='eq:'+hashlib.sha256(json.dumps(list(key)).encode()).hexdigest()[:16]
        for row in rows:
            if row['supplement_id'] in group['ids']:
                row['equivalence']={'key':token,'basis':group['basis'],'count':len(group['ids']),'supplementIds':sorted(group['ids']),'verified':False}
    # Updates first, newest version first; then DLC; identity breaks ties.
    updates=sorted([r for r in rows if r['package_type']=='update'],key=lambda r:(_version_key(r['version']),r['supplement_id']),reverse=True)
    rows=updates+sorted([r for r in rows if r['package_type']!='update'],key=lambda r:r['supplement_id'])
    limit=max(1,min(60,int(limit)));offset=max(0,min(200000,int(offset)));items=rows[offset:offset+limit]
    latest=next((r['version'] for r in updates if r['version']),None)
    return {**capabilities(),'schema':'gamesourcehub-rom-game-supplements-v1','contractVersion':1,'domain':'rom',
            'canonical_game_id':gid,'catalogRevision':revision,'selectedSourceId':source or None,
            'latestUpdateVersion':latest,'latestUpdateVersionVerified':False,
            'distinctSupplementCount':len({(r.get('equivalence') or {}).get('key') or r['supplement_id'] for r in rows}),
            'counts':{'update':len(updates),'dlc':len(rows)-len(updates)},
            'items':items,'total':len(rows),'limit':limit,'offset':offset,
            'nextOffset':offset+len(items) if offset+len(items)<len(rows) else None,
            'startsDownload':False,'requiresFullCatalogFetch':False,'linksIncluded':False}


def download_unit(release_id,supplement_id,*,canonical_game_id,catalog_revision,source=''):
    if not canonical_game_id or not catalog_revision:raise SelectionContextMismatch('supplement_base_context_required')
    payload,info,groups=_read(release_id,canonical_game_id,catalog_revision,source)
    if supplement_id not in groups:raise KeyError(supplement_id)
    group=groups[supplement_id]
    if group['ambiguous']:raise SelectionContextMismatch('supplement_identity_ambiguous')
    artifact=deepcopy(group['artifact'])
    facts=_version_facts(artifact)
    from app.services.rom_client_metadata import artifact_evidence
    from app.services.rom_payload_metadata import annotate
    artifact['integrity']=artifact_evidence(artifact)
    artifact=annotate(artifact,payload['platform'])
    selected_source=_source_id(payload,artifact)
    from app.services.rom_source_identity import project as project_source_identity
    provenance=project_source_identity(payload['_published_source_rows'],source)
    result={**capabilities(),**provenance,'schema':'gamesourcehub-rom-supplement-download-v1','contractVersion':1,'domain':'rom',
            'supplement_id':supplement_id,'unit_id':supplement_id,'base_release_id':release_id,
            'canonical_game_id':payload['canonical_game_id'],'catalogRevision':info['catalogRevision'],
            'platform':payload['platform'],'regions':payload.get('regions',[]),
            'package_type':artifact['package_type'],'artifact_selection':'one','artifacts':[artifact],
            'selectedSourceId':selected_source,'requestedSourceId':source or None,
            'source_id':selected_source,'sourceIdentity':{'id':selected_source,'state':'known' if selected_source else 'unknown','scope':'artifact_source_metadata','payloadVerified':False},
            'baseSourceIdentity':provenance['sourceIdentity'],
            'providerAuthorized':True,'authorizationBasis':'owner_designated_legitimate_provider',
            'acquisitionAllowed':True,'downloadConsentRequired':True,'startsDownload':False,'downloadReady':False,
            'content_verified':False,'downloadReadinessChecked':False,'automaticInstallSupported':False,
            'supplementalInstallContractVersion':1,'installAdapter':None,
            'baseRequirement':{'canonicalGameId':payload['canonical_game_id'],'platform':payload['platform'],
                'releaseId':release_id,'sourceId':selected_source,'installedVersion':None,'sha256':None,
                'titleId':facts['baseTitleId'],'baseFileInThisRelease':bool(payload.get('artifacts')),
                'localBaseReadinessRequired':True,'clientMustPreserveExistingBase':True},
            'resultVersion':facts['version'] if artifact['package_type']=='update' else None,
            'resultVersionNumber':facts['versionNumber'] if artifact['package_type']=='update' else None,'versionFacts':facts,'emulatorImportContextVerified':False,
            'installability':{'allowed':False,'reason':'supplement_install_manifest_unavailable','retryable':False},
            'blockers':[{'code':code,'owner':'gamesourcehub','retryable':False} for code in (
                'base_version_not_documented','base_payload_identity_not_documented',
                *(() if facts['version'] or facts['versionNumber'] is not None or artifact['package_type']!='update' else ('supplement_result_version_not_documented',)),
                'supplement_payload_not_verified','supplement_import_adapter_not_verified')],
            'validation':{'localSha256Required':True,'localHashAloneProvesAuthenticity':False,
                'networkTargetValidationRequired':True,'exactExpectationsMustMatchWhenPresent':True,
                'archiveInspectionRequired':True,'formatPlatformAndAdapterValidationRequired':True,
                'unsafePathsLinksAndOverwriteForbidden':True},
            'installationVerifiedByThisPlan':False,'runtimeVerified':False}

    from app.services.rom_reviewed_updates import certify_update
    return certify_update(result,payload)


def expose_legacy(unit):
    """Add paths to the existing shape, without changing its base artifacts."""
    unit.update(capabilities(),supplementsPath=_paths(unit['release_id']))
    for artifact in unit.get('supplemental_artifacts',[]):
        if artifact.get('package_type') in ('update','dlc') and _safe_url(artifact.get('url')):
            sid=_identity(unit,artifact);artifact.update(supplement_id=sid,downloadsPath=_paths(unit['release_id'],sid))
    return unit
