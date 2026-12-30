"""Presentation families backed by a verified IGDB ID; editions keep their IDs."""
import copy
import json
import re
import unicodedata
import threading
import time
from contextlib import closing
from urllib.parse import quote,urlencode
from datetime import date
from app.services import rom_discovery as r,media_cache as media
from app.services.discovery_errors import check_catalog_revision
from app.rom_metadata import platform_label

BASE='/api/rom-discovery/families'

# 0.1.378: family pages and facets only change with the snapshot revision. Pages keep
# 60 s at most (cover URLs appear as media get cached), facets the whole revision; live
# snapshot info (rebuild, stale) is merged on every hit, like rom_discovery.games.
_CACHE={};_CACHE_LOCK=threading.Lock();_CACHE_MAX=128


def _cached(kind,params,ttl,compute,catalog_revision=''):
    with closing(r._connect()) as con:info=r._info(con)
    check_catalog_revision(catalog_revision,info)
    key=(kind,str(r._path()),info['catalogRevision'],tuple(sorted(params.items())));now=time.monotonic()
    with _CACHE_LOCK:hit=_CACHE.get(key)
    if hit and (ttl is None or now-hit[0]<ttl):return {**copy.deepcopy(hit[1]),**info}
    value=compute()
    if value.get('catalogRevision')==info['catalogRevision']:
        with _CACHE_LOCK:
            if len(_CACHE)>=_CACHE_MAX:
                for old in sorted(_CACHE,key=lambda k:_CACHE[k][0])[:_CACHE_MAX//4]:_CACHE.pop(old,None)
            _CACHE[key]=(now,copy.deepcopy(value))
    return value


def build(con):
    con.executescript('CREATE TABLE family_members(family_id TEXT,game_id TEXT PRIMARY KEY); CREATE INDEX family_lookup ON family_members(family_id,game_id);'
                      'CREATE TABLE family_aliases(alias_id TEXT PRIMARY KEY,family_id TEXT NOT NULL);')
    facts={};members=[]
    # 0.1.445: read only the six fields used here (a JSON array, so values keep their JSON
    # types) instead of every game's full metadata, fetched all at once: +1.27 GiB at the
    # peak of the ROM snapshot build for 140,000 games.
    for gid,wire in con.execute("SELECT id,json_extract(meta,'$.identity_status','$.external_ids.igdb_id','$.officialTitle',"
                                "'$.igdb_launch_date','$.publisher','$.developer') FROM games WHERE json_extract(meta,'$.content_type')='game'"):
        status,igdb,title,launch,publisher,developer=json.loads(wire)
        fid='rom-family:igdb:'+str(igdb) if status=='matched' and type(igdb)is int and igdb>0 else 'rom-family:edition:'+gid
        members.append((fid,gid))
        if fid.startswith('rom-family:igdb:'):
            facts.setdefault(fid,[]).append({'officialTitle':title,'igdb_launch_date':launch,'publisher':publisher,'developer':developer})
    con.executemany('INSERT INTO family_members VALUES(?,?)',members)
    members=None
    merge_same_name(con,facts)
    facts=None
    # 0.1.394: one row per family that has a game version, with the title it is sorted by.
    # The unfiltered list (first page of every client) read every game and sorted them on
    # each request: 0.5 s on a fast disk, 1.1 s median in production.
    con.execute('CREATE TABLE families(family_id TEXT PRIMARY KEY,sort_title TEXT)')
    con.execute("INSERT INTO families SELECT f.family_id,MIN(g.title) FROM family_members f JOIN games g ON g.id=f.game_id "
                "WHERE EXISTS(SELECT 1 FROM variants v WHERE v.game_id=g.id AND v.content_type='game') GROUP BY f.family_id")
    con.execute('CREATE INDEX families_order ON families(sort_title COLLATE NOCASE,family_id)')


def condition(q='',platform='',source='',genre='',region='',language='',available_only=False,has_candidates=False,acquirable_only=False,flag='',prefilter=True):
    from app.services.rom_discovery import platform_id;platform=platform_id(platform)
    clauses=["EXISTS(SELECT 1 FROM variants v WHERE v.game_id=g.id AND v.content_type='game'" ];args=[]
    if source:clauses[0]+=' AND EXISTS(SELECT 1 FROM variant_sources vs WHERE vs.game_id=v.game_id AND vs.variant_id=v.id AND vs.source_id=?)';args.append(source)
    if has_candidates:clauses[0]+=' AND v.usable=1'
    if acquirable_only:
        from app.services.rom_discovery import ACQUIRABLE_CONDITION
        clauses[0]+=ACQUIRABLE_CONDITION
    if available_only:
        eligible,values=r.reviewed_plan_condition();clauses[0]+=' AND ('+eligible+')';args+=values
    for field,value in [('regions',region),('languages',language),('flags',flag)]:
        if value:clauses[0]+=" AND EXISTS(SELECT 1 FROM json_each(v.payload,'$."+field+"') WHERE value=? COLLATE NOCASE)";args.append(value)
    clauses[0]+=')'
    if source and prefilter and SOURCE_PREFILTER:
        # 0.1.445: necessary for the variant clause above, driven by the source_lookup index.
        # The planner otherwise read every family member and probed its variants: 0.86 s
        # locally for a source page, 0.19 s with it (same families, same totals).
        clauses.insert(0,'g.id IN (SELECT vs.game_id FROM variant_sources vs WHERE vs.source_id=?)');args.insert(0,source)
    if platform:clauses.append('g.platform=?');args.append(platform)
    if genre:clauses.append('EXISTS(SELECT 1 FROM game_genres gg WHERE gg.game_id=g.id AND gg.genre_id=?)');args.append(genre)
    for clause,value in r.search_clauses(q):clauses.append(clause);args.append(value)
    return ' AND '.join(clauses),args


_LEGAL=re.compile(r'\b(?:inc|incorporated|corp|corporation|co|ltd|limited|llc|gmbh|sa|srl|kk|plc|the|software|entertainment|games|game|interactive|studios|studio|productions|publishing|media|digital|company)\b')


def _name_key(name):
    text=unicodedata.normalize('NFKD',str(name or '')).casefold().replace('&',' and ')
    text=''.join(c for c in text if not unicodedata.combining(c))
    return re.sub(r'[\W_]+','',text)


def _companies(metas):
    out=set()
    for meta in metas:
        for field in ('publisher','developer'):
            for part in re.split(r'[,/;]|\s&\s|\sand\s',str(meta.get(field) or '')):
                key=re.sub(r'[\W_]+','',_LEGAL.sub(' ',part.casefold()))
                if len(key)>=3:out.add(key)
    return out


def merge_same_name(con,facts):
    """0.1.420: one family for the same game released on several consoles under one name.

    IGDB often keeps a separate record per console version (« James Bond 007: The World Is Not
    Enough » on N64, PlayStation and Game Boy Color: three IDs, one name, 2000–2001), so the store
    showed the same game several times (reported by the owner on 1 December 2026). Two IGDB
    families join when their official IGDB name is the same (letters and digits, accents and
    punctuation ignored) and their earliest console release is at most one year apart. A
    one-word name (« Boxing », « Goal », « Batman ») also needs a publisher or developer in
    common: those names are shared by unrelated games. Editions keep their own IDs, platforms
    and files; hacks, betas and unmatched editions are not IGDB families and stay apart. The
    family with the most editions keeps its ID (then the lowest IGDB ID); the others become
    aliases that still open it."""
    groups={}
    for fid,metas in facts.items():
        names=sorted({str(m.get('officialTitle') or '').strip() for m in metas if m.get('officialTitle')})
        years=sorted(int(d[:4]) for m in metas for d in [str(m.get('igdb_launch_date') or '')] if d[:4].isdigit())
        key=_name_key(names[0]) if names else ''
        if not key or not years or not re.search(r'[a-z]',key):continue
        groups.setdefault(key,[]).append({'fid':fid,'year':years[0],'members':len(metas),'companies':_companies(metas),
                                          'words':len(re.findall(r'[\w]+',names[0]))})
    parent={}
    def root(x):
        while parent.get(x,x)!=x:x=parent[x]
        return x
    merged=0
    for families in groups.values():
        if len(families)<2:continue
        for i,a in enumerate(families):
            for b in families[i+1:]:
                if abs(a['year']-b['year'])>1:continue
                if (a['words']<2 or b['words']<2) and not a['companies']&b['companies']:continue
                ra,rb=root(a['fid']),root(b['fid'])
                if ra!=rb:parent[rb]=ra
    clusters={}
    sizes={fid:len(metas) for fid,metas in facts.items()}
    for fid in list(parent):clusters.setdefault(root(fid),set()).add(fid)
    for top,members in clusters.items():
        members.add(top)
        keep=sorted(members,key=lambda f:(-sizes.get(f,0),int(f.rsplit(':',1)[1])))[0]
        for fid in members-{keep}:
            con.execute('UPDATE family_members SET family_id=? WHERE family_id=?',(keep,fid))
            con.execute('INSERT OR REPLACE INTO family_aliases VALUES(?,?)',(fid,keep))
            merged+=1
    return merged


def resolve(con,fid):
    """Family ID after a merge (0.1.420); an unknown ID is returned as is."""
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='family_aliases'").fetchone():
        row=con.execute('SELECT family_id FROM family_aliases WHERE alias_id=?',(fid,)).fetchone()
        if row:return row[0]
    return fid


def card(con,fid):
    rows=con.execute('SELECT g.id,g.title,g.platform,g.cover,g.meta FROM games g JOIN family_members f ON f.game_id=g.id WHERE f.family_id=? ORDER BY g.platform,g.id',(fid,)).fetchall()
    if not rows:raise KeyError(fid)
    # Representative artwork belongs to this very IGDB identity, never a similar title.
    rows.sort(key=lambda row:(not bool(row[3]),json.loads(row[4]).get('artworkEvidence',{}).get('provider')!='igdb',row[2],row[0]))
    base=r._card(con,rows[0]);platforms=sorted({row[2] for row in rows})
    has_aliases=con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='family_aliases'").fetchone()
    merged=[x[0] for x in con.execute('SELECT alias_id FROM family_aliases WHERE family_id=? ORDER BY alias_id',(fid,))] if has_aliases else []
    # 0.1.378: start from the family. Without statistics SQLite drove this join from every
    # game version (by_type index): 156 ms per card, 24 s for a page of 60 families.
    variants=con.execute("SELECT v.usable,v.payload FROM family_members f CROSS JOIN variants v ON v.game_id=f.game_id WHERE f.family_id=? AND v.content_type='game'",(fid,)).fetchall()
    payloads=[json.loads(x[1]) for x in variants];sources=con.execute('SELECT vs.source_id,MIN(vs.label),COUNT(DISTINCT vs.variant_id) FROM variant_sources vs JOIN family_members f ON f.game_id=vs.game_id WHERE f.family_id=? GROUP BY vs.source_id ORDER BY MIN(vs.label)',(fid,)).fetchall()
    from app.services.rom_certification import game_manifest
    reviewed_count=sum(bool(row[0]) and bool(game_manifest(json.loads(row[1]))) for row in variants)
    base.update(reviewed_payload_manifest_release_count=reviewed_count,id=fid,canonical_game_id=None,family_id=fid,groupingContractVersion=1,
        groupingEvidence=('same_igdb_name_across_consoles' if merged else 'verified_igdb_identity') if fid.startswith('rom-family:igdb:') else 'unmatched_edition_kept_separate',
        mergedFamilyIds=merged,
        platform=None,platformLabel=' · '.join(platform_label(p) for p in platforms),
        platforms=[{'id':p,'label':platform_label(p)} for p in platforms],platform_count=len(platforms),member_count=len(rows),
        availability={'state':'listed' if any(v[0] for v in variants) else 'metadata_only','hasReleaseCandidates':any(v[0] for v in variants),'downloadReadinessChecked':False},preflightable_count=sum(bool(v[0]) for v in variants),
        release_count=len(variants),available_release_count=sum(bool(v[0]) for v in variants),candidate_count=sum(bool(v[0]) for v in variants),
        sources=[s[1] for s in sources],source_count=len(sources),sourceOptions=[{'id':s[0],'label':s[1],'releaseCount':s[2]} for s in sources],
        regions=sorted({x for v in payloads for x in v.get('regions',[])}),languages=sorted({x for v in payloads for x in v.get('languages',[])}),
        max_local_players=None,multiplayer_details={},release_year=None,
        detailPath=BASE+'/'+quote(fid,safe=''),releasesPath=BASE+'/'+quote(fid,safe='')+'/releases',
        editionsKeepCanonicalIds=True,downloadContextUsesEditionId=True)
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='game_first_seen'").fetchone():
        from app.services import rom_catalog_added as added
        newest=con.execute('SELECT MAX(s.first_seen) FROM family_members f JOIN game_first_seen s ON s.game_id=f.game_id WHERE f.family_id=?',(fid,)).fetchone()[0]
        base.update(added.card_fields(newest))
    if r._has_launch_dates(con):
        # 0.1.417: most recent launch among the family's console editions already out (IGDB).
        # Each edition keeps its own launch date; this one only orders « recent releases ».
        from app.services.launch_dates import ROM_PROVENANCE
        latest=con.execute('SELECT MAX(l.launch_date) FROM family_members f JOIN game_launch l ON l.game_id=f.game_id WHERE f.family_id=? AND l.launch_date<=?',(fid,date.today().isoformat())).fetchone()[0]
        base.update(latestLaunchDate=latest or None,latestLaunchDateProvenance=ROM_PROVENANCE if latest else None)
    return base


def games(*,catalog_revision='',**params):
    return _cached('games',params,60.0,lambda:_games(catalog_revision=catalog_revision,**params),catalog_revision)


def _games(*,q='',platform='',source='',genre='',region='',language='',available_only=False,has_candidates=False,acquirable_only=False,flag='',sort='title',limit=24,offset=0,catalog_revision='',content_type='game'):
    if content_type!='game':raise ValueError('family grouping is for games only')
    if sort not in ('title','title_desc','variants','recommended','alphabetical','added_desc','released_desc'):raise ValueError('invalid family sort')
    limit=max(1,min(60,int(limit)));offset=max(0,min(200000,int(offset)));where,args=condition(q,platform,source,genre,region,language,available_only,has_candidates,acquirable_only,flag)
    with closing(r._connect()) as con:
        info=r._info(con);check_catalog_revision(catalog_revision,info)
        sql=' FROM family_members f JOIN games g ON g.id=f.game_id WHERE '+where
        if _search_first(q):
            # 0.1.395: with a text search the games come first. The planner read every
            # family member and fetched its (wide) game row to test the text: 0.2 s on a
            # fast disk, 1.1 s in production. Driven from the games, the search index
            # answers alone: 16-33 ms, same families in the same order (15 cases compared
            # on the production snapshot). CROSS JOIN only fixes the join order.
            sql=' FROM games g CROSS JOIN family_members f ON f.game_id=g.id WHERE '+where
        unfiltered=not any((q,platform,source,genre,region,language,available_only,has_candidates,acquirable_only,flag))
        if FAST_UNFILTERED and unfiltered and sort in ('title','title_desc','recommended','alphabetical') and _has_families(con):
            # Same families, same order as the general query below (see build()).
            total=con.execute('SELECT COUNT(*) FROM families').fetchone()[0]
            ids=[v[0] for v in con.execute('SELECT family_id FROM families ORDER BY sort_title COLLATE NOCASE '+('DESC' if sort=='title_desc' else 'ASC')+',family_id LIMIT ? OFFSET ?',(limit,offset))]
            return _answer(con,info,ids,total,limit,offset,sort,sort,dict(q=q,platform=platform,source=source,genre=genre,region=region,language=language,available_only=available_only,has_candidates=has_candidates,acquirable_only=acquirable_only,flag=flag or None))
        total=con.execute('SELECT COUNT(DISTINCT f.family_id)'+sql,args).fetchone()[0]
        order='MIN(g.title) COLLATE NOCASE '+('DESC' if sort=='title_desc' else 'ASC')+',f.family_id'
        order_args=[];search_order=None
        if q and sort in ('title','recommended','alphabetical'):
            # 0.1.445: the relevance of /games (0.1.379) in the family list too: exact title,
            # then titles that start with the query, then word starts, then the rest. « zelda »
            # listed cheat discs and hacks before « The Legend of Zelda ». Same families and
            # totals; only the order of a search changes. A family takes its best edition.
            tier,tier_args=r.search_tier(q)
            if tier:order='MIN('+tier+'),'+order;order_args=tier_args;search_order='title_match_first'
        if sort=='variants':order="(SELECT COUNT(*) FROM variants v JOIN family_members ff ON ff.game_id=v.game_id WHERE ff.family_id=f.family_id AND v.content_type='game') DESC,f.family_id"
        requested_sort=sort
        if sort=='added_desc':
            # 0.1.385 (ROMDeck GSH-ROM-20261127-99): a family takes the date of its newest game.
            if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='game_first_seen'").fetchone():
                newest="(SELECT MAX(s.first_seen) FROM family_members ff JOIN game_first_seen s ON s.game_id=ff.game_id WHERE ff.family_id=f.family_id)"
                order=newest+' IS NULL,'+newest+' DESC,MIN(g.title) COLLATE NOCASE,f.family_id'
            else:sort='title'
        if sort=='released_desc' and not r._has_launch_dates(con):sort='title'
        if sort=='released_desc':
            ids=_released_page(con,where,args,limit,offset,date.today().isoformat(),unfiltered=unfiltered)
        else:
            ids=[v[0] for v in con.execute('SELECT f.family_id'+sql+' GROUP BY f.family_id ORDER BY '+order+' LIMIT ? OFFSET ?',args+order_args+[limit,offset])]
        return _answer(con,info,ids,total,limit,offset,sort,requested_sort,dict(q=q,platform=platform,source=source,genre=genre,region=region,language=language,available_only=available_only,has_candidates=has_candidates,acquirable_only=acquirable_only,flag=flag or None),search_order=search_order)


def _released_page(con,where,args,limit,offset,today,unfiltered=False):
    """Page of ``sort=released_desc`` (0.1.417): families with an edition already out, newest
    launch first, then the others by title. The date is the newest launch among the editions
    that match the filters (a console filter orders by that console's editions).

    Driven from the launch dates: a subquery per family took 2.1 s for the first page on the
    production snapshot (120 000 families). Measured there with 61 951 launch dates: first page
    1.4 s with the filters, 0.35 s without them (same 48 458 dated families, same rows)."""
    if unfiltered:
        # Launch dates come from the IGDB enrichment of games only, so no filter is needed.
        dated_sql='SELECT f.family_id,MAX(l.launch_date) latest FROM game_launch l CROSS JOIN family_members f ON f.game_id=l.game_id WHERE l.launch_date<=? GROUP BY f.family_id'
        dated_args=[today]
    else:
        dated_sql=('SELECT f.family_id,MAX(l.launch_date) latest FROM game_launch l CROSS JOIN family_members f ON f.game_id=l.game_id '
                   'JOIN games g ON g.id=f.game_id WHERE l.launch_date<=? AND '+where+' GROUP BY f.family_id')
        dated_args=[today]+args
    dated=con.execute('SELECT COUNT(*) FROM ('+dated_sql+')',dated_args).fetchone()[0]
    ids=[]
    if offset<dated:
        ids=[x[0] for x in con.execute('SELECT d.family_id FROM ('+dated_sql+') d ORDER BY d.latest DESC,d.family_id LIMIT ? OFFSET ?',dated_args+[limit,offset])]
    if len(ids)<limit:
        rest=('SELECT f.family_id FROM family_members f JOIN games g ON g.id=f.game_id WHERE '+where+
              ' AND f.family_id NOT IN (SELECT family_id FROM ('+dated_sql+')) GROUP BY f.family_id ORDER BY MIN(g.title) COLLATE NOCASE,f.family_id LIMIT ? OFFSET ?')
        ids+=[x[0] for x in con.execute(rest,args+dated_args+[limit-len(ids),max(0,offset-dated)])]
    return ids


FAST_UNFILTERED=True  # tests compare both paths
SOURCE_PREFILTER=True  # idem (0.1.445)
SEARCH_FIRST=True  # idem


def _search_first(q):
    """A search of three letters or more. A shorter one matches most of the catalogue, and
    the general join order is then as fast (« a » : 120 061 families)."""
    return SEARCH_FIRST and sum(len(t) for t in r._search(q).split()[:12])>=3


def _has_families(con):
    return bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='families'").fetchone())


def _answer(con,info,ids,total,limit,offset,sort,requested_sort,filters,search_order=None):
    items=[card(con,fid) for fid in ids]
    # The family count is written once in the snapshot statistics (same query).
    count=info.get('familyCount')
    if type(count) is not int:count=con.execute('SELECT COUNT(DISTINCT family_id) FROM family_members').fetchone()[0]
    extra={'requestedSort':requested_sort,'sortUnavailable':'catalog_snapshot_rebuilding'} if requested_sort!=sort else {}
    return {**r._page(items,total,limit,offset,info),**extra,'familyGroupingContractVersion':1,'familyCount':count,'grouping':'verified_identity','sort':sort,
        'filters':filters,'editionsKeepCanonicalIds':True,'searchOrder':search_order}


def releases(fid,*,platform='',source='',region='',language='',limit=24,offset=0,catalog_revision=''):
    from app.services.rom_discovery import platform_id;platform=platform_id(platform)
    limit=max(1,min(60,int(limit)));offset=max(0,min(200000,int(offset)))
    with closing(r._connect()) as con:
        info=r._info(con);check_catalog_revision(catalog_revision,info);fid=resolve(con,fid);card(con,fid)
        # One family: its few members are probed directly, no list of the source's games.
        where,args=condition(platform=platform,source=source,region=region,language=language,prefilter=False)
        members=[x[0] for x in con.execute('SELECT g.id FROM games g JOIN family_members f ON f.game_id=g.id WHERE f.family_id=? AND '+where,[fid]+args)]
        if not members:return {**r._page([],0,limit,offset,info),'family_id':fid,'downloadLinksIncluded':False}
        clauses=['f.family_id=?',"v.content_type='game'"];params=[fid]
        if platform:clauses.append('g.platform=?');params.append(platform)
        if source:clauses.append('EXISTS(SELECT 1 FROM variant_sources vs WHERE vs.game_id=v.game_id AND vs.variant_id=v.id AND vs.source_id=?)');params.append(source)
        for field,value in [('regions',region),('languages',language)]:
            if value:clauses.append("EXISTS(SELECT 1 FROM json_each(v.payload,'$."+field+"') WHERE value=? COLLATE NOCASE)");params.append(value)
        tail=' FROM family_members f CROSS JOIN variants v ON v.game_id=f.game_id JOIN games g ON g.id=v.game_id WHERE '+' AND '.join(clauses)
        total=con.execute('SELECT COUNT(*)'+tail,params).fetchone()[0]
        selected=con.execute('SELECT v.game_id,v.id'+tail+' ORDER BY g.platform,v.id LIMIT ? OFFSET ?',params+[limit,offset]).fetchall()
        cache={};items=[]
        for gid,vid in selected:
            if gid not in cache:
                # Read only the selected release summaries, without whole-family materialisation.
                cache[gid]={}
            payload=con.execute('SELECT payload,usable,direct_count FROM variants WHERE game_id=? AND id=?',(gid,vid)).fetchone()
            raw=json.loads(payload[0]);raw.update(r.public_names(raw.pop('name_metadata',{}),raw['title']));raw['datTitle']=raw['title'];raw['releaseTags']=r.release_tags(raw)
            arts=raw.pop('artifacts');raw['artifact_count']=len(arts);raw['supplemental_artifact_count']=len(raw.pop('supplemental_artifacts',[]));raw.update(r._install_evidence())
            options=con.execute('SELECT source_id,label FROM variant_sources WHERE game_id=? AND variant_id=? ORDER BY label',(gid,vid)).fetchall()
            raw.update(family_id=fid,sourceOptions=[{'id':x[0],'label':x[1]} for x in options],selectedSourceId=source or None,gameInstallSupported=True,
                availability={'state':'candidate' if payload[1] else 'unavailable','verification':'syntax_only'},
                downloadsPath='/api/rom-store-downloads/releases/'+quote(vid,safe='')+'?'+urlencode({'canonical_game_id':gid,'catalog_revision':info['catalogRevision'],**({'source':source} if source else {})}))
            items.append(raw)
        return {**r._page(items,total,limit,offset,info),'family_id':fid,'downloadLinksIncluded':False,'editionContextRequired':True}


def detail(fid,*,platform='',source='',region='',language='',catalog_revision=''):
    from app.services.rom_discovery import platform_id;platform=platform_id(platform)
    with closing(r._connect()) as con:
        info=r._info(con);check_catalog_revision(catalog_revision,info);requested=fid;fid=resolve(con,fid);c=card(con,fid)
        row=con.execute('SELECT g.meta FROM games g JOIN family_members f ON f.game_id=g.id WHERE f.family_id=? ORDER BY g.id LIMIT 1',(fid,)).fetchone();meta=json.loads(row[0])
        # Local player limits and dates remain in each console edition, never promoted to a family.
        shared={k:meta.get(k) for k in ('description','officialTitle','genres','metadata_source')};urls=meta.get('_screenshots') or [];shared['screenshots']=list(media.local_asset_urls(urls).values())
    query=urlencode({k:v for k,v in dict(platform=platform,source=source,region=region,language=language,catalog_revision=info['catalogRevision']).items() if v})
    return {**info,'family_id':fid,'requested_family_id':requested,'card':c,'metadata':shared,'releasesPath':c['releasesPath']+'?'+query,
        'releases':releases(fid,platform=platform,source=source,region=region,language=language,catalog_revision=info['catalogRevision']),
        'platformMetadataScope':'edition_only','filters':{'platform':platform,'source':source}}


def facets(*,content_type='game',catalog_revision='',platform=''):
    if content_type!='game':raise ValueError('families contain games only')
    return _cached('facets',{'platform':str(platform or '').strip()[:96]},None,lambda:_facets(content_type=content_type,catalog_revision=catalog_revision,platform=platform),catalog_revision)


def _facets(*,content_type='game',catalog_revision='',platform=''):
    """0.1.316: ``platform`` scopes sources, genres, regions and languages to one console,
    like the store facets since 0.1.314. Platform counts stay global (they choose the console)."""
    from app.services.rom_discovery import platform_id;platform=platform_id(platform)
    if content_type!='game':raise ValueError('families contain games only')
    platform=str(platform or '').strip()[:96]
    with closing(r._connect()) as con:
        info=r._info(con);check_catalog_revision(catalog_revision,info)
        if platform and SCOPED_FACETS:
            # 0.1.445: the console list is the same for every console: read once per revision.
            # The scoped lists start from the console's games (games(platform) index); with
            # « (?='' OR g.platform=?) » SQLite read every source or genre row: 1.5 s per
            # console after each rebuild, about 0.6 s now, same lists.
            platforms=_platform_counts(con,info['catalogRevision'])
            sources=[{'id':i,'label':label,'count':n} for i,label,n in con.execute("SELECT vs.source_id,MIN(vs.label),COUNT(DISTINCT f.family_id) FROM games g JOIN variant_sources vs ON vs.game_id=g.id JOIN family_members f ON f.game_id=g.id WHERE g.platform=? GROUP BY vs.source_id ORDER BY MIN(vs.label) LIMIT 200",(platform,))]
            genres=[{'id':i,'label':label,'count':n} for i,label,n in con.execute("SELECT gg.genre_id,MIN(gg.label),COUNT(DISTINCT f.family_id) FROM games g JOIN game_genres gg ON gg.game_id=g.id JOIN family_members f ON f.game_id=g.id WHERE g.platform=? GROUP BY gg.genre_id ORDER BY MIN(gg.label) LIMIT 200",(platform,))]
            values={}
            for field in ('regions','languages'):
                values[field]=[{'id':label,'label':label,'count':n} for label,n in con.execute("SELECT j.value,COUNT(DISTINCT f.family_id) FROM games g JOIN variants v ON v.game_id=g.id JOIN family_members f ON f.game_id=g.id,json_each(v.payload,?) j WHERE g.platform=? AND v.content_type='game' GROUP BY j.value ORDER BY j.value",('$.'+field,platform))]
        else:
            platforms=[{'id':p,'label':platform_label(p),'count':n} for p,n in con.execute('SELECT g.platform,COUNT(DISTINCT f.family_id) FROM family_members f JOIN games g ON g.id=f.game_id GROUP BY g.platform ORDER BY g.platform')]
            scope=(platform,platform)
            sources=[{'id':i,'label':label,'count':n} for i,label,n in con.execute("SELECT vs.source_id,MIN(vs.label),COUNT(DISTINCT f.family_id) FROM variant_sources vs JOIN family_members f ON f.game_id=vs.game_id JOIN games g ON g.id=vs.game_id WHERE (?='' OR g.platform=?) GROUP BY vs.source_id ORDER BY MIN(vs.label) LIMIT 200",scope)]
            genres=[{'id':i,'label':label,'count':n} for i,label,n in con.execute("SELECT gg.genre_id,MIN(gg.label),COUNT(DISTINCT f.family_id) FROM game_genres gg JOIN family_members f ON f.game_id=gg.game_id JOIN games g ON g.id=gg.game_id WHERE (?='' OR g.platform=?) GROUP BY gg.genre_id ORDER BY MIN(gg.label) LIMIT 200",scope)]
            values={}
            for field in ('regions','languages'):
                values[field]=[{'id':label,'label':label,'count':n} for label,n in con.execute("SELECT j.value,COUNT(DISTINCT f.family_id) FROM variants v JOIN family_members f ON f.game_id=v.game_id JOIN games g ON g.id=v.game_id,json_each(v.payload,?) j WHERE v.content_type='game' AND (?='' OR g.platform=?) GROUP BY j.value ORDER BY j.value",('$.'+field,*scope))]
        return {**info,'items':platforms,'sources':sources,'genres':genres,**values,'facetCountScope':'presentation_families_platform' if platform else 'presentation_families',
                'facetPlatform':platform or None,'facetsPlatformScoped':True,'familyGroupingContractVersion':1}


SCOPED_FACETS=True  # tests compare both forms (0.1.445)
_PLATFORM_COUNTS={};_PLATFORM_COUNTS_LOCK=threading.Lock()


def _platform_counts(con,revision):
    """Families per console of one snapshot revision (the console list of every facet)."""
    key=(str(r._path()),revision)
    with _PLATFORM_COUNTS_LOCK:hit=_PLATFORM_COUNTS.get(key)
    if hit is None:
        hit=[(p,n) for p,n in con.execute('SELECT g.platform,COUNT(DISTINCT f.family_id) FROM family_members f JOIN games g ON g.id=f.game_id GROUP BY g.platform ORDER BY g.platform')]
        with _PLATFORM_COUNTS_LOCK:
            _PLATFORM_COUNTS.clear();_PLATFORM_COUNTS[key]=hit
    return [{'id':p,'label':platform_label(p),'count':n} for p,n in hit]


def home(*,section_limit=12):
    page=games(limit=section_limit);systems=facets(catalog_revision=page['catalogRevision'])
    sections=[{'id':'families','title':'Jeux consoles','items':page['items'],'strategy':'verified_identity_grouping'}]
    recent=games(limit=section_limit,sort='released_desc',catalog_revision=page['catalogRevision'])
    if recent.get('sort')=='released_desc':
        # 0.1.417: games out recently, by the launch date of their newest console edition (IGDB).
        sections.append({'id':'recent_releases','title':'Sorties récentes','items':[i for i in recent['items'] if i.get('latestLaunchDate')],'strategy':'released_desc'})
    return {k:v for k,v in page.items() if k not in {'items','total','pageCount','limit','offset','nextOffset','filters','sort'}} | {'sections':sections,'platforms':systems['items']}
