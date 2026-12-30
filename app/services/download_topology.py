"""Public display metadata for required files and alternative download candidates.

No resolver calls, no URL copies, no claim that equally named files share bytes.
"""
from __future__ import annotations
import hashlib
import re
from urllib.parse import urlsplit


def group_identity(option_id, group):
    part = 'part:'+str(group['part_index']) if group.get('part_index') is not None else 'payload'
    return 'grp:'+hashlib.sha256((str(option_id)+'|'+part).encode()).hexdigest()[:16]


def _hosting(uri):
    from app.catalog import container_resolver_type
    url=uri.get('final_url') or uri.get('url') or ''
    try:host=urlsplit(str(url)).hostname
    except ValueError:host=None
    resolver=uri.get('resolver_type') or uri.get('runtime_resolver_type') or container_resolver_type(url)
    unresolved=bool(resolver or (uri.get('resolution') or {}).get('required'))
    label=str(uri.get('sourceLabel') or uri.get('label') or '')
    declared=re.match(r'(?i)^(FileKeeper|DataNodes|GoFile|FuckingFast|Pixeldrain|VikingFile)\b',label)
    return {'entryHost':host,'declaredHoster':declared[1].casefold() if declared else None,
            'destinationHost':None if unresolved else host,'destinationKnown':not unresolved and bool(host),
            'requiresResolution':unresolved,'verification':'unresolved' if unresolved else 'url_only','fileEquivalenceVerified':False}


def describe_topology(contract, uris):
    """Decorate unit/preflight responses; the large raw catalogue stays compact."""
    from app.catalog import DownloadURI, _legacy_zovo_position_label
    by_id={u.get('uri_id'):u for u in uris if u.get('uri_id')}
    for position,uri in enumerate(uris,1):
        uri['hosting']=_hosting(uri)
        uri['selectionGroups']=[]
        probe=DownloadURI(url=uri.get('url') or uri.get('final_url') or '',filename=uri.get('filename'),label=uri.get('sourceLabel') or uri.get('label'),resolver_type=uri.get('resolver_type') or uri.get('runtime_resolver_type'))
        if _legacy_zovo_position_label(probe):
            uri.setdefault('sourceLabel',uri.get('label'))
            declared=uri['hosting']['declaredHoster']
            uri['label']=(declared+' · ' if declared else '')+'Zovo · lien '+str(position)
            uri['labelCorrection']='legacy_link_position_not_archive_part'
        filename=str(uri.get('filename') or '')
        source_label=uri.get('label') if uri.get('labelCorrection') else uri.get('sourceLabel') or uri.get('label')
        payload_filename=bool(re.search(r'(?i)\.(?:zip|rar|7z|tar|gz|bz2|xz|exe|msi|bin|iso|torrent|sh)(?:\.\d{3,4})?$',filename))
        label=(filename if payload_filename else source_label or filename) or 'Lien '+str(position)
        if uri['hosting']['requiresResolution'] and uri['hosting']['entryHost'] in {'zovo.to','www.zovo.to'} and not uri.get('filename') and not uri.get('labelCorrection'):
            label=str(label)+' · lien '+str(position)
        uri['displayLabel']=str(label)[:240]+' · '+str(uri['hosting']['entryHost'] or 'hôte inconnu')+(' · destination à résoudre' if uri['hosting']['requiresResolution'] else '')
    for option in contract.get('options') or []:
        groups=option.get('groups') or []
        option['selection_policy']='all_required_groups_one_candidate_each'
        option['requiredGroupCount']=sum(g.get('required',True) for g in groups)
        option['candidateCount']=sum(len(set(g.get('uri_ids') or [])) for g in groups)
        option['requiresResolvedFileListing']=any(by_id[uid]['hosting']['requiresResolution'] for g in groups for uid in g.get('uri_ids') or [] if uid in by_id)
        for group in groups:
            group['id']=group_identity(option.get('id'),group)
            group['selection']='one'
            group['uri_ids']=list(dict.fromkeys(group.get('uri_ids') or []))
            group['candidateCount']=len(group['uri_ids'])
            part=group.get('part_index');total=option.get('declared_part_total')
            group['displayLabel']=('Partie '+str(part)+(' / '+str(total) if total else '')) if part is not None else 'Fichier ou conteneur à résoudre' if option['requiresResolvedFileListing'] else 'Fichier'
            group['mirrorVerification']='conflicting_metadata' if group.get('issues') else 'unverified'
            group['candidates']=[]
            for position,uid in enumerate(group['uri_ids'],1):
                uri=by_id.get(uid)
                if uri is None:continue
                group['candidates'].append({'uri_id':uid,'position':position,'entryHost':uri['hosting']['entryHost'],
                    'declaredHoster':uri['hosting']['declaredHoster'],'destinationKnown':uri['hosting']['destinationKnown'],
                    'displayLabel':uri['displayLabel']})
                uri['selectionGroups'].append({'optionId':option['id'],'groupId':group['id'],'partIndex':part,
                    'partTotal':total,'candidatePosition':position,'candidateCount':group['candidateCount']})
        if option.get('multipart'):
            option['displayLabel']=str(option.get('displayLabel') or option.get('method') or '')+' · '+str(option['requiredGroupCount'])+' parties · '+str(option['candidateCount'])+' liens alternatifs'
    for uri in uris:
        if any(g['partIndex'] is not None or g['candidateCount']>1 for g in uri['selectionGroups']) or uri['hosting']['requiresResolution']:
            uri.setdefault('sourceLabel',uri.get('label'))
            uri['label']=uri['displayLabel']
    contract['display_contract_version']=1
    contract['fileEquivalenceVerified']=False
    return contract
