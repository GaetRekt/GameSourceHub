"""Bounded opt-in rechecks and coalesced normal catalogue publication."""
from contextlib import closing
import threading
import time
from app import db
from app.services import link_health as health
from app.services.job_activity import any_active_job

_STOP=threading.Event();_THREAD=None;_LOCK=threading.Lock();_RUNNING=False;_PUBLISH=None
_LAST=0.;_LAST_PUBLISH=0.;_LAST_ERROR=None;_LAST_REPORTS=0.;_LAST_REFRESH=None;_LAST_REBUILD=None
# Rebuild found necessary by a refresh but refused by admission: retried at the next tick
# without a new refresh job (0.1.445 integration of the link refresh and admission).
_PENDING_REBUILD=None
# 0.1.445: a rebuild that left the same files stale under the same links is not repeated
# before this delay (a rebuild of the same inputs gives the same files).
_REBUILD_BACKOFF=6*3600
RECHECK_EVERY=3600;REPORTS_EVERY=600;PUBLISH_EVERY=300  # seconds (0.1.445: named for the console)


def busy():
    from app.services.publish_jobs import _LOCK as publish_lock,_active_job
    with publish_lock:publishing=_active_job()
    return _RUNNING or bool(publishing)



def recheck(limit=2):
    global _RUNNING,_LAST_ERROR
    if not _LOCK.acquire(blocking=False):raise RuntimeError('link_health_busy')
    _RUNNING=True;job=None;count=0
    try:
        if any_active_job(100):raise RuntimeError('jobs_busy')
        if not health.path().exists():return {'checked':0}
        with closing(health._write()) as con:
            # 0.1.445: a hard exclusion still in force comes first, so it is renewed before it
            # lapses (a lapse then a new 404 counted as a new exclusion: a new revision).
            hard=sorted(health.HARD_REASONS);marks=','.join('?'*len(hard));now=time.time()
            rows=con.execute(f"SELECT hash,url,source,kind FROM links WHERE state IN ('blocked','delegated') AND next_check<=? "
                             f"ORDER BY (state='blocked' AND reason IN ({marks}) AND until_ts>?) DESC,next_check LIMIT ?",
                             (now,*hard,now,max(1,min(limit,10)))).fetchall()
        if not rows:return {'checked':0}
        job=db.create_job('link-health','recheck',origin='automation')
        from app.services.download_resolution import resolve_download
        from app.services.rom_payload_inspection import inspect
        token=health.RECHECK.set(True)
        try:
            for digest,url,source,kind in rows:
                if _STOP.is_set():break
                started=time.time()
                try:
                    if kind=='rom':inspect({'url':url,'artifact_id':digest,'source':source,'direct':True})
                    else:resolve_download({'url':url,'source':source,'probe':True})
                except Exception:pass  # No remote URL/token/exception string enters logs.
                finally:
                    with closing(health._write()) as con:
                        # Keep a later date set by record() for a renewed hard exclusion.
                        con.execute('UPDATE links SET next_check=MAX(next_check,?) WHERE hash=?',(_next_check(con,digest,started),digest));con.commit()
                count+=1
            db.finish_job(job,'success',{'checked':count});db.add_log(job,f'Link health: {count} contrôle(s) borné(s), aucune URL dans le journal.')
        finally:health.RECHECK.reset(token)
        _LAST_ERROR=None
        return {'checked':count,'jobId':job}
    except Exception:
        if job:db.finish_job(job,'failed',{'code':'link_health_failed'})
        raise
    finally:_RUNNING=False;_LOCK.release()


def _next_check(con,digest,started):
    """0.1.448: the next recheck of a row after an inconclusive check, with a growing delay.

    Until then every check that saw nothing (timeout, rate limit, challenge) put the row back
    one hour later, forever: a few links behind a protection took the two hourly rechecks and
    the others waited. The delay doubles up to one day, and for an exclusion in force never
    goes past four hours before it lapses (a lapse then a new failure counts as a new
    exclusion). A row that ``record`` scheduled later keeps its date."""
    now=time.time()
    row=con.execute('SELECT state,until_ts,reason,checked,next_check FROM links WHERE hash=?',(digest,)).fetchone()
    if not row:return now+3600
    # The check recorded an observation: record() already chose the date.
    if (row[3] or 0)>=started:return now+3600
    cap=86400.
    if row[0]=='blocked' and row[2] in health.HARD_REASONS and (row[1] or 0)>now:
        cap=min(health._hard_recheck_delay(row[2]),row[1]-now-4*3600)
    return now+health._backoff(row,cap)


def process_reports(limit=2):
    """0.1.403: check due dead-link reports, one bounded job, never next to another job."""
    global _RUNNING,_LAST_ERROR
    if not _LOCK.acquire(blocking=False):raise RuntimeError('link_health_busy')
    _RUNNING=True;job=None
    try:
        if any_active_job(100):raise RuntimeError('jobs_busy')
        from app.services import link_reports
        if not link_reports.summary()['pending']:return {'checked':0}
        job=db.create_job('link-health','reports',origin='automation')
        result=link_reports.process(limit)
        db.finish_job(job,'success',result)
        db.add_log(job,'Liens signalés morts : '+', '.join(f'{k} {v}' for k,v in result.items())+' ; aucune URL dans le journal.')
        _LAST_ERROR=None
        return {**result,'jobId':job}
    except Exception:
        if job:db.finish_job(job,'failed',{'code':'link_reports_failed'})
        raise
    finally:_RUNNING=False;_LOCK.release()


def refresh_exports(stale=None):
    """0.1.445: one bounded job that re-filters the stale public exports (link_refresh).

    It replaces the full PC + ROM rebuild that a link change used to start. The result's
    ``rebuild`` names the domains that still need one (missing or outdated twin, ROM link).
    """
    global _RUNNING,_LAST_ERROR
    from app.services import link_refresh
    if not _LOCK.acquire(blocking=False):raise RuntimeError('link_health_busy')
    _RUNNING=True;job=None
    try:
        if any_active_job(100):raise RuntimeError('jobs_busy')
        job=db.create_job(link_refresh.JOB_KIND,'refresh',origin='automation')
        result=link_refresh.refresh(stale=stale)
        summary=link_refresh.summary(result)
        db.finish_job(job,'success',summary)
        db.add_log(job,f"Liens : {summary['refiltered']+summary['unchanged']} export(s) filtré(s) de nouveau, "
                       f"{summary['sources']} source(s) régénérée(s), sans reconstruction complète ; aucune URL dans le journal.")
        if summary['rebuild']:
            db.add_log(job,'Reconstruction encore nécessaire : '+', '.join(summary['rebuild']))
        _LAST_ERROR=None
        return {**result,'jobId':job}
    except Exception:
        if job:db.finish_job(job,'failed',{'code':'link_refresh_failed'})
        raise
    finally:_RUNNING=False;_LOCK.release()


def tick():
    global _LAST,_LAST_PUBLISH,_PUBLISH,_LAST_REPORTS,_LAST_REFRESH,_LAST_REBUILD,_PENDING_REBUILD
    if not health.status()['enabled'] or busy():return
    if any_active_job(100):return
    now=time.monotonic()
    if now-_LAST>=RECHECK_EVERY:
        _LAST=now;recheck(2)
    elif now-_LAST_REPORTS>=REPORTS_EVERY:
        _LAST_REPORTS=now;process_reports(2)
    if _PENDING_REBUILD is None and now-_LAST_PUBLISH<PUBLISH_EVERY:return
    from app.services import link_refresh
    stale=link_refresh.stale_targets()
    if not stale:
        _PENDING_REBUILD=None;return
    # Never repeat a refresh that could not change anything (same files, same links).
    attempt=(tuple(stale),health.revision(),health.exclusion_key())
    if attempt==_LAST_REFRESH:return
    if _LAST_REBUILD is not None and _LAST_REBUILD[0]==attempt and now-_LAST_REBUILD[1]<_REBUILD_BACKOFF:return
    if _PENDING_REBUILD is not None and _PENDING_REBUILD[0]==attempt:
        # The refresh already ran for this state and asked for a rebuild that admission
        # deferred: only the admission is asked again.
        rebuild=set(_PENDING_REBUILD[1])
    else:
        _PENDING_REBUILD=None
        if now-_LAST_PUBLISH<PUBLISH_EVERY:return
        _LAST_PUBLISH=now
        try:outcome=refresh_exports(stale)
        except RuntimeError as exc:
            if str(exc) in {'link_health_busy','jobs_busy'}:return
            outcome={'rebuild':['pc','rom']}
        if outcome.get('deferred') or outcome.get('retry'):return
        rebuild=set(outcome.get('rebuild') or [])
        if not rebuild and not outcome.get('refiltered'):
            # Same bytes (only the marks were renewed) or per-source files: nothing to publish.
            _LAST_REFRESH=attempt if link_refresh.stale_targets() else None
            return
    if rebuild:
        # 0.1.445: a rebuild never starts while a scan, a rebuild or a pending coalesced
        # rebuild runs (admission.py). Tried again at the next tick.
        from app.services import admission
        if not admission.decide('publish').admitted:
            _PENDING_REBUILD=(attempt,frozenset(rebuild));return
    _PENDING_REBUILD=None
    _LAST_PUBLISH=now
    _LAST_REFRESH=None
    if rebuild:_LAST_REBUILD=(attempt,now)
    from app.services.publish_jobs import start_publish_job
    if rebuild>={'pc','rom'}:_PUBLISH=start_publish_job(rebuild=True)['job_id']
    elif rebuild:_PUBLISH=start_publish_job(rebuild=True,rebuild_domains=sorted(rebuild))['job_id']
    else:_PUBLISH=start_publish_job(rebuild=False)['job_id']


def schedule():
    """0.1.445: cadence of the automation for the console (seconds; None before the first run)."""
    now=time.monotonic()
    nxt=lambda last,every:None if not last else max(0,round(every-(now-last)))
    return {'recheckEverySeconds':RECHECK_EVERY,'reportsEverySeconds':REPORTS_EVERY,'publishMinIntervalSeconds':PUBLISH_EVERY,
            'nextRecheckInSeconds':nxt(_LAST,RECHECK_EVERY),'nextReportsInSeconds':nxt(_LAST_REPORTS,REPORTS_EVERY),
            'publishing':bool(_PUBLISH) and _publish_active(_PUBLISH)}


def _publish_active(job_id):
    from app.services.publish_jobs import active_publish_job
    row=active_publish_job()
    return bool(row) and row.get('job_id')==job_id


def start():
    global _THREAD
    if _THREAD and _THREAD.is_alive():return
    _STOP.clear()
    def run():
        global _LAST_ERROR
        if _STOP.wait(120):return
        while not _STOP.is_set():
            try:tick()
            except Exception as exc:_LAST_ERROR=type(exc).__name__[:64]  # No message or remote URL.
            _STOP.wait(60)
    _THREAD=threading.Thread(target=run,name='link-health-automation',daemon=True);_THREAD.start()


def stop():
    _STOP.set()
    if _THREAD:_THREAD.join(85)
