"""Exact reviewed metadata corrections; raw catalogues and URI/release IDs stay intact.

No fuzzy matching or remote lookup on a request path. Each correction requires the
published identity, release ID, source and complete source-title SHA to agree.
"""
from copy import deepcopy
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re


@lru_cache(maxsize=1)
def rules():
    payload=json.loads(Path(__file__).with_name('reviewed_release_identities.json').read_text())
    assert payload['schema']=='gamesourcehub-reviewed-release-identities-v1'
    values=payload['rules'];assert len(values)<=32
    return {r['releaseId']:r for r in values}


def correction(row, game_id=None):
    rule=rules().get(row.get('release_id'))
    if not rule:return None
    if (game_id or row.get('canonical_game_id'))!=rule['publishedGameId']:return None
    if row.get('source')!=rule['source']:return None
    if hashlib.sha256(str(row.get('title') or '').encode()).hexdigest()!=rule['titleSha256']:return None
    if rule.get('bindingKey'):
        from app import db
        binding=db.get_identity_binding(rule['bindingKey'])
        if binding and binding.get('locked'):return None
    return {'contractVersion':1,'reason':rule['reason'],'publishedCanonicalGameId':rule['publishedGameId'],
            'canonicalGameId':rule['targetGameId'],'reference':rule['reference'],
            'releaseIdPreserved':True,'downloadLinksChanged':False,'scope':'reviewed_metadata_identity'}


def corrected_row(row):
    fixed=correction(row)
    if fixed:
        row={**row,'canonical_game_id':fixed['canonicalGameId'],'identityCorrection':fixed}
    return row


def _title_key(value):
    return re.sub('[^a-z0-9]+','',str(value or '').casefold())


def reviewed_games(games):
    """Stream unaffected games; retain only the bounded set of related cards."""
    related={r[k] for r in rules().values() for k in ('publishedGameId','targetGameId')}
    held={}
    for game in games:
        gid=game.get('canonical_game_id') if isinstance(game,dict) else None
        if gid in related:held[gid]=deepcopy(game)
        else:yield game
    for rule in rules().values():
        origin=held.get(rule['publishedGameId']);target=held.get(rule['targetGameId'])
        if not origin:continue
        if not target or _title_key(target.get('display_title') or target.get('canonical_title'))!=_title_key(rule['targetTitle']):
            # Never guess a missing/renamed canonical destination. The raw association
            # remains visible for review, but its preflight is independently refused.
            continue
        releases=origin.get('releases') or []
        hits=[r for r in releases if isinstance(r,dict) and correction(r,rule['publishedGameId']) and r.get('release_id')==rule['releaseId']]
        if len(hits)!=1:continue
        row=hits[0]
        if any(r.get('release_id')==rule['releaseId'] for r in target.get('releases',[]) if isinstance(r,dict)):continue
        origin['releases']=[r for r in releases if r is not row]
        moved={**row,'identityCorrection':correction(row,rule['publishedGameId'])}
        target['releases']=[*(target.get('releases') or []),moved]
        for game in (origin,target):
            game['release_count']=len(game['releases'])
            game['latest_version']=None  # source versions remain explicit per release
    yield from held.values()


def repair_scan_items(items):
    """Apply the same reviewed evidence during ordinary scans/offline binding passes.

    This is never called by browsing/startup. It prevents an old positive automatic
    binding from recreating the reviewed error at the next catalogue publication.
    Locked user choices and unrelated source IDs are preserved.
    """
    from app import db
    by_source={r['source'] for r in rules().values()}
    touched=0
    for item in items:
        if item.source not in by_source:continue
        digest=hashlib.sha256(str(item.title or '').encode()).hexdigest()
        rule=next((r for r in rules().values() if r['source']==item.source and r['titleSha256']==digest),None)
        if not rule or not rule.get('bindingKey') or not rule.get('targetExternalIds'):continue
        stored=db.get_identity_binding(rule['bindingKey'])
        if stored and stored.get('locked'):continue
        current=str(item.steam_appid or (item.external_ids or {}).get('steam_appid') or '')
        old_steam=rule['publishedGameId'].rsplit(':',1)[-1]
        target=rule['targetExternalIds']
        if current and current not in (old_steam,target.get('steam_appid')):continue
        before=(item.steam_appid,dict(item.external_ids or {}))
        item.external_ids={k:v for k,v in (item.external_ids or {}).items() if k not in ('steam_appid','steam','steam_store_appid','steam_store','igdb_id','igdb')}
        item.external_ids.update(target)
        item.steam_appid=int(target['steam_appid'])
        item.extra=dict(item.extra or {})
        item.extra['reviewed_identity_correction']={'publishedCanonicalGameId':rule['publishedGameId'],
            'canonicalGameId':rule['targetGameId'],'reference':rule['reference'],'scope':'reviewed_metadata_identity'}
        stored_ids={str(k):str(v) for k,v in json.loads((stored or {}).get('external_ids_json') or '{}').items()}
        if stored_ids!=target or str((stored or {}).get('match_method') or '')!='reviewed_exact_release_identity':
            db.upsert_identity_binding(rule['bindingKey'],rule['targetTitle'],target,
                confidence=0.999,match_method='reviewed_exact_release_identity',locked=False)
        touched+=before!=(item.steam_appid,item.external_ids)
    return {'items_repaired':touched,'network_requests':0,'scope':'reviewed_exact_source_title'}
