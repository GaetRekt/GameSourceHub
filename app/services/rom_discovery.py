"""Separate ROM storefront; complete atomic snapshots and no provider calls on browse."""
from __future__ import annotations
from contextlib import closing
import copy
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
from datetime import date, datetime, timezone
from app.services.launch_dates import valid as valid_launch
from app.services.discovery_errors import SelectionContextMismatch, check_catalog_revision
from app.services.rom_client_metadata import project_metadata, artifact_evidence, name_metadata, public_names, release_tags
from urllib.parse import quote,urlsplit
from app import __version__
from app.services.provider_certification import certificate as provider_certificate
from app.services.rom_certification import capabilities as certified_capabilities
from app.paths import state_root
from app.services import storefront as sf, media_cache as media, child_build as _child_build
from app.services.catalog_audit import iter_catalog_items
from app.rom_catalog import norm
from app.rom_metadata import normalize_game, platform_label, CONTENT_TYPES, SYSTEM_TYPES, CONTENT_LABELS

_LOCK=threading.Lock()
_SCHEMA='gamesourcehub-rom-discovery-v1'
_SNAPSHOT_VERSION='30'  # 0.1.455: ROMSFUN format labels join copies, numbered demos/taikenban/trial labelled demos, ROMSFUN plain files named by their page again (extensions loaded in the build child), compilation/budget tags, TOSEC publisher spellings, trademark signs and lone-year conflicts in the console merge; 0.1.420: same-name IGDB families joined (family_aliases); 0.1.417: game launch dates on each console (game_launch, IGDB only); 0.1.394: browse indexes (title, console, search) and the families list table, same content; 0.1.386: duplicate copies and parts of one game joined, release parts (part.setKey/members), demo titles labelled; 0.1.385: catalogue added dates (game_first_seen); 0.1.379: LoLROMs amiibo data are utilities, Disk System on fds; 0.1.377: Sega Model 2/3 platforms; 0.1.367: supplement versions, supplement-only releases
# 0.1.321: the full Axekin catalogue (21 288 games) took the snapshot past 256 MiB; the
# build was then discarded and restarted on every request. Derived file, regenerable.
# 0.1.323: LoLROMs complete (96 650 entries) brings the snapshot to 675 MB.
# 0.1.394: 1.32 GB on 28 November 2026 (139 134 games), 82 % of the former 1.5 GiB limit:
# the next large source would have blocked every rebuild. GSH_ROM_SNAPSHOT_MAX_MIB sets it.
def _max_bytes():
    try:value=int(os.getenv('GSH_ROM_SNAPSHOT_MAX_MIB','4096'))
    except ValueError:value=4096
    return max(256,value)*1024*1024
_MAX_BYTES=_max_bytes()
_DESCRIPTION_CHARS=4000
_RETRY_AFTER_FAILURE=600
_LAST_FAILURE={}


def _source():return state_root()/'exports/romdeck/catalog.json'
def _path():return state_root()/'data/discovery/rom-store.sqlite3'
def _stamp():
    from app.services.rom_identity import overlay_stamp
    from app.services.rom_libretro_thumbnails import stamp as thumbnails_stamp
    from app.services.rom_arcade_directories import stamp as arcade_stamp
    return sf._fingerprint(_source())+':'+overlay_stamp()+':'+thumbnails_stamp()+':'+arcade_stamp()
def _source_stamp():
    try:return _stamp()
    except OSError:return None


def _metadata(con):return dict(con.execute('SELECT key,value FROM metadata').fetchall())


# 0.1.378: snapshot versions whose tables and columns this code reads. A content-only
# bump (re-derived data, same structure) adds the new version and keeps the old ones, so
# the complete previous snapshot keeps serving browse reads while the new one is built;
# a structural bump resets this set to the new version alone.
_READABLE_SNAPSHOT_VERSIONS=frozenset({'23','24','25','26','27','28','29'})


def _compatible():
    try:
        with closing(sqlite3.connect(_path().as_uri()+'?mode=ro',uri=True)) as con:return _metadata(con).get('snapshot_version') in _READABLE_SNAPSHOT_VERSIONS|{_SNAPSHOT_VERSION}
    except (OSError,sqlite3.Error):return False


def _current():
    try:
        with closing(sqlite3.connect(_path().as_uri()+'?mode=ro',uri=True)) as con:
            meta=_metadata(con)
        return meta.get('revision')==_stamp() and meta.get('snapshot_version')==_SNAPSHOT_VERSION
    except (OSError,sqlite3.Error):return False


_TRADEMARKS=re.compile('[\u2122\u2120\u00ae\u00a9]')


def merge_key(title):
    """0.1.324: spelling-only differences of one title (« Astro Boy: Omega Factor » /
    « Astro Boy - Omega Factor », « The Official Frogger » / « Official Frogger, The »,
    « M&M's » / « M&Ms »). Every word and parenthesised tag stays significant."""
    import unicodedata
    # 0.1.455: trademark signs (« Zelda™ Skyward Sword HD ») are not part of a name; NFKD
    # would write ™ as « TM ».
    text=unicodedata.normalize('NFKD',_TRADEMARKS.sub('',str(title or ''))).casefold()
    text=''.join(c for c in text if not unicodedata.combining(c))
    # « Sentinel » and « The Sentinel » may be two games: the article must be present in
    # both spellings (leading or DAT trailing form) to merge.
    article=bool(re.match(r'(?:the|a|an)\s+',text.strip()) or re.search(r',\s*(?:the|a|an)(?=\s*(?:$|[-:(\[]))',text))
    text=re.sub(r'^(?:the|a|an)\s+','',text.strip())
    text=re.sub(r',\s*(?:the|a|an)(?=\s*(?:$|[-:(\[]))','',text)
    text=text.replace('&',' and ')
    key=re.sub(r'[^0-9a-z]+','',text)
    return (key+'#article') if key and article else key


LAST_MERGE_JOINS={}


def merge_plan(rows,overlay):
    """Map each title of one game to one representative title per console (0.1.324
    spellings, 0.1.363 copy tags and IGDB identity, see ``rom_merge``). Titles matched to
    different IGDB games are never merged."""
    from app.services import rom_merge
    def igdb_of(platform,title):
        hit=overlay.get(_gid(platform,title)) or {}
        return hit.get('igdb_id') if hit.get('status')=='matched' else None
    plan,joins=rom_merge.plan(rows,igdb_of,merge_key,norm)
    LAST_MERGE_JOINS.clear();LAST_MERGE_JOINS.update(joins)
    return plan


def _gid(platform,title):return 'rom:'+platform+':'+hashlib.sha1(f'{platform}\0{norm(title)}'.encode()).hexdigest()[:20]
def _search(value):return sf._search(str(value or '')).replace('-',' ').replace('_',' ')
QUERY_MAX_LENGTH=150


def _like(value):return '%'+value.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%'


def search_clauses(q):
    """0.1.314 (GSH-ROM-58): `_`/`-` are word separators in the search index, so a query
    made only of separators used to drop every token and match the whole catalogue.
    Such a query now matches the literal text in the title; wildcards stay escaped."""
    tokens=_search(q).split()[:12]
    if tokens:return [("g.search LIKE ? ESCAPE '\\'",_like(t)) for t in tokens]
    raw=' '.join(str(q or '').split())[:QUERY_MAX_LENGTH]
    return [("g.title LIKE ? ESCAPE '\\'",_like(raw))] if raw else []


def search_tier(q):
    """0.1.379: with a query and ``sort=title``, the exact title first, then titles that
    start with the query, then titles where it starts a word, then other matches (aliases,
    inner words); alphabetical inside each group. « zelda » used to list amiibo figurines and
    « 2 Games in 1 » compilations before « The Legend of Zelda ». A leading article
    (« The … », DAT « …, The ») is ignored. The index column ``search`` starts with the
    normalized title (accents removed, « - »/« _ » as spaces), so « pokemon » ranks
    « Pokémon … » titles too."""
    tokens=_search(q).split()[:12]
    if not tokens:return '',[]
    qn=' '.join(tokens)
    esc=qn.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')
    norm="substr(g.search,1,length(g.title))"
    padded="(' '||replace(replace("+norm+",':',' '),',',' ')||' ')"
    sql=("CASE WHEN rtrim(replace("+norm+",', the',''))=? OR "+norm+" IN ('the '||?,'a '||?,'an '||?) THEN 0 "
         "WHEN "+padded+" LIKE ? ESCAPE '\\' OR "+padded+" LIKE ? ESCAPE '\\' OR "+padded+" LIKE ? ESCAPE '\\' OR "+padded+" LIKE ? ESCAPE '\\' THEN 1 "
         "WHEN "+padded+" LIKE ? ESCAPE '\\' THEN 2 ELSE 3 END")
    return sql,[qn,qn,qn,qn,' '+esc+'%',' the '+esc+'%',' a '+esc+'%',' an '+esc+'%','% '+esc+'%']


def _size(value):return value if isinstance(value,int) and not isinstance(value,bool) and value>0 else None


def _facet_id(kind,label):
    return kind+':'+hashlib.sha256(' '.join(str(label).casefold().split()).encode()).hexdigest()[:24]


def _install_evidence():
    # Provider certification covers every entry. Technical installation requires
    # a separate per-file payload/context preflight.
    return {**provider_certificate(),'automaticInstallSupported':False,'installable_count':0,'installable_release_count':0,
            'installability':{'allowed':False,'reason':'payload_not_verified',
                             'owner':'gamesourcehub','retryable':False,'verification':'payload_not_verified'}}


def _acquisition_evidence(value):
    # Normalize old derived ROM11 rows at read time, without rebuilding user data.
    evidence=dict(value or {})
    if evidence.get('reason')=='rights_and_payload_not_verified':
        evidence['reason']='payload_not_verified'
    evidence.update(providerAuthorized=True,authorizationBasis='owner_designated_legitimate_provider',
                    payloadVerificationSeparate=True)
    return evidence


_BACKGROUND=None;_BACKGROUND_LOCK=threading.Lock()
# 0.1.445: why the last background build was not started (admission), and when it was logged.
_DEFERRED={'reason':None,'at':None,'logged':0.0}
_DEFERRAL_LOG_SECONDS=600.0


def background_deferral():
    """The last reason the background snapshot build waited, ``None`` once it started."""
    return dict(_DEFERRED) if _DEFERRED['reason'] else None


def _rebuild_in_background():
    """Start the snapshot build in the background, unless heavy work runs (0.1.445).

    A read of a stale snapshot used to start this in-process build (≥ 768 MiB) whatever
    else ran. It now waits for the PC/ROM rebuilds to end and for memory: the previous
    snapshot keeps serving (``stale``) and the next read or prewarm pass tries again."""
    global _BACKGROUND
    with _BACKGROUND_LOCK:
        if _LOCK.locked() or (_BACKGROUND is not None and _BACKGROUND.is_alive()):return
        from app.services import admission
        decision=admission.decide('rom_snapshot')
        if not decision.admitted:
            now=time.monotonic()
            _DEFERRED.update(reason=decision.code,at=datetime.now(timezone.utc).isoformat(timespec='seconds'))
            if now-_DEFERRED['logged']>=_DEFERRAL_LOG_SECONDS:
                _DEFERRED['logged']=now
                from app.logging_utils import warn
                warn('rom_discovery','reconstruction du catalogue ROM différée',reason=decision.code)
            return
        _DEFERRED.update(reason=None,at=None,logged=0.0)
        def run():
            try:ensure_ready()
            except Exception:pass  # logged by ensure_ready; readers keep the previous snapshot
        _BACKGROUND=threading.Thread(target=run,name='gsh-rom-snapshot',daemon=True);_BACKGROUND.start()


def ensure_ready(*,serve_stale=False):
    """Build the ROM snapshot when the catalogue changed.

    0.1.378: with ``serve_stale`` (browse reads), a complete readable previous snapshot
    keeps serving, marked ``stale``, while the new one is built in a background thread.
    Before, every read answered 503 for the ~15 min of each rebuild (after each ROM scan
    and each snapshot version), ~400 ROMDeck errors in the week to 25 November.

    0.1.394: the memory of a build is given back here, once the build function has
    returned. The clean-up of 0.1.379 ran inside it, while the overlay, the cover set and
    the merge plan were still referenced: measured on production data, 768 MiB stayed
    after a build and 562 MiB of them left only with a clean-up run afterwards."""
    attempted=[]
    try:return _ensure_ready(attempted,serve_stale=serve_stale)
    finally:
        if attempted:
            try:
                # 0.1.445: the arcade directory results read by the build (its stamp stays).
                from app.services.rom_arcade_directories import release as release_arcade
                release_arcade()
            except Exception:
                pass
            try:
                from app.services.memory_cleanup import release_unused_memory
                release_unused_memory()
            except Exception:
                pass


def _ensure_ready(attempted,*,serve_stale=False):
    if not _source().is_file():return
    if _current():return
    if serve_stale and _compatible():
        _rebuild_in_background();return
    failure=dict(_LAST_FAILURE)
    if failure and failure.get('stamp')==_source_stamp() and time.monotonic()-failure.get('at',0)<_RETRY_AFTER_FAILURE:
        # Same catalogue, same failure: do not restart a long build on every request.
        raise RuntimeError('rom_index_build_failed')
    # An explicit (non-browse) call makes the snapshot current: it waits for a build
    # already running (background or another caller), then rebuilds if still needed.
    if not _LOCK.acquire(blocking=False) and (serve_stale or not _LOCK.acquire(timeout=1800)):
        if _compatible():return
        raise RuntimeError('rom_index_preparing')
    stamp=None
    try:
        if _current():return
        attempted.append(True)
        stamp=_stamp()
        if _snapshot_isolated():
            try:
                _build_snapshot_in_child(stamp)
                _LAST_FAILURE.clear()
                return
            except _child_build.ChildUnavailable as exc:
                print(f'[GameSourceHub] Instantané ROM construit dans le serveur (processus enfant indisponible : {exc}).',flush=True)
        _build_snapshot(stamp)
        _LAST_FAILURE.clear()
        # 0.1.379: the pages freed by the build go back to the system; since 0.1.394 from
        # ensure_ready(), after this function has returned (see its docstring).
    except Exception as exc:
        _LAST_FAILURE.clear();_LAST_FAILURE.update(stamp=stamp,at=time.monotonic(),error=type(exc).__name__+': '+str(exc)[:300])
        print(f'[GameSourceHub] ⚠️ Instantané ROM non construit ({_LAST_FAILURE["error"]}) ; nouvel essai dans {_RETRY_AFTER_FAILURE} s.',flush=True)
        raise
    finally:
        _LOCK.release()


def _snapshot_isolated():
    """0.1.445: the snapshot is built in a child process (``GSH_ROM_SNAPSHOT_ISOLATED``, on by
    default), like the ROM export since 0.1.379. Its peak (0.9 to 2.1 GiB measured) and the
    interpreter time it holds leave the server; on a memory overflow the kernel ends the
    build, retried after ``_RETRY_AFTER_FAILURE``, instead of the server."""
    return _child_build.enabled('GSH_ROM_SNAPSHOT_ISOLATED')


def _build_snapshot_in_child(stamp):
    run=_child_build.run('app.services.rom_discovery:_child_build_snapshot',{'stamp':stamp},label='Instantané ROM')
    joins=(run.get('value') or {}).get('mergeJoins')
    if isinstance(joins,dict):LAST_MERGE_JOINS.clear();LAST_MERGE_JOINS.update(joins)


def _child_build_snapshot(params,emit):
    """Child side of the snapshot build (see ``child_build.run``)."""
    with _LOCK:
        _build_snapshot(params['stamp'])
    return {'mergeJoins':dict(LAST_MERGE_JOINS)}


def _build_snapshot(stamp):
    """Build the snapshot of catalogue ``stamp`` and publish it (``_LOCK`` held by the caller)."""
    tmp=None
    from app.services.store_downloads import _safe_url
    try:
        build_started=datetime.now(timezone.utc).isoformat();target=_path();target.parent.mkdir(parents=True,exist_ok=True)
        # 0.1.394: work files of builds that a killed process left behind (never this build's).
        try:
            from app.services import stale_temp
            stale_temp.sweep(target.parent,prefixes=('rom-store-',))
        except Exception:
            pass
        fd,name=tempfile.mkstemp(prefix='rom-store-',suffix='.sqlite3',dir=target.parent);os.close(fd);tmp=__import__('pathlib').Path(name)
        quality={'sourceRows':0,'excludedCategories':0,'genericCovers':0,'metadataOnlyVariants':0,'legacyPaginationRows':0,'contentTypeCounts':{k:0 for k in CONTENT_TYPES}}
        from app.services.rom_identity import load_overlay
        overlay=load_overlay()
        covers=set()
        with closing(sqlite3.connect(tmp)) as con:
            # 0.1.380: a private temporary file, fsynced then atomically renamed once
            # complete: no journal or per-write sync is needed, and a larger page cache
            # keeps the one big transaction from spilling pages to the (rotational) disk.
            con.execute('PRAGMA journal_mode=OFF');con.execute('PRAGMA synchronous=OFF')
            con.execute('PRAGMA temp_store=MEMORY');con.execute('PRAGMA cache_size=-131072')
            con.executescript('CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT); CREATE TABLE games(id TEXT PRIMARY KEY,title TEXT,platform TEXT,cover TEXT,search TEXT,meta TEXT); CREATE TABLE variants(id TEXT,game_id TEXT,payload TEXT,content_type TEXT,usable INTEGER,direct_count INTEGER,PRIMARY KEY(id,game_id)); CREATE TABLE aliases(id TEXT PRIMARY KEY,game_id TEXT); CREATE INDEX by_game ON variants(game_id,content_type,usable); CREATE INDEX by_platform ON games(platform,title); CREATE INDEX by_type ON variants(content_type,usable); CREATE TABLE variant_sources(game_id TEXT,variant_id TEXT,source_id TEXT,label TEXT,PRIMARY KEY(game_id,variant_id,source_id)); CREATE INDEX source_lookup ON variant_sources(source_id,game_id,variant_id); CREATE TABLE game_genres(game_id TEXT,genre_id TEXT,label TEXT,PRIMARY KEY(game_id,genre_id)); CREATE INDEX genre_lookup ON game_genres(genre_id,game_id);')
            from app.services.rom_payload_metadata import corrected_platform
            _,prepass=iter_catalog_items(_source(),array_key='games',validate_tail=True)
            spellings=[]
            for raw in prepass:
                prow=normalize_game(raw,inplace=True);pident=(prow.get('extra') or {}).get('rom_identity') or {}
                if pident.get('content_type')!='game':continue
                pplatform,_=corrected_platform(str(prow.get('platform') or '')[:96],prow.get('artifacts') or [])
                spellings.append((pplatform,str(pident.get('canonical_title') or prow.get('title') or '')[:512]))
            spelling_plan=merge_plan(spellings,overlay);del spellings
            quality['mergedSpellings']=len(spelling_plan);quality['mergeJoins']=dict(LAST_MERGE_JOINS)
            header,rows=iter_catalog_items(_source(),array_key='games',validate_tail=True)
            quality['excludedCategories']=int((header.get('quality') or {}).get('quarantinedCategoryRows') or 0)
            quality['sourceRows']=quality['excludedCategories']
            for raw in rows:
                quality['sourceRows']+=1
                row=normalize_game(raw,inplace=True);extra=row.get('extra') or {};ident=extra.get('rom_identity') or {}
                if ident.get('content_type')=='category':quality['excludedCategories']+=1;continue
                quality['contentTypeCounts'][ident['content_type']]+=1
                if 'romspedia' in str(extra.get('source') or '').casefold() and extra.get('collector_version') not in {2,3}:quality['legacyPaginationRows']+=1
                platform=str(row.get('platform') or '')[:96];vid=str(ident.get('variant_id') or '')[:128];title=str(ident.get('canonical_title') or row.get('title') or '')[:512]
                if not vid or not platform or not title:continue
                from app.services.rom_payload_metadata import corrected_platform,annotate as annotate_payload,rank as payload_rank
                source_platform=platform
                platform,platform_correction=corrected_platform(platform,row.get('artifacts') or [])
                content_type=ident['content_type']
                written=None
                if content_type=='game' and (platform,norm(title)) in spelling_plan:
                    written,title=title,spelling_plan[(platform,norm(title))]
                gid=_gid(platform,title) if content_type=='game' else _gid(platform,title+'\0'+content_type)
                if written is not None:
                    # The other spelling's identifier keeps resolving to the merged game.
                    con.execute('INSERT OR REPLACE INTO aliases VALUES(?,?)',(_gid(platform,written),gid))
                if platform_correction and content_type=='game':
                    con.execute('INSERT OR REPLACE INTO aliases VALUES(?,?)',(_gid(source_platform,title),gid))
                cover=(row.get('images') or {}).get('cover')
                if not isinstance(cover,str) or not media._media_url_ok(cover):cover=None
                if cover:covers.add(cover)
                issues=extra.get('quality_issues') or []
                quality['genericCovers']+=int('generic_cover' in issues)
                metadata={key:row.get(key) for key in ('description','release_date','developer','publisher','genres')}
                if isinstance(metadata.get('description'),str) and len(metadata['description'])>_DESCRIPTION_CHARS:
                    metadata['description']=metadata['description'][:_DESCRIPTION_CHARS].rstrip()+'…'
                metadata.update(project_metadata(row));metadata['qualityIssues']=issues
                metadata['content_type']=content_type
                enrichment=overlay.get(gid,{}) if content_type=='game' else {}
                if written is not None and enrichment.get('status')!='matched' and overlay.get(_gid(platform,written),{}).get('status')=='matched':
                    enrichment=overlay[_gid(platform,written)]
                enriched=enrichment.get('metadata') if enrichment.get('status')=='matched' else None
                # 0.1.417: the console launch date IGDB gives, kept apart: when IGDB has no date
                # for this console, ``release_date`` keeps the source's (sometimes its post date).
                metadata['igdb_launch_date']=(valid_launch(enriched.get('release_date')) or None) if isinstance(enriched,dict) else None
                if isinstance(enriched,dict):
                    metadata.update({k:v for k,v in enriched.items() if v is not None and v!=[] and not k.startswith('_cover')})
                    if isinstance(enriched.get('_cover'),str) and media._media_url_ok(enriched['_cover']):
                        cover=enriched['_cover'];covers.add(cover)
                        metadata['artworkEvidence']={'provider':'igdb','igdb_id':enrichment.get('igdb_id'),'role':'cover','scope':'game_identity','consoleEditionArtworkVerified':False,'platformIdentityVerified':True,'regionVerified':False,'width':enriched.get('_cover_width'),'height':enriched.get('_cover_height')}
                if not cover and content_type=='game':
                    # 0.1.318: libretro-thumbnails box art by exact DAT name, cached list only.
                    from app.services import rom_libretro_thumbnails as thumbnails
                    hit=thumbnails.lookup(platform,str(row.get('title') or title),row.get('artifacts') or [],ident.get('regions') or [])
                    if hit and media._media_url_ok(hit['url']):
                        cover=hit['url'];covers.add(cover);metadata['artworkEvidence']=thumbnails.evidence(hit)
                metadata['identity_status']=enrichment.get('status','pending' if content_type=='game' else 'not_applicable')
                metadata['identity_reason']=enrichment.get('reason','not_enriched' if content_type=='game' else 'not_a_game')
                if isinstance(enrichment.get('platformEvidence'),dict):
                    metadata['platformEvidence']=enrichment['platformEvidence']
                    metadata['qualityIssues']=sorted(set(metadata['qualityIssues'])|{'title_known_only_on_other_platforms'})
                metadata['artwork_status']='available' if cover else 'missing'
                metadata['artwork_reason']=None if cover else 'provider_has_no_cover' if enriched else metadata['identity_reason']
                if cover and 'artworkEvidence' not in metadata:metadata['artworkEvidence']={'provider':'source','role':'cover','platformIdentityVerified':False,'regionVerified':False,'width':None,'height':None}
                covers.update(metadata.get('_screenshots',[]))
                search=_search(' '.join([title,str(row.get('title') or ''),platform_label(platform),str(metadata.get('officialTitle') or ''),*metadata.get('aliases',[])[:32]]))
                previous=con.execute('SELECT meta,search FROM games WHERE id=?',(gid,)).fetchone()
                if previous:
                    old=json.loads(previous[0])
                    if cover and old.get('artwork_status')=='missing':
                        # A later variant brings the first cover: its evidence wins over « missing ».
                        for key in ('artwork_status','artwork_reason','artworkEvidence'):old.pop(key,None)
                    metadata={k:old.get(k) or v for k,v in metadata.items()};metadata['qualityIssues']=sorted(set(old.get('qualityIssues',[])+issues+(['title_known_only_on_other_platforms'] if metadata.get('platformEvidence') else [])));search=previous[1]+' '+search
                shown=title
                if content_type=='demo' and not re.search(r'(?i)\b(?:demo|d[ée]mo|taikenban|kiosk|trial)\b',title):
                    # 0.1.386: a demo entry no longer looks like a second copy of the full game.
                    shown=title+' (Démo)'
                con.execute('INSERT INTO games VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET cover=COALESCE(games.cover,excluded.cover),search=excluded.search,meta=excluded.meta',(gid,shown,platform,cover,search[:16384],json.dumps(metadata,ensure_ascii=False)))
                for genre in metadata.get('genres') or []:
                    if isinstance(genre,str) and 0<len(genre.strip())<=128:
                        label=' '.join(genre.split());con.execute('INSERT OR IGNORE INTO game_genres VALUES(?,?,?)',(gid,_facet_id('genre',label),label))
                legacy=ident.get('legacy_canonical_title') or (raw.get('extra') or {}).get('rom_identity',{}).get('canonical_title')
                if legacy and content_type=='game':
                    alias=_gid(platform,legacy)
                    if alias!=gid:con.execute("INSERT INTO aliases VALUES(?,?) ON CONFLICT(id) DO UPDATE SET game_id=CASE WHEN aliases.game_id=excluded.game_id THEN aliases.game_id ELSE '' END",(alias,gid))
                # Keep the derived index compact. Rich archive descriptions are
                # projected on the selected unit, never duplicated in every row.
                artifacts=[dict(a) for a in row.get('artifacts') or [] if isinstance(a,dict)]
                if len(artifacts)>1000:raise ValueError('ROM artifact count exceeds safety limit')
                from app.services.system_asset_versions import game_constraints
                version_requirements=game_constraints(extra,platform,row.get('page_url'))
                for declaration in version_requirements:declaration['sourceId']=_facet_id('source',str(extra.get('source') or ''))
                payload={'game_system_requirements':version_requirements,'release_id':vid,'canonical_game_id':gid,'title':str(row.get('title') or '')[:512],
                    **({'platformCorrection':platform_correction,'sourcePlatform':source_platform} if platform_correction else {}),
                    'platform':platform,'platformLabel':platform_label(platform),'regions':ident.get('regions') or [],'languages':ident.get('languages') or [],
                    'revision':ident.get('revision'),'disc':ident.get('disc'),'year_label':ident.get('year_label'),'publisher_label':ident.get('publisher_label'),'dump_tags':ident.get('dump_tags') or [],'flags':ident.get('flags') or [],'content_type':ident.get('content_type') or 'game',
                    'name_metadata':name_metadata(row),'content_type_provenance':ident.get('content_type_provenance'),'content_verified':False,
                    'acquisitionEvidence':{'acquisition_status':'unverified','redistribution_status':'unknown','license':None,'verified_at':None,'reason':'payload_not_verified'},
                    'is_system_asset':ident.get('is_system_asset',False),'is_playable_game':ident.get('content_type')=='game',
                    'origins':extra.get('origins') or ([extra['source']] if extra.get('source') else []),
                    'artifact_selection':'one' if extra.get('base_selection')=='one_mirror' else 'all_required',
                    'artifactSelectionEvidence':extra.get('artifact_selection_evidence'),'linkEvidence':extra.get('artifact_retention'),
                    'supplemental_artifacts':[a for a in extra.get('supplemental_artifacts') or [] if isinstance(a,dict) and a.get('package_type') in {'update','dlc'} and _safe_url(a.get('url'))][:1000],
                    'size_bytes':_size(extra.get('catalog_size')) or (_size(artifacts[0].get('size_bytes')) if len(artifacts)==1 else None),'artifacts':artifacts,'qualityIssues':issues}
                # 0.1.386: one disk, side or file of a game sold in several parts.
                from app.services import rom_parts
                part=rom_parts.facts(platform,payload['title'])
                if part:payload['part']=part
                from app.services.rom_exporter import romsfun_choice
                choice=romsfun_choice(row)
                if choice:
                    match=re.fullmatch(r'/download/[a-z0-9-]+-(\d+)/(\d+)/?',urlsplit(choice).path)
                    if match:payload['sourceFileIdentity']={'contractVersion':1,'sourceId':'rom-romsfun','sourceEntryId':match[1],'sourceFileId':match[2],'verification':'source_reference_only'}
                previous=con.execute('SELECT payload FROM variants WHERE id=? AND game_id=?',(vid,gid)).fetchone()
                if previous:
                    old=json.loads(previous[0])
                    if any(old.get(k)!=payload.get(k) for k in ('title','regions','languages','revision','disc','content_type')):
                        old['ambiguous']=True;old['qualityIssues']=sorted(set(old.get('qualityIssues',[])+['variant_identity_conflict']))
                    if old.get('artifact_selection')!=payload.get('artifact_selection'):
                        old['ambiguous']=True;old['qualityIssues']=sorted(set(old.get('qualityIssues',[])+['artifact_selection_conflict']))
                    declarations=old.setdefault('game_system_requirements',[])
                    for declaration in payload.get('game_system_requirements',[]):
                        if declaration not in declarations and len(declarations)<32:declarations.append(declaration)
                    supplementary=old.setdefault('supplemental_artifacts',[])
                    seen_optional={a.get('url') for a in supplementary}
                    for artifact in payload.get('supplemental_artifacts') or []:
                        if artifact.get('url') not in seen_optional:supplementary.append(artifact);seen_optional.add(artifact.get('url'))
                    seen={a.get('url') for a in old['artifacts']}
                    for artifact in artifacts:
                        if artifact.get('url') not in seen:old['artifacts'].append(artifact);seen.add(artifact.get('url'))
                    old['origins']=sorted(set(old['origins']+payload['origins']));old['size_bytes']=old['size_bytes'] or payload['size_bytes'];payload=old
                artifacts=payload['artifacts']
                # 0.1.367: a release with only an update or a DLC (no base file) says so;
                # clients install it over a base game taken from another release.
                payload['supplementOnly']=not artifacts and bool(payload.get('supplemental_artifacts'))
                payload['contentPackages']=sorted({str(a.get('package_type') or 'full_game') for a in artifacts}|{a['package_type'] for a in payload.get('supplemental_artifacts') or []})
                described=[annotate_payload(a,platform) for a in artifacts]
                payload['artifactPreparationRank']=max((payload_rank(a) for a in described),default=0)
                # 0.1.342 (ROMDeck GSH-ROM-78): artifacts with an automatic route (direct or
                # qualified resolution), for the « acquirable_only » filter.
                payload['automaticCandidateCount']=sum(a.get('acquisitionRoute',{}).get('route') in ('direct','qualified_resolution') for a in described)
                if len(artifacts)>1000:raise ValueError('ROM artifact count exceeds safety limit')
                usable=bool(artifacts) and not payload.get('ambiguous') and all(_safe_url(a.get('url')) for a in artifacts)
                direct=sum(bool(a.get('direct') is True and _safe_url(a.get('url'))) for a in described)
                quality['metadataOnlyVariants']+=int(not usable)
                wire=json.dumps(payload,ensure_ascii=False)
                if len(wire.encode())>2*1024*1024:raise ValueError('ROM variant exceeds safety limit')
                con.execute('INSERT OR REPLACE INTO variants VALUES(?,?,?,?,?,?)',(vid,gid,wire,payload['content_type'],int(usable),direct))
                for origin in payload.get('origins') or []:
                    if isinstance(origin,str) and 0<len(origin.strip())<=128:
                        label=' '.join(origin.split());con.execute('INSERT OR IGNORE INTO variant_sources VALUES(?,?,?,?)',(gid,vid,_facet_id('source',label),label))
                if tmp.stat().st_size>_MAX_BYTES:raise ValueError('ROM index exceeds safety limit')
            # 0.1.445: the IGDB overlay (about 600 MiB) and the merge plan only serve the loop
            # above; the families, indexes and statistics below allocated on top of them.
            overlay=spelling_plan=rows=prepass=None
            con.execute('UPDATE variants SET usable=0 WHERE id IN (SELECT id FROM variants GROUP BY id HAVING COUNT(*)>1)')
            if _stamp()!=stamp:raise RuntimeError('ROM catalogue changed during preparation')
            from app.services import rom_parts
            quality['partSets']=rom_parts.link_members(con)
            from app.services.rom_families import build as build_families
            build_families(con)
            # 0.1.394: the browse reads walked the whole games table (about 250 MB of wide
            # rows) and sorted it for every page. Measured on production data: first page
            # 162 ms -> under 1 ms, page of one console under 1 ms, search 80 -> 21 ms,
            # same rows in the same order. The three indexes add about 63 MB.
            con.execute('CREATE INDEX games_title ON games(title COLLATE NOCASE,id)')
            con.execute('CREATE INDEX games_platform_title ON games(platform,title COLLATE NOCASE,id)')
            con.execute('CREATE INDEX games_search ON games(search,title COLLATE NOCASE,id,platform)')
            # 0.1.385 (ROMDeck GSH-ROM-20261127-99): date each game first entered the catalogue.
            from app.services import rom_catalog_added as added
            eligible_ids=[r[0] for r in con.execute("SELECT g.id FROM games g WHERE EXISTS(SELECT 1 FROM variants v WHERE v.game_id=g.id AND v.content_type='game')")]
            alias_map={a:g for a,g in con.execute("SELECT id,game_id FROM aliases WHERE game_id!=''")}
            added_dates,added_register=added.assign(eligible_ids,alias_map,build_started)
            con.execute('CREATE TABLE game_first_seen(game_id TEXT PRIMARY KEY,first_seen TEXT)')
            con.executemany('INSERT INTO game_first_seen VALUES(?,?)',list(added_dates.items()))
            eligible_ids=alias_map=added_dates=None
            con.execute('CREATE INDEX first_seen_order ON game_first_seen(first_seen)')
            # 0.1.417: launch date of the game on its console, from IGDB only. A source's date
            # can be the day it posted the file, so it never makes a game a recent release.
            con.execute('CREATE TABLE game_launch(game_id TEXT PRIMARY KEY,launch_date TEXT NOT NULL)')
            con.executemany('INSERT INTO game_launch VALUES(?,?)',launch_rows(con))
            con.execute('CREATE INDEX launch_order ON game_launch(launch_date,game_id)')
            eligible="EXISTS(SELECT 1 FROM variants v WHERE v.game_id=g.id AND v.content_type='game')"
            from app.services.rom_identity import IDENTITY_COUNTS_SQL  # 0.1.395: counts kept in the snapshot
            stats={'launchDateCount':con.execute('SELECT COUNT(*) FROM game_launch l JOIN games g ON g.id=l.game_id WHERE '+eligible).fetchone()[0],
                'gameCount':con.execute('SELECT COUNT(*) FROM games g WHERE '+eligible).fetchone()[0],
                'releaseCount':con.execute("SELECT COUNT(*) FROM variants WHERE content_type='game'").fetchone()[0],
                'referencedGameCount':con.execute("SELECT COUNT(*) FROM games g WHERE EXISTS(SELECT 1 FROM variants v WHERE v.game_id=g.id AND v.content_type='game' AND v.usable=1)").fetchone()[0],
                'platformCount':con.execute('SELECT COUNT(DISTINCT platform) FROM games g WHERE '+eligible).fetchone()[0],
                'familyCount':con.execute('SELECT COUNT(DISTINCT family_id) FROM family_members').fetchone()[0],
                'coverCount':con.execute('SELECT COUNT(*) FROM games g WHERE cover IS NOT NULL AND '+eligible).fetchone()[0]}
            for key,value in {'revision':stamp,'snapshot_version':_SNAPSHOT_VERSION,'stats':json.dumps(stats),'quality':json.dumps(quality),'generatedAt':header.get('generatedAt') or '', 'build_started_at':build_started,'build_completed_at':datetime.now(timezone.utc).isoformat(),'identity_counts':json.dumps(dict(con.execute(IDENTITY_COUNTS_SQL)))}.items():con.execute('INSERT INTO metadata VALUES(?,?)',(key,value))
            con.commit()
        if tmp.stat().st_size>_MAX_BYTES:raise ValueError('ROM index exceeds safety limit')
        media.register_additional_assets(covers)
        with tmp.open('rb') as stream:os.fsync(stream.fileno())
        os.replace(tmp,target)
        try:added.save(added_register)
        except OSError:pass
    except Exception:
        # 0.1.394: a refused or failed build drops its large objects before it raises: the
        # traceback keeps this frame alive while ensure_ready() gives the memory back.
        overlay=covers=spelling_plan=spellings=rows=prepass=header=eligible_ids=alias_map=added_dates=added_register=None
        raise
    finally:
        if tmp:tmp.unlink(missing_ok=True)


def _connect():
    try:ensure_ready(serve_stale=True)
    except (OSError,ValueError,sqlite3.Error,RuntimeError) as exc:
        if not _compatible():
            # 0.1.378: a build in progress stays the retryable code; before, it became the
            # generic « indisponible » 503. A failed build keeps that generic answer.
            if isinstance(exc,RuntimeError) and str(exc)=='rom_index_preparing':raise
            raise RuntimeError('rom_index_unavailable') from None
    con=sqlite3.connect(_path().as_uri()+'?mode=ro',uri=True);con.execute('PRAGMA query_only=ON');con.execute('BEGIN');return con


def _info(con):
    meta=_metadata(con);stamp=meta['revision'];stats=json.loads(meta['stats'])
    # The revision names the served snapshot: a previous version served during a rebuild
    # keeps its own revision, and the rebuilt one gets a new one even with the same source.
    version=meta.get('snapshot_version') or _SNAPSHOT_VERSION
    revision=hashlib.sha256((stamp+':'+version+':availability-v2').encode()).hexdigest()[:24]
    return {'availabilityFilterContractVersion':2,'availableOnlyMeaning':'reviewed_payload_manifest_preflight_required','hasCandidatesMeaning':'syntax_valid_referenced_artifacts','acquirableOnlyMeaning':'variant_with_direct_or_qualified_resolution_artifact_not_readiness','availableOnlyIsRuntimeGuarantee':False,'schema':_SCHEMA,'domain':'rom','snapshotVersion':version,'catalogRevision':revision,'storeRevision':revision,
        'snapshot_revision':revision,'build_started_at':meta.get('build_started_at'),'build_completed_at':meta.get('build_completed_at'),'is_rebuilding':_LOCK.locked(),
        'available':bool(stats['gameCount']),'stale':stamp!=_source_stamp() or version!=_SNAPSHOT_VERSION,'updatedAt':meta.get('generatedAt') or None,
        **stats,'quality':json.loads(meta['quality'])}


def revision():
    if not _source().is_file() and not _path().is_file():return {'schema':_SCHEMA,'domain':'rom','catalogRevision':None,'available':False,'stale':False,'gameCount':0,'releaseCount':0,'platformCount':0}
    with closing(_connect()) as con:return _info(con)


def bootstrap():
    from app.services.rom_game_acquisition import capabilities as game_acquisition_capabilities
    from app.services.rom_system_assets import delivery_contract as system_delivery_contract
    from app.services.rom_supplements import capabilities as supplement_capabilities
    from app.services.rom_source_identity import contract as source_identity_contract
    from app.services.rom_context_vocabulary import contract as context_vocabulary
    info=revision()
    from app.services.link_health import contract as link_contract
    return {**link_contract(),**context_vocabulary(),**game_acquisition_capabilities(),**info,'available':bool(info.get('available') and not info.get('stale')),
        'metadataAvailable':bool(info.get('available')),'catalogState':'rebuilding' if info.get('stale') or info.get('is_rebuilding') else 'ready' if info.get('available') else 'empty',
        'sourceFileIdentityContractVersion':1,'artifactRedirectPolicyContractVersion':1,
        'artifactRedirectPolicyScope':'reviewed_manifest_subset_only','discoveryErrorContractVersion':1,
        'schema':_SCHEMA,'version':__version__,'serverVersion':__version__,'scope':'rom','domain':'rom','contractVersion':1,
        'requiresFullCatalogFetch':False,'requiresLibraryImport':False,'supportsCatalogFreeBrowse':True,'supportsCatalogFreeInstall':True,
        'familyHomePath':'/api/rom-discovery/family-home','familyGroupingContractVersion':1,'familiesPath':'/api/rom-discovery/families','familyDetailPathTemplate':'/api/rom-discovery/families/{family_id}','familyReleasesPathTemplate':'/api/rom-discovery/families/{family_id}/releases','familyGroupingEvidence':'verified_igdb_identity','familyDownloadContext':'edition_canonical_game_id','homePath':'/api/rom-discovery/home','gamesPath':'/api/rom-discovery/games','facetsPath':'/api/rom-discovery/facets',
        'capabilitiesPath':'/api/rom-discovery/capabilities','revisionPath':'/api/rom-discovery/revision',
        'detailPathTemplate':'/api/rom-discovery/games/{canonical_game_id}','releasesPathTemplate':'/api/rom-discovery/games/{canonical_game_id}/releases',
        'downloadsPathTemplate':'/api/rom-store-downloads/releases/{release_id}','downloadsContentTypes':['game'],'maxPageSize':60,'queryMaxLength':QUERY_MAX_LENGTH,'facetsPlatformScoped':True,'facetsPlatformParameter':'platform','snapshotContextVersion':1,'snapshotContextParameter':'catalog_revision','snapshotMismatchStatus':409,'romMetadataContractVersion':1,'romTitleContractVersion':1,'romTitleTagsContractVersion':1,'facetsCachedPerRevision':True,'installSupportMeaning':'protocol_only_requires_client_preflight','artifactIntegrityContractVersion':1,'systemImportContractVersion':1,'systemEmulatorCoveragePath':'/api/rom-discovery/system-emulators','platformCoveragePath':'/api/rom-discovery/platform-coverage','systemImportContractPathTemplate':'/api/rom-discovery/system-assets/{requirement_id}/import-contract','providerCertificateIncludesSystemAssets':True,'systemAssetVersionContractVersion':1,'systemGameVersionRequirementsContractVersion':1,'systemAssetDependenciesContractVersion':1,'systemAssetDependenciesContextParameters':['platform','emulator','emulator_version','adapter_id','packaging','system_revision'],'systemAssetDependenciesCertified':False,'downloadContextParameters':['canonical_game_id','catalog_revision','source','emulator','emulator_version','adapter_id','packaging','system_revision'],
        'romEnrichmentContractVersion':1,'artworkStatusExplicit':True,'identityPlatformScoped':True,
        'artifactSelectionExplicit':True,'supplementalArtifactsSeparated':True,'romDownloadContractVersion':2,
        'romPayloadMetadataContractVersion':1,'romPayloadInspectionContractVersion':1,
        'payloadInspectionPathTemplate':'/api/rom-store-downloads/releases/{release_id}/artifacts/{artifact_id}/inspection',
        'payloadInspectionMaxBytes':135168,'payloadInspectionScope':'http_magic_zip_and_7z_directory_not_payload_certification',
        'payloadInspection7zDirectorySupported':True,'payloadInspection7zHeaderMethods':['store','lzma','lzma2'],'payloadInspectionMemberNamesLimit':64,
        'payloadInspectionContextParameters':['canonical_game_id','catalog_revision','source'],
        'systemAssetMissingContextContractVersion':1,
        'availabilityFilterContractVersion':2,'availableOnlyMeaning':'reviewed_payload_manifest_preflight_required','hasCandidatesMeaning':'syntax_valid_referenced_artifacts','acquirableOnlyMeaning':'variant_with_direct_or_qualified_resolution_artifact_not_readiness','availableOnlyIsRuntimeGuarantee':False,
        'filters':['platform','region','language','source','genre','available_only','has_candidates','acquirable_only','flag','content_type'],'flagFilterSemantics':'release_dump_flag_exact_casefold_for_example_aga','acquirableOnlyMeaning':'variant_with_direct_or_qualified_resolution_artifact_not_readiness','romFilterContractVersion':2,'facetMaxValues':200,'sourceFilterSemantics':'same_variant_origin_membership_not_download_source_pin','genreFilterSemantics':'canonical_game_metadata','cardCountScope':'all_releases_of_game','availabilityEvidenceVersion':1,'legacyAvailableReleaseCountMeaning':'syntax_valid_candidates',**provider_certificate(),**certified_capabilities(),
        'contentClassificationVersion':1,'defaultContentType':'game','contentTypes':[{'id':k,'label':CONTENT_LABELS[k]} for k in CONTENT_TYPES],
        **system_delivery_contract(),**supplement_capabilities(),**source_identity_contract(),'systemAssetsSeparated':True,'supportsSystemAssetInstall':True,'systemAssetContractVersion':1,'systemAssetDownloadContractVersion':1,'systemAssetDownloadsPathTemplate':'/api/rom-store-downloads/system-assets/{requirement_id}','systemAssetPayloadVerificationRequired':True,'systemAssetRequirementsPath':'/api/rom-discovery/system-assets','systemAssetSourcesPath':'/api/rom-discovery/system-sources','systemAssetCatalogIndependent':True,'sorts':list(SORTS),**__import__('app.services.launch_dates',fromlist=['capabilities']).capabilities('rom'),**__import__('app.services.rom_catalog_added',fromlist=['capabilities']).capabilities(),**__import__('app.services.rom_descriptions',fromlist=['capabilities']).capabilities(),**__import__('app.services.rom_links',fromlist=['capabilities']).capabilities(),
        'downloadConsentRequired':True,'startsDownloads':False,'emulatorProvided':False,'firmwareProvided':False,
        'ranking':{'strategy':'alphabetical','provider':'catalogue','popularityAvailable':False}}


def _page(items,total,limit,offset,info):
    return {**info,'items':items,'total':total,'pageCount':len(items),'limit':limit,'offset':offset,
        'nextOffset':offset+len(items) if offset+len(items)<total else None,'requiresFullCatalogFetch':False,'requiresLibraryImport':False}


def _canonical(con,gid):
    if con.execute('SELECT 1 FROM games WHERE id=?',(gid,)).fetchone():return gid
    row=con.execute('SELECT game_id FROM aliases WHERE id=?',(gid,)).fetchone()
    if row and row[0]:return row[0]
    raise KeyError(gid)


def _type_filter(value):
    if value not in (*CONTENT_TYPES,'all'):raise ValueError('invalid ROM content type')
    return value


_CARD_VARIANTS="SELECT game_id,json_object('origins',json_extract(payload,'$.origins'),'regions',json_extract(payload,'$.regions'),'languages',json_extract(payload,'$.languages')),usable,direct_count FROM variants WHERE game_id IN ({}) AND (?='all' OR content_type=?) ORDER BY game_id,id"


def _card_batch(con,gids,content_type):
    """0.1.305: one variant query and one reviewed-count query per page instead of two per card."""
    gids=list(dict.fromkeys(gids));by_game={g:[] for g in gids};reviewed={}
    for start in range(0,len(gids),400):
        chunk=gids[start:start+400];marks=','.join('?'*len(chunk))
        for gid,obj,usable,direct in con.execute(_CARD_VARIANTS.format(marks),chunk+[content_type,content_type]):by_game[gid].append((obj,usable,direct))
        eligible,values=reviewed_plan_condition()
        reviewed.update(con.execute('SELECT v.game_id,COUNT(*) FROM variants v WHERE v.game_id IN ('+marks+') AND ('+eligible+') GROUP BY v.game_id',chunk+values).fetchall())
    return {g:(by_game[g],int(reviewed.get(g,0))) for g in gids}


def _artwork(cover,shot):
    return {'contractVersion':1,'cover':cover,'hero':shot,'header':shot,'logo':None,'icon':None,
            'roles':{'cover':'box_art' if cover else None,'hero':'igdb_screenshot' if shot else None,'header':'igdb_screenshot' if shot else None},
            'publishedRoles':[r for r,v in (('cover',cover),('hero',shot),('header',shot)) if v]}


def launch_rows(con):
    """(game id, launch date) of the games whose IGDB date is scoped to their console."""
    from app.services.launch_dates import valid
    rows=con.execute("SELECT id,json_extract(meta,'$.igdb_launch_date') FROM games WHERE json_extract(meta,'$.igdb_launch_date') IS NOT NULL "
                     "AND json_extract(meta,'$.metadataEvidence.releaseDatePlatformScoped')=1")
    return [(gid,day) for gid,raw in rows if (day:=valid(raw))]


def _has_launch_dates(con):
    return bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='game_launch'").fetchone())


def _launch_fields(value):
    from app.services.launch_dates import ROM_PROVENANCE
    return {'launchDate':value or None,'launchDateProvenance':ROM_PROVENANCE if value else None}


def _released_page(con,where,args,limit,offset,today):
    """Page of ``sort=released_desc`` (0.1.417): released games newest first, then the others
    (no IGDB date on this console, or not out yet) by title. Same split as ``_added_page``."""
    dated_where=where+' AND l.launch_date<=?'
    source=' FROM game_launch l CROSS JOIN games g ON g.id=l.game_id'
    dated=con.execute('SELECT COUNT(*)'+source+dated_where,args+[today]).fetchone()[0]
    ids=[]
    if offset<dated:
        ids=[x[0] for x in con.execute('SELECT g.id'+source+dated_where+' ORDER BY l.launch_date DESC,g.title COLLATE NOCASE,g.id LIMIT ? OFFSET ?',args+[today,limit,offset])]
    if len(ids)<limit:
        undated=' AND NOT EXISTS(SELECT 1 FROM game_launch l WHERE l.game_id=g.id AND l.launch_date<=?)'
        ids+=[x[0] for x in con.execute('SELECT g.id FROM games g'+where+undated+' ORDER BY g.title COLLATE NOCASE,g.id LIMIT ? OFFSET ?',args+[today,limit-len(ids),max(0,offset-dated)])]
    return ids


def _has_added_dates(con):
    return bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='game_first_seen'").fetchone())


def _card(con,row,local=None,content_type='game',source='',prefetched=None,added_dates=None,launches=None):
    """Card with its catalogue added date (0.1.385) and launch date (0.1.417); a page passes
    the dates it read once."""
    card=_card_base(con,row,local,content_type,source,prefetched)
    if launches is None and con is not None and _has_launch_dates(con):
        launches=dict(con.execute('SELECT game_id,launch_date FROM game_launch WHERE game_id=?',(row[0],)).fetchall())
    card.update(_launch_fields((launches or {}).get(row[0])))
    if added_dates is None and con is not None and _has_added_dates(con):
        added_dates=dict(con.execute('SELECT game_id,first_seen FROM game_first_seen WHERE game_id=?',(row[0],)).fetchall())
    if added_dates is not None and row[0] in added_dates:
        from app.services import rom_catalog_added as added
        card.update(added.card_fields(added_dates[row[0]]))
    return card


def _card_base(con,row,local=None,content_type='game',source='',prefetched=None):
    gid,title,platform,cover,metadata=row
    rows,reviewed_count=prefetched if prefetched is not None else _card_batch(con,[gid],content_type)[gid]
    variants=[json.loads(r[0]) for r in rows];origins=sorted({o for v in variants for o in v['origins']})
    meta=json.loads(metadata)
    shot=next((u for u in meta.get('_screenshots') or [] if isinstance(u,str)),None)
    if local is None:local=media.local_asset_urls([u for u in (cover,shot) if u]) if cover or shot else {}
    content_type=meta.get('content_type','game')
    return {**public_names(meta,title),'canonical_game_id':gid,'id':gid,'title':title,'platform':platform,'platformLabel':platform_label(platform),'domain':'rom',
        'content_type':content_type,'content_label':CONTENT_LABELS.get(content_type,'Tous les contenus'),'is_system_asset':content_type in SYSTEM_TYPES,
        'is_playable_game':content_type=='game','content_verified':False,'gameInstallSupported':content_type=='game',
        'reviewed_payload_manifest_release_count':reviewed_count,'release_count':len(variants),'source_count':len(origins),'sources':origins,'regions':sorted({x for v in variants for x in v['regions']}),
        'languages':sorted({x for v in variants for x in v['languages']}),'available_release_count':sum(bool(r[1]) for r in rows),
        'release_year':meta.get('release_year'),'regionEvidence':meta.get('regionEvidence'),'max_local_players':meta.get('max_local_players'),'multiplayer_details':meta.get('multiplayer_details') or {},'game_modes':meta.get('game_modes') or [],'metadata_source':meta.get('metadata_source'),
        **{k:meta.get(k) for k in ('external_ids','identity_status','identity_reason','artwork_status','artwork_reason','artworkEvidence','genres','rating','rating_count','platformEvidence')},
        'cover':local.get(cover),'media_cover_path':local.get(cover),'qualityIssues':meta.get('qualityIssues') or [],
        # 0.1.358 (ROMDeck GSH-ROM-20261118-79): wide roles for Steam pages. The first
        # IGDB screenshot of a recognised game stands in for hero/header; no logo source.
        'artwork':_artwork(local.get(cover),local.get(shot) if shot else None),
        'image':{'role':'cover','path':local.get(cover),'provider':(meta.get('artworkEvidence') or {}).get('provider') if cover else None,'width':(meta.get('artworkEvidence') or {}).get('width'),'height':(meta.get('artworkEvidence') or {}).get('height')},
        **_install_evidence(),'candidate_count':sum(bool(r[1]) for r in rows),'preflightable_count':sum(bool(r[1]) for r in rows) if content_type=='game' else 0,'preflightableMeaning':'metadata_preflight_not_certified_download',
        'availability':{'state':'listed' if any(r[1] for r in rows) else 'metadata_only','hasReleaseCandidates':any(r[1] for r in rows),'downloadReadinessChecked':False},
        'detailPath':'/api/rom-discovery/games/'+quote(gid,safe='')+('' if content_type=='game' else '?content_type='+content_type)+((('&' if content_type!='game' else '?')+'source='+quote(source,safe='')) if source else ''),'releasesPath':'/api/rom-discovery/games/'+quote(gid,safe='')+'/releases'+('' if content_type=='game' else '?content_type='+content_type)+((('&' if content_type!='game' else '?')+'source='+quote(source,safe='')) if source else '')}


def reviewed_plan_condition(alias='v'):
    """Indexed, local manifest eligibility. The network is checked only at preflight."""
    from app.services.rom_certification import game_manifests,SOURCE_NAME
    if alias!='v':raise ValueError('unsupported variant alias')
    conditions=[];args=[]
    for manifest in game_manifests():
        conditions.append("""(v.usable=1 AND v.content_type='game'
            AND EXISTS(SELECT 1 FROM variant_sources certified_source WHERE certified_source.game_id=v.game_id AND certified_source.variant_id=v.id AND certified_source.source_id=?)
            AND json_extract(v.payload,'$.platform')=?
            AND json_extract(v.payload,'$.title') IN (?,?)
            AND json_array_length(v.payload,'$.artifacts')=1
            AND json_extract(v.payload,'$.artifacts[0].url')=?
            AND json_type(v.payload,'$.artifacts[0].direct')='true'
            AND COALESCE(json_extract(v.payload,'$.artifacts[0].requires_resolution'),0)=0)""")
        args.extend([_facet_id('source',SOURCE_NAME),manifest['platform'],manifest['title'],
                     manifest['title']+' (v'+manifest['version']+')',manifest['url']])
    return '('+' OR '.join(conditions)+')',args


# 0.1.305: ROMDeck repeats identical list queries (pagination back, refresh after a
# detail). Pages are a pure function of the immutable snapshot revision, except cover
# URLs that appear as media gets cached: keep a page 60 s at most, live info merged.
_GAMES_CACHE={};_GAMES_CACHE_LOCK=threading.Lock();_GAMES_TTL=60.0;_GAMES_MAX=64


def games(*,catalog_revision='',**params):
    if not _source().is_file() and not _path().is_file():return _games(catalog_revision=catalog_revision,**params)
    with closing(_connect()) as con:info=_info(con)
    check_catalog_revision(catalog_revision,info)
    key=(str(_path()),info['catalogRevision'],tuple(sorted(params.items())));now=time.monotonic()
    with _GAMES_CACHE_LOCK:hit=_GAMES_CACHE.get(key)
    if hit and now-hit[0]<_GAMES_TTL:return {**copy.deepcopy(hit[1]),**info}
    result=_games(catalog_revision=catalog_revision,**params)
    if result.get('catalogRevision')==info['catalogRevision']:
        with _GAMES_CACHE_LOCK:
            if len(_GAMES_CACHE)>=_GAMES_MAX:
                for old in sorted(_GAMES_CACHE,key=lambda k:_GAMES_CACHE[k][0])[:_GAMES_MAX//4]:_GAMES_CACHE.pop(old,None)
            _GAMES_CACHE[key]=(now,copy.deepcopy(result))
    return result


# 0.1.324 (ROMDeck GSH-ROM-66): short console names answered nothing, without error.
_PLATFORM_SHORT={'gc':'gamecube','ngc':'gamecube','sms':'mastersystem','gg':'gamegear','md':'genesis','megadrive':'genesis',
    'ps1':'psx','pce':'pcengine','tg16':'pcengine','fc':'nes','sfc':'snes','gbc':'gbc','n3ds':'3ds'}


def platform_id(value):
    value=str(value or '').strip()
    return _PLATFORM_SHORT.get(value.casefold(),value) if value else ''


# 0.1.342: snapshots older than 18 lack the count and match nothing until rebuilt.
ACQUIRABLE_CONDITION=" AND v.usable=1 AND COALESCE(json_extract(v.payload,'$.automaticCandidateCount'),0)>0"


ADDED_PAGE_SPLIT=True  # tests compare both ways
SOURCE_PREFILTER=True  # idem (0.1.445): the source filter read from the source_lookup index
SCOPED_FACETS=True  # idem (0.1.445): per-console facets without « (?='' OR g.platform=?) »
# 0.1.417: released_desc, newest game launch on its console first (IGDB dates only).
SORTS=('title','title_desc','variants','added_desc','released_desc')


def _added_page(con,where,args,limit,offset):
    """Page of ``sort=added_desc``: dated games newest first, then the others by title.

    0.1.394: the single ORDER BY read the added date of every game and sorted the whole
    catalogue for each page (0.26 s on production data, 0.47 s once the title index made
    the planner walk the games in title order). The dated games are few and indexed by
    date; the others are already in title order in the index. Same rows, same order."""
    dated_where=where+' AND s.first_seen IS NOT NULL'
    source=' FROM game_first_seen s CROSS JOIN games g ON g.id=s.game_id'
    dated=con.execute('SELECT COUNT(*)'+source+dated_where,args).fetchone()[0]
    ids=[]
    if offset<dated:
        ids=[x[0] for x in con.execute('SELECT g.id'+source+dated_where+' ORDER BY s.first_seen DESC,g.title COLLATE NOCASE,g.id LIMIT ? OFFSET ?',args+[limit,offset])]
    if len(ids)<limit:
        undated=" AND NOT EXISTS(SELECT 1 FROM game_first_seen s WHERE s.game_id=g.id AND s.first_seen IS NOT NULL)"
        ids+=[x[0] for x in con.execute('SELECT g.id FROM games g'+where+undated+' ORDER BY g.title COLLATE NOCASE,g.id LIMIT ? OFFSET ?',args+[limit-len(ids),max(0,offset-dated)])]
    return ids


def _games(*,q='',platform='',region='',language='',source='',genre='',available_only=False,has_candidates=False,acquirable_only=False,flag='',sort='title',limit=24,offset=0,content_type='game',catalog_revision=''):
    content_type=_type_filter(content_type)
    if sort in {'recommended','alphabetical'}:sort='title'
    if sort not in SORTS:raise ValueError('invalid ROM sort')
    limit=max(1,min(60,int(limit)));offset=max(0,min(200000,int(offset)))
    if not _source().is_file() and not _path().is_file():
        info=revision();check_catalog_revision(catalog_revision,info);return _page([],0,limit,offset,info)
    where=' WHERE 1=1';args=[];variant_args=[content_type,content_type];variant="v.game_id=g.id AND (?='all' OR v.content_type=?)"
    platform=platform_id(platform)
    if platform:where+=' AND g.platform=?';args.append(platform)
    if genre:where+=' AND EXISTS(SELECT 1 FROM game_genres gg WHERE gg.game_id=g.id AND gg.genre_id=?)';args.append(genre)
    if source:
        variant+=' AND EXISTS(SELECT 1 FROM variant_sources vs WHERE vs.game_id=v.game_id AND vs.variant_id=v.id AND vs.source_id=?)';variant_args.append(source)
        # 0.1.445: necessary for the clause above, read from the source_lookup index.
        if SOURCE_PREFILTER:where+=' AND g.id IN (SELECT vs.game_id FROM variant_sources vs WHERE vs.source_id=?)';args.append(source)
    if q:
        for clause,value in search_clauses(q):where+=' AND '+clause;args.append(value)
    if has_candidates:variant+=' AND v.usable=1'
    if acquirable_only:variant+=ACQUIRABLE_CONDITION
    if available_only:
        eligible,values=reviewed_plan_condition();variant+=' AND ('+eligible+')';variant_args+=values
    for field,value in [('regions',region),('languages',language),('flags',flag)]:
        if value:variant+=f' AND EXISTS(SELECT 1 FROM json_each(v.payload,\'$.{field}\') WHERE value=? COLLATE NOCASE)';variant_args.append(value)
    where+=' AND EXISTS(SELECT 1 FROM variants v WHERE '+variant+')'
    args+=variant_args

    order='g.title COLLATE NOCASE '+('DESC' if sort=='title_desc' else 'ASC')+',g.id'
    order_args=[]
    search_order=None
    if sort=='title' and q:
        tier,order_args=search_tier(q)
        if tier:order='('+tier+'),'+order;search_order='title_match_first'
    if sort=='variants':
        order="(SELECT COUNT(*) FROM variants v WHERE v.game_id=g.id AND (?='all' OR v.content_type=?)) DESC,g.title COLLATE NOCASE,g.id"
        order_args=[content_type,content_type]
    requested_sort=sort
    with closing(_connect()) as con:
        check_catalog_revision(catalog_revision,_info(con))
        has_added=bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='game_first_seen'").fetchone())
        has_launch=_has_launch_dates(con)
        if sort=='released_desc' and not has_launch:sort='title'  # an older snapshot is served while the new one is built
        if sort=='added_desc':
            if has_added:
                # Dated games newest first, then games present when tracking started, by title.
                order="(SELECT f.first_seen FROM game_first_seen f WHERE f.game_id=g.id) IS NULL,(SELECT f.first_seen FROM game_first_seen f WHERE f.game_id=g.id) DESC,g.title COLLATE NOCASE,g.id"
                order_args=[]
            else:sort='title'  # an older snapshot is served while the new one is built
        total=con.execute('SELECT COUNT(*) FROM games g'+where,args).fetchone()[0]
        # 0.1.378: page on ids, then read the selected rows. Sorting whole rows (with their
        # large `meta`) made every page cost the full sort: 5.3 s at offset 110 000 in
        # production, 0.3 s for the same ids alone.
        if sort=='added_desc' and has_added and ADDED_PAGE_SPLIT:
            page_ids=_added_page(con,where,args,limit,offset)
        elif sort=='released_desc':
            page_ids=_released_page(con,where,args,limit,offset,date.today().isoformat())
        else:
            page_ids=[x[0] for x in con.execute('SELECT g.id FROM games g'+where+' ORDER BY '+order+' LIMIT ? OFFSET ?',args+order_args+[limit,offset])]
        found={x[0]:x for x in con.execute('SELECT id,title,platform,cover,meta FROM games WHERE id IN ('+','.join('?'*len(page_ids))+')',page_ids)} if page_ids else {}
        rows=[found[i] for i in page_ids if i in found]
        shots=[next((u for u in json.loads(r[4]).get('_screenshots') or [] if isinstance(u,str)),None) for r in rows]
        local=media.local_asset_urls([r[3] for r in rows if r[3]]+[u for u in shots if u]);batch=_card_batch(con,[r[0] for r in rows],content_type)
        dates=dict(con.execute('SELECT game_id,first_seen FROM game_first_seen WHERE game_id IN ('+','.join('?'*len(rows))+')',[r[0] for r in rows])) if has_added and rows else ({} if has_added else None)
        launches=dict(con.execute('SELECT game_id,launch_date FROM game_launch WHERE game_id IN ('+','.join('?'*len(rows))+')',[r[0] for r in rows])) if has_launch and rows else {}
        items=[_card(con,row,local,content_type,source,batch[row[0]],dates,launches) for row in rows]
        info=_info(con)
    extra={'requestedSort':requested_sort,'sortUnavailable':'catalog_snapshot_rebuilding'} if requested_sort!=sort else {}
    return {**_page(items,total,limit,offset,info),**extra,'filters':{'platform':platform or None,'region':region or None,'language':language or None,'available_only':available_only,'has_candidates':has_candidates,'acquirable_only':acquirable_only,'flag':flag or None,'content_type':content_type,'source':source or None,'genre':genre or None},'sort':sort,'searchOrder':search_order}


# 0.1.303: facet aggregates scan every variant (~1.5 s on the ARM64 host) but only
# change with the snapshot. Keep them per immutable revision; _info stays live.
_FACETS_CACHE={};_FACETS_CACHE_LOCK=threading.Lock()


def facets(*,content_type='game',catalog_revision='',platform=''):
    content_type=_type_filter(content_type);platform=platform_id(platform)
    if not _source().is_file() and not _path().is_file():
        info=revision();check_catalog_revision(catalog_revision,info);return {**info,'items':[],'regions':[],'languages':[]}
    with closing(_connect()) as con:
        info=_info(con);check_catalog_revision(catalog_revision,info)
        key=(str(_path()),info['catalogRevision'],content_type,platform)
        with _FACETS_CACHE_LOCK:cached=_FACETS_CACHE.get(key)
        if cached is None:
            cached=_facet_values(con,content_type,platform) if platform else _facet_values(con,content_type)
            with _FACETS_CACHE_LOCK:
                # One entry per console and type for the live revision (~70 consoles).
                if len(_FACETS_CACHE)>=256:_FACETS_CACHE.clear()
                _FACETS_CACHE[key]=cached
        return {**info,'kind':'platform','content_type':content_type,**json.loads(cached),'facetsCachedPerRevision':True}


def _facet_values(con,content_type,platform=''):
    # 0.1.314 (GSH-ROM-58): with `platform`, regions/languages/sources/genres and their
    # counts only cover that console, so a filter never leads to an empty list. The
    # console list itself (`items`) stays the whole snapshot to keep the selector usable.
    eligible="EXISTS(SELECT 1 FROM variants v WHERE v.game_id=g.id AND (?='all' OR v.content_type=?))"
    rows=con.execute('SELECT platform,COUNT(*) FROM games g WHERE '+eligible+' GROUP BY platform ORDER BY platform',(content_type,content_type)).fetchall()
    scoped=(content_type,content_type,platform,platform)
    on_platform="(?='' OR g.platform=?)"
    if platform and SCOPED_FACETS:
        # 0.1.445: a plain equality lets SQLite start from the console's games (index
        # by_platform) instead of reading every variant, source or genre row.
        scoped=(content_type,content_type,platform);on_platform='g.platform=?'
    values={}
    for name in ('regions','languages'):
        values[name]=[{'id':r[0],'label':r[0],'count':r[1]} for r in con.execute("SELECT j.value,COUNT(DISTINCT v.game_id) FROM variants v JOIN games g ON g.id=v.game_id,json_each(v.payload,?) j WHERE (?='all' OR v.content_type=?) AND "+on_platform+" GROUP BY j.value ORDER BY j.value",('$.'+name,)+scoped).fetchall()]
    from app.services.source_labels import fields
    values['sources']=[{'id':r[0],**fields(r[1]),'count':r[2],'releaseCount':r[3]} for r in con.execute("SELECT vs.source_id,MIN(vs.label),COUNT(DISTINCT vs.game_id),COUNT(DISTINCT vs.variant_id) FROM variant_sources vs JOIN variants v ON v.game_id=vs.game_id AND v.id=vs.variant_id JOIN games g ON g.id=vs.game_id WHERE (?='all' OR v.content_type=?) AND "+on_platform+" GROUP BY vs.source_id ORDER BY MIN(vs.label) LIMIT 201",scoped)]
    values['genres']=[{'id':r[0],'label':r[1],'count':r[2]} for r in con.execute('SELECT gg.genre_id,MIN(gg.label),COUNT(DISTINCT gg.game_id) FROM game_genres gg JOIN games g ON g.id=gg.game_id WHERE '+eligible+' AND '+on_platform+' GROUP BY gg.genre_id ORDER BY MIN(gg.label) LIMIT 201',scoped)]
    values['facetsTruncated']={k:len(values[k])>200 for k in ('sources','genres')}
    for k in ('sources','genres'):values[k]=values[k][:200]
    values['facetCountScope']='platform' if platform else 'content_type_snapshot'
    values['facetPlatform']=platform or None
    values['platformItemsScope']='content_type_snapshot'
    values['items']=[{'id':p,'label':platform_label(p),'count':n} for p,n in rows]
    return json.dumps(values,ensure_ascii=False)


def home(*,section_limit=12):
    page=games(limit=section_limit);systems=facets()
    if page['catalogRevision']!=systems['catalogRevision']:
        page=games(limit=section_limit)
        if page['catalogRevision']!=systems['catalogRevision']:raise RuntimeError('rom_snapshot_changed')
    sections=[{'id':'catalogue','title':'Jeux consoles & ROM','items':page['items'],'strategy':'alphabetical'}]
    recent=games(limit=section_limit,sort='released_desc')
    if recent.get('sort')=='released_desc' and recent['catalogRevision']==page['catalogRevision']:
        # 0.1.417: games out recently, by their launch date on the console (IGDB).
        sections.append({'id':'recent_releases','title':'Sorties récentes','items':[i for i in recent['items'] if valid_launch(i.get('launchDate')) and i['launchDate']<=date.today().isoformat()],'strategy':'released_desc'})
    return {k:v for k,v in page.items() if k not in {'items','total','pageCount','limit','offset','nextOffset','filters','sort'}} | {'sections':sections,'platforms':systems['items']}


def _releases(con,gid,limit,offset,region='',language='',content_type='game',source=''):
    content_type=_type_filter(content_type)
    limit=max(1,min(60,int(limit)));offset=max(0,min(200000,int(offset)))
    where=" WHERE game_id=? AND (?='all' OR content_type=?)";args=[gid,content_type,content_type]
    for field,value in [('regions',region),('languages',language)]:
        if value:where+=f" AND EXISTS(SELECT 1 FROM json_each(payload,'$.{field}') WHERE value=? COLLATE NOCASE)";args.append(value)
    if source:where+=' AND EXISTS(SELECT 1 FROM variant_sources vs WHERE vs.game_id=variants.game_id AND vs.variant_id=variants.id AND vs.source_id=?)';args.append(source)
    total=con.execute('SELECT COUNT(*) FROM variants'+where,args).fetchone()[0]
    rows=con.execute('SELECT payload,usable,direct_count FROM variants'+where+" ORDER BY CAST(COALESCE(json_extract(payload,'$.artifactPreparationRank'),3) AS INTEGER) DESC,id LIMIT ? OFFSET ?",args+[limit,offset]).fetchall();items=[]
    from app.services.rom_source_identity import rows_for_game,project as project_source_identity
    source_rows=rows_for_game(con,gid) if rows else {}
    for wire,usable,direct_count in rows:
        payload=json.loads(wire)
        payload.update(project_source_identity(source_rows.get(payload['release_id'],[]),source))
        payload['acquisitionEvidence']=_acquisition_evidence(payload.get('acquisitionEvidence'))
        from app.services.rom_certification import game_manifest
        manifest=game_manifest(payload) if usable else None
        payload.update(reviewedPayloadManifestAvailable=bool(manifest),payloadManifestId=manifest['id'] if manifest else None)
        payload.update(public_names(payload.pop('name_metadata',{}),payload['title']));payload['datTitle']=payload['title'];payload['releaseTags']=release_tags(payload);artifacts=payload.pop('artifacts');supplemental=payload.pop('supplemental_artifacts',[]);payload['supplemental_artifact_count']=len(supplemental);payload['artifact_count']=len(artifacts);payload['direct_artifact_count']=direct_count
        payload['downloadsPath']='/api/rom-store-downloads/releases/'+quote(payload['release_id'],safe='') if payload['content_type']=='game' else None
        if supplemental and payload['content_type']=='game':
            from app.services.rom_supplements import _paths
            payload['supplementsPath']=_paths(payload['release_id'])
        payload['gameInstallSupported']=payload['content_type']=='game'
        payload.update(_install_evidence())
        payload['content_label']=CONTENT_LABELS.get(payload['content_type'])
        payload['sizes']={'downloadBytes':payload['size_bytes'],'installedBytes':None,'verification':'source_declared','payloadVerified':False}
        payload['intended_use']='emulator_system_asset' if payload['is_system_asset'] else 'game' if payload['content_type']=='game' else 'non_game_content'
        payload['availability']={'state':'candidate' if usable else 'unavailable','reason':None if usable else 'ambiguous_identity' if payload.get('ambiguous') or con.execute('SELECT COUNT(*) FROM variants WHERE id=?',(payload['release_id'],)).fetchone()[0]>1 else 'no_download_links' if not artifacts else 'unsupported_download_address','checkedAt':None,'verification':'syntax_only','requiresPreflight':True}
        items.append(payload)
    return {**_page(items,total,limit,offset,_info(con)),'canonical_game_id':gid,'downloadLinksIncluded':False}


def releases(game_id,*,limit=24,offset=0,region='',language='',source='',content_type='game',catalog_revision=''):
    with closing(_connect()) as con:
        check_catalog_revision(catalog_revision,_info(con))
        return _releases(con,_canonical(con,game_id),limit,offset,region,language,content_type,source)


def detail(game_id,*,content_type='game',catalog_revision='',source='',lang=''):
    content_type=_type_filter(content_type)
    with closing(_connect()) as con:
        check_catalog_revision(catalog_revision,_info(con))
        gid=_canonical(con,game_id);row=con.execute('SELECT id,title,platform,cover,meta FROM games WHERE id=?',(gid,)).fetchone()
        card=_card(con,row,content_type=content_type,source=source);metadata=json.loads(row[4]);info=_info(con)
        if card['content_type']=='game' and not card['artwork']['logo']:
            from app.services import rom_logos
            titles = [row[1], card.get('displayTitle'), metadata.get('officialTitle'), *(metadata.get('aliases') or [])[:20]]
            if logo := rom_logos.for_game(row[2], titles, card['regions']):
                try:
                    path = media.local_rom_logo(logo['url'])
                except (OSError, sqlite3.Error):
                    path = None
                if path:
                    card['artwork']['logo'] = path
                    card['artwork']['roles']['logo'] = 'clear_logo'
                    card['artwork']['publishedRoles'].append('logo')
                    card.setdefault('artwork_meta', {})['logo'] = {k: v for k, v in logo.items() if k != 'url'}
        urls=metadata.pop('_screenshots',[])
        metadata['screenshots']=list(media.local_asset_urls(urls).values()) if urls else []
        # 0.1.387 (ROMDeck GSH-ROM-20261128-100): descriptions per language, read outside the snapshot.
        from app.services import rom_descriptions, rom_links
        return {**info,'canonical_game_id':gid,'requested_game_id':game_id,'card':card,'metadata':metadata,
            **rom_descriptions.for_game(metadata,lang),
            # 0.1.405 (ROMDeck GSH-ROM-20261129-101): public links of the matched game.
            **rom_links.for_game(metadata,lang),
            'description':metadata.get('description') or None,'releases':_releases(con,gid,24,0,content_type=content_type,source=source),'releasesPath':card['releasesPath'],
            # 0.1.367: updates and DLC of this game from every release, including releases
            # that carry only an update or only DLC.
            'supplementsPath':'/api/rom-discovery/games/'+quote(gid,safe='')+'/supplements'}


def download_release(release_id,*,canonical_game_id='',catalog_revision='',emulator='',emulator_version='',adapter_id='',packaging='',system_revision='',source=''):
    from app.services.store_downloads import _safe_url
    with closing(_connect()) as con:
        meta=_metadata(con)
        check_catalog_revision(catalog_revision,_info(con))
        if meta['revision']!=_source_stamp():raise RuntimeError('rom_index_preparing')
        rows=con.execute('SELECT payload FROM variants WHERE id=?',(release_id,)).fetchall()
        if len(rows)!=1:raise KeyError(release_id)
        from app.services.rom_source_identity import rows_for_game,project as project_source_identity
        result=json.loads(rows[0][0]);result['acquisitionEvidence']=_acquisition_evidence(result.get('acquisitionEvidence'));result.update(public_names(result.pop('name_metadata',{}),result['title']));result['datTitle']=result['title'];result['releaseTags']=release_tags(result);artifacts=result.get('artifacts') or []
        if canonical_game_id and result['canonical_game_id']!=canonical_game_id:
            try:matches=_canonical(con,canonical_game_id)==result['canonical_game_id']
            except KeyError:matches=False
            if not matches:raise SelectionContextMismatch('release_game_mismatch')
        if result.get('ambiguous') or result['content_type']!='game' or not artifacts or any(not _safe_url(a.get('url')) for a in artifacts):raise ValueError('ROM links unavailable')
        result['artifacts']=[{k:v for k,v in a.items() if k in {'artifact_id','kind','transport','url','host','filename','size_bytes','direct','source','page_url','package_type','requires_resolution','resolver_type','resolver_endpoint','size_verified','size_precision','source_size_text','source_checksum','representation','source_filename_label','resolution_contract','label','source_entry_id','source_file_id','sourceTransport','source_url','sourceAccess','humanStepExpected','automation','link_protector'}} for a in artifacts]
        result['supplemental_artifacts']=[{k:v for k,v in a.items() if k in {'artifact_id','kind','transport','url','host','filename','size_bytes','direct','source','page_url','package_type','requires_resolution','resolver_type','resolver_endpoint','size_verified','size_precision','source_size_text','source_label','source_version','source_format','source_base_title_id','source_bundle','source_file_title_id','source_file_version_number','source_url','sourceAccess','humanStepExpected','automation','link_protector'}} for a in result.get('supplemental_artifacts') or []]
        for artifact in [*result['artifacts'],*result['supplemental_artifacts']]:
            # The link as published (a MEGA file key lives in the fragment the artifact URL drops).
            kept=artifact.get('source_url')
            if kept is not None and not (isinstance(kept,str) and kept.startswith('https://') and '#' in kept and _safe_url(kept.split('#',1)[0])):
                artifact.pop('source_url',None)
        if source:
            if not con.execute('SELECT 1 FROM variant_sources WHERE game_id=? AND variant_id=? AND source_id=?',(result['canonical_game_id'],release_id,source)).fetchone():raise SelectionContextMismatch('release_source_mismatch')
            origins=result.get('origins') or []
            chosen=[a for a in result['artifacts'] if isinstance(a.get('source'),str) and _facet_id('source',a['source'])==source]
            if not chosen and len(origins)==1 and _facet_id('source',origins[0])==source and all(not a.get('source') for a in result['artifacts']):chosen=result['artifacts']
            if not chosen:raise SelectionContextMismatch('source_artifact_provenance_unavailable')
            result['artifacts']=chosen
            result['supplemental_artifacts']=[a for a in result['supplemental_artifacts'] if isinstance(a.get('source'),str) and _facet_id('source',a['source'])==source]
            result['game_system_requirements']=[r for r in result.get('game_system_requirements',[]) if r.get('sourceId')==source]
            result['selectedSourceId']=source
            result['sourceSelectionEvidence']='artifact_source_metadata'
        result.update(project_source_identity(rows_for_game(con,result['canonical_game_id']).get(release_id,[]),source))
        result['supplemental_downloads_automatic']=False
        for artifact in result['artifacts']:artifact['integrity']=artifact_evidence(artifact)
        from app.services.rom_payload_metadata import annotate as annotate_payload
        from app.services.link_health import artifacts as filter_links
        original_artifact_count=len(result['artifacts'])
        result['artifacts']=filter_links(result['artifacts'])
        result['supplemental_artifacts']=filter_links(result.get('supplemental_artifacts',[]))
        result['linkQuality']={'contractVersion':1,'suppressedArtifactCount':original_artifact_count-len(result['artifacts']),'policy':'exclude_observed_failures_keep_unknown'}
        result['artifacts']=[annotate_payload(a,result['platform'],emulator) for a in result['artifacts']]
        # 0.1.342 (ROMDeck GSH-ROM-78): automatic routes first (direct, then qualified
        # resolution), catalogue order kept within each group; nothing is removed.
        _order={'direct':0,'qualified_resolution':1}
        # 0.1.369 (ROMDeck GSH-ROM-20261122-89): a link the provider saw expired or
        # unavailable during the last 24 h (resolution or recheck) is marked before any
        # resolution, kept in the list for information, placed last and not counted as an
        # automatic candidate. The observation expires by itself; a later success clears it.
        from app.services.link_health import dead_links
        dead=dead_links([a.get('url') for a in result['artifacts']])
        for artifact in result['artifacts']:
            seen=dead.get(artifact.get('url'))
            if seen:artifact['linkHealth']={'contractVersion':1,'state':'dead_observed','reason':seen['reason'],'checkedAt':seen['checkedAt'],
                'scope':'provider_observation','expiresWithin':'24h'}
        def _rank(a):
            return 3 if a.get('linkHealth') else _order.get((a.get('acquisitionRoute') or {}).get('route'),2)
        result['artifacts'].sort(key=_rank)
        result['automaticCandidateCount']=sum(_rank(a) in (0,1) for a in result['artifacts'])
        result['deadObservedCandidateCount']=sum(1 for a in result['artifacts'] if a.get('linkHealth'))
        result['artifactOrder']='automatic_route_then_catalog_order'
        for artifact in result['artifacts']:
            artifact['inspectionPath']='/api/rom-store-downloads/releases/'+quote(release_id,safe='')+'/artifacts/'+quote(str(artifact.get('artifact_id') or ''),safe='')+'/inspection'
        result.update(_install_evidence())
        result.update(schema='gamesourcehub-rom-download-v1',domain='rom',startsDownload=False,requiresFullCatalogFetch=False,
            downloadConsentRequired=True,downloadReadinessChecked=False,catalogRevision=_info(con)['catalogRevision'],
            availability={'state':'candidate','verification':'syntax_only','checkedAt':None,'requiresPreflight':True})
        if not result['artifacts']:result['availability']={'state':'unavailable','reason':'known_unusable_links','retryable':False}
        from app.services.rom_system_dependencies import describe as system_dependencies
        result.update(system_dependencies(result['platform'],emulator=emulator,emulator_version=emulator_version,adapter_id=adapter_id,packaging=packaging,system_revision=system_revision,regions=result.get('regions',[]),game_requirements=result.pop('game_system_requirements',[]),title=result.get('datTitle') or result.get('title') or ''))
        from app.services.rom_system_dependencies import content_conditions
        result['systemAssetContentConditions']=content_conditions(result.get('systemAssetRequirements') or [],result['artifacts'])
        if meta['revision']!=_source_stamp():raise RuntimeError('rom_index_preparing')
        from app.services.rom_certification import certify_game
        from app.services.rom_game_acquisition import describe as game_acquisition
        result=certify_game(result)
        result['gameAcquisition']=game_acquisition(result)
        from app.services.rom_supplements import expose_legacy
        return expose_legacy(result)
