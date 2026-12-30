"""One release at a time, behind download access. No remote resolution on read."""
from __future__ import annotations
from app.services.release_evidence import bonus_evidence
from contextlib import closing
from dataclasses import asdict
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import zlib
from typing import Any
from urllib.parse import urlsplit, parse_qs
import re

from app.paths import state_root
from app.services.source_provenance import published_source_id, source_identity
from app.services import storefront as sf
from app.services.catalog_audit import iter_catalog_items
from app.services.client_evidence import date_evidence
from app.catalog import item_from_manifest_dict, build_download_options, _download_uri_identity, dedupe_uris

_LOCK = threading.Lock()
MAX_INDEX_BYTES = 512 * 1024 * 1024
# 0.1.427 (GameDeck GD-GSH-INDEX-503-20261202): projection 13 stores each payload compressed
# (zlib, about a fifth of the JSON text). With projection 12 the index of 87 164 releases
# already weighed 464 MiB: past about 90 000 releases every build stopped at the 512 MiB
# limit, and the server answered « index_preparing » without end.
PROJECTION_VERSION = '15'  # 0.1.439: declared file platforms kept (RuTracker); 0.1.436: Steam build fields of the source page


class IndexSizeLimit(ValueError):
    """The index would exceed its safety limit: retrying the same catalogue cannot help."""


def max_index_bytes(source: Path | None = None) -> int:
    """Safety limit of the index: 512 MiB, or the size of the catalogue it projects when
    larger (the index keeps a subset of each release, compressed). ``GSH_STORE_DOWNLOADS_MAX_MB``
    overrides it."""
    configured = os.getenv('GSH_STORE_DOWNLOADS_MAX_MB', '').strip()
    if configured.isdigit() and int(configured) > 0:
        return int(configured) * 1024 * 1024
    try:
        size = (source or _manifest()).stat().st_size
    except OSError:
        size = 0
    return max(MAX_INDEX_BYTES, size)


def encode_payload(text: str) -> bytes:
    return zlib.compress(text.encode('utf-8'), 6)


def decode_payload(value: Any) -> dict[str, Any]:
    """Payload of one index row: compressed (projection 13) or JSON text (projection 12)."""
    if isinstance(value, memoryview):
        value = bytes(value)
    if isinstance(value, bytes):
        try:
            value = zlib.decompress(value).decode('utf-8')
        except zlib.error as exc:
            raise ValueError('unreadable download index payload') from exc
    return json.loads(value)


def _manifest() -> Path:
    durable=state_root() / 'data/unified/catalog.json'
    return durable if durable.is_file() else state_root() / 'exports/unified/catalog.json'


def _path() -> Path:
    return state_root() / 'data/discovery/store-downloads.sqlite3'


def _stamp(path):
    return sf._fingerprint(path)


def _safe_url(value: Any) -> bool:
    if not isinstance(value, str) or not value or len(value) > 8192 or any(ord(c)<32 for c in value): return False
    try:
        parsed=urlsplit(value)
        if parsed.scheme=='magnet':
            topics=parse_qs(parsed.query).get('xt', [])
            return any(re.fullmatch(r'urn:btih:(?:[a-fA-F0-9]{40}|[A-Za-z2-7]{32})', topic, re.I) or re.fullmatch(r'urn:btmh:1220[a-fA-F0-9]{64}', topic, re.I) for topic in topics)
        return parsed.scheme in {'https','http'} and bool(parsed.hostname) and not parsed.username and not parsed.password and sf._public_media_origin(parsed.hostname)
    except ValueError: return False


def _project(row):
    """Recompute the existing downloader contract, omit arbitrary extra/header data."""
    raw_uris=row.get('uris') or []
    if not isinstance(raw_uris,list) or len(raw_uris)>1000:
        return None  # Never publish a partial multipart package.
    from app.services.client_evidence import appnetica_size, date_evidence
    size_evidence={}
    allowed=[]
    for raw in raw_uris:
        url=raw if isinstance(raw,str) else raw.get('url') if isinstance(raw,dict) else None
        if not _safe_url(url):
            return None  # Filtering one part could silently break the whole release.
        if isinstance(raw,dict):
            # DownloadURI's explicit data contract, without arbitrary HTTP headers.
            allowed.append({key:val for key,val in raw.items() if key in {
                'url','kind','label','size_bytes','host','filename','checksum','package_type','requires_existing_game',
                'install_mode','target_version','requires_version','package_confidence','classification_reason',
                'download_engine','aria2c_ready','download_readiness','runtime_resolver_type','resolver_type','link_access'}})
            evidence=appnetica_size(raw,row.get('source'))
            if evidence:
                previous=allowed[-1].get('size_bytes')
                if previous is None:allowed[-1]['size_bytes']=evidence['downloadBytes']
                if previous in (None,evidence['downloadBytes']):size_evidence[url]=evidence
        else: allowed.append(raw)
    safe={key:row.get(key) for key in ('source','title','version','size_bytes','size_text','languages','platforms','archive_password','release_variant','hypervisor_bypass','hypervisor_guide_url','hypervisor_required','hypervisor_provider','hypervisor_cpu_support','hypervisor_requires_virtualization','hypervisor_requires_reboot','hypervisor_requires_test_signing','content_kind','content_role','requires_base_game','includes_base_game','identity_class','published_at','updated_at','upload_date','release_date','source_added_at','package_published_at')}
    # Sparse client catalogues omit empty optional lists. Preserve the existing
    # store-download response shape rather than changing [] into null.
    for key in ('languages', 'hypervisor_cpu_support'):
        if safe[key] is None:
            safe[key] = []
    safe['source_id'] = published_source_id(row)
    safe['uris']=allowed
    item=item_from_manifest_dict(safe)
    item.uris, duplicate_entries = dedupe_uris(item.uris)
    # 0.1.432 (GameDeck GD-GSH-VOLUME-NAMES-20261202): publish the volume's file name given by
    # the source label, never a share identifier taken from the URL. It is applied before the
    # download options are built, so the same archive on several hosts forms one group of
    # mirrors (and a label's « part N » belongs to that name) instead of one method per host.
    from app.catalog import published_filename
    filename_sources = []
    for uri in item.uris:
        origin = None
        if _url_like(uri.filename):
            # Some sources store the whole link as the file name (FitGirl DataNodes links of
            # « Red Dead Redemption 2 »: « https://datanodes.to/<id>/RDR2_….part001.rar »).
            # The share id then made every volume its own file family: 140 one-part
            # « partial » methods instead of one more mirror per part.
            uri.filename = _url_basename(uri.filename)
            origin = 'url_path' if uri.filename else None
        name, label_origin = published_filename(uri.filename, uri.label)
        if label_origin:
            uri.filename = name
            origin = label_origin
        filename_sources.append(origin)
    from app.services.download_contract import apply_file_evidence
    from app.services.download_contract import magnet_length
    for uri in item.uris:
        apply_file_evidence(uri, title=row.get('title'))
        hint=magnet_length(uri.url)
        if not uri.size_bytes and hint is not None:
            uri.size_bytes=hint;uri._magnet_length_hint=True
    uris=[asdict(uri) for uri in item.uris]
    for uri, origin in zip(uris, filename_sources):
        if origin:
            uri['filenameSource'] = origin
    # All resolver paths are same-origin and owned by this server, never a feed URL.
    for uri in uris:
        for key in ('resolver_endpoint','runtime_resolver_endpoint'):
            if uri.get(key): uri[key]='/api/download-resolver/resolve'
    result={key:safe[key] for key in safe if key!='uris'}
    # Rebuild this known structure from normalized catalogue fields. Never copy
    # arbitrary nested launch requirements, headers or executable instructions.
    guide = item.hypervisor_guide_url
    if guide and (not _safe_url(guide) or urlsplit(guide).scheme not in {'https', 'http'}):
        item.hypervisor_guide_url = None
    result['hypervisor_bypass'] = item.hypervisor_bypass
    result['hypervisor_guide_url'] = item.hypervisor_guide_url
    requirements = None
    if item.hypervisor_bypass is True or item.release_variant == 'hypervisor':
        hv = {'required': True if item.hypervisor_required is None else bool(item.hypervisor_required),
              'provider': item.hypervisor_provider, 'cpu_support': item.hypervisor_cpu_support,
              'requires_virtualization': item.hypervisor_requires_virtualization,
              'requires_reboot': item.hypervisor_requires_reboot,
              'requires_test_signing': item.hypervisor_requires_test_signing,
              'guide_url': item.hypervisor_guide_url}
        requirements = {'hypervisor_bypass': {k: v for k, v in hv.items() if v not in (None, [], '')}}
    result['launch_requirements'] = requirements
    result.update(schema='gamesourcehub-store-download-v1',contractVersion=1,
        canonical_game_id=sf._text(row.get('canonical_game_id'),256),release_id=sf._text(row.get('release_id'),128),
        uris=uris,uri_ids=[_download_uri_identity(uri) for uri in item.uris],download_options=build_download_options(item.uris, title=row.get('title')),
        requiresFullCatalogFetch=False,requiresLibraryImport=False,startsDownload=False,
        duplicateUriEntriesRemoved=duplicate_entries,
        linkAccessContractVersion=1,linkAccessScope='exact_uri_in_selected_release',
        runtimeResolverPath='/api/download-resolver/resolve',downloadReadinessChecked=False,
        package_summary=item.package_summary(),download_summary=item.download_readiness_summary())
    from app.services.provider_certification import certificate
    result.update(certificate())
    from app.services.execution_context import classify
    result['executionContext']=classify(row)
    result['sourceIdentityContractVersion']=1
    from app.services.release_evidence import bonus_evidence
    result['bonusEvidence']=bonus_evidence(row)
    # 0.1.433 (GameDeck GD-GSH-MULTI-FLAG-RAVENSWATCH-20261202): online play this release
    # declares (network fix, source title), apart from the game's coop/multiplayer modes.
    from app.services.online_play import describe as online_play
    result['onlinePlay']=online_play(row)
    from app.services.steam_build import describe as steam_build
    result['steamBuild']=steam_build(row)
    result['sourceIdentity'] = source_identity(result['source_id'], result.get('source'))
    result['size_bytes'] = result.get('size_bytes') or None
    size_provenance='source' if result['size_bytes'] else None
    if not result['size_bytes'] and len(item.uris)==1 and getattr(item.uris[0],'_magnet_length_hint',False):
        result['size_bytes']=item.uris[0].size_bytes;size_provenance='magnet_xl'
    result['dateEvidence']=date_evidence(row)
    result['installerHints'] = None
    # 0.1.438: what the size measures (a « from X » minimum is set apart later by size_semantics).
    result['sizeMeaning'] = 'declared_release_size' if result['size_bytes'] else None
    result['sizes'] = {'downloadBytes': result['size_bytes'], 'fullDownloadBytes': result['size_bytes'], 'installedBytes': None, 'temporaryBytes': None,
                       'provenance': size_provenance, 'verified': False, 'unit':'bytes', 'confidence':'declared' if result['size_bytes'] else 'unknown'}
    result['availability'] = {'state': 'candidate' if uris else 'unavailable',
        'reason': None if uris else 'no_download_links', 'checkedAt': None,
        'retryable': False, 'verification': 'syntax_only', 'requiresPreflight': True}
    # IGDB enrichment merges canonical platforms into row.platforms; it is not
    # evidence that the selected installer supports every one of those systems.
    source=str(row.get('source') or '').casefold()
    from app.services.version_evidence import release_platforms, describe, selection_identity
    platform_contract=release_platforms(source,variant=result.get('release_variant'),declared=row.get('declared_payload_platforms'))
    from app.services.language_evidence import describe as language_details
    language_info = language_details(row)
    result['languages'] = language_info['namedLanguages']
    result['language_count'] = language_info['declaredLanguageCount']
    result['multi_language'] = language_info['multiLanguage']
    result['languageEvidence'] = language_info
    languages = language_info['namedLanguages'] or None
    raw_languages = language_info['languageLabels'] or None
    result['releaseMetadata'] = {'platforms':platform_contract,'catalogPlatforms':result.pop('platforms',None) or None,
        'platformProvenance':'source_contract' if platform_contract else None,'platformsVerified':False,
        'languages':languages,'languageLabels':raw_languages,'systemRequirements':language_info['systemRequirements'],
        'systemRequirementsProvenance':'source_metadata' if language_info['systemRequirements'] else None,'scope':'release','provenance':'source','languagesVerified':False}
    result['catalogRevision'] = (sf.snapshot_info() or {}).get('catalogRevision')
    result['versionInfo'] = describe(result.get('version'),title=result.get('title'),source=result.get('source'),game_id=result.get('canonical_game_id'),platforms=platform_contract,variant=result.get('release_variant'))
    result['version_scheme']=result['versionInfo']['scheme']
    result['comparable_version_key']=result['versionInfo']['comparableKey']
    by_id = dict(zip(result['uri_ids'], uris))
    for uid, uri in by_id.items(): uri['uri_id'] = uid
    roles = {'full_game': 'base', 'update': 'patch', 'hotfix': 'patch', 'fix': 'repair', 'repair': 'repair',
             'dlc': 'optional', 'bonus': 'bonus', 'language_pack': 'language'}
    for index, uri in enumerate(uris):
        url = uri.get('url') or ''
        kind = str(uri.get('kind') or '')
        runtime = bool(uri.get('resolver_type') or uri.get('runtime_resolver_type') or kind == 'resolver')
        transport = 'unknown' if runtime else ('torrent' if url.startswith('magnet:') or kind == 'torrent' or url.split('?',1)[0].lower().endswith('.torrent') else 'https' if url.startswith('https:') else 'http' if url.startswith('http:') else 'unknown')
        uri['final_transport'] = transport
        uri['resolution'] = {'required': runtime, 'type': uri.get('runtime_resolver_type') or uri.get('resolver_type') or ('runtime' if runtime else None)}
        uri['role'] = item.uris[index]._contract_role
        uri['size_bytes'] = uri.get('size_bytes') or None
        uri['size_provenance']='magnet_xl' if getattr(item.uris[index],'_magnet_length_hint',False) else 'source' if uri['size_bytes'] else None
        if url in size_evidence:
            uri['sizeEvidence']=size_evidence[url]
            uri['size_provenance']='appnetica_file_size_field'
        # A BTIH identifies the info dictionary, never a whole-file checksum.
        from app.catalog import magnet_infohash
        infohash = magnet_infohash(url) if url.startswith('magnet:') else None
        uri['torrentIdentity'] = ({'algorithm': 'btih', 'value': infohash,
            'scope': 'bittorrent_info_dictionary', 'provenance': 'magnet_xt',
            'verified': False, 'payloadChecksum': False} if infohash else None)
    for option in result['download_options']['options']:
        option['role'] = roles.get(option.get('package_type'), 'unknown')
        option['defaultSelected'] = option['id'] == result['download_options'].get('best_option_id') and option['role'] == 'base'
        option['requiresExistingGame'] = option['role'] in {'patch', 'repair', 'language'}
        option['dependencies'] = None  # Unknown dependencies are never invented.
        selected = [by_id[uid] for group in option['groups'] for uid in group['uri_ids'] if uid in by_id]
        transports = {uri['final_transport'] for uri in selected}
        option['final_transport'] = next(iter(transports)) if len(transports) == 1 else 'unknown'
    from app.services.download_contract import annotate_options
    annotate_options(result['download_options'], uris, title=row.get('title'))
    for option in result['download_options'].get('options') or []:
        members=[by_id[uid] for group in option.get('groups',[]) for uid in group['uri_ids'] if uid in by_id]
        if members and all(m.get('sizeEvidence') for m in members) and option['sizes']['downloadBytes']:
            option['sizes'].update(provenance='appnetica_file_size_field',confidence='approximate',verified=False,usableAsVerifiedDiskBudget=False)
    options=result['download_options'].get('options') or []
    # A release total is attributable to a method only for a single magnet and
    # one unambiguous complete option. Never divide a total between files/mirrors.
    declared = result['size_bytes']
    if (len(uris) == 1 and len(options) == 1 and len(item.uris) == 1
            and str(uris[0].get('url') or '').startswith('magnet:')
            and isinstance(declared, int) and not isinstance(declared, bool) and 0 < declared <= 2**63-1
            and not uris[0].get('size_bytes')):
        option = options[0]
        groups = option.get('groups') or []
        if (not option.get('selection_blocked') and option.get('completeness', 'complete') == 'complete'
                and len(groups) == 1 and groups[0].get('uri_ids') == result['uri_ids']):
            option['sizes'].update(downloadBytes=declared, provenance='release_single_magnet',
                confidence='declared', verified=False, scope='torrent_payload')
    if options and all(o.get('selection_blocked') for o in options):
        result['availability'].update(state='unavailable',reason='conflicting_download_metadata')
    try:
        from app.services.release_automation import classify_uri, release as release_automation
        from app.services.link_health import dead_links
        dead=dead_links([u.get('url') for u in result.get('uris') or [] if isinstance(u,dict)])
        result['downloadAutomation']=release_automation(result.get('uris') or [],dead)
        page=row.get('page_url') if isinstance(row.get('page_url'),str) else None
        # 0.1.324 (GameDeck GD-GSH-WAIT): the release page on the source site, so a person
        # can open the hoster from there when the hoster requires that provenance.
        result['sourcePageUrl']=page if page and _safe_url(page) and page.startswith('https://') else None
        for uri in result.get('uris') or []:
            if isinstance(uri,dict):
                uri['automation']=classify_uri(uri,dead.get(uri.get('url')))
                # 0.1.318 (GameDeck GD-GSH-QR): stated before the click, next to download_readiness.
                uri['humanStepExpected']=uri['automation']['humanStep']['expected']
                # 0.1.327 (GameDeck GD-GSH-VIKING): same fact in the readiness vocabulary;
                # download_readiness keeps its values (ready/runtime).
                from app.services.hoster_registry import entry as hoster_entry
                known=hoster_entry(urlsplit(str(uri.get('url') or '')).hostname or '') if not str(uri.get('url') or '').startswith('magnet:') else None
                if uri.get('download_readiness')=='ready' and known and (known['family'] in {'mirror_list','container','shortener'} or not known['serverResolves']):
                    # 0.1.336 (GameDeck GD-GSH-FAMILIES): « ready » means the file. A mirror
                    # list or a page with a button is resolved first (server or client).
                    uri['readinessCorrection']={'from':'ready','to':'runtime','reason':'host_serves_page_not_file' if known['family']=='hoster' else known['family']+'_page','host':known['domain']}
                    uri['download_readiness']='runtime'
                uri['download_readiness_hint']='interactive' if uri['humanStepExpected'] else 'client_flow' if uri['automation']['humanStep'].get('clientFlowAvailable') else None
                if uri['automation'].get('referrerLocked'):
                    uri['referrerLocked']=True;uri['sourcePageUrl']=result['sourcePageUrl']
                if dead.get(uri.get('url')):
                    uri['linkObservation']={'state':'broken',**dead[uri['url']],'scope':'exact_uri','retained':True,'contractVersion':1}
        _sync_corrected_readiness(result)
        from app.services.release_automation import decorate_options
        decorate_options(result)
    except Exception:
        pass
    from app.services.size_semantics import apply as apply_size_semantics
    result=apply_size_semantics(result,row)
    from app.services.installer_evidence import enrich
    result=enrich(result)
    from app.services.launch_metadata import enrich as launch_enrich
    result=launch_enrich(result)
    result['selectionIdentity']=selection_identity(result)
    from app.services.link_health import pc as filter_links
    return filter_links(result)


def _url_like(value):
    return isinstance(value, str) and bool(re.match(r'(?i)^[a-z][a-z0-9+.-]*://', value.strip()))


def _url_basename(value):
    """Last path segment of a URL used as a file name, decoded; None when there is none."""
    from urllib.parse import unquote
    try:
        path = urlsplit(value.strip()).path
    except ValueError:
        return None
    name = unquote(path.rstrip('/').rsplit('/', 1)[-1]).strip()
    return name if name and len(name) <= 255 and not any(ord(c) < 32 for c in name) else None


_READINESS_RANK = {'ready': 0, 'runtime': 1, 'resolver': 2, 'unavailable': 3}


def _sync_corrected_readiness(result):
    """Carry a link's corrected readiness (ready → runtime) up to its group and method.

    A group is as ready as its best candidate, a method as its worst required group.
    Only a downgrade is applied: a method is never shown readier than its links.
    """
    by_id = {u.get('uri_id'): u for u in result.get('uris') or [] if isinstance(u, dict)}
    for option in (result.get('download_options') or {}).get('options') or []:
        changed = False
        for group in option.get('groups') or []:
            states = [by_id[uid].get('download_readiness') for uid in group.get('uri_ids') or [] if uid in by_id]
            states = [s for s in states if s in _READINESS_RANK]
            if not states:
                continue
            best = min(states, key=_READINESS_RANK.get)
            if _READINESS_RANK.get(group.get('readiness'), 3) < _READINESS_RANK[best]:
                group['readiness'] = best
                changed = True
        if not changed:
            continue
        required = [g.get('readiness') for g in option.get('groups') or [] if g.get('required', True)]
        worst = max(required, key=lambda s: _READINESS_RANK.get(s, 3)) if required else 'unavailable'
        if _READINESS_RANK.get(option.get('readiness'), 3) < _READINESS_RANK.get(worst, 3):
            option['readinessCorrection'] = {'from': option.get('readiness'), 'to': worst, 'reason': 'link_readiness_corrected'}
            option['readiness'] = worst


def _current(source, target):
    if not target.is_file(): return False
    try:
        with closing(sqlite3.connect(target.as_uri()+'?mode=ro',uri=True)) as con:
            row=con.execute('SELECT value FROM metadata WHERE key=?',('fingerprint',)).fetchone()
            version=con.execute("SELECT value FROM metadata WHERE key='projection_version'").fetchone()
        return row and row[0]==_stamp(source) and version and version[0]==PROJECTION_VERSION
    except (sqlite3.Error,OSError):return False


def _single_magnet_btih(uris):
    magnets=[u if isinstance(u,str) else (u or {}).get('url') for u in uris or []]
    magnets=[m for m in magnets if isinstance(m,str) and m.startswith('magnet:')]
    if len(magnets)!=1:return None
    # Parsed, not matched as text: some sources percent-encode ``xt`` (``urn%3Abtih%3A…``)
    # and BitTorrent also allows base32 hashes.
    from app.catalog import magnet_infohash
    value=magnet_infohash(magnets[0])
    return value if value and re.fullmatch(r'[0-9a-f]{40}',value) else None


def _row_count(path):
    try:
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=1)) as con:
            return int(con.execute('SELECT COUNT(*) FROM releases').fetchone()[0])
    except (sqlite3.Error,OSError,TypeError):
        return None


def ensure_ready(*, source=None, target=None, cancellable=False, progress=None):
    source=source or _manifest();target=target or _path()
    if _current(source,target):return
    with _LOCK:
        if _current(source,target):return
        fingerprint=_stamp(source);target.parent.mkdir(parents=True,exist_ok=True)
        limit=max_index_bytes(source)
        if progress:progress(rows=0,expected=_row_count(target))
        fd,name=tempfile.mkstemp(prefix='downloads-',suffix='.sqlite3',dir=target.parent);os.close(fd)
        temp=Path(name)
        try:
            with closing(sqlite3.connect(temp)) as con:
                con.executescript('CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT); CREATE TABLE releases(release_id TEXT PRIMARY KEY,game_id TEXT,payload BLOB,ambiguous INTEGER DEFAULT 0);')
                _,rows=iter_catalog_items(source)
                minimum_btih=set();btih_rows={};done=0
                for row in rows:
                    if cancellable and _STOP.is_set():raise RuntimeError('index preparation cancelled')
                    rid=sf._text(row.get('release_id'),128);gid=sf._text(row.get('canonical_game_id'),256)
                    if not rid or not gid:continue
                    # Hash the normalized source first; projection is only needed on a
                    # selected release, not on every catalogue row during indexing.
                    payload={key:row.get(key) for key in ('canonical_game_id','release_id','source','title','play_via','version','size_bytes','size_text','languages','platforms','archive_password','uris','release_variant','hypervisor_bypass','hypervisor_guide_url','hypervisor_required','hypervisor_provider','hypervisor_cpu_support','hypervisor_requires_virtualization','hypervisor_requires_reboot','hypervisor_requires_test_signing','content_kind','content_role','requires_base_game','includes_base_game','identity_class','published_at','updated_at','upload_date','release_date','source_added_at','package_published_at','has_bonus','bonus_count','bonuses','release_title','page_url')}
                    payload['source_id'] = published_source_id(row)
                    # 0.1.439: the platforms a source declares for its files; without them the
                    # detail's execution context and platforms of every RuTracker release were empty.
                    if row.get('declared_payload_platforms'):payload['declared_payload_platforms'] = row.get('declared_payload_platforms')
                    # 0.1.436 (GameDeck GD-GSH-STEAM-BUILD-20261203): Steam build stated by the page.
                    from app.services.steam_build import fields as steam_build_fields
                    steam_build = steam_build_fields(row)
                    if steam_build:payload['steam_build'] = steam_build
                    # 0.1.311: keep the « Repack Size: from X [Selective Download] » meaning.
                    from app.services.size_semantics import evidence as size_evidence
                    if size_evidence(row):payload['size_minimum']=True
                    btih=_single_magnet_btih(payload.get('uris'))
                    same_repack=('title',str(row.get('source') or '').casefold(),gid,' '.join(str(row.get('title') or '').casefold().split()))
                    for key in ([('btih',btih)] if btih else [])+([same_repack] if same_repack[1] and same_repack[3] else []):
                        btih_rows.setdefault(key,[]).append(rid)
                        if payload.get('size_minimum'):minimum_btih.add(key)
                    payload['language_count'] = row.get('language_count')
                    payload['multi_language'] = row.get('multi_language')
                    from app.services.language_evidence import _strings
                    extra = row.get('extra') if isinstance(row.get('extra'),dict) else {}
                    payload['system_requirements'] = _strings(row.get('system_requirements') or extra.get('system_requirements'))
                    wire=json.dumps(payload,ensure_ascii=False)
                    if len(wire)>2*1024*1024:continue
                    blob=encode_payload(wire)
                    previous=con.execute('SELECT game_id,payload FROM releases WHERE release_id=?',(rid,)).fetchone()
                    if previous:
                        if previous!=(gid,blob):con.execute('UPDATE releases SET ambiguous=1 WHERE release_id=?',(rid,))
                    else:con.execute('INSERT INTO releases(release_id,game_id,payload) VALUES(?,?,?)',(rid,gid,blob))
                    done+=1
                    if done%2000==0:
                        if temp.stat().st_size>limit:raise IndexSizeLimit('download index exceeds safety limit')
                        if progress:progress(rows=done)
                # 0.1.316 (GameDeck GD-GSH-BO2): the Hydra copy of a FitGirl release loses the
                # « from » of « Repack Size: from 8.4 GB [Selective Download] ». The same repack
                # published by FitGirl itself carries it: same torrent info hash, or same source,
                # same canonical game and same exact title.
                for btih in minimum_btih:
                    for other in btih_rows.get(btih,[]):
                        found=con.execute('SELECT payload FROM releases WHERE release_id=?',(other,)).fetchone()
                        if not found:continue
                        value=decode_payload(found[0])
                        if value.get('size_minimum'):continue
                        value['size_minimum']=True;value['size_minimum_evidence']='same_torrent_info_hash' if btih[0]=='btih' else 'same_source_game_and_title'
                        con.execute('UPDATE releases SET payload=? WHERE release_id=?',(encode_payload(json.dumps(value,ensure_ascii=False)),other))
                current=_stamp(source)
                if current!=fingerprint:
                    # 0.1.441: a header-only rewrite during the build keeps the rows read.
                    if not _header_only_since(fingerprint,current):raise RuntimeError('catalogue changed during download index build')
                    fingerprint=current
                con.execute('INSERT INTO metadata VALUES(?,?)',('fingerprint',fingerprint));con.execute('INSERT INTO metadata VALUES(?,?)',('projection_version',PROJECTION_VERSION));con.commit()
            if temp.stat().st_size>limit:raise IndexSizeLimit('download index exceeds safety limit')
            if progress:progress(rows=done)
            with temp.open('rb') as stream:os.fsync(stream.fileno())
            os.replace(temp,target)
        finally:temp.unlink(missing_ok=True)


def release(release_id: str, *, wait: bool = True, canonical_game_id: str = '', catalog_revision: str = '', source_id: str = '', client_domain: str = '', execution_revision: str = '') -> dict[str, Any]:
    if not release_id or len(release_id)>128:raise ValueError('release_id invalide')
    sf.ensure_ready()
    snapshot=sf.snapshot_info()
    from app.services.discovery_errors import check_catalog_revision, SelectionContextMismatch
    # The served revision can still be the one advertised by bootstrap while
    # the publisher is preparing its replacement. This is temporary unavailability,
    # not a caller selection mismatch. Never read links from the stale snapshot.
    if sf.selection_blocked(snapshot):raise RuntimeError('discovery_index_preparing')
    check_catalog_revision(catalog_revision, snapshot)
    # Only identities actually published in Discovery may be requested.
    with closing(sf._read_conn()) as con:
        linked=[r[0] for r in con.execute('SELECT DISTINCT game_id FROM game_releases WHERE release_id=?',(release_id,))]
    if len(linked)!=1:raise KeyError(release_id)
    if canonical_game_id and canonical_game_id != linked[0]:
        raise SelectionContextMismatch('release_game_mismatch')
    previous=None
    if not wait and not _current(_manifest(),_path()):
        request_prewarm()
        # 0.1.441 (GameDeck GD-GSH-INDEX-503-20261203): during a rebuild, a release whose links
        # are exactly those of the published catalogue is served from the previous index.
        previous=_previous_index_row(release_id,linked[0])
        if previous is None:raise RuntimeError('download_index_preparing')
    if wait:ensure_ready(progress=_note_progress)
    if previous is not None:
        row=previous
    else:
        with closing(sqlite3.connect(_path().as_uri()+'?mode=ro',uri=True)) as con:
            row=con.execute('SELECT game_id,payload,ambiguous FROM releases WHERE release_id=?',(release_id,)).fetchone()
        if not wait and not _current(_manifest(),_path()):
            request_prewarm()
            raise RuntimeError('download_index_preparing')
    if not row or row[2]:raise KeyError(release_id)
    published_row = decode_payload(row[1])
    if published_row.get('canonical_game_id')!=row[0]:raise KeyError(release_id)
    from app.services.release_identity_review import corrected_row
    published_row=corrected_row(published_row)
    if published_row.get('canonical_game_id')!=linked[0]:
        if published_row.get('identityCorrection'):raise SelectionContextMismatch('release_identity_conflict')
        raise KeyError(release_id)
    if source_id and source_id != published_source_id(published_row):
        raise SelectionContextMismatch('release_source_mismatch')
    from app.services.execution_context import release_context,classify
    indexed_execution=release_context(release_id)
    execution=classify(published_row,(indexed_execution or {}).get('gamePlatforms'))
    if previous is not None and execution!=indexed_execution:raise RuntimeError('download_index_preparing')
    if indexed_execution and (client_domain not in ('','all') or execution_revision) and execution!=indexed_execution:
        raise SelectionContextMismatch('execution_context_mismatch')
    payload=_project(published_row)
    if payload is None:raise ValueError('release incomplete or contains unsupported download addresses')
    if published_row.get('identityCorrection'):payload['identityCorrection']=published_row['identityCorrection']
    payload['executionContext']=execution
    if client_domain not in ('','all','gamedeck','romdeck'):raise ValueError('client_domain invalide')
    if client_domain and client_domain!='all' and execution.get('recommendedClient')!=client_domain:raise SelectionContextMismatch('release_client_domain_mismatch')
    if execution_revision and execution_revision!=execution.get('revision'):raise SelectionContextMismatch('execution_context_mismatch')
    # 0.1.325 (GameDeck GD-GSH-WAW): name of the source site the release comes from
    # (needed by clients that open referrer-locked hosters from that site).
    payload['origin_source']=payload.get('source')
    from app.services.release_observations import annotate as annotate_observations
    annotate_observations(payload)
    if previous is not None:
        payload['downloadIndex']={'contractVersion':1,'state':'previous_index','reason':'download_index_rebuild',
                                  'linksMatchPublishedCatalog':True,'basis':'exact_link_digest',
                                  'otherFieldsMayBeOlder':True}
    if sf.snapshot_info()!=snapshot:raise RuntimeError('discovery_snapshot_changed')
    return payload


def _previous_index_row(release_id, game_id):
    """0.1.441: the previous download index row of a release whose links did not change.

    Only when the previous index has the current projection, a single unambiguous row for
    the same game, and an exact link digest equal to the one the published game index
    gives for this release. Anything else keeps the 503 « index_preparing »."""
    target=_path()
    if not target.is_file():return None
    try:
        with closing(sf._read_conn()) as con:
            found=[r[0] for r in con.execute('SELECT payload FROM game_releases WHERE release_id=?',(release_id,))]
        if len(found)!=1:return None
        published=json.loads(found[0]).get('uri_digest')
        if not published:return None
        with closing(sqlite3.connect(target.as_uri()+'?mode=ro',uri=True,timeout=1)) as con:
            version=con.execute("SELECT value FROM metadata WHERE key='projection_version'").fetchone()
            if not version or version[0]!=PROJECTION_VERSION:return None
            row=con.execute('SELECT game_id,payload,ambiguous FROM releases WHERE release_id=?',(release_id,)).fetchone()
        if not row or row[2] or row[0]!=game_id:return None
        from app.services.link_digest import digest
        if digest(decode_payload(row[1]).get('uris'))!=published:return None
        return row
    except (OSError,sqlite3.Error,ValueError,TypeError):
        return None

# Cold/stale indexes are prepared outside HTTP request workers. A stale index is
# never served for a release whose links changed (0.1.441: only exact-digest rows are).
_PREPARE_LOCK = threading.Lock()
_PREPARE_THREAD = None
_STOP = threading.Event()
_PREPARE_STATE = {'running':False,'lastError':None}
# 0.1.427 (GameDeck GD-GSH-INDEX-503-20261202): what the last preparation did, so that a
# client is told how long a build in progress should still take, and a failure is reported
# as such instead of « preparing » without end. A failure is not retried for the same
# catalogue on every request (each attempt read the whole catalogue for minutes): a durable
# one waits for a new catalogue, another one for ``RETRY_AFTER_FAILURE`` seconds.
RETRY_AFTER_FAILURE = 300
_RUN = {'startedAt':None,'rows':0,'expectedRows':None,'lastDurationSeconds':None,
        'failedFingerprint':None,'failedAt':None,'durable':False}
# 0.1.445 review: a build deferred for memory (admission) is retried by a timer, not only by
# the next request, and starts anyway after GSH_DOWNLOAD_INDEX_MAX_DEFER_MINUTES: a long
# Full scan must not keep downloads « preparing » for hours (the 2 December outage class).
DEFER_RETRY_SECONDS = 30.0
_DEFER = {'since':None,'timer':None}
_defer_clock = time.monotonic
_defer_timer = threading.Timer


def _max_defer_seconds():
    try:return max(0.0,float(os.getenv('GSH_DOWNLOAD_INDEX_MAX_DEFER_MINUTES','10')))*60
    except ValueError:return 600.0


def _arm_deferred_retry():
    """Under ``_PREPARE_LOCK``: one pending retry of a deferred build at most."""
    if _DEFER['timer'] is not None:return
    def retry():
        with _PREPARE_LOCK:_DEFER['timer']=None
        try:request_prewarm()
        except Exception:
            with _PREPARE_LOCK:_PREPARE_STATE['lastError']='index_preparation_failed'
    timer=_defer_timer(DEFER_RETRY_SECONDS,retry)
    timer.daemon=True
    _DEFER['timer']=timer
    timer.start()


def _clear_deferral():
    _PREPARE_STATE.pop('deferredReason',None);_PREPARE_STATE.pop('deferredSince',None)
    _DEFER['since']=None
    timer,_DEFER['timer']=_DEFER['timer'],None
    if timer is not None:
        try:timer.cancel()
        except Exception:pass


def _note_progress(*, rows=None, expected=None):
    with _PREPARE_LOCK:
        if rows is not None:_RUN['rows']=rows
        if expected is not None:_RUN['expectedRows']=expected


def _failure_holds(fingerprint):
    """The last preparation failed for this catalogue and must not be started again yet."""
    if not _RUN['failedFingerprint'] or _RUN['failedFingerprint']!=fingerprint:return False
    return bool(_RUN['durable']) or (time.time()-(_RUN['failedAt'] or 0))<RETRY_AFTER_FAILURE


def request_prewarm() -> bool:
    global _PREPARE_THREAD
    source,target=_manifest(),_path()
    if not source.is_file() or not sf._index_path().is_file():return False
    if _current(source,target) and sf.current():
        with _PREPARE_LOCK:_clear_deferral()
        return False
    try:fingerprint=_stamp(source)
    except OSError:return False
    with _PREPARE_LOCK:
        if _PREPARE_THREAD is not None and _PREPARE_THREAD.is_alive():return False
        if _failure_holds(fingerprint):return False
        # 0.1.445: not next to a scan or a rebuild when memory is short (11 December OOM);
        # a timer (and the next request) tries again. The PC rebuild that asks for this
        # index at its very end, and the scan that ran it, are not counted against it
        # (admission.acting_for). After GSH_DOWNLOAD_INDEX_MAX_DEFER_MINUTES of deferral the
        # build starts anyway: downloads of changed releases wait for it.
        from app.services import admission
        decision=admission.decide('download_index',ignore=('pc_build',))
        if not decision.admitted:
            now=_defer_clock()
            if _DEFER['since'] is None:
                _DEFER['since']=now
                _PREPARE_STATE['deferredSince']=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())
            limit=_max_defer_seconds()
            if not limit or now-_DEFER['since']<limit:
                _PREPARE_STATE['deferredReason']=decision.code
                _arm_deferred_retry()
                return False
        _clear_deferral()
        _STOP.clear()
        _PREPARE_STATE.update(running=True,lastError=None)
        _RUN.update(startedAt=time.time(),rows=0,failedFingerprint=None,failedAt=None,durable=False)
        def run():
            error=None;durable=False
            try:
                if _STOP.is_set():return
                sf.ensure_ready()
                if not _STOP.is_set():ensure_ready(source=source,target=target,cancellable=True,progress=_note_progress)
            except IndexSizeLimit:
                error,durable='index_size_limit',True
            except RuntimeError as exc:
                if str(exc)=='index preparation cancelled':error=None
                elif str(exc)=='catalogue changed during download index build':error='catalogue_changed'
                else:error='index_preparation_failed'
            except Exception:
                error='index_preparation_failed'
            finally:
                with _PREPARE_LOCK:
                    _PREPARE_STATE['running']=False
                    if error:
                        _PREPARE_STATE['lastError']=error
                        # A catalogue replaced during the build is rebuilt at the next request.
                        if error!='catalogue_changed':
                            _RUN.update(failedFingerprint=fingerprint,failedAt=time.time(),durable=durable)
                    elif _RUN['startedAt'] and not _STOP.is_set():
                        _RUN['lastDurationSeconds']=round(time.time()-_RUN['startedAt'],1)
        _PREPARE_THREAD=threading.Thread(target=run,name='store-download-index',daemon=True)
        try:_PREPARE_THREAD.start()
        except Exception:
            _PREPARE_THREAD=None
            _PREPARE_STATE.update(running=False,lastError='index_preparation_failed')
            raise
    return True


def prewarm_after_publication():
    if os.getenv('GSH_STORE_DOWNLOADS_PREWARM','1').lower() not in {'0','false','off'}:
        try:return request_prewarm()
        except Exception:
            with _PREPARE_LOCK:_PREPARE_STATE['lastError']='index_preparation_failed'
    return False


def stop():
    _STOP.set()
    with _PREPARE_LOCK:
        timer,_DEFER['timer']=_DEFER['timer'],None
    if timer is not None:
        try:timer.cancel()
        except Exception:pass
    thread=_PREPARE_THREAD
    if thread is not None and thread.is_alive():thread.join(timeout=3)


def _estimate_seconds(run, now):
    """Honest remaining time of a build in progress, or ``None`` when nothing supports one."""
    started=run['startedAt'];rows=run['rows'] or 0;expected=run['expectedRows']
    if started and rows and expected and expected>rows:
        rate=rows/max(1e-3,now-started)
        return (expected-rows)/rate if rate>0 else None
    if started and run['lastDurationSeconds']:
        return max(0.0,run['lastDurationSeconds']-(now-started))
    return None


def preparation_status():
    with _PREPARE_LOCK:state=dict(_PREPARE_STATE);run=dict(_RUN)
    snapshot=sf.snapshot_info()
    stale=bool(snapshot and snapshot.get('stale'))
    blocked=sf.selection_blocked(snapshot)
    source=_manifest()
    current=_current(source,_path())
    ready=bool(snapshot and not blocked and current)
    try:fingerprint=_stamp(source)
    except OSError:fingerprint=None
    now=time.time()
    holds=bool(run['durable']) or (now-(run['failedAt'] or 0))<RETRY_AFTER_FAILURE
    failed=bool(not state['running'] and not current and fingerprint and run['failedFingerprint']==fingerprint and holds)
    if ready:status='ready'
    elif state['running'] or blocked:status='preparing'
    elif failed:status='unavailable'
    else:status='not_ready'
    retry_after=None;retryable=not ready
    if status=='preparing':
        estimate=_estimate_seconds(run,now) if state['running'] else None
        if estimate is None and blocked:
            # 0.1.436: the browse snapshot is being replaced; how long that should still take.
            from app.services.preparation_estimate import snapshot_wait
            estimate=snapshot_wait()['seconds']
        retry_after=int(min(600,max(5,estimate))) if estimate is not None else 10
    elif status=='unavailable':
        if run['durable']:retryable,retry_after=False,None
        else:retry_after=int(max(5,RETRY_AFTER_FAILURE-(now-(run['failedAt'] or now))))
    elif status=='not_ready':retry_after=5
    progress=None
    if state['running'] and run['startedAt']:
        progress={'startedAt':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime(run['startedAt'])),
                  'releasesIndexed':run['rows'] or 0,'releasesExpected':run['expectedRows'],
                  'expectedFrom':'previous_index' if run['expectedRows'] else None}
    return {**state,'state':status,'browseSnapshotStale':stale,'browseSnapshotStaleReason':(snapshot or {}).get('staleReason'),
            'ready':ready,'retryable':retryable,
            'retryAfterSeconds':retry_after,'progress':progress,
            'failure':{'reason':state['lastError'],'durable':bool(run['durable']),
                       'at':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime(run['failedAt']))} if status=='unavailable' else None,
            'lastDurationSeconds':run['lastDurationSeconds'],'projectionVersion':PROJECTION_VERSION}


def unavailable_response(exc: BaseException | None = None) -> tuple[dict[str, Any], int]:
    """503 body of ``/api/store-downloads/releases/{id}`` when no release can be read.

    ``index_preparing``: a build is in progress (or the browse snapshot is being replaced);
    ``retry_after`` comes from its progress. ``index_unavailable``: the last build for this
    catalogue failed, or an unexpected error; ``retryable`` says whether waiting can help."""
    status=preparation_status()
    known=str(exc or '') in {'download_index_preparing','discovery_index_preparing','discovery_snapshot_changed','catalog_index_preparing'}
    from app.services.discovery_errors import DiscoveryIndexError
    if exc is not None and not known and not isinstance(exc,DiscoveryIndexError) and status['state']!='preparing':
        body={'detail':'Index des versions indisponible (erreur inattendue)','code':'index_unavailable',
              'reason':'unexpected_error','retryable':True,'retry_after':30}
    elif status['state']=='unavailable':
        reason=(status['failure'] or {}).get('reason') or 'index_preparation_failed'
        body={'detail':'Index des versions indisponible : la dernière préparation a échoué pour ce catalogue',
              'code':'index_unavailable','reason':reason,'retryable':status['retryable'],
              'retry_after':status['retryAfterSeconds']}
    else:
        body={'detail':'Index des versions en préparation','code':'index_preparing','retryable':True,
              'retry_after':status['retryAfterSeconds'] or 5}
        if status['progress']:body['progress']=status['progress']
    body['preparation']={k:status[k] for k in ('state','browseSnapshotStale','lastDurationSeconds','projectionVersion')}
    if status.get('deferredReason') and not status.get('running'):
        # 0.1.445 review: why the build has not started yet (other heavy work and short
        # memory); it starts at the latest GSH_DOWNLOAD_INDEX_MAX_DEFER_MINUTES later.
        body['preparation'].update(deferredReason=status['deferredReason'],deferredSince=status.get('deferredSince'))
    return body,503


# 0.1.441: header-only rewrites of the catalogue (source state, resolver headers), kept so
# that a download index build running at that moment is not thrown away. On 3 December a
# source job prewarmed the index right after its rebuild, then rewrote ``sourceState``
# 8 s later; the build held ``_LOCK``, could not take the note, and discarded 8 minutes of
# work at its end (« catalogue changed »): downloads stayed « index_preparing » 31 minutes.
_HEADER_ONLY_LOCK = threading.Lock()
_HEADER_ONLY: dict[str, str] = {}
_HEADER_ONLY_MAX = 64


def _record_header_only(old_fingerprint: str, new_fingerprint: str) -> None:
    if not old_fingerprint or not new_fingerprint or old_fingerprint == new_fingerprint:return
    with _HEADER_ONLY_LOCK:
        _HEADER_ONLY.pop(old_fingerprint, None)
        _HEADER_ONLY[old_fingerprint] = new_fingerprint
        while len(_HEADER_ONLY) > _HEADER_ONLY_MAX:_HEADER_ONLY.pop(next(iter(_HEADER_ONLY)))


def _header_only_since(start: str, end: str) -> bool:
    """Every change from ``start`` to ``end`` was noted as header-only (release rows unchanged)."""
    with _HEADER_ONLY_LOCK:
        seen = start
        for _ in range(_HEADER_ONLY_MAX + 1):
            if seen == end:return True
            seen = _HEADER_ONLY.get(seen)
            if not seen:return False
    return False


def note_header_only_change(source: Path, old_fingerprint: str) -> bool:
    """Called ONLY by writers proving that release rows were not changed."""
    if source != _manifest() or not old_fingerprint:return False
    try:_record_header_only(old_fingerprint, _stamp(source))
    except OSError:pass
    if not _LOCK.acquire(blocking=False):return False
    try:
        target=_path()
        if not target.is_file():return False
        new_fingerprint=_stamp(source)
        with closing(sqlite3.connect(target.as_uri()+'?mode=rw',uri=True,timeout=1)) as con:
            cur=con.execute("UPDATE metadata SET value=? WHERE key='fingerprint' AND value=?",(new_fingerprint,old_fingerprint))
            con.commit()
            return cur.rowcount==1
    except (OSError,sqlite3.Error):return False
    finally:_LOCK.release()


def release_facts_for(release_ids):
    """Bounded read of unit syntax state; never resolve a host or stream a catalogue."""
    if not release_ids or sf.selection_blocked(sf.snapshot_info()): return {}
    ids = list(dict.fromkeys(release_ids))[:60]
    if not _current(_manifest(), _path()):
        # 0.1.445: while the download index is rebuilt, the releases whose links are exactly
        # those of the published catalogue keep their facts from the previous index, like
        # the download detail does since 0.1.441 (« previous_index »). The others stay
        # « index_preparing ».
        return _previous_index_facts(ids)
    try:
        with closing(sqlite3.connect(_path().as_uri()+'?mode=ro', uri=True)) as con:
            rows=con.execute('SELECT release_id,payload,ambiguous FROM releases WHERE release_id IN ('+','.join('?' for _ in ids)+')',ids).fetchall()
        result={rid:_release_facts(wire,ambiguous) for rid,wire,ambiguous in rows}
        return result if _current(_manifest(), _path()) else {}
    except (OSError,ValueError,sqlite3.Error): return {}


def _previous_index_facts(ids):
    """Facts of the previous-index rows that ``_previous_index_row`` would serve, in two
    batched queries. Same conditions: current projection, one published row for the
    release, same game, not ambiguous, exact link digest."""
    target=_path()
    if not ids or not target.is_file():return {}
    marks=','.join('?' for _ in ids)
    try:
        with closing(sf._read_conn()) as con:
            published={}
            for rid,game_id,wire in con.execute('SELECT release_id,game_id,payload FROM game_releases WHERE release_id IN ('+marks+')',ids):
                published.setdefault(rid,[]).append((game_id,wire))
        with closing(sqlite3.connect(target.as_uri()+'?mode=ro',uri=True,timeout=1)) as con:
            version=con.execute("SELECT value FROM metadata WHERE key='projection_version'").fetchone()
            if not version or version[0]!=PROJECTION_VERSION:return {}
            rows=con.execute('SELECT release_id,game_id,payload,ambiguous FROM releases WHERE release_id IN ('+marks+')',ids).fetchall()
        from app.services.link_digest import digest
        result={}
        for rid,game_id,wire,ambiguous in rows:
            found=published.get(rid) or []
            if len(found)!=1 or ambiguous or found[0][0]!=game_id:continue
            expected=json.loads(found[0][1]).get('uri_digest')
            if not expected or digest(decode_payload(wire).get('uris'))!=expected:continue
            facts=_release_facts(wire,ambiguous)
            facts['availability']['basis']='previous_index'
            result[rid]=facts
        return result
    except (OSError,ValueError,TypeError,sqlite3.Error):
        return {}


def _release_facts(wire,ambiguous):
    from app.services.release_identity_review import corrected_row
    row=corrected_row(decode_payload(wire));uris=row.get('uris') or []
    from app.services.link_health import blocked
    has_bad=bool(blocked([u if isinstance(u,str) else u.get('url') for u in uris]))
    if has_bad:
        projected=_project(row)
        uris=projected.get('uris',[]) if projected else []
    valid=bool(uris) and len(uris)<=1000 and not ambiguous and all(_safe_url(u if isinstance(u,str) else u.get('url') if isinstance(u,dict) else None) for u in uris)
    facts={'availability':{'state':'candidate' if valid else 'unavailable','reason':None if valid else 'ambiguous_identity' if ambiguous else 'no_download_links' if not uris else 'unsupported_download_address','checkedAt':None,'verification':'syntax_only','retryable':False,'requiresPreflight':True}, 'canonical_game_id':row.get('canonical_game_id'), 'source_id':published_source_id(row) if not ambiguous else None,'bonusEvidence':bonus_evidence(row),'dateEvidence':date_evidence(row),'dates':{k:row.get(k) for k in ('published_at','updated_at','upload_date','release_date','source_added_at','package_published_at')}}
    facts['uri_count']=len(uris)
    from app.services.online_play import describe as online_play
    facts['onlinePlay']=online_play(row)
    from app.services.steam_build import describe as steam_build
    facts['steamBuild']=steam_build(row)
    from app.services.size_semantics import evidence as size_evidence_of
    semantics=size_evidence_of(row)
    facts['sizeSemantics']={**semantics,'declaredBytes':row.get('size_bytes')} if semantics else None
    try:
        from app.services.release_automation import release as release_automation
        from app.services.link_health import dead_links
        facts['downloadAutomation']=release_automation(uris,dead_links([u.get('url') if isinstance(u,dict) else u for u in uris]))
    except Exception:
        pass
    if has_bad and not uris:facts['availability']['reason']='known_unusable_links'
    return facts


