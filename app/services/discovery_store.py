"""Additive store contract: paginated browse, explicit provenance and availability."""
from __future__ import annotations
from collections import OrderedDict
from contextlib import closing
import datetime as dt
import json
import threading
import time
from typing import Any
from urllib.parse import quote

from app.services import storefront as sf, discovery_rankings as rankings, execution_context as execution

LOCAL = {
    'recommended': ('À découvrir', 'metadata-quality', '', sf._SORT['recommended']),
    'top_50': ('Top 50 du catalogue', 'confidence-adjusted-rating', ' AND g.rating>0',
        '(g.rating * COALESCE(json_extract(g.card,\'$.rating_count\'),0) + 70.0*20) / (COALESCE(json_extract(g.card,\'$.rating_count\'),0)+20) DESC, g.score DESC, g.game_id'),
    'recently_added': ('Ajouts récents', 'catalogue-added-date', " AND g.added_at!=''", sf._SORT['recently_added']),
    'new_releases': ('Dernières sorties', 'game-launch-date', " AND g.launch_date!='' AND g.launch_date<=?", sf._SORT['new_releases']),
    'coop': ('À plusieurs en coopération', 'coop-metadata', ' AND g.coop=1', sf._SORT['recommended']),
    'split_screen': ('Sur le même écran', 'split-screen-metadata', " AND EXISTS(SELECT 1 FROM tags t WHERE t.game_id=g.game_id AND t.kind='mode' AND t.label='Split screen' COLLATE NOCASE)", sf._SORT['recommended']),
}


def contract() -> dict[str, Any]:
    from app.services.discovery_access import effective_access
    from app.services.store_downloads import preparation_status
    from app import __version__
    from app.services.launchers import contract as launcher_contract
    from app.services.launch_metadata import contract as launch_metadata_contract
    return {**launch_metadata_contract(),**launcher_contract(),**execution.contract(),'version': __version__, 'serverVersion': __version__,
            'storefronts': [{'domain': 'pc', 'bootstrapPath': '/api/discovery/bootstrap'},
                           {'domain': 'rom', 'bootstrapPath': '/api/rom-discovery/bootstrap'}],
            'dateEvidenceContractVersion':1,'versionDisplayContractVersion':1,'methodSizeEvidenceContractVersion':1,
            'versionInfoContractVersion': 1, 'selectionIdentityContractVersion': 1,
            'downloadTopologyDisplayVersion': 1, 'multipartMirrorsExplicit': True,
            'releaseListContractVersion': 1,
            'releaseListPagination': {'defaultLimit': 24, 'maxLimit': 60, 'maxOffset': 200000,
                'order': 'published_ordinal', 'generationParameter': 'catalog_revision',
                'generationMismatchStatus': 409, 'linksIncluded': False},
            'sourceIdentityContractVersion': 1, 'bonusEvidenceContractVersion':1, 'languageEvidenceContractVersion': 1,
            'releaseUnitContextParameters': ['canonical_game_id', 'catalog_revision', 'source_id','client_domain','execution_revision'],
            'installerHintsContractVersion': 1, 'installerHintsRequirePayloadVerification': True,
            'mediaRolesExplicit': True,
            'storeContractVersion': 1, 'supportsCatalogFreeBrowse': True, 'supportsCatalogFreeInstall': True,
            'requiresFullCatalogFetch': False, 'requiresLibraryImport': False,
            'effectiveAccess':effective_access(), 'downloadIndexPreparation':preparation_status(),
            # 0.1.431 (GameDeck GD-GSH-VERSION-MAGE-ARENA-20261202): ``freshness`` on release list items.
            'releaseFreshnessContractVersion': 1,
            # 0.1.433 (GameDeck GD-GSH-MULTI-FLAG-RAVENSWATCH-20261202): ``coop``/``multiplayer`` of
            # release rows are the game's modes; ``onlinePlay`` (releases, downloads) and
            # ``online_play_declared`` (catalogues) say what the release itself declares.
            'releaseOnlinePlayContractVersion': 1, 'releaseCoopMultiplayerScope': 'game',
            # 0.1.436 (GameDeck GD-GSH-STEAM-BUILD / GD-GSH-INDEX-503-20261203).
            'releaseSteamBuildContractVersion': 1, 'indexPreparingRetryAfterEstimated': True,
            # 0.1.441: unchanged releases served from the previous download index during a rebuild.
            'downloadIndexPreviousServedContractVersion': 1,
            'staleSnapshotServesReleasesWhenOnlyExecutionChanged': True,
            # 0.1.427 (GameDeck GD-GSH-INDEX-503-20261202): 503 codes of the downloads endpoint.
            'downloadIndexErrorCodes': {'index_preparing': 'build_in_progress_retry_after_from_progress',
                'index_unavailable': 'last_build_failed_or_unexpected_error_see_retryable'},
            'storeEndpoints': {'bootstrap': '/api/discovery/bootstrap', 'collections': '/api/discovery/collections',
                'collection': '/api/discovery/collections/{collection_id}',
                'releases': '/api/discovery/games/{canonical_game_id}/releases',
                'downloads': '/api/store-downloads/releases/{release_id}'},
            'downloadAccess': {'separateFromDiscovery': True, 'publicEnvironmentFlag': 'GSH_PUBLIC_DOWNLOADS',
                               'resolverPublicEnvironmentFlag': 'GSH_PUBLIC_RESOLVER',
                               'userSelectionRequired': True, 'startsDownloads': False},
            'rankingCollections': list(rankings.PRIMITIVES) + list(rankings.GAME_FEEDS),
            'requiresUserLibraryUpload': False,
            'clientRequirements': ['render-discovery-pages', 'select-one-release', 'consume-download-options', 'use-runtime-resolver-when-required']}


def bootstrap() -> dict[str, Any]:
    # Metadata-only clients must not need a games/unit request to start the cold
    # index rebuild. Explicit handshakes may prepare local caches even when automatic
    # post-publication prewarm is disabled; this never starts a source scan/download.
    from app.services.store_downloads import preparation_status, request_prewarm
    if not preparation_status()['ready']:request_prewarm()
    return {'schema': sf.SCHEMA, 'contractVersion': 1, **contract(), **sf.revision(),
            'homePath': '/api/discovery/home', 'capabilitiesPath': '/api/discovery/capabilities',
            'gamesPath': '/api/discovery/games', 'metadataPath': '/api/discovery/metadata',
            'recommendationsPath': '/api/discovery/recommendations',
            'revisionPath': '/api/discovery/revision', 'facetsPath': '/api/discovery/facets',
            'cardsPath': '/api/discovery/cards', 'detailPathTemplate': '/api/discovery/games/{canonical_game_id}',
            'catalogueImport': {'required': False, 'automatic': False},
            'rankings': rankings.status(), 'attribution': {'name': 'GameSourceHub', 'providers': ['IGDB']},
            'scope': 'pc', 'maxPageSize': 60, 'queryMaxLength': 150, 'recommendationSeedsMax': 8, 'recommendationExclusionsMax': 100}


def collections(*, _cache=None, _state=None) -> dict[str, Any]:
    items = [{'id': key, 'title': info[0], 'strategy': info[1], 'provider': 'GameSourceHub',
              'available': True, 'heuristic': key in {'recommended', 'top_50'},
              'gamesPath': '/api/discovery/collections/' + key, 'maxItems': 50 if key == 'top_50' else None}
             for key, info in LOCAL.items()]
    cache = rankings.shared() if _cache is None else _cache
    state = rankings.status(_cached=cache) if _state is None else _state
    if not state['available']: cache = {}
    for key, definition in {**rankings.PRIMITIVES, **rankings.GAME_FEEDS}.items():
        feed = cache.get('feeds', {}).get(key)
        age = max(0, time.time() - feed.get('updatedUnix', 0)) if feed else None
        usable = bool(feed) and age < rankings.MAX_STALE_SECONDS
        items.append({'id': key, 'title': definition[0], 'provider': 'IGDB', 'available': usable,
            'reason': None if usable else 'rankings_not_available', 'heuristic': False,
            'updatedAt': dt.datetime.fromtimestamp(feed['updatedUnix'], dt.timezone.utc).isoformat() if feed else None,
            'stale': bool(feed) and age >= state['refreshHours'] * 3600,
            'gamesPath': '/api/discovery/collections/' + key, 'maxItems': 50})
    return {'schema': sf.SCHEMA, 'items': items, 'count': len(items), 'rankings': state,
            'requiresFullCatalogFetch': False}


def _page(items, total, limit, offset, **extra):
    return {'schema': sf.SCHEMA, 'items': items, 'total': total, 'limit': limit, 'offset': offset,
            'nextOffset': offset + len(items) if offset + len(items) < total else None,
            'requiresFullCatalogFetch': False, 'requiresLibraryImport': False, **extra}


@sf._cached_browse
def _local_collection(collection_id: str, limit: int, offset: int) -> dict[str, Any]:
    sf.ensure_ready()
    title, strategy, condition, order = LOCAL[collection_id]
    args = [dt.date.today().isoformat()] if collection_id == 'new_releases' else []
    where = " WHERE g.identity_class NOT IN ('mod','auxiliary','composite')" + condition
    with closing(sf._read_conn()) as con:
        count = con.execute('SELECT COUNT(*) FROM games g' + where, args).fetchone()[0]
        if collection_id == 'top_50': count = min(50, count)
        rows = sf._rows(con, where, args, order, min(limit, max(0, count-offset)), offset) if offset < count else []
    return _page(rows, count, limit, offset, collectionId=collection_id, title=title,
                 provider='GameSourceHub', strategy=strategy, heuristic=collection_id in {'top_50', 'recommended'},
                 methodology={'priorMean':70,'priorVotes':20,'notPopularity':True} if collection_id=='top_50' else None)


def _mapped_cards(feed, cache, *, available_only: bool):
    sf.ensure_ready()
    requested = ['pc:igdb:' + str(row['igdbId']) for row in feed['rows']]
    with closing(sf._read_conn()) as con:
        mapping = sf._canonical_for_ids(con, requested)
        cards = {gid: execution.decorate_card(json.loads(row)) for gid, row in con.execute('SELECT game_id,card FROM games WHERE game_id IN (' + ','.join('?' for _ in set(mapping.values())) + ')', tuple(set(mapping.values())))} if mapping else {}
    results = []; seen = set()
    for rank, row in enumerate(feed['rows'], 1):
        alias = 'pc:igdb:' + str(row['igdbId']); canonical = mapping.get(alias)
        if canonical and canonical in cards:
            card = cards[canonical]
            if card.get('identity_class') in sf._BASE_EXCLUDE: continue
        else:
            if available_only or execution.scope(): continue
            game = cache.get('games', {}).get(str(row['igdbId']))
            if not game: continue  # Not PC, unresolved or malformed provider metadata.
            card = {**game, 'title': game['display_title'], 'release_count': 0, 'source_count': 0, 'sources': [],
                    'availability': {'state': 'metadata_only', 'hasReleaseCandidates': False, 'downloadReadinessChecked': False},
                    'detailPath': '/api/discovery/games/' + quote(alias, safe=''), 'releasesPath': None,
                    'media_cover_path': None, 'media_background_path': None}
        if card['canonical_game_id'] in seen: continue
        seen.add(card['canonical_game_id'])
        results.append({**execution.decorate_card(card), 'ranking': {'position': rank, 'value': row['value'], 'metric': feed['metric'],
                                          'provider': feed['source'], 'calculatedAt': row.get('calculatedAt')}})
        if len(results) >= 50: break
    return results


def collection(collection_id: str, *, limit: int = 24, offset: int = 0, available_only: bool = True, _cache=None, _state=None) -> dict[str, Any]:
    limit = min(60, max(1, int(limit))); offset = max(0, int(offset))
    if collection_id in LOCAL:
        return _local_collection(collection_id, limit, offset)
    if collection_id not in rankings.PRIMITIVES and collection_id not in rankings.GAME_FEEDS:
        raise ValueError('collection inconnue')
    cache = rankings.shared() if _cache is None else _cache
    state = rankings.status(_cached=cache) if _state is None else _state
    if not state['available']: cache = {}
    feed = cache.get('feeds', {}).get(collection_id)
    if not feed or time.time() - feed.get('updatedUnix', 0) >= rankings.MAX_STALE_SECONDS:
        return _page([], 0, limit, offset, collectionId=collection_id, available=False,
                     emptyReason='rankings_not_available', rankings=state, provider='IGDB', heuristic=False)
    items = _mapped_cards(feed, cache, available_only=available_only)
    return _page(items[offset:offset+limit], len(items), limit, offset, collectionId=collection_id,
        title=feed['title'], available=True, availableOnly=available_only, provider=feed['source'],
        metric=feed['metric'], heuristic=False, updatedAt=dt.datetime.fromtimestamp(feed['updatedUnix'], dt.timezone.utc).isoformat(),
        stale=time.time()-feed['updatedUnix'] >= state['refreshHours']*3600,
        sampleLimit=feed.get('sampleLimit',100), population='PC games matched from a bounded provider sample',
        sourcePositionsPreserved=True, attribution=state['attribution'])


# 0.1.445: the assembled home, per snapshot, rankings file, scope, date and section size.
# It was rebuilt on every call, If-None-Match revalidations included (48-56 ms locally once
# the rankings copy was gone). Entries are shared and read-only; see home().
_HOME_LOCK = threading.Lock()
_HOME_CACHE: OrderedDict = OrderedDict()
_HOME_CACHE_MAX = 8


def _stat(path) -> tuple | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _rankings_flags(cache, state) -> tuple:
    """What home reads of the rankings beyond the file: the state (its age excepted) and,
    per feed, the time-dependent « usable » and « stale » of collections()/collection()."""
    now = time.time()
    feeds = (cache or {}).get('feeds', {}) if state['available'] else {}
    flags = []
    for key in (*rankings.PRIMITIVES, *rankings.GAME_FEEDS):
        feed = feeds.get(key)
        age = max(0, now - feed.get('updatedUnix', 0)) if feed else None
        flags.append((key, bool(feed) and age < rankings.MAX_STALE_SECONDS,
                      bool(feed) and age >= state['refreshHours'] * 3600))
    return (json.dumps({k: v for k, v in state.items() if k != 'ageSeconds'}, sort_keys=True, default=str), tuple(flags))


def home(*, section_limit: int = 12) -> dict[str, Any]:
    sf.ensure_ready()
    cache = rankings.shared()
    state = rankings.status(_cached=cache)
    before = _stat(sf._path())
    key = None
    if before is not None:
        key = (str(sf._path()), before, dt.date.today().isoformat(), execution.scope(), int(section_limit),
               _stat(rankings._path()), _rankings_flags(cache, state))
        with _HOME_LOCK:
            hit = _HOME_CACHE.get(key)
            if hit is not None:
                _HOME_CACHE.move_to_end(key)
        if hit is not None:
            # A new top-level dict: readers update its first level (revision, clientDomain);
            # nested sections are shared and never changed. The age follows the request.
            return {**hit, 'rankings': state}
    payload = _home(section_limit=section_limit, cache=cache, state=state)
    if key is not None and _stat(sf._path()) == before:
        with _HOME_LOCK:
            _HOME_CACHE[key] = payload
            _HOME_CACHE.move_to_end(key)
            while len(_HOME_CACHE) > _HOME_CACHE_MAX:
                _HOME_CACHE.popitem(last=False)
        return {**payload}
    return payload


def _home(*, section_limit: int, cache, state) -> dict[str, Any]:
    payload = sf.home(section_limit=section_limit)
    for section in payload['sections']:
        section.update(provider='GameSourceHub', heuristic=section['id'] == 'recommended',
                       gamesPath='/api/discovery/games?' + ('coop=true' if section['id']=='coop' else 'multiplayer=true' if section['id']=='multiplayer' else 'split_screen=true' if section['id']=='split_screen' else 'sort='+section['id']))
    top = collection('top_50', limit=section_limit)
    payload['sections'].insert(1, {'id':'top_50','title':top['title'],'items':top['items'],'gamesPath':'/api/discovery/collections/top_50','heuristic':True,'provider':'GameSourceHub'})
    for descriptor in collections(_cache=cache, _state=state)['items']:
        if descriptor['provider']=='IGDB' and descriptor['available']:
            page = collection(descriptor['id'], limit=section_limit, _cache=cache, _state=state)
            payload['sections'].append({**descriptor, 'items':page['items'], 'total':page['total']})
    payload.update(storeContractVersion=1, requiresFullCatalogFetch=False, rankings=state,
                   collectionsPath='/api/discovery/collections', featured=next((r for s in payload['sections'] for r in s['items'] if r.get('media_cover_path')), None))
    return payload


def detail(game_id: str) -> dict[str, Any]:
    try:
        payload = sf.detail(game_id)
        metadata=payload.get('metadata') or {}
        metadata['descriptionInfo']={'locale':None,'provider':metadata.get('metadata_source') or None,'translated':False,'fallback':None,'localeVerified':False,'updatedAt':None}
        card=payload.get('card') or {}
        payload['artworkInfo']=artwork_info(card)
        payload['catalogRevision']=sf.revision()['catalogRevision']
        payload.update(releasesPath='/api/discovery/games/' + quote(payload['canonical_game_id'], safe='') + '/releases',
                       requiresFullCatalogFetch=False)
        return payload
    except KeyError:
        prefix='pc:igdb:'
        value=game_id.removeprefix(prefix)
        if not game_id.startswith(prefix) or not value.isdigit(): raise
        cache=rankings.shared(); state=rankings.status(_cached=cache)
        if not state['available']: cache={}
        game=cache.get('games',{}).get(value)
        if not game: raise
        card={**game,'title':game['display_title'],'release_count':0,'source_count':0,'sources':[],
              'availability':{'state':'metadata_only','hasReleaseCandidates':False,'downloadReadinessChecked':False}}
        return {**sf.provider_certificate(),'schema':sf.SCHEMA,'canonical_game_id':game_id,'card':execution.decorate_card(card),'metadata':game,'releases':[],
                'releasesPath':None,'downloadLinksIncluded':False,'requiresFullCatalogFetch':False,'requiresLibraryImport':False,
                'metadataOnly':True,'attribution':state['attribution']}


def recommendations(seed_ids: list[str], *, limit: int = 24, exclude_ids: list[str] | None = None) -> dict[str, Any]:
    result = sf.recommendations(seed_ids, limit=limit, exclude_ids=exclude_ids)
    if result['items']:
        result.update(fallbackUsed=False, coldStart=False)
        return result
    sf.ensure_ready()
    requested = list(dict.fromkeys(seed_ids[:8] + (exclude_ids or [])[:100]))
    with closing(sf._read_conn()) as con:
        blocked = list(set(sf._canonical_for_ids(con, requested).values()))
        where = " WHERE g.identity_class NOT IN ('mod','auxiliary','composite')"
        if blocked:
            where += ' AND g.game_id NOT IN ('+','.join('?' for _ in blocked)+')'
        rows = sf._rows(con, where, blocked, sf._SORT['recommended'], min(60,max(1,limit)), 0)
    for card in rows:
        card['recommendationReason'] = {'strategy':'metadata-quality-fallback','seedIds':result['seedIds']}
    result.update(items=rows, strategy='metadata-quality-fallback', fallbackUsed=True,
                  coldStart=not bool(result['seedIds']), personalized=False)
    return result


def _batch_with_external(ids: list[str], *, metadata: bool) -> dict[str, Any]:
    result = sf.metadata(ids) if metadata else sf.cards(ids)
    # 0.1.445: the rankings cache is read (never copied) and only for missing IGDB ids.
    if any(requested.startswith('pc:igdb:') for requested in result['missing']):
        snapshot = rankings.shared()
        state = rankings.status(_cached=snapshot)
        cached = snapshot.get('games', {}) if state['available'] else {}
    else:
        cached = {}
    found = {row['requested_game_id']: row for row in result['items']}
    for requested in result['missing']:
        if not requested.startswith('pc:igdb:'): continue
        game = cached.get(requested.removeprefix('pc:igdb:'))
        if game:
            found[requested] = {**execution.decorate_card(game), 'requested_game_id':requested, 'requested_id':requested,
                'title':game['display_title'], 'metadataOnly':True, 'release_count':0,
                'availability':{'state':'metadata_only','hasReleaseCandidates':False,'downloadReadinessChecked':False}}
    result['items'] = [found[key] for key in dict.fromkeys(ids) if key in found]
    result['missing'] = [key for key in dict.fromkeys(ids) if key not in found]
    result['requiresFullCatalogFetch'] = False
    if metadata and any(row.get('metadataOnly') for row in result['items']):
        result['metadataSource'] = 'canonical-index-and-igdb-cache'
    return result


def cards(ids: list[str]) -> dict[str, Any]:
    return _batch_with_external(ids, metadata=False)


def metadata(ids: list[str]) -> dict[str, Any]:
    return _batch_with_external(ids, metadata=True)


def artwork_info(card):
    """Safe role/dimension provenance from the existing image registry; no fetch."""
    import re
    import sqlite3
    from urllib.parse import urlsplit
    from app.paths import state_root
    result={}
    paths={'cover':card.get('media_cover_path'),'background':card.get('media_background_path')}
    overrides={}
    override_path=state_root()/'data/catalog-admin-overrides.json'
    try:
        if override_path.stat().st_size<=2*1024*1024:
            overrides=json.loads(override_path.read_text()).get('games',{}).get('canonical:'+str(card.get('canonical_game_id')),{}).get('artwork',{})
    except (OSError,ValueError,AttributeError):pass
    connection=None
    try:
        path=state_root()/'data/media-cache/media.sqlite'
        try:
            if path.is_file():connection=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=.2)
        except (OSError,sqlite3.Error):pass
        for role,path in paths.items():
            entry={'role':role,'path':path,'width':None,'height':None,'provider':None,'manual':None,'revision':None}
            match=re.fullmatch(r'/api/media/assets/([a-f0-9]{64})',str(path or ''))
            if connection is not None and match:
                try:
                    row=connection.execute('SELECT width,height,source_url,content_sha256 FROM assets WHERE asset_key=?',(match[1],)).fetchone()
                    if row:
                        entry.update(width=row[0] or None,height=row[1] or None,provider='IGDB' if urlsplit(row[2]).hostname=='images.igdb.com' else 'source',revision=row[3] or match[1])
                        if overrides.get(role)==row[2]:entry['manual']=True
                except sqlite3.Error:pass
            result[role]=entry
    finally:
        if connection is not None:connection.close()
    return result
