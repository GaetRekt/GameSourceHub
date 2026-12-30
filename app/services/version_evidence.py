"""Conservative version families, independent of source names or installer engines."""
from datetime import datetime
import hashlib
import json
import re


_DECLARABLE = ('windows', 'linux', 'macos')
_SIZE_LABEL = re.compile(r'(?i)(?:from\s+|~\s*)?\d+(?:[.,]\d+)?\s*(?:[KMGT]i?B|Go|Mo)')


def declared_platforms(value):
    """Systems a source extension declares for the files of one release (0.1.416).

    ``CatalogItem.declared_payload_platforms``: the extension knows where its releases come
    from (a Linux section of a forum, a Windows installer) without a rule naming its site in
    the core. Only « windows », « linux » and « macos » are accepted; anything else is « not
    declared »."""
    if not isinstance(value, (list, tuple)):
        return None
    out = []
    for item in value:
        name = str(item or '').casefold()
        if name in _DECLARABLE and name not in out:
            out.append(name)
    return out or None


def release_platforms(source, *, variant=None, declared=None):
    declared = declared_platforms(declared)
    if declared:
        return declared
    source = str(source or '').casefold()
    if source=='appnetica':
        return {'appnetica_windows':['windows'],'appnetica_linux':['linux'],'appnetica_macos':['macos']}.get(str(variant or '').casefold())
    if 'torrminatorr' in source and 'linuxrulez' in source: return ['linux']
    if source in {'dodi','dodi repack','fitgirl','fitgirl repacks','steamrip','online-fix.me','online-fix'}: return ['windows']
    # 0.1.385: gamepciso.com only distributes Windows installers (ElAmigos, DODI, repacks),
    # and its collector marks every release « windows ». Without this contract none of its
    # 31 567 releases reached GameDeck.
    if source in {'game pc iso','gamepciso'}: return ['windows']
    return None


def payload_platforms(row):
    """What the files of one release are for, as the list of a game's releases says it.

    0.1.395 (GameDeck GD-GSH-PLATFORMS-20261128). Same contract as ``versionInfo.platforms``:
    the systems a source declares for its own files, never the platforms of the game. An
    empty list means « not known », not « none »."""
    if not isinstance(row, dict): return []
    return list(release_platforms(row.get('source'), variant=row.get('release_variant'),
                                  declared=row.get('declared_payload_platforms')) or [])


def describe(raw, *, title=None, source=None, game_id=None, platforms=None, variant=None):
    text = raw.strip() if isinstance(raw, str) and len(raw) <= 96 else ''
    title = str(title or '')[:512]
    editions = [name for name in ('gog','steam') if re.search(r'\['+name+r'\]|\('+name+r'\)|\b'+name+r'\s+edition\b', title, re.I)]
    edition = editions[0] if len(editions) == 1 else None
    scheme = 'unknown'; value = None; precision = None; label_issue = None
    match = re.fullmatch(r'(?i)steam\s*build\s*[:#-]?\s*(\d{1,12})', text)
    if match:
        scheme='steam_build';value=int(match[1]);edition='steam' if not editions else edition
    elif re.fullmatch(r'\d{12}|\d{14}', text):
        scheme='source_label'
        try:
            date = datetime.strptime(text, '%Y%m%d%H%M' if len(text)==12 else '%Y%m%d%H%M%S')
            if 1990 <= date.year <= 2100:
                scheme='build_timestamp';precision='minute' if len(text)==12 else 'second';value=date.isoformat()
        except ValueError: pass
    elif numeric := re.fullmatch(r'(?i)(?:v\s*\.?\s*|\.)?(\d{1,8}(?:\.\d{1,8}){1,3})', text):
        # « V 1.17.2 » (a store's « Current Version » field), « v.1.2 » and the « .1.9.7.14 »
        # left by a « (v.1.9.7.14) » title are the same numeric release as « 1.17.2 ».
        scheme='numeric_release';value=[int(p) for p in numeric[1].split('.')]
    elif re.fullmatch(r'(?i)build\s*[:#-]?\s*\d{1,12}|b\s+\d{4,12}',text):
        scheme='source_build'  # a generic "Build" is not evidence of a Steam build
    elif _SIZE_LABEL.fullmatch(text):
        # « From 68.5 GB » read from a « (From 68.5 GB) » title: a size, not a version.
        scheme='unknown';label_issue='size_not_version'
    elif text:
        scheme='source_label'
    comparable = None
    conflict = len(editions)>1 or bool(match and edition and edition!='steam')
    if (scheme in {'steam_build','build_timestamp','numeric_release'} and not conflict
            and edition and game_id and source and isinstance(platforms,list) and len(platforms)==1):
        scope=[game_id,str(source).strip().casefold(),platforms,edition,scheme,precision,str(variant or 'unknown')]
        comparable='vcmp:'+hashlib.sha256(json.dumps(scope,sort_keys=True).encode()).hexdigest()[:24]
    from app.services.client_evidence import version_display
    return {**version_display(raw,source),'raw':raw,'kind':'source_label','verified':False,'scheme':scheme,'comparableKey':comparable,
            'sortValue':value if comparable else None,'edition':edition,'platforms':platforms,
            'precision':precision,'timezone':None,'comparisonPolicy':'same_nonnull_key_only',
            'provenance':'parsed_source_label' if text else None,'editionConflict':conflict,
            'labelIssue':label_issue}


def selection_identity(release):
    """Only stable selection material; never URLs/cookies/installer observations."""
    options=[]
    for option in release.get('download_options',{}).get('options',[]):
        entry={key:option.get(key) for key in ('id','method','package_type','completeness')}
        entry['groups']=sorted([{**{k:v for k,v in g.items() if k in {'required','readiness','part_index','issues'}},'uri_ids':sorted(set(g.get('uri_ids') or []))} for g in option.get('groups',[])],key=lambda g:json.dumps(g,sort_keys=True))
        options.append(entry)
    material={'game':release.get('canonical_game_id'),'release':release.get('release_id'),
              'source':release.get('source'),'version':release.get('version'),
              'uris':sorted(release.get('uri_ids') or []),'options':sorted(options,key=lambda o:str(o['id']))}
    access=[{'uriId':uid,'access':uri['link_access']} for uid,uri in zip(release.get('uri_ids') or [],release.get('uris') or []) if isinstance(uri,dict) and uri.get('link_access')]
    if access:material['publicLinkAccess']=sorted(access,key=lambda x:x['uriId'])
    digest=hashlib.sha256(json.dumps(material,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return {'schema':'gamesourcehub-selection-identity-v1','release_id':release.get('release_id'),
            'canonical_game_id':release.get('canonical_game_id'),'catalogRevision':release.get('catalogRevision'),
            'releaseRevision':digest,'optionIds':[o['id'] for o in options],
            'requiresFreshPreflight':True,'containsResolvedTargets':False}
