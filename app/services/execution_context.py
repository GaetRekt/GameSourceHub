"""Edition/runtime evidence, separate from installer host and provider authority.

No title blacklist, Steam requirement, upstream call, binary inspection or script.
An explicit '+ Cemu' declaration is evidence from the source, not a game-name rule.
"""
from contextvars import ContextVar
from contextlib import closing
from pathlib import Path
import hashlib,json,re,sqlite3,sys
from app.paths import state_root

_SCOPE=ContextVar('gsh_client_domain',default='')
_DOMAINS=('gamedeck','romdeck')
_EMULATORS={'cemu':('wiiu',),'yuzu':('switch',),'ryujinx':('switch',),'rpcs3':('ps3',),'xenia':('xbox360',),'pcsx2':('ps2',),'dolphin':('gamecube','wii')}
_PC={'pc','pc (microsoft windows)','windows','linux','mac','macos','mac os','dos','steamvr'}
# 0.1.385: a PC port of a console game, declared as such by the source (« Recompiled for
# PC », « Unofficial PC Port », « [SOH Native Port] »). IGDB often lists only the console,
# which used to leave these releases offered to no client. An emulator declaration still
# wins, and a release that says nothing stays unclassified. 0.1.416: the « [Recomp] » tag
# (RuTracker: recompiled PC builds of console games) is the same declaration.
_PC_PORT=re.compile(r'\brecompil(?:ed|ation)\b|\[\s*recomp\s*\]|\b(?:unofficial\s+|fan[- ]?made\s+)?(?:pc|native|windows|linux)\s+port\b'
                    r'|\bdecompilation\b|\bdecomp\b|\bship\s+of\s+harkinian\b|\b2\s*ship\s*2\s*harkinian\b',re.I)

def scope():return _SCOPE.get()
def select_scope(value):
    if value not in ('','all',*_DOMAINS):raise ValueError('client_domain invalide')
    return _SCOPE.set('' if value=='all' else value)
def reset_scope(token):_SCOPE.reset(token)
def _paths():return [state_root()/'exports/unified/catalog.json',state_root()/'data/identity-cache/igdb-games.json']
def stamp():
    parts=[]
    for p in _paths()[1:]:
        try:s=p.stat();parts.append((s.st_mtime_ns,s.st_size))
        except OSError:parts.append(None)
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:24]

def _parse_provider_platforms(path):
    """Platforms of every IGDB game of the identity cache. Run it in a child process.

    0.1.425: the cache is read one entry at a time and only the platforms are kept. It used to
    be parsed whole, refused above 128 MiB (an empty map), and reached 125 MiB on 2 December
    2026 as RuTracker brought new games: the platforms would have been dropped silently."""
    from app.services.json_stream import ObjectStream
    try:
        return {str(k):{'values':r['metadata']['platforms'],'provider':'igdb','providerGameId':str(k),'checkedAt':r.get('checked_at'),'verification':'provider_metadata_not_payload'}
                for k,r in ObjectStream(Path(path)) if isinstance(r,dict) and r.get('status')=='ok' and isinstance(r.get('metadata'),dict) and isinstance(r['metadata'].get('platforms'),list)}
    except (OSError,ValueError,TypeError,KeyError):return {}

def _compact_path():return state_root()/'data/identity-cache/igdb-platforms.compact.json'

def _compact_main():
    # Child process entry point: parse the large cache, write the compact map, exit.
    import os,sys
    source,target,key=sys.argv[1],sys.argv[2],json.loads(sys.argv[3])
    tmp=target+'.tmp'
    with open(tmp,'w',encoding='utf-8') as f:json.dump({'source':key,'platforms':_parse_provider_platforms(source)},f,separators=(',',':'))
    os.replace(tmp,target)

def _read_compact(key):
    try:
        data=json.loads(_compact_path().read_text())
        if data.get('source')==key and isinstance(data.get('platforms'),dict):return data['platforms']
    except (OSError,ValueError,AttributeError):pass
    return None

_PROVIDER_CACHE={'key':None,'value':{}}
def provider_platforms():
    """Provider platforms by IGDB id, kept compact and reused while the IGDB cache is unchanged.

    0.1.355: parsing the 60 MB cache in the service took ~520 MB at peak and left ~215 MB
    resident, during the unified export (an index rebuild was OOM-killed on 20 November).
    The parse now runs in a short-lived child process that writes a small file next to the
    cache; the service only reads that file. In-process parsing remains the fallback."""
    import subprocess,sys
    source=_paths()[1]
    try:s=source.stat();key=[str(source),s.st_mtime_ns,s.st_size]
    except OSError:return {}
    if _PROVIDER_CACHE['key']==key:return _PROVIDER_CACHE['value']
    value=_read_compact(key)
    if value is None:
        try:
            subprocess.run([sys.executable,'-c','from app.services.execution_context import _compact_main;_compact_main()',
                            str(source),str(_compact_path()),json.dumps(key)],
                           cwd=str(Path(__file__).resolve().parents[2]),check=True,timeout=300,capture_output=True)
            value=_read_compact(key)
        except (OSError,subprocess.SubprocessError):value=None
    if value is None:value=_parse_provider_platforms(source)
    _PROVIDER_CACHE.update(key=key,value=value)
    return value

def cached_provider_platforms():return provider_platforms()

def release_provider_cache():
    """0.1.445: drop the parsed IGDB platform map once a build no longer needs it.

    Only the store snapshot and the unified export use it; kept between builds it only added
    to the idle memory of the server. The next build reloads the small compact file."""
    _PROVIDER_CACHE.update(key=None,value={})

def recommended_client(row,igdb_id=''):
    """Client the discovery scope offers this release to: 'gamedeck', 'romdeck' or None.

    Same classification as ``client_domain`` (0.1.353, GameDeck GD-GSH-SCOPE-INDEX-20261119)."""
    return classify(row,cached_provider_platforms().get(str(igdb_id or '')))['recommendedClient']

def _hosts(row):
    from app.services.version_evidence import release_platforms,declared_platforms
    result=release_platforms(row.get('source'),variant=row.get('release_variant'),declared=row.get('declared_payload_platforms'))
    if result:return result
    # 0.1.439 (GameDeck, World at War RuTracker): rows that only keep the computed
    # ``payload_platforms`` (index rows, older snapshots) still say what their files are for.
    # Without it the 43 462 RuTracker releases had no recommended client and never reached GameDeck.
    computed=declared_platforms(row.get('payload_platforms'))
    if computed:return computed
    source=str(row.get('source','')).casefold()
    if source in {'ankergames','astralgames','gnarly repacks'}:return ['windows']
    if source in {'gog revived','gog-rev'}:
        # 0.1.344 (GameDeck GD-GSH-GOGREVIVED-20261117): GOG offline installers; the
        # collector records the GOG product platforms of each release. A Windows
        # installer runs through Proton, so it is preferred when several are declared.
        declared={str(p).casefold() for p in (row.get('platforms') or [])}
        for name,aliases in (('windows',{'windows'}),('linux',{'linux'}),('macos',{'mac','macos','osx'})):
            if declared&aliases:return [name]
    return []

def classify(row,platforms=None):
    platforms=platforms or {'values':[],'provider':None,'verification':'unknown'}
    values=platforms.get('values') or [];host=_hosts(row);title=str(row.get('title') or '')[:1024]
    via=row.get('play_via') if isinstance(row.get('play_via'),list) else []
    declared=[]
    for name in _EMULATORS:
        token=re.escape(name)
        if any(str(v).casefold()==name for v in via) or re.search(r'(?:\+|\(|\bvia\b|\bwith\b)\s*'+token+r'\b|\b'+token+r'\s+(?:v?\d|(?:pc\s+)?emu)',title,re.I):declared.append(name)
    generic=bool(re.search(r'(?:\+|\(|\bwith\b)\s*switch\s+emulators?\b',title,re.I))
    conflicts=[];runtime='unknown';target=[];emulator=None;requires=None;client=None;family='unknown';proof=[]
    if declared or generic:
        emulator=declared[0] if len(declared)==1 else None
        target=sorted({p for name in declared for p in _EMULATORS[name]} or ({'switch'} if generic else set()))
        runtime='console_emulator';requires=True;client='romdeck';family='console'
        proof.append({'type':'explicit_source_runtime_declaration','source':row.get('source'),'field':'play_via_or_release_title','emulators':declared,'verified':False})
    elif values and any(str(p).casefold() in _PC for p in values) and host:
        runtime='linux_native' if host==['linux'] else 'macos_application' if host==['macos'] else 'windows_application' if host==['windows'] else 'unknown'
        if runtime!='unknown':requires=False;client='gamedeck';family='pc'
        proof.append({'type':'provider_platform_and_source_installer_contract','verified':False})
    elif values and not any(str(p).casefold() in _PC for p in values) and host:
        port=_PC_PORT.search(title)
        runtime_kind='linux_native' if host==['linux'] else 'macos_application' if host==['macos'] else 'windows_application' if host==['windows'] else 'unknown'
        if port and runtime_kind!='unknown':
            runtime=runtime_kind;requires=False;client='gamedeck';family='pc'
            proof.append({'type':'explicit_source_pc_port_declaration','source':row.get('source'),'field':'release_title',
                          'declaration':port.group(0)[:64],'verified':False})
        else:
            conflicts.append('desktop_installer_for_console_only_provider_identity')
    # 0.1.429 (GameDeck GD-GSH-CONTEXT-409-20261202): a row that carries its links (the
    # download payload of a release) gets the edition from them, as the store build does from
    # the catalogue. Without it the list and the detail of 266 Online-Fix releases computed two
    # different revisions and every fresh selection was refused (409).
    edition=row.get('store_edition') if isinstance(row.get('store_edition'),dict) else store_edition(row) if row.get('uris') else None
    if edition and edition.get('value')=='microsoft_store_gdk' and client=='gamedeck':
        # The Xbox app build is a PC game, but not one GameDeck can run on Linux.
        client=None;requires=None;family='pc'
        conflicts.append('microsoft_store_gdk_edition_needs_windows_gaming_services')
        proof.append({'type':'store_edition','edition':edition['value'],'evidence':edition['evidence'],'files':edition.get('files',[]),'verified':False})
    payload={'contractVersion':1,'family':family,'recommendedClient':client,'gamePlatforms':platforms,'storeEdition':edition,
             'catalogPlatforms':row.get('platforms') or [],'installerPlatforms':{'values':host,'provenance':'source_contract' if host else None,'verified':False},
             'runtime':{'kind':runtime,'emulator':emulator,'emulatorCandidates':declared,'targetPlatforms':target,'requiresEmulator':requires,'verification':'source_declared' if client else 'unknown'},
             'conflicts':conflicts,'evidence':proof,'payloadVerified':False,'linuxLaunchValidated':False,
             'editionRelations':[],'editionRelationsVerified':False,'requiresFreshPreflight':True}
    payload['revision']=hashlib.sha256(json.dumps(payload,sort_keys=True,ensure_ascii=False).encode()).hexdigest()[:24]
    return payload

# 0.1.391: Online-Fix publishes one fix per store edition of a PC game
# (« PEAK_Fix_Repair_GDK_Generic.rar », « …_Fix_Repair_Steam_Generic.rar »). A GDK edition is the
# Microsoft Store / PC Game Pass build: it needs Windows Xbox Gaming Services, not Proton.
_FIX_STORE=re.compile(r'(?i)_Fix_Repair_(GDK|Steam|Epic|GOG)(?=[_.\s(]|$)')
_STORE_NAMES={'gdk':'microsoft_store_gdk','steam':'steam','epic':'epic_games_store','gog':'gog'}


def store_edition(row):
    """Store edition a release targets, from the fix files its source names; None if unknown."""
    hits=set();files=[]
    for uri in row.get('uris') or []:
        if not isinstance(uri,dict):continue
        name=str(uri.get('filename') or uri.get('label') or '')
        m=_FIX_STORE.search(name)
        if m:hits.add(m[1].casefold());files.append(name[:160])
    if len(hits)!=1:return None
    return {'value':_STORE_NAMES[hits.pop()],'evidence':'source_fix_file_name','files':sorted(set(files))[:4],'verified':False}


_CONTEXT_FIELDS=('source','title','platforms','play_via','release_variant','declared_payload_platforms','payload_platforms')


def build_context():
    from app.services.catalog_audit import iter_catalog_items
    providers=provider_platforms();releases={};path=_paths()[0]
    if path.is_file():
        try:
            _,rows=iter_catalog_items(path)
            for row in rows:
                rid=row.get('release_id')
                if rid:
                    # 0.1.439: the platforms a source declares for its files (RuTracker sections).
                    # 0.1.445: only what classify() reads (canonical_game_id was never read);
                    # the source names repeat on every row and share one string.
                    releases[rid]=entry={k:row.get(k) for k in _CONTEXT_FIELDS}
                    for k in ('source','release_variant'):
                        if type(entry[k]) is str:entry[k]=sys.intern(entry[k])
                    edition=store_edition(row)
                    if edition:releases[rid]['store_edition']=edition
        except (OSError,ValueError):
            # A valid published index remains browseable if optional raw evidence
            # is absent/corrupt. Never promote incomplete raw claims.
            releases={}
    return providers,releases,{}

def aggregate(game,context):
    providers,releases,typed=context or ({},{},{})
    igdb=str(game.get('igdb_id') or (game.get('external_ids') or {}).get('igdb_id') or '')
    rows=game.get('releases') or [];contracts=[classify(releases.get(r.get('release_id')) or r,providers.get(igdb)) for r in rows]
    for row,contract in zip(rows,contracts):typed[row.get('release_id')]=contract
    domains={domain:[r for r,c in zip(rows,contracts) if c['recommendedClient']==domain] for domain in _DOMAINS}
    active=[k for k,v in domains.items() if v];family='mixed' if len(active)>1 else 'pc' if active==['gamedeck'] else 'console' if active==['romdeck'] else 'unknown'
    return {'contractVersion':1,'family':family,'clientDomains':active,'pcReleaseCount':len(domains['gamedeck']),'consoleReleaseCount':len(domains['romdeck']),
            'unknownReleaseCount':sum(c['recommendedClient'] is None for c in contracts),'gamePlatforms':providers.get(igdb) or {'values':[],'provider':None,'verification':'unknown'},
            'catalogPlatforms':game.get('platforms') or [],'sourcesByClient':{k:sorted({str(r.get('source')) for r in v if r.get('source')}) for k,v in domains.items()},
            'classificationScope':'release_declarations_and_provider_edition_metadata','payloadVerified':False,'editionRelations':[],'editionRelationsVerified':False}

def decorate_card(card):
    # Also applies to mapped cards that bypass storefront._rows.
    from app.services.provider_certification import decorate
    card=decorate(card);current=scope();info=card.get('executionContext') or {}
    if current:
        count=info.get('pcReleaseCount' if current=='gamedeck' else 'consoleReleaseCount',0)
        sources=info.get('sourcesByClient',{}).get(current,[])
        card.update(release_count=count,sources=sources,source_count=len(sources),clientDomain=current)
    return card

def apply_scope(con):
    current=scope()
    if not current:return
    # Only TEMP views change; the underlying connection remains mode=ro.
    count='pcReleaseCount' if current=='gamedeck' else 'consoleReleaseCount'
    if not con.in_transaction:con.execute('PRAGMA temp_store=MEMORY')
    columns=[r[1] for r in con.execute('PRAGMA main.table_info(games)')]
    select=[]
    for name in columns:
        quoted='g."'+name.replace('"','""')+'"'
        if name=='card':quoted="json_set(g.card,'$.release_count',COALESCE(json_extract(g.card,'$.executionContext."+count+"'),0),'$.sources',json_extract(g.card,'$.executionContext.sourcesByClient."+current+"'),'$.source_count',json_array_length(json_extract(g.card,'$.executionContext.sourcesByClient."+current+"')))"
        select.append(quoted+' AS "'+name.replace('"','""')+'"')
    con.execute('CREATE TEMP VIEW games AS SELECT g.rowid AS rowid,'+','.join(select)+" FROM main.games g WHERE COALESCE(json_extract(g.card,'$.executionContext."+count+"'),0)>0")
    con.execute("CREATE TEMP VIEW game_releases AS SELECT * FROM main.game_releases WHERE json_extract(payload,'$.executionContext.recommendedClient')='"+current+"'")
    for table in ('game_metadata','game_details'):
        con.execute('CREATE TEMP VIEW '+table+' AS SELECT t.* FROM main.'+table+' t WHERE EXISTS(SELECT 1 FROM games g WHERE g.game_id=t.game_id)')
    # Filtering must never turn a globally ambiguous provider alias into a
    # unique match, or rebind an existing canonical identity hidden by scope.
    con.execute("CREATE TEMP VIEW game_aliases AS SELECT t.* FROM main.game_aliases t WHERE EXISTS(SELECT 1 FROM games g WHERE g.game_id=t.game_id) AND NOT EXISTS(SELECT 1 FROM main.game_aliases other WHERE other.alias_id=t.alias_id AND other.game_id!=t.game_id) AND NOT EXISTS(SELECT 1 FROM main.games original WHERE original.game_id=t.alias_id AND original.game_id!=t.game_id)")
    con.execute("CREATE TEMP VIEW tags AS SELECT t.* FROM main.tags t WHERE EXISTS(SELECT 1 FROM games g WHERE g.game_id=t.game_id) AND (t.kind!='source' OR EXISTS(SELECT 1 FROM game_releases r WHERE r.game_id=t.game_id AND json_extract(r.payload,'$.source')=t.label))")

def release_context(release_id):
    from app.services import storefront as sf
    try:
        with closing(sf._read_conn()) as con:rows=con.execute('SELECT payload FROM game_releases WHERE release_id=?',(release_id,)).fetchall()
        if len(rows)==1:return json.loads(rows[0][0]).get('executionContext')
    except (OSError,sqlite3.Error):pass
    return None

def contract():
    return {'executionContextContractVersion':1,'clientDomainFiltering':True,'clientDomainParameter':'client_domain',
            'clientDomainValues':['all','gamedeck','romdeck'],'clientDomainLegacyDefault':'all',
            'executionContextProofMeaning':'source_declarations_and_provider_platforms_not_payload_or_linux_test',
            'classificationDoesNotChangeProviderCertification':True,
            'executionContextUnitParameters':['client_domain','execution_revision'],
            'clientDomainFilterScope':'local_browse_facets_collections_recommendations_releases_and_unit_preflight',
            'unknownRuntimePolicy':'legacy_visible_excluded_from_explicit_client_domain'}
