"""Private exact-URL observations; no speculative blacklisting or network on browse."""
from contextlib import closing
from contextvars import ContextVar
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from datetime import datetime, timezone
from app.paths import state_root

_LOCK=threading.RLock()
_CACHE=None
RECHECK=ContextVar('link_health_recheck',default=False)
HARD_REASONS={'http_not_found','unsafe_archive_directory','reported_dead','replaced_at_source'}
# 0.1.403: exclusions decided from a client's dead-link report (see link_reports).
REPORT_REASONS={'reported_dead','replaced_at_source'}
# 0.1.324: « This link is no longer available » (Zovo) is a durable statement about the
# link itself; it stays listed (policy 2 keeps container links) but is reported dead.
DEAD_REASONS={'link_expired','link_unavailable'}
REASONS={'http_not_found':86400,'link_expired':86400,'link_unavailable':7*86400,'destination_not_allowed':86400,
         'tls_failure':3600,'html_payload':21600,'unsafe_archive_directory':86400,'invalid_payload':21600,
         'reported_dead':30*86400,'replaced_at_source':30*86400}


def path():return state_root()/'data/link-health.sqlite3'
def key(url):return hashlib.sha256(str(url).encode()).hexdigest()


# 0.1.445: write-ahead log and NORMAL sync (set once per file and process): a record cost
# several fsyncs in the default rollback journal with FULL sync. The observations are
# private and recomputable; a crash loses at most the last ones, never the file.
_WAL_FILES=set()
MAX_ROWS=10000


def _write():
    p=path();p.parent.mkdir(parents=True,exist_ok=True)
    con=sqlite3.connect(p,timeout=2);os.chmod(p,0o600)
    marker=str(p)
    if marker not in _WAL_FILES:
        try:
            if str(con.execute('PRAGMA journal_mode=WAL').fetchone()[0]).lower()=='wal':_WAL_FILES.add(marker)
        except sqlite3.Error:pass  # busy: the next connection tries again
    con.execute('PRAGMA synchronous=NORMAL')
    con.execute('CREATE TABLE IF NOT EXISTS links(hash TEXT PRIMARY KEY,url TEXT,source TEXT,kind TEXT,state TEXT,reason TEXT,checked REAL,until_ts REAL,next_check REAL)')
    con.execute('CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT)')
    return con


def _stamp():
    """Identity of the file's content: in WAL mode a commit changes the -wal file first."""
    p=path();stat=p.stat()
    try:
        wal=Path(str(p)+'-wal').stat()
        # An empty log is created by any connection that opens the file: no content.
        wal=(wal.st_mtime_ns,wal.st_size) if wal.st_size else None
    except OSError:wal=None
    return (str(p),stat.st_mtime_ns,stat.st_size,wal)


def _remember(url,state,before):
    """0.1.445: after a record, update the cached states in place instead of reading all
    the rows again at the next blocked() (10 ms for 10,000 rows locally). Only when the
    cache was current just before this write; otherwise it is dropped as before. Every
    write of these columns happens in this module under _LOCK."""
    global _CACHE
    try:
        after=_stamp()
    except OSError:
        _CACHE=None;return
    if _CACHE is not None and before is not None and _CACHE[0]==before:
        # Copy on write: ``exclusions()`` iterates the dict returned by ``_states()``
        # outside the lock.
        states=dict(_CACHE[1]);states[key(url)]=state
        _CACHE=(after,states)
    else:
        _CACHE=None


def _bound(con,now):
    """Keep at most MAX_ROWS observations, active failures before old successes."""
    if con.execute('SELECT COUNT(*) FROM links').fetchone()[0]<=MAX_ROWS:return False
    con.execute("DELETE FROM links WHERE hash IN (SELECT hash FROM links ORDER BY (state='blocked' AND until_ts>?) DESC,checked DESC LIMIT -1 OFFSET ?)",(now,MAX_ROWS))
    return True


def record(url,reason=None,*,source='',kind='pc',working=False):
    if not isinstance(url,str) or not url or len(url)>8192 or (not working and reason not in REASONS):return
    from urllib.parse import urlsplit
    try:
        parsed=urlsplit(url)
        if parsed.scheme not in {'http','https','magnet'} or parsed.username is not None or parsed.password is not None:return
    except ValueError:return
    global _CACHE
    now=time.time()
    with _LOCK:
        try:before=_stamp() if path().exists() else None
        except OSError:before=None
        with closing(_write()) as con:
            prior=con.execute('SELECT state,until_ts,reason,checked,next_check FROM links WHERE hash=?',(key(url),)).fetchone()
            was_blocked=bool(prior and prior[0]=='blocked' and prior[1]>now and prior[2] in HARD_REASONS)
            is_blocked=not working and reason in HARD_REASONS
            if was_blocked and not working and not is_blocked:
                # 0.1.403: a softer failure (relay, protection, timeout) says nothing new about a
                # link that is excluded as dead; only a success or the expiry lifts it.
                # 0.1.448: rechecked with a growing delay (1 h, 2 h, 4 h... up to the renewal
                # delay), not every hour: a link reported dead stayed excluded 30 days and took
                # one of the two hourly rechecks every hour of them.
                # Never past four hours before the exclusion lapses (see _hard_recheck_delay).
                delay=_backoff(prior,min(_hard_recheck_delay(prior[2]),prior[1]-now-4*3600))
                con.execute('UPDATE links SET checked=?,next_check=? WHERE hash=?',(now,now+delay,key(url)));con.commit()
                kept=(prior[0],prior[2],now,prior[1])
            else:
                if was_blocked != is_blocked or (working and prior and prior[0]=='blocked' and prior[2] in HARD_REASONS):
                    con.execute("INSERT INTO settings VALUES('revision',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(str(time.time_ns()),))
                state='working' if working else 'blocked' if is_blocked else 'delegated'
                # 0.1.448: the same soft failure seen again backs off like a softer failure on
                # an exclusion (a link that keeps answering HTML is not checked hourly forever).
                repeated=bool(prior and state=='delegated' and prior[0]=='delegated' and prior[2]==reason)
                until=0 if working else now+REASONS[reason]
                con.execute('INSERT INTO links VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(hash) DO UPDATE SET url=excluded.url,source=excluded.source,kind=excluded.kind,state=excluded.state,reason=excluded.reason,checked=excluded.checked,until_ts=excluded.until_ts,next_check=excluded.next_check',
                    (key(url),url,str(source)[:96],kind,state,None if working else reason,now,until,
                     now+_hard_recheck_delay(reason) if is_blocked and was_blocked
                     else now+_backoff(prior,86400) if repeated else now+3600))
                # Bound private observations. Keep active failures before old successes. 0.1.445:
                # the sorted delete ran on every record; it now runs only above the bound.
                kept=None if _bound(con,now) else (state,None if working else reason,now,until)
                con.commit()
        # After the connection is closed (its checkpoint changes the file too).
        if kept is None:_CACHE=None
        else:_remember(url,kept,before)


def _states():
    """{hash: (state, reason, checked, until_ts)}, cached by the private file's stamp."""
    global _CACHE
    # WAL mode (0.1.445): a commit changes the -wal file first, see ``_stamp``.
    stamp=_stamp()
    with _LOCK:
        if _CACHE is None or _CACHE[0]!=stamp:
            with closing(sqlite3.connect(path().as_uri()+'?mode=ro',uri=True,timeout=2)) as con:
                rows=con.execute('SELECT hash,state,reason,checked,until_ts FROM links').fetchall()
            _CACHE=(stamp,{r[0]:r[1:] for r in rows})
        return _CACHE[1]


def _backoff(prior,cap):
    """Twice the previous recheck interval of ``prior`` (a links row), between 1 h and ``cap``."""
    try:previous=float(prior[4])-float(prior[3])
    except (TypeError,ValueError,IndexError):previous=0.
    return max(3600.,min(float(cap),2*previous))


def _hard_recheck_delay(reason):
    """0.1.445: recheck a hard exclusion shortly before it lapses, never after.

    The automation checks two rows an hour. With ~100 delegated rows, an hourly
    ``next_check`` brought a 24 h block back after about 48 h: it had lapsed unseen, and the
    same 404 seen again then counted as a new exclusion (a new revision, a new export
    refresh). Four hours before the end, at most daily, keeps it renewed in place.

    Only a block seen again uses this delay: a new exclusion is rechecked about an hour
    later, as before, so a working link hidden by one transient 404 comes back quickly."""
    return max(3600,min(REASONS[reason]-4*3600,86400))


def blocked(urls):
    urls=[u for u in urls if isinstance(u,str)]
    result={}
    if not urls:return result
    from app.services.rom_payload_metadata import _registry
    # Exact reviewed URL hashes only, not a source/domain ban.
    bundle=_registry()[1]
    reviewed={r['urlHash'] for r in bundle['items'] if r.get('kind')=='unsafe_archive_directory'}
    for url in urls:
        if key(url) in reviewed:result[url]={'reason':'unsafe_archive_directory','checkedAt':bundle['observedAt'],'evidence':'reviewed_exact_url'}
    if not path().is_file():
        for url in result:record(url,'unsafe_archive_directory',kind='rom')
        if not path().is_file():return result
    try:states=_states()
    except sqlite3.Error:raise RuntimeError('link_health_unavailable') from None
    now=time.time()
    for url in urls:
        state=states.get(key(url))
        if state is None and url in result:record(url,'unsafe_archive_directory',kind='rom')
        if state and state[0]=='working':result.pop(url,None)
        elif state and state[0]=='blocked' and state[3]>now and state[1] in HARD_REASONS:
            result[url]={'reason':state[1],'checkedAt':state[2],'evidence':'provider_observation'}
    return result


def dead_links(urls):
    """Per-URL dead-link observations still valid: {url: {'reason','checkedAt'}}."""
    urls=[u for u in urls if isinstance(u,str)]
    if not urls or not path().is_file():return {}
    try:
        with closing(sqlite3.connect(path().as_uri()+'?mode=ro',uri=True,timeout=2)) as con:
            keys={key(u):u for u in urls};now=time.time();out={}
            marks=','.join('?'*len(keys))
            for h,reason,checked,until in con.execute(f'SELECT hash,reason,checked,until_ts FROM links WHERE state!=\'working\' AND hash IN ({marks})',list(keys)):
                if reason in DEAD_REASONS and until and until>now:
                    out[keys[h]]={'reason':reason,'checkedAt':datetime.fromtimestamp(checked,timezone.utc).isoformat(timespec='seconds')}
            return out
    except sqlite3.Error:return {}


_GONE_STATUSES={'broken','not_found','deleted','expired','link_expired'}


def _http_status(value):
    try:return int(value or 0)
    except (TypeError,ValueError):return 0


def resolver_verdict(result):
    """What one resolution says about its link: ``(state, reason)``.

    ``state`` is ``working``, ``dead`` or ``unknown``; ``reason`` is the observation to
    record (``None``: nothing worth recording). Only explicit evidence makes a link dead: the
    host's own « gone » answer (a resolver status such as ``broken`` or ``not_found``, an
    expiry), an HTTP 404/410 on the link or one of its files, or Zovo's retired-link notice.

    0.1.448: until then every ``broken`` verdict was recorded as ``link_unavailable`` (seven
    days, reported « dead » to both clients), because the runtime decoration copies the
    not-ready reason into the top-level ``reason`` that this function read first. That
    included a target that merely answered HTML or a JSON error body (a landing page, a
    throttling notice), which proves nothing about the file: it is now an ``html_payload``
    observation (six hours, never reported dead), and a 404 is ``link_expired`` again.
    Rate limits, 5xx, timeouts and challenges never reach ``dead``.
    """
    if not isinstance(result,dict):return 'unknown',None
    readiness=result.get('download_readiness')
    if result.get('download_ready') and readiness=='ready':return 'working',None
    # Zovo's « This link is no longer available » notice (HTTP 200 page): set by the resolver
    # itself, before the decoration fills ``reason`` for any broken verdict.
    if result.get('observed_unavailable') or (result.get('reason')=='link_unavailable'
            and (readiness!='broken' or result.get('browser_status')=='not_found')):
        return 'dead','link_unavailable'
    if result.get('code')=='destination_not_allowed':return 'unknown','destination_not_allowed'
    if readiness=='broken' or result.get('code')=='link_expired':
        status=str(result.get('status') or '').casefold()
        explicit=(status in _GONE_STATUSES or bool(result.get('expired'))
                  or _http_status(result.get('http_status')) in (404,410))
        for target in result.get('targets') or []:
            if explicit or not isinstance(target,dict):break
            sample=target.get('payload_sample') if isinstance(target.get('payload_sample'),dict) else {}
            probe=target.get('probe') if isinstance(target.get('probe'),dict) else {}
            explicit=(_http_status(sample.get('status_code') or probe.get('status_code')) in (404,410)
                      or probe.get('reason')=='link_expired')
        return ('dead','link_expired') if explicit else ('unknown','html_payload')
    if result.get('error_type') in {'SSLError','CertificateVerifyError'}:return 'unknown','tls_failure'
    return 'unknown',None


def observe_resolver(url,result,source=''):
    state,reason=resolver_verdict(result)
    if state=='working':record(url,source=source,working=True)
    elif reason:record(url,reason,source=source)
    # A failed destination does not condemn its parent container. Only an exact
    # binary-looking destination with an actual404/410 is terminal here.
    from urllib.parse import urlsplit
    for target in result.get('targets') or []:
        if any(target.get(k) for k in ('challenge','authentication_required','interactive_required')):continue
        sample=target.get('payload_sample') or {};probe=target.get('probe') or {}
        if sample.get('challenge'):continue
        status=sample.get('status_code') or probe.get('status_code')
        candidate=target.get('final_url') or target.get('url')
        if status in (404,410) and candidate and urlsplit(candidate).path.lower().endswith(('.zip','.rar','.7z','.iso','.bin','.nsp','.xci','.exe','.msi','.chd','.pkg','.pup')):
            record(candidate,'http_not_found',source=source)


def observe_inspection(artifact,result):
    kind=result.get('kind');url=artifact.get('url')
    if kind=='unsafe_archive_directory' or (kind=='html_response' and artifact.get('direct') is True and not artifact.get('requires_resolution') and not any(result.get(flag) for flag in ('challenge','authenticationRequired','transientFailure'))):
        record(url,'html_payload' if kind=='html_response' else kind,source=artifact.get('source',''),kind='rom')
    # 0.1.448: an Atari 7800 image is recognised by its own header, as much a payload as an
    # archive (the report check already counted it as working).
    elif kind in {'zip_directory','7z_directory','7z_archive','rar_archive','atari7800_rom'}:
        record(url,source=artifact.get('source',''),kind='rom',working=True)


def pc(unit,bad=None):
    """Prune complete methods, not a list of parts subsequently re-guessed as complete."""
    uris=unit.get('uris') or [];urls=[u.get('url') if isinstance(u,dict) else u for u in uris]
    bad=blocked(urls) if bad is None else {u:d for u,d in bad.items() if u in urls}
    if not bad:return unit
    out=deepcopy(unit);identities=out.get('uri_ids') or []
    if len(identities)!=len(uris):
        from app.catalog import DownloadURI,_download_uri_identity
        identities=[_download_uri_identity(DownloadURI.from_url(u)) for u in urls]
    removed={uid for uid,url in zip(identities,urls) if url in bad}
    options=[]
    for option in out.get('download_options',{}).get('options',[]):
        groups=[];complete=True
        for group in option.get('groups',[]):
            group['uri_ids']=[uid for uid in group.get('uri_ids',[]) if uid not in removed]
            if not group['uri_ids']:
                if group.get('required') is not False:complete=False;break
            else:groups.append(group)
        if complete and groups:option['groups']=groups;options.append(option)
    allowed={uid for option in options for group in option['groups'] for uid in group['uri_ids']}
    # A topology-free legacy row cannot establish that the remaining parts form a method.
    out['uris']=[u for uid,u in zip(identities,uris) if uid in allowed]
    out['uri_ids']=[uid for uid in identities if uid in allowed]
    if any(field in out for field in ('package_summary','download_summary')):
        from app.catalog import item_from_manifest_dict
        summary_item=item_from_manifest_dict(out)
        if 'package_summary' in out:out['package_summary']=summary_item.package_summary()
        if 'download_summary' in out:out['download_summary']=summary_item.download_readiness_summary()
    block=out.setdefault('download_options',{});block['options']=options
    best=block.get('best_option_id');block['best_option_id']=best if any(o.get('id')==best for o in options) else (options[0]['id'] if len(options)==1 else None)
    # 0.1.435: the automation order is computed before this pruning; never point a client at a
    # method that is no longer served (West Hunt: the MegaUp method stayed first after its 404).
    if isinstance(block.get('automationOrderedOptionIds'),list):
        kept={o.get('id') for o in options}
        block['automationOrderedOptionIds']=[i for i in block['automationOrderedOptionIds'] if i in kept]
        if 'automationBestOptionId' in block:
            block['automationBestOptionId']=block['automationOrderedOptionIds'][0] if block['automationOrderedOptionIds'] else None
    block['option_count']=len(options)
    block['multipart_option_count']=sum(len(o['groups'])>1 for o in options)
    block['partial_multipart_option_count']=sum(o.get('completeness')=='partial' for o in options)
    out['linkQuality']={'contractVersion':1,'suppressedUriCount':len(uris)-len(out['uris']),'suppressedUriIds':[uid for uid in identities if uid not in allowed],
        'suppressedOptionIds':[o.get('id') for o in unit.get('download_options',{}).get('options',[]) if not any(kept.get('id')==o.get('id') for kept in options)],
        'reasons':sorted({detail['reason'] for detail in bad.values()}),
        'policy':'exclude_observed_failures_keep_unknown','verification':'not_payload_certification'}
    out['uri_count']=len(out['uris'])
    if not out['uris']:out['availability']={'state':'unavailable','reason':'known_unusable_links','retryable':False,'requiresPreflight':True}
    return out


def artifacts(values):
    bad=blocked([a.get('url') for a in values]);return [a for a in values if a.get('url') not in bad]


def status():
    if not path().exists():return {'enabled':False,'blocked':0,'working':0,'retainedForClientResolution':0}
    with closing(sqlite3.connect(path(),timeout=2)) as con:
        counts=dict(con.execute("SELECT state,COUNT(*) FROM links WHERE state='working' OR until_ts>? GROUP BY state",(time.time(),)))
        row=con.execute("SELECT value FROM settings WHERE key='enabled'").fetchone()
    return {'retainedForClientResolution':counts.get('delegated',0),'enabled':bool(row and row[0]=='true'),'blocked':counts.get('blocked',0),'working':counts.get('working',0),'contractVersion':1}


def enabled(value):
    with _LOCK,closing(_write()) as con:
        con.execute("INSERT INTO settings VALUES('enabled',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",('true' if value else 'false',));con.commit()


def export_row(row):
    """A filtered delivery projection; source manifests stay authoritative."""
    if not isinstance(row,dict):return row
    if row.get('uris'):
        if not blocked([u.get('url') if isinstance(u,dict) else u for u in row['uris']]):return row
        if not row.get('download_options'):
            return None  # Hydra has no topology: never turn a partial set into a package.
        return pc(row)
    if row.get('artifacts') or row.get('supplemental_artifacts'):
        out=dict(row)
        for field in ('artifacts','supplemental_artifacts'):
            if field in row:out[field]=artifacts(row[field])
        return out
    out=dict(row)
    for field in ('releases','variants','items','downloads','games'):
        if isinstance(row.get(field),list):
            out[field]=[value for child in row[field] if (value:=export_row(child)) is not None or child is None]
    return out


def export_document(document):
    if not isinstance(document,dict):return document
    out=dict(document)
    for field in ('items','downloads','games'):
        if isinstance(document.get(field),list):
            out[field]=[value for row in document[field] if (value:=export_row(row)) is not None or row is None]
    return out


def revision():
    if not path().exists():return '0'
    with closing(sqlite3.connect(path(),timeout=2)) as con:
        row=con.execute("SELECT value FROM settings WHERE key='revision'").fetchone()
    return row[0] if row else '0'


def _export_key(target):
    p=Path(target)
    if p.is_absolute():p=p.relative_to(state_root()/'exports')
    if '..' in p.parts:raise ValueError('invalid export path')
    value=str(p)
    return 'export:'+value.removeprefix('exports/')


def _export_stamp(target):
    p=Path(target)
    if not p.is_absolute():p=state_root()/'exports'/str(p).removeprefix('exports/')
    try:
        stat=p.stat();return [stat.st_size,stat.st_mtime_ns]
    except OSError:return None


def exports_current(target=None,*,exact=False):
    """Whether a public export still matches the link observations it was filtered with.

    0.1.445: an export written with its link scope (the URLs its filter looked at) stays
    current across a revision change that excludes or restores none of its own URLs: a ROM
    link no longer makes the PC catalogue stale, and a link that is excluded again after
    lapsing changes nothing. ``exact`` also reports an exclusion that lapsed since the
    export was written (the revision does not move then); the automation uses it.
    """
    current=revision()
    if current=='0':return True
    if target is None:
        from app.services.publish_workflow import DEFAULT_UNIFIED_FILES
        targets=DEFAULT_UNIFIED_FILES
    else:targets=[target]
    return not stale_exports(targets,exact=exact,_revision=current)


def stale_exports(targets,*,exact=False,_revision=None):
    """The subset of ``targets`` that ``exports_current`` would refuse, with one connection."""
    current=revision() if _revision is None else _revision
    if current=='0':return []
    stale=[]
    with closing(sqlite3.connect(path(),timeout=2)) as con:
        for p in targets:
            row=con.execute('SELECT value FROM settings WHERE key=?',(_export_key(p),)).fetchone()
            try:value=json.loads(row[0]) if row else {}
            except ValueError:value={}
            if not isinstance(value,dict) or value.get('stamp') is None or value.get('stamp')!=_export_stamp(p):
                stale.append(p);continue
            if value.get('revision')==current and not (exact and value.get('scopeDigest')):continue
            if not _scope_current(p,value):stale.append(p)
    return stale


def export_mark(target):
    """The stored link-quality mark of one export (``{}`` when none)."""
    if not path().exists():return {}
    with closing(sqlite3.connect(path(),timeout=2)) as con:
        row=con.execute('SELECT value FROM settings WHERE key=?',(_export_key(target),)).fetchone()
    try:value=json.loads(row[0]) if row else {}
    except ValueError:return {}
    return value if isinstance(value,dict) else {}


def mark_exports(rev,targets=None,*,scopes=None):
    """Record that ``targets`` were filtered with revision ``rev``.

    ``scopes`` maps a target to the ``ScopeCollector`` of the rows its filter saw. The
    scope is stored only when the exclusions did not change while the file was written;
    otherwise the mark falls back to the revision alone, as before 0.1.445.
    """
    if revision()!=rev:raise RuntimeError('links_changed_during_export_retry')
    if targets is None:
        from app.services.publish_workflow import DEFAULT_UNIFIED_FILES
        targets=DEFAULT_UNIFIED_FILES
    scopes={_export_key(k):v for k,v in (scopes or {}).items() if v is not None}
    exclusions_now=None
    with _LOCK,closing(_write()) as con:
        for target in targets:
            stamp=_export_stamp(target)
            if stamp is not None:
                mark={'revision':rev,'stamp':stamp}
                collector=scopes.get(_export_key(target))
                if collector is not None and collector.key is not None:
                    if exclusions_now is None:exclusions_now=exclusions()
                    if collector.key==_exclusion_key(exclusions_now):
                        scope_file=_scope_path(target);values=collector.values_sorted()
                        _write_scope(scope_file,values)
                        mark.update(scope=_file_stamp(scope_file),scopeDigest=_scope_digest(values,exclusions_now))
                value=json.dumps(mark,separators=(',',':'))
                con.execute('INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(_export_key(target),value))
        con.commit()


def restamp_export(rev,target):
    """Renew the mark of an export rewritten with the very same rows (a header-only splice).

    0.1.445: the link scope and its digest are kept, only the file stamp and the revision
    are renewed. The caller checks first that the export was current for the exact test
    (``exports_current(target, exact=True)``); otherwise it uses ``mark_exports``."""
    if revision()!=rev:raise RuntimeError('links_changed_during_export_retry')
    old=export_mark(target);stamp=_export_stamp(target)
    if stamp is None:return
    mark={'revision':rev,'stamp':stamp}
    if old.get('scopeDigest') and old.get('scope') is not None and old.get('scope')==_file_stamp(_scope_path(target)):
        mark.update(scope=old['scope'],scopeDigest=old['scopeDigest'])
    with _LOCK,closing(_write()) as con:
        con.execute('INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                    (_export_key(target),json.dumps(mark,separators=(',',':'))))
        con.commit()


# 0.1.445: exact link scopes ------------------------------------------------------------
# An export depends on the link observations only through ``blocked()`` answers for the URLs
# its filter looks at. The « scope » of an export is that URL set, stored privately as the
# sorted first 4 bytes of each URL hash (a collision only widens the scope: an unrelated
# exclusion then counts as affecting the file, the safe direction). Its « digest » is the
# SHA-256 of the exclusions (hash and reason) that fall in that scope.

def row_urls(row):
    """Every URL whose ``blocked()`` answer can change ``export_row(row)`` (same traversal)."""
    if not isinstance(row,dict):return
    if row.get('uris'):
        for u in row['uris']:
            url=u.get('url') if isinstance(u,dict) else u
            if isinstance(url,str):yield url
        return
    if row.get('artifacts') or row.get('supplemental_artifacts'):
        for field in ('artifacts','supplemental_artifacts'):
            for value in row.get(field) or []:
                if isinstance(value,dict) and isinstance(value.get('url'),str):yield value['url']
        return
    for field in ('releases','variants','items','downloads','games'):
        if isinstance(row.get(field),list):
            for child in row[field]:yield from row_urls(child)


class ScopeCollector:
    """URL hash prefixes seen by an export filter, and the exclusions in force when it began."""

    __slots__=('_values','key')

    def __init__(self):
        from array import array
        self._values=array('I')
        try:self.key=exclusion_key()
        except (sqlite3.Error,OSError,RuntimeError):self.key=None  # unreadable: no scope stored

    def add_url(self,url):
        if isinstance(url,str):self._values.append(int(key(url)[:8],16))

    def add_row(self,row):
        for url in row_urls(row):self.add_url(url)

    def add_document(self,document):
        """Mirror of ``export_document``: rows of its top-level row arrays."""
        if not isinstance(document,dict):return
        for field in ('items','downloads','games'):
            if isinstance(document.get(field),list):
                for row in document[field]:self.add_row(row)

    def merge(self,other):
        self._values.extend(other._values)
        if other.key!=self.key:self.key=None  # never store a scope across a change

    def values_sorted(self):
        from array import array
        out=array('I');last=None
        for value in sorted(self._values):  # no set: one int per URL is enough transient memory
            if value!=last:out.append(value);last=value
        return out


_REVIEWED=None
_DIGESTS={}


def _reviewed_hashes():
    global _REVIEWED
    from app.services import rom_payload_metadata as payloads
    try:stamp=(id(payloads._registry),(Path(payloads.__file__).parent/'rom_payload_observations.json').stat().st_mtime_ns)
    except OSError:stamp=(id(payloads._registry),None)
    if _REVIEWED is None or _REVIEWED[0]!=stamp:
        bundle=payloads._registry()[1]
        _REVIEWED=(stamp,frozenset(r['urlHash'] for r in bundle['items'] if r.get('kind')=='unsafe_archive_directory'))
    return _REVIEWED[1]


def exclusions(now=None):
    """Hard exclusions in force, by URL hash: what ``blocked()`` answers, without the URLs."""
    now=time.time() if now is None else now
    out={h:'unsafe_archive_directory' for h in _reviewed_hashes()}
    if path().is_file():
        for h,state in _states().items():
            if state[0]=='working':out.pop(h,None)
            elif state[0]=='blocked' and state[3]>now and state[1] in HARD_REASONS:out[h]=state[1]
    return out


def _exclusion_key(values):
    return hashlib.sha256('\n'.join(f'{h}:{r}' for h,r in sorted(values.items())).encode()).hexdigest()


def exclusion_key():
    return _exclusion_key(exclusions())


def _scope_digest(values,excluded):
    """SHA-256 of the exclusions whose hash prefix is in the sorted scope ``values``."""
    from bisect import bisect_left
    found=[]
    for h,reason in sorted(excluded.items()):
        try:prefix=int(h[:8],16)
        except ValueError:continue
        i=bisect_left(values,prefix)
        if i<len(values) and values[i]==prefix:found.append(f'{h}:{reason}')
    return hashlib.sha256('\n'.join(found).encode()).hexdigest()


def _scope_path(target):
    name=hashlib.sha256(_export_key(target).encode()).hexdigest()[:32]
    return path().parent/'link-scopes'/f'{name}.bin'  # next to the private observations


def _file_stamp(p):
    try:
        stat=p.stat();return [stat.st_size,stat.st_mtime_ns]
    except OSError:return None


def _write_scope(p,values):
    import tempfile
    p.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(prefix=p.name+'.',suffix='.tmp',dir=str(p.parent))
    try:
        with os.fdopen(fd,'wb') as fh:
            fh.write(values.tobytes());fh.flush();os.fsync(fh.fileno())
        os.replace(tmp,p)
    except BaseException:
        try:os.unlink(tmp)
        except OSError:pass
        raise


def _scope_current(target,value):
    digest=value.get('scopeDigest');scope_file=_scope_path(target);stamp=_file_stamp(scope_file)
    if not digest or stamp is None or stamp!=value.get('scope'):return False
    try:excluded=exclusions()
    except (sqlite3.Error,OSError,RuntimeError):return False
    ex_key=_exclusion_key(excluded)
    cache_key=(str(scope_file),tuple(stamp),ex_key)
    cached=_DIGESTS.get(cache_key)
    if cached is None:
        from array import array
        values=array('I')
        try:values.frombytes(scope_file.read_bytes())
        except (OSError,ValueError):return False
        cached=_scope_digest(values,excluded)
        if len(_DIGESTS)>512:_DIGESTS.clear()
        _DIGESTS[cache_key]=cached
    return cached==digest


def safe_result(url,result):
    # Never echo a freshly rejected URL back as another actionable destination.
    if blocked([url]):
        out={k:v for k,v in result.items() if k not in {'url','container_url','final_url','targets','aria2c','download_request','headers','cookies','download_options','clientResolution'}}
        out.update(download_ready=False,aria2c_ready=False,all_targets_ready=False,targets=[],target_count=0,ready_target_count=0)
        return out
    bad=blocked([t.get('final_url') or t.get('url') for t in result.get('targets') or []])
    if bad:
        out=dict(result);out['targets']=[t for t in result['targets'] if (t.get('final_url') or t.get('url')) not in bad]
        out.update(download_ready=False,all_targets_ready=False,aria2c_ready=False,code='known_unusable_link',status='not_ready')
        for field in ('aria2c','download_request','download_options'):out.pop(field,None)
        out['target_count']=len(out['targets']);out['ready_target_count']=sum(bool(t.get('aria2c_ready')) for t in out['targets']);result=out
    if not result.get('download_ready'):
        from app.services.download_resolution import _safe_public_http_url
        if _safe_public_http_url(url):
            result=dict(result)
            if not result.get('requiresInteraction') and (result.get('code') in {'link_expired','destination_not_allowed','known_unusable_link'} or result.get('error_type') in {'SSLError','CertificateVerifyError'}):
                result['providerResolutionFailure']={'code':result.get('code'),'downloadReadiness':result.get('download_readiness'),'scope':'provider_attempt'}
                result.update(code='client_resolution_required',status='client_resolution_required',download_readiness='resolver',
                    message='La résolution GameSourceHub n’a pas abouti ; le client peut vérifier ses propres capacités de résolution.')
            result['clientResolution']={'allowed':True,'capabilityOwner':'client','originalUrl':url,
                'providerReady':False,'payloadVerified':False,'networkValidationRequired':True,'clientCapabilityMustBeChecked':True,
                **client_resolution_context(url,result)}
    return result


def client_resolution_context(url,result):
    """0.1.434 (GameDeck GD-GSH-WEST-HUNT-METHODS-20261202): which host the client is handed,
    and what GameSourceHub's own attempt saw there.

    West Hunt: GoFile, 1fichier and Google Drive came back as ``client_resolution_required``
    without saying which host, nor that GameSourceHub had just seen the file gone (1fichier HTTP
    404); GameDeck, which has no flow for two of them, could only stop. Nothing here removes a
    link (policy 2): a client that confirms the absence reports it, GameSourceHub checks again.
    """
    from urllib.parse import urlsplit
    from app.services.hoster_registry import entry
    try:
        host=(urlsplit(url).hostname or '').casefold().rstrip('.').removeprefix('www.')
    except ValueError:
        host=''
    known=entry(host) if host else None
    not_ready=result.get('notReady') if isinstance(result.get('notReady'),dict) else {}
    failure=result.get('providerResolutionFailure') if isinstance(result.get('providerResolutionFailure'),dict) else {}
    reason=not_ready.get('reason') or result.get('reason') or failure.get('code') or None
    unavailable=(reason=='link_unavailable' or failure.get('code')=='link_expired'
                 or result.get('download_readiness')=='broken' or failure.get('downloadReadiness')=='broken')
    status=result.get('http_status')
    status=status if isinstance(status,int) and not isinstance(status,bool) and 100<=status<=599 else None
    seen=result.get('resolutionObservation') if isinstance(result.get('resolutionObservation'),dict) else {}
    observation={'linkState':'unavailable' if unavailable else 'not_resolved','reason':reason,'httpStatus':status,
                 'observedAt':seen.get('checkedAt'),'scope':'provider_attempt','verified':False}
    if unavailable:
        # What to send to /api/link-reports if the client's own attempt confirms it (or it has
        # no flow for this host and chooses to): GameSourceHub checks the link and the source
        # page again before excluding it.
        observation['linkReport']={'path':'/api/link-reports','kind':'http_not_found' if status in (404,410) else 'link_expired',
                                   'httpStatus':status if status in (404,410) else None,'removalRequiresProviderCheck':True}
    return {'host':host or None,'hoster':str(result.get('hoster') or '')[:64] or None,
            'registry':{'domain':known['domain'],'strategy':known['strategy'],'owner':known['owner'],
                        'serverResolves':bool(known['serverResolves'])} if known else None,
            'providerObservation':observation,'contextContractVersion':1}


def contract():
    from app.services.link_reports import contract as report_contract
    return {**report_contract(),'linkQualityContractVersion':1,'knownUnusableLinksSuppressed':True,
        'unknownLinksRetained':True,'multipartCompletenessPreserved':True,
        'linkQualityRevision':revision(),'linkQualityIsPayloadCertification':False,'linkQualityPolicyVersion':2,
        'providerFailureDoesNotSuppressLinks':True,'clientResolutionCapabilityOwner':'client',
        # 0.1.434: clientResolution names the host and what GameSourceHub's attempt saw there.
        'clientResolutionContextContractVersion':1,
        'linkQualityFixturePath':'/api/discovery/fixtures/link-quality'}


def system_item(item):
    out=deepcopy(item)
    for field,value in list(out.items()):
        if isinstance(value,str) and ('url' in field.lower()) and blocked([value]):out.pop(field,None)
        elif field in {'referenceDownloads','candidates','downloads'} and isinstance(value,list):
            out[field]=[entry for entry in value if not blocked([entry.get('url') if isinstance(entry,dict) else entry])]
    return out


def apply_client_resolution_policy():
    """Release ambiguous exclusions, including observations reintroduced by rollback."""
    if not path().is_file():return False
    global _CACHE
    with _LOCK,closing(_write()) as con:
        row=con.execute("SELECT value FROM settings WHERE key='visibility_policy'").fetchone()
        kept=sorted(HARD_REASONS);marks=','.join('?'*len(kept))
        changed=con.execute(f"UPDATE links SET state='delegated' WHERE state='blocked' AND reason NOT IN ({marks})",kept).rowcount
        if row and row[0]=='2' and not changed:return False
        con.execute("INSERT INTO settings VALUES('visibility_policy','2') ON CONFLICT(key) DO UPDATE SET value=excluded.value")
        if changed:
            con.execute("INSERT INTO settings VALUES('revision',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(str(time.time_ns()),))
        con.commit();_CACHE=None
    return True


def fixture_unit():
    """0.1.305: stable synthetic unit for client display tests (GameDeck rc557 request).

    Runs the real projection with fixed observations, without a scan, a registry write
    or any real host: the RFC 2606 ``.invalid`` domain cannot resolve.
    """
    base='https://files.fixture.invalid/gsh-link-quality/'
    urls={'p1':base+'game.part1.rar','p2':base+'game.part2.rar','m1':base+'mirror/game.part1.rar','one':base+'game.zip','iso':base+'game.iso'}
    unit={'id':'fixture:link-quality-unit','title':'GameSourceHub link quality fixture','fixture':True,
        'uris':[{'url':urls[k]} for k in ('p1','p2','m1','one','iso')],'uri_ids':['fx-p1','fx-p2','fx-m1','fx-one','fx-iso'],
        'download_options':{'best_option_id':'multipart','options':[
            {'id':'multipart','completeness':'complete','groups':[{'required':True,'uri_ids':['fx-p1','fx-m1']},{'required':True,'uri_ids':['fx-p2']}]},
            {'id':'single-archive','completeness':'complete','groups':[{'required':True,'uri_ids':['fx-one']}]},
            {'id':'disc-image','completeness':'complete','groups':[{'required':True,'uri_ids':['fx-iso']}]}]}}
    bad={urls['p1']:{'reason':'http_not_found'},urls['iso']:{'reason':'http_not_found'}}
    after=pc(unit,bad)
    return {'fixture':True,'synthetic':True,'published':False,'scanPerformed':False,'linkQualityContractVersion':1,
        'description':'part1 is known unusable but its mirror survives, so the multipart method is kept; the disc image method loses its only part and is removed.',
        'expected':{'suppressedUriCount':2,'suppressedOptionIds':['disc-image'],'keptOptionIds':['multipart','single-archive'],'bestOptionId':'multipart'},
        'before':unit,'after':after}
