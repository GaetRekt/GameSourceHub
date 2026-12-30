"""Delayed, bounded RetroBIOS metadata maintenance; browsing stays offline."""
import json,os,threading
import requests
from app.services import rom_system_assets as system
from app.services.bios_metadata_sources import RETRO_API,envelope
_STOP=threading.Event()
_THREAD=None
_START_LOCK=threading.Lock()


def check_once():
    snapshot=system._snapshot(system._source('retrobios'))
    headers={'Accept':'application/json','User-Agent':'GameSourceHub system metadata updater'}
    etag=snapshot.get('metadataCatalogEtag')
    if isinstance(etag,str) and len(etag)<=256 and not any(ord(c)<32 or ord(c)==127 for c in etag):headers['If-None-Match']=etag
    with requests.Session() as session:
        session.trust_env=False
        with session.get(RETRO_API+'catalog.json',headers=headers,timeout=(4,10),stream=True,allow_redirects=False) as r:
            if r.status_code==304:
                if not etag:raise ValueError('unexpected metadata 304')
                commit=snapshot.get('metadataRevision');new_etag=etag
            else:
                r.raise_for_status()
                if r.status_code!=200:raise ValueError('unexpected metadata response')
                chunks=[];size=0
                for part in r.iter_content(16384):
                    size+=len(part)
                    if size>256*1024:raise ValueError('metadata catalog too large')
                    chunks.append(part)
                _,commit=envelope(json.loads(b''.join(chunks)),'catalog')
                new_etag=r.headers.get('ETag')
    changed=commit!=snapshot.get('metadataRevision')
    if changed:
        system.refresh('retrobios')
    if not system._LOCK.acquire(blocking=False):return {'status':'busy','changed':False}
    try:
        current=system._snapshot(system._source('retrobios'))
        # Another manual refresh may have completed; never downgrade it.
        if current.get('metadataRevision')!=commit:return {'status':'generation_changed','changed':changed}
        current['checkedAt']=system._now()
        if isinstance(new_etag,str) and 0<len(new_etag)<=256 and not any(ord(c)<32 or ord(c)==127 for c in new_etag):current['metadataCatalogEtag']=new_etag
        system._write_snapshot('retrobios',current)
    finally:system._LOCK.release()
    return {'status':'updated' if changed else 'unchanged','changed':changed}


def _run():
    # No startup network/write burst, including during deployment health checks.
    if _STOP.wait(600):return
    while not _STOP.is_set():
        try:check_once()
        except (requests.RequestException,OSError,ValueError,TypeError,KeyError,RuntimeError):
            pass  # Keep the complete last-valid snapshot; retry at the next interval.
        if _STOP.wait(6*3600):return


def start():
    global _THREAD
    if os.getenv('GSH_SYSTEM_METADATA_BACKGROUND','1').casefold() in {'0','false','off','no'}:return
    with _START_LOCK:
        if _THREAD and _THREAD.is_alive():return
        _STOP.clear();_THREAD=threading.Thread(target=_run,name='gsh-system-metadata',daemon=True);_THREAD.start()


def stop():
    _STOP.set()
