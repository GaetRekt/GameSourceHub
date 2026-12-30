"""Continue public resolution without exporting the human browser's storage."""
import base64
import re
import time
from types import SimpleNamespace
from urllib.parse import urlsplit
import requests


def _zovo(session):
    """The Zovo page's single public Visit step, read from redirect headers only."""
    from app.services.zovo import ZovoBrowser
    from app.services.zovo_public_step import public_visit_url,follow_public_visit
    from app.services.download_resolution import _zovo_allowed_url
    from app.services.zovo import parse_allowed_hosts
    step=public_visit_url(session.url,ZovoBrowser._body_state(session.driver) or {})
    if not step:return []
    allowed=parse_allowed_hosts(None)
    with requests.Session() as public:
        public.trust_env=False
        destination=follow_public_visit(public,session.url,step,lambda value:_zovo_allowed_url(value,allowed),
            user_agent='GameSourceHub public continuation',timeout=6)
    return [destination] if destination else []


def _filecrypt(session,page_url=None):
    from app.services import link_containers as containers
    from app.services.human_challenge import ChallengeError
    page_url=page_url or session.url
    html=session.driver.page_source
    # Never use the permissive HTML-URL fallback: ad URLs are not container files.
    if not containers._extract_filecrypt_dlc_id(html):return []
    origin=urlsplit(page_url)
    class BrowserMetadata:
        def get(self,url,**kwargs):
            if url==page_url:return SimpleNamespace(status_code=200,text=html,content=html.encode())
            p=urlsplit(url)
            if ((p.scheme,p.netloc)!=(origin.scheme,origin.netloc)
                    or not re.fullmatch(r'/DLC/[A-Za-z0-9_-]{1,128}\.dlc',p.path)
                    or p.query or p.fragment):raise ValueError('human_metadata_target_rejected')
            data=session.driver.execute_async_script('''
                const url=arguments[0],done=arguments[arguments.length-1];
                fetch(url,{credentials:'same-origin',redirect:'error'}).then(async r=>{
                  const reader=r.body.getReader();let chunks=[],size=0;
                  while(true){const {done:ended,value}=await reader.read();if(ended)break;
                    size+=value.length;if(size>2097152){await reader.cancel();throw Error('budget');}chunks.push(value);}
                  let text='';for(const chunk of chunks)for(const b of chunk)text+=String.fromCharCode(b);
                  done({status:r.status,data:btoa(text)});
                }).catch(()=>done({status:502}));''',url)
            body=base64.b64decode(data.get('data',''),validate=True)
            if len(body)>2*1024**2:raise ChallengeError('human_metadata_budget')
            return SimpleNamespace(status_code=data['status'],content=body,text=body.decode('utf-8','replace'))
        def post(self,url,**kwargs):
            # These existing decrypt services receive the DLC only, never the
            # browser session, page HTML or authentication/profile material.
            if url not in {containers.FILECRYPT_PRIMARY_ENDPOINT,containers.FILECRYPT_DCRYPT_UPLOAD,containers.FILECRYPT_DCRYPT_PASTE}:
                raise ValueError('human_decrypt_target_rejected')
            from app.services.download_resolution import _probe_target_allowed
            if not _probe_target_allowed(url):raise ValueError('human_decrypt_target_rejected')
            kwargs['allow_redirects']=False;kwargs['timeout']=(3,5)
            with requests.Session() as public:
                public.trust_env=False
                with public.post(url,stream=True,**kwargs) as response:
                    body=b''
                    for chunk in response.iter_content(16384):
                        body+=chunk
                        if len(body)>2*1024**2:raise ValueError('human_decrypt_budget')
                    result=requests.Response();result.status_code=response.status_code
                    result._content=body;result.headers=response.headers.copy();return result
    result=containers.resolve_filecrypt(page_url,session=BrowserMetadata(),timeout=5,
        user_agent='GameSourceHub human continuation',max_depth=0)
    return result.get('urls',[])


def resume(session):
    from app.services.human_challenge import _accepted,_context,ChallengeError
    from app.services import download_resolution as resolver,link_health as quality
    from app.services.link_containers import is_filecrypt
    from app.services.zovo import ZovoBrowser,is_zovo,destination_allowed,parse_allowed_hosts
    session.check();session.check_origin()
    current,_=_context(session.context)
    if current!=session.url:raise ChallengeError('human_context_changed')
    if not session.had_widget or not _accepted(session.driver):
        return {'state':'interaction_required','downloadReady':False,'requiresNewFrame':True}
    # Completion is attempted only after a human response. A widget token alone
    # does not establish that the provider accepted it or that any file is ready.
    page=str(getattr(session.driver,'current_url','') or '')
    if is_filecrypt(session.url):urls=_filecrypt(session)
    elif is_zovo(session.url) and is_filecrypt(page):
        # The session's browser opened the FileCrypt container behind the Zovo step.
        urls=_filecrypt(session,page)
    elif is_zovo(session.url):
        urls=[u for u in ZovoBrowser._candidate_urls(session.driver)
              if destination_allowed(u,parse_allowed_hosts(None))] or _zovo(session)
    else:raise ChallengeError('human_source_unsupported',422)
    urls=list(dict.fromkeys(urls))
    if not urls:return {'state':'continuation_not_ready','downloadReady':False,'requiresNewFrame':True}
    if len(urls)>8:
        session.close();return {'state':'incomplete_listing','downloadReady':False,'fullMethodRepreflightRequired':True}
    targets=[];deadline=time.monotonic()+18
    with requests.Session() as public:
        public.trust_env=False
        for url in urls:
            session.check()
            if quality.blocked([url]) or not resolver._probe_target_allowed(url):continue
            targets.append(resolver._target(public,url,container_url=session.url,
                user_agent='GameSourceHub public continuation',probe=True,deadline=deadline))
    observed=resolver._decorate_runtime_result({"targets":targets})
    quality.observe_resolver("",observed)
    rejected=quality.blocked([u for target in targets for u in (target.get("url"),target.get("final_url"))])
    targets=[target for target in targets if not any(target.get(field) in rejected for field in ("url","final_url"))]
    # A catalogue change during probes cannot leave usable target URLs behind.
    current,_=_context(session.context)
    session.check()
    if current!=session.url:raise ChallengeError('human_context_changed')
    ready=bool(targets) and len(targets)==len(urls) and all(t.get('aria2c_ready') for t in targets)
    session.close()
    return {'schema':'gamesourcehub-human-continuation-v1','state':'uri_targets_ready' if ready else 'continuation_not_ready',
        'context':session.context,'targets':targets,'uriTargetsReady':ready,
        'downloadReady':False,'wholeMethodReady':False,'fullMethodRepreflightRequired':True,
        'readinessScope':'exact_selected_uri_targets_only','startsDownload':False,
        'browserSessionExported':False,'browserClosed':True}
