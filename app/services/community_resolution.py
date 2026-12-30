"""Runtime-only source redirects; no source session or temporary URL in exports."""
from urllib.parse import urljoin,urlsplit,unquote,quote,urlencode
import json
import re
import time

CLOUD_MAIL_ORIGIN='https://cloud.mail.ru'
CLOUD_MAIL_MAX_FILES=64
_CLOUD_MAIL_BODY_LIMIT=512*1024
_SIDECAR_RE=re.compile(r'\.(?:md5|sfv|sha1|sha256|sha512|crc|txt|nfo)$',re.I)
_WEBLINK_RE=re.compile(r'[A-Za-z0-9_-]{1,32}/[A-Za-z0-9_-]{1,64}(?:/[^/\x00-\x1f\x7f]{1,255}){0,8}')


def browser_result(source,url,*,reason='hoster_requires_browser',entry_url=None):
    from app.services.download_resolution import SCHEMA,_safe_public_http_url
    if not _safe_public_http_url(url):raise ValueError('URL de navigation non sûre')
    return {'schema':SCHEMA,'source':source,'resolver':'browser','status':'browser_required','interactive_required':True,
        'download_ready':False,'targets':[],'target_count':0,'ready_target_count':0,'all_targets_ready':False,
        'container_url':entry_url or url,'browser_url':url,'reason':reason}


def cloud_mail_weblink(url):
    """The public weblink of a cloud.mail.ru share address (``/public/<a>/<b>[/path]``)."""
    try:p=urlsplit(str(url or ''))
    except ValueError:return None
    if p.scheme!='https' or (p.hostname or '').casefold()!='cloud.mail.ru' or p.port not in (None,443):return None
    if p.username or p.password or p.query or not p.path.startswith('/public/'):return None
    weblink=unquote(p.path[len('/public/'):]).strip('/')
    if len(weblink)>512 or '..' in weblink.split('/') or not _WEBLINK_RE.fullmatch(weblink):return None
    return weblink


def _cloud_mail_json(session,url,headers):
    response=session.get(url,headers=headers,timeout=12,allow_redirects=False,stream=True)
    try:
        if response.status_code!=200:return None
        kind=next((str(v) for k,v in dict(response.headers or {}).items() if str(k).casefold()=='content-type'),'')
        if 'json' not in kind.casefold():return None
        body=b''
        chunks=response.iter_content(65536) if hasattr(response,'iter_content') else [response.content or b'']
        for chunk in chunks:
            body+=chunk or b''
            if len(body)>_CLOUD_MAIL_BODY_LIMIT:return None
    finally:response.close()
    try:return json.loads(body)
    except ValueError:return None


def cloud_mail_public(session,share_url,*,user_agent):
    """List a public cloud.mail.ru share through the site's own anonymous JSON API and build
    the public download address of each file (the same addresses its web page uses).

    Only a complete listing of files is returned: a share with sub-folders, more files than
    announced or more than ``CLOUD_MAIL_MAX_FILES`` stays a browser step. Nothing is
    downloaded here and the host's own file hash (not a SHA) is not published."""
    weblink=cloud_mail_weblink(share_url)
    if not weblink:return None
    headers={'User-Agent':user_agent,'Accept':'application/json','Referer':CLOUD_MAIL_ORIGIN+'/public/'+quote(weblink,safe='/')}
    data=_cloud_mail_json(session,CLOUD_MAIL_ORIGIN+'/api/v4/public/list?'+urlencode({'weblink':weblink}),headers)
    if not isinstance(data,dict):return None
    if data.get('kind')=='file' and data.get('weblink')==weblink:rows=[data]
    elif data.get('kind')=='folder':
        rows=data.get('list');count=data.get('count') or {}
        if (not isinstance(rows,list) or not isinstance(count,dict) or count.get('folders')!=0
                or count.get('files')!=len(rows) or not 0<len(rows)<=CLOUD_MAIL_MAX_FILES):return None
    else:return None
    files=[]
    for row in rows:
        if not isinstance(row,dict):return None
        name=row.get('name');link=row.get('weblink')
        if (row.get('kind')!='file' or not isinstance(name,str) or not isinstance(link,str)
                or '/' in name or link not in (weblink,weblink+'/'+name)):return None
        size=row.get('size')
        files.append({'name':name,'weblink':link,'size':size if isinstance(size,int) and size>=0 else None})
    dispatcher=_cloud_mail_json(session,CLOUD_MAIL_ORIGIN+'/api/v2/dispatcher',headers)
    try:base=str(dispatcher['body']['weblink_get'][0]['url'])
    except (KeyError,IndexError,TypeError):return None
    b=urlsplit(base)
    if b.scheme!='https' or not (b.hostname or '').casefold().endswith('.cloud.mail.ru') or b.query or b.fragment:return None
    for row in files:row['url']=base.rstrip('/')+'/'+quote(row.pop('weblink'),safe='/')
    return {'weblink':weblink,'files':files,'listing_complete':True}


def resolve_cloud_mail(payload,opened,share_url,*,source,user_agent,entry_url=None):
    """Public cloud.mail.ru share → probed file targets, or the browser step when the listing
    cannot be read completely."""
    from app.services import download_resolution as dr
    session=dr._open_session(opened)
    listing=cloud_mail_public(session,share_url,user_agent=user_agent)
    if not listing:
        return browser_result(source,share_url,reason='cloud_mail_public_listing_requires_browser',entry_url=entry_url)
    probe=payload.get('probe',True) is not False
    deadline=time.monotonic()+dr._PROBE_BUDGET_SECONDS
    # Payload files first, checksum sidecars (".md5", ".sfv"...) last: the primary target
    # of the answer is then the game file, never its checksum.
    files=sorted(listing['files'],key=lambda f:bool(_SIDECAR_RE.search(f['name'])))
    targets=[]
    for known in files:
        if not dr._safe_public_http_url(known['url']):continue
        target=dr._target(session,known['url'],container_url=share_url,user_agent=user_agent,probe=probe,deadline=deadline)
        target.setdefault('filename',known['name'])
        target['listed_name']=known['name']
        if known['size'] is not None:target['declared_size']=known['size'];target['declared_size_source']='cloud_mail_listing'
        targets.append(target)
    ready=[t for t in targets if t.get('aria2c_ready')]
    complete=len(targets)==len(listing['files'])
    result={'schema':dr.SCHEMA,'source':source,'resolver':'cloud_mail','strategy':'public_share_listing',
        'status':'ready' if ready and len(ready)==len(targets) and complete else 'resolved_not_direct',
        'container_url':entry_url or share_url,'share_url':share_url,
        'download_ready':bool(ready) and len(ready)==len(targets) and complete,
        'targets':targets,'target_count':len(targets),'ready_target_count':len(ready),
        'all_targets_ready':bool(targets) and len(ready)==len(targets) and complete,
        'listing_complete':complete,'listed_file_count':len(listing['files'])}
    primary=ready[0] if ready else (targets[0] if targets else None)
    if primary:
        for key in ('final_url','filename','headers','cookies','expires_at','aria2c_ready','download_engine','aria2c','download_request'):
            result[key]=primary.get(key)
    return result


def resolve_browser_share(payload,opened,*,source,url):
    """A community share page chosen by a client: a public cloud.mail.ru share is listed and
    probed; anything else stays the browser step it was."""
    from app.services import download_resolution as dr
    if cloud_mail_weblink(url):
        agent=dr._clean_header_value(payload.get('user_agent'),dr._DEFAULT_UA,limit=512)
        return resolve_cloud_mail(payload,opened,url,source=source,user_agent=agent)
    return browser_result(source,url)


def resolve_appnetica(payload,opened):
    from app.services import download_resolution as dr
    from app import db
    url=str(payload.get('url') or payload.get('container_url') or '')
    p=urlsplit(url)
    if p.hostname!='appnetica.com' or not re.fullmatch(r'/file/[A-Za-z0-9_-]+/?',p.path) or not dr._safe_public_http_url(url):raise ValueError('URL fichier Appnetica attendue')
    config=db.get_source_config('appnetica').get('config') or {}
    agent=dr._clean_header_value(config.get('user_agent'),dr._DEFAULT_UA,limit=512)
    headers={'User-Agent':agent,'Referer':'https://appnetica.com/'}
    from app.plugins.community_cookies import source_cookie_header
    cookie=source_cookie_header(config.get('cookie_header'),url)
    if cookie:headers['Cookie']=cookie
    session=dr._open_session(opened)
    response=session.get(url,headers=headers,timeout=20,stream=True,allow_redirects=False)
    try:
        status=response.status_code
        if status in {401,403}:return browser_result('appnetica',url,reason='source_authentication_required')
        found={str(k).casefold():str(v) for k,v in dict(response.headers or {}).items()}
        if status in {301,302,303,307,308}:
            if not found.get('location'):return browser_result('appnetica',url,reason='source_interactive_page')
            target=urljoin(url,found['location'])
            if not dr._safe_public_http_url(target):raise ValueError('Destination Appnetica non sûre')
        else:
            response.raise_for_status()
            # Never read payload bytes to learn the destination.
            kind=found.get('content-type','').lower()
            if 'html' in kind:return browser_result('appnetica',url,reason='source_interactive_page')
            target=url
    finally:response.close()
    if target!=url and (dr.download_hoster_page_type(target) or dr.is_filecrypt(target)):
        child=dict(payload,source='appnetica',url=target);child.pop('resolver',None);child.pop('mode',None)
        result=dr._resolve_download(child,opened);result['source_container_url']=url
        return result
    if (urlsplit(target).hostname or '').casefold()=='cloud.mail.ru':
        result=resolve_cloud_mail(payload,opened,target,source='appnetica',user_agent=agent,entry_url=url)
        result['source_container_url']=url
        return result
    if target==url:
        # The Appnetica address itself answers with a file: probe it here. Handing it back
        # to the general resolver would route it to this function again.
        target_row=dr._target(session,url,container_url='https://appnetica.com/',user_agent=agent,
            probe=payload.get('probe',True) is not False,deadline=time.monotonic()+dr._PROBE_BUDGET_SECONDS)
        ready=bool(target_row.get('aria2c_ready'))
        result={'schema':dr.SCHEMA,'source':'appnetica','resolver':'aria2','strategy':'aria2_probe','container_url':url,
            'status':'ready' if ready else 'not_ready','download_ready':ready,'targets':[target_row],'target_count':1,
            'ready_target_count':int(ready),'all_targets_ready':ready,'source_container_url':url}
        for key in ('final_url','filename','headers','cookies','expires_at','aria2c_ready','download_engine','aria2c','download_request'):
            result[key]=target_row.get(key)
        return result
    if re.search(r'\.(?:zip|rar|7z|exe|bin|sh|torrent)(?:$|[?#])',target,re.I):
        child=dict(payload,source='appnetica',url=target,mode='direct');child.pop('resolver',None)
        result=dr._resolve_download(child,opened);result['source_container_url']=url
        return result
    return browser_result('appnetica',target,entry_url=url)
