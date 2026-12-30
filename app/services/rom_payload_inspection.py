"""Explicit bounded HTTP magic / ZIP-directory inspection, never payload certification."""
from datetime import datetime,timezone
import copy,hashlib,io,json,os,re,threading,time,zipfile
from pathlib import PurePosixPath
from urllib.parse import urlsplit,urljoin
import requests

_SLOTS=threading.BoundedSemaphore(2)
_CACHE={};_LOCK=threading.Lock();TTL=300
MAX_BYTES=4096+2*65536
# 0.1.366 (ROMDeck GSH-ROM-20261122-87): RomsPedia takes more than 10 s for its TLS
# handshake alone (19.6 s measured for « Mario Strikers Battle League.rar », first byte at
# 37.8 s) and up to 25 s per byte range; the former 3 s connect, 5 s read and 18 s
# budget always expired there. A successful inspection is also kept for 7 days on disk.
CONNECT_TIMEOUT=45
READ_TIMEOUT=60
BUDGET_SECONDS=120
KEPT_SECONDS=7*86400
KEPT_MAX=5000
_KEPT_KINDS={'html_response','zip_directory','7z_directory','unsafe_archive_directory','7z_archive','rar_archive'}


def _key(artifact):return (artifact.get('artifact_id'),hashlib.sha256((artifact.get('url') or '').encode()).hexdigest())


def _kept_path():
    from app.paths import state_root
    return state_root()/'data/identity/rom/payload-inspections.json'


# 0.1.380: the ROM snapshot build asks for 375 000 artifacts; each call re-read and decoded
# this file (80 s of a 216 s build). Keep the decoded file until it changes on disk.
_KEPT_MEMO={'stamp':None,'data':{}}


def _kept_load():
    path=_kept_path()
    try:
        st=path.stat();stamp=(str(path),st.st_mtime_ns,st.st_size)
    except OSError:
        return {}
    if _KEPT_MEMO['stamp']==stamp:return _KEPT_MEMO['data']
    try:data=json.loads(path.read_text())
    except (OSError,ValueError):return {}
    if not isinstance(data,dict):return {}
    _KEPT_MEMO.update(stamp=stamp,data=data)
    return data


def _kept_store(artifact,result):
    path=_kept_path();key='|'.join(str(x) for x in _key(artifact))
    with _LOCK:
        data=dict(_kept_load());data[key]={'checkedAt':time.time(),'result':result}
        if len(data)>KEPT_MAX:
            for old in sorted(data,key=lambda k:data[k].get('checkedAt',0))[:len(data)-KEPT_MAX]:data.pop(old,None)
        path.parent.mkdir(parents=True,exist_ok=True);tmp=path.with_suffix('.tmp')
        tmp.write_text(json.dumps(data,ensure_ascii=False,separators=(',',':')));os.replace(tmp,path)


def cached_observation(artifact):
    with _LOCK:
        value=_CACHE.get(_key(artifact))
        if value and time.monotonic()-value[0]<TTL:return copy.deepcopy(value[1])
    kept=_kept_load().get('|'.join(str(x) for x in _key(artifact)))
    if isinstance(kept,dict) and time.time()-float(kept.get('checkedAt') or 0)<KEPT_SECONDS and isinstance(kept.get('result'),dict):
        result=copy.deepcopy(kept['result']);result['keptObservation']=True
        return result
    return None


def classify(prefix,content_type,tail=None):
    """No decompression: only magic and bounded central-directory entries."""
    magic=prefix.lstrip(b'\xef\xbb\xbf \t\r\n').lower()
    if magic.startswith((b'<!doctype html',b'<html',b'<head',b'<body')) or 'html' in content_type.casefold():
        flags={}
        from app.services.hoster_flows import active_challenge
        # Cloudflare's passive /cdn-cgi/challenge-platform/scripts/ beacon is not a check.
        if active_challenge(magic.decode('utf-8','replace')) or b'verify you are human' in magic:flags['challenge']=True
        if any(marker in magic for marker in (b'type="password"',b"type='password'",b'sign in to download',b'log in to download')):flags['authenticationRequired']=True
        if any(marker in magic for marker in (b'temporarily unavailable',b'please try again later',b'503 service unavailable',b'502 bad gateway')):flags['transientFailure']=True
        return {'kind':'html_response','payloadVerified':False,**flags}
    if prefix.startswith((b'PK\x03\x04',b'PK\x05\x06',b'PK\x07\x08')):
        if tail is None:return {'kind':'zip_directory_unavailable','payloadVerified':False}
        try:
            with zipfile.ZipFile(io.BytesIO(tail)) as archive:
                entries=archive.infolist()
                if len(entries)>4096:raise ValueError('archive_member_budget')
                for item in entries:
                    path=item.filename
                    if (not path or '\\' in path or ':' in path or path.startswith('/')
                        or any(x in ('.','..') for x in path.rstrip('/').split('/'))
                        or any(ord(c)<32 for c in path) or len(path)>1024
                        or (item.external_attr>>16)&0o170000==0o120000):
                        return {'kind':'unsafe_archive_directory','payloadVerified':False}
                files=[i for i in entries if not i.is_dir()]
                return {'kind':'zip_directory','memberCount':len(files),
                        'memberExtensions':sorted({PurePosixPath(i.filename).suffix.casefold() for i in files}),
                        'members':[{'name':i.filename,'size':i.file_size,'crc':'%08x'%i.CRC} for i in files[:512]],
                        'membersTruncated':len(files)>512,'payloadVerified':False}
        except (ValueError,OSError,zipfile.BadZipFile):
            return {'kind':'zip_directory_unavailable','payloadVerified':False}
    for magic,version in ((b'Rar!\x1a\x07\x00',4),(b'Rar!\x1a\x07\x01\x00',5)):
        if prefix.startswith(magic):
            return {'kind':'rar_archive','formatVersion':version,'memberExtensions':None,
                    'memberInspectionRequired':True,'payloadVerified':False}
    if prefix[1:10]==b'ATARI7800':return {'kind':'atari7800_rom','headered':True,'payloadVerified':False}
    if prefix.startswith(b'7z\xbc\xaf\x27\x1c'):return {'kind':'7z_archive','memberExtensions':None,
        'memberInspectionRequired':True,'payloadVerified':False}
    return {'kind':'unrecognized_format','payloadVerified':False}


_FAILURE_REASONS={'inspection_timeout':'timeout','inspection_http_unavailable':'http_unavailable',
    'inspection_range_unavailable':'range_unsupported','inspection_encoded_response':'encoded_response',
    'inspection_resource_changed':'resource_changed','inspection_redirect_limit':'redirect_limit',
    'inspection_target_rejected':'target_rejected'}


def inspect(artifact):
    """0.1.328 (ROMDeck GSH-ROM-70): every answer states startsPayloadDownload=false."""
    result=_inspect(artifact)
    result.setdefault('startsPayloadDownload',False)
    return result


# 0.1.385 (ROMDeck GSH-ROM-20261122-90): an inspection of a slow host (RomsPedia, 20-25 s
# measured for « Street Fighter Alpha 3 Max (USA).zip ») outlived the client's request and
# was redone from scratch at every call. The client route now answers from the kept result
# when there is one; otherwise it runs the inspection in the background, waits a little and
# says « in progress » with a retry delay. The finished answer is handed to the next call.
ROUTE_WAIT_SECONDS=max(0.0,min(float(os.getenv('GSH_INSPECTION_ROUTE_WAIT_SECONDS','8')),60.0))
PENDING_RETRY_AFTER=10
PENDING_KEEP_SECONDS=600
_PENDING={};_PENDING_LOCK=threading.Lock();_PENDING_MAX=512


def _pending_answer():
    return {'kind':'inspection_pending','reason':'inspection_in_progress','retryable':True,
            'retryAfterSeconds':PENDING_RETRY_AFTER,'payloadVerified':False,'metadataBytesRead':0,
            'startsPayloadDownload':False}


def inspect_for_client(artifact,wait=None):
    """Kept observation, else the background inspection's answer, else « in progress »."""
    kept=cached_observation(artifact)
    if kept is not None:
        kept.setdefault('startsPayloadDownload',False)
        return kept
    key=_key(artifact);now=time.monotonic()
    with _PENDING_LOCK:
        entry=_PENDING.get(key)
        if entry is not None and entry['done'].is_set() and now-entry['finishedAt']>PENDING_KEEP_SECONDS:
            _PENDING.pop(key,None);entry=None
        if entry is None:
            if len(_PENDING)>=_PENDING_MAX:
                for old in [k for k,v in _PENDING.items() if v['done'].is_set()][:len(_PENDING)-_PENDING_MAX+1]:
                    _PENDING.pop(old,None)
            entry={'done':threading.Event(),'result':None,'finishedAt':0.0}
            _PENDING[key]=entry
            def run(entry=entry,target=dict(artifact)):
                try:entry['result']=inspect(target)
                except Exception:
                    entry['result']={'kind':'inspection_unavailable','reason':'unexpected_response','retryable':True,
                                     'payloadVerified':False,'metadataBytesRead':0,'startsPayloadDownload':False}
                finally:
                    entry['finishedAt']=time.monotonic();entry['done'].set()
            threading.Thread(target=run,name='rom-inspection',daemon=True).start()
    if entry['done'].wait(ROUTE_WAIT_SECONDS if wait is None else wait):
        result=copy.deepcopy(entry['result'])
        if result.get('kind') in {'inspection_busy','inspection_unavailable'}:
            # A failure is reported once; the next call tries again.
            with _PENDING_LOCK:
                if _PENDING.get(key) is entry:_PENDING.pop(key,None)
        return result
    return _pending_answer()


def _failure_reason(exc):
    if isinstance(exc,requests.Timeout):return 'timeout'
    if isinstance(exc,requests.ConnectionError):return 'connection_failed'
    if isinstance(exc,ValueError):return _FAILURE_REASONS.get(str(exc),'unexpected_response')
    return 'network_error'


def _inspect(artifact):
    from app.services.download_resolution import _probe_target_allowed
    if artifact.get('direct') is False or artifact.get('requires_resolution') is True:
        return {'kind':'inspection_unavailable','reason':'container_requires_resolution','requiresResolution':True,
                'retryable':False,'payloadVerified':False,'metadataBytesRead':0,'startsPayloadDownload':False}
    if not _SLOTS.acquire(blocking=False):return {'kind':'inspection_busy','reason':'inspection_capacity','retryable':True,'payloadVerified':False}
    read=0
    try:
        url=artifact['url'];origin=urlsplit(url)
        if origin.scheme!='https' or origin.port not in (None,443):
            return {'kind':'inspection_target_rejected','payloadVerified':False}
        started=time.monotonic();read=0
        with requests.Session() as session:
            session.trust_env=False
            def fetch(target,byte_range,budget,expected_range=None):
                nonlocal read
                for _ in range(4):
                    p=urlsplit(target)
                    if (p.scheme,p.hostname,p.port or 443)!=(origin.scheme,origin.hostname,origin.port or 443) or not _probe_target_allowed(target):
                        raise ValueError('inspection_target_rejected')
                    if time.monotonic()-started>BUDGET_SECONDS:raise ValueError('inspection_timeout')
                    session.cookies.clear()
                    with session.get(target,headers={'Range':byte_range,'Accept-Encoding':'identity','User-Agent':'GameSourceHub ROM metadata'},timeout=(CONNECT_TIMEOUT,READ_TIMEOUT),stream=True,allow_redirects=False) as response:
                        if response.status_code in (301,302,303,307,308):
                            target=urljoin(target,response.headers.get('Location',''));continue
                        if response.status_code in (404,410):
                            from app.services.link_health import record
                            record(target,'http_not_found',source=artifact.get('source',''),kind='rom' if artifact.get('direct') is True else 'pc')
                        if response.status_code not in (200,206):raise ValueError('inspection_http_unavailable')
                        if response.headers.get('Content-Encoding','identity') not in ('','identity'):raise ValueError('inspection_encoded_response')
                        if expected_range is not None:
                            content_range=response.headers.get('Content-Range','')
                            match=re.fullmatch(r'bytes ([0-9]+)-([0-9]+)/([0-9]+)',content_range)
                            if (response.status_code!=206 or not match or
                                (int(match[1]),int(match[2]))!=expected_range or int(match[3])<=int(match[2])):
                                raise ValueError('inspection_range_unavailable')
                        chunks=[]
                        # Check the deadline even against a trickling response.
                        for _ in range(budget):
                            if time.monotonic()-started>BUDGET_SECONDS:raise ValueError('inspection_timeout')
                            chunk=response.raw.read(1,decode_content=False)
                            if not chunk:break
                            chunks.append(chunk)
                        data=b''.join(chunks);read+=len(data)
                        return target,data,response.headers.get('Content-Type','')[:128],response.status_code,response.headers.get('ETag'),response.headers.get('Last-Modified')
                raise ValueError('inspection_redirect_limit')
            target,prefix,mime,status,etag,modified=fetch(url,'bytes=0-4095',4096)
            result=classify(prefix,mime)
            if result['kind']=='zip_directory_unavailable':
                _,tail,tail_mime,tail_status,tail_etag,tail_modified=fetch(target,'bytes=-65536',65536)
                if (etag and tail_etag and etag!=tail_etag) or (modified and tail_modified and modified!=tail_modified):
                    raise ValueError('inspection_resource_changed')
                # A server ignoring Range might return only a prefix. Never fetch
                # the rest of a game or pretend its directory was inspected.
                result=classify(prefix,mime,tail)
            if result['kind']=='7z_archive':
                from app.services.rom_sevenzip import header_window,directory
                result['directoryInspection']='unavailable'
                try:
                    start,end,position,checksum=header_window(prefix)
                    if end<=len(prefix):window=prefix[start:end]
                    else:
                        _,window,_,_,next_etag,next_modified=fetch(target,
                            f'bytes={start}-{end-1}',end-start,expected_range=(start,end-1))
                        if (etag and next_etag!=etag) or (modified and next_modified!=modified):
                            raise ValueError('inspection_resource_changed')
                    result=directory(prefix,window,start,end,position,checksum)
                except (ValueError,OSError,requests.RequestException):pass
            result.update(contentType=mime,status=status,observedAt=datetime.now(timezone.utc).isoformat(timespec='seconds'),
                          metadataBytesRead=read,maxMetadataBytes=MAX_BYTES,evidence='bounded_http_magic_and_directory',
                          inspectionScope='http_magic_only' if result['kind'] in {'rar_archive','7z_archive'} else 'http_magic_and_7z_directory_only' if result['kind']=='7z_directory' else 'http_magic_and_zip_central_directory_only',startsPayloadDownload=False)
        from app.services.link_health import observe_inspection
        observe_inspection(artifact,result)
        if result['kind'] in _KEPT_KINDS:
            with _LOCK:
                if len(_CACHE)>=256:_CACHE.pop(next(iter(_CACHE)))
                _CACHE[_key(artifact)]=(time.monotonic(),copy.deepcopy(result))
            try:_kept_store(artifact,result)
            except OSError:pass
        return result
    except (requests.RequestException,OSError,ValueError) as exc:
        reason=_failure_reason(exc)
        return {'kind':'inspection_unavailable','reason':reason,'retryable':reason!='target_rejected','payloadVerified':False,
                'metadataBytesRead':read,'host':urlsplit(str(artifact.get('url') or '')).hostname}
    finally:_SLOTS.release()
