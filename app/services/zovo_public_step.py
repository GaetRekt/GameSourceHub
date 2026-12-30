"""The observed public Visit relay: headers only, no browser click or payload."""
import re
import requests
from curl_cffi.requests.exceptions import RequestException as CurlRequestException, Timeout as CurlTimeout
from urllib.parse import urlsplit,urljoin


def is_public_visit(entry,url):
    try:
        if not isinstance(entry,str) or not isinstance(url,str) or any(ord(c)<33 or ord(c)==127 for c in entry+url):return False
        a,b=urlsplit(entry),urlsplit(url)
        return (a.scheme==b.scheme=='https' and a.hostname in {'zovo.to','www.zovo.to'}
                and a.hostname==b.hostname and a.port in (None,443) and b.port in (None,443)
                and a.username is None and a.password is None and b.username is None and b.password is None
                and not b.query and not b.fragment and len(url)<=2100
                and re.fullmatch(r'/go/[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){0,3}',b.path) is not None
                and 16<=len(b.path[4:])<=2048)
    except (ValueError,TypeError):return False


def public_visit_url(entry,state):
    rows=state.get('buttons') if isinstance(state,dict) else None
    if not isinstance(rows,list) or len(rows)>128:return None
    found=set()
    for row in rows:
        if not isinstance(row,dict) or row.get('tag')!='A' or row.get('visible') is not True:continue
        text=' '.join(str(row.get('text') or '').split()).strip(' »→')
        href=row.get('href')
        if text.casefold()=='visit' and isinstance(href,str) and is_public_visit(entry,href):found.add(href)
    return next(iter(found)) if len(found)==1 else None


DIAGNOSTIC_CODES=('not_attempted','invalid_step','non_redirect_response','missing_location',
                  'invalid_destination','destination_not_allowed','timeout','transport_error','resolved')


def _host(value):
    try:host=(urlsplit(value).hostname or '').casefold().rstrip('.')
    except ValueError:return None
    return host if host and '.' in host and len(host)<=253 and re.fullmatch(r'[a-z0-9.-]+',host) else None


def follow_public_visit(session,entry,step,allow_url,*,user_agent,timeout=6,diagnostic=None):
    # 0.1.403: the host of a destination that is not followed is kept (host only, never the
    # address), so a client can say which site the person will reach instead of « refused ».
    def record(status,http_status=None,host=None):
        if isinstance(diagnostic,dict):
            diagnostic.clear();diagnostic.update(status=status,httpStatus=http_status)
            if host:diagnostic['destinationHost']=host
    record('not_attempted')
    if not is_public_visit(entry,step):record('invalid_step');return None
    try:
        response=session.get(step,headers={'User-Agent':user_agent,'Referer':entry},timeout=timeout,allow_redirects=False,stream=True)
    except (requests.Timeout,CurlTimeout,TimeoutError):record('timeout');return None
    except (requests.RequestException,CurlRequestException) as error:
        record('timeout' if getattr(error,'code',None)==28 else 'transport_error');return None
    try:
        raw_status=int(response.status_code)
        status=raw_status if 100<=raw_status<=599 else None
        if raw_status not in {301,302,303,307,308}:record('non_redirect_response',status);return None
        value=(response.headers or {}).get('Location') or (response.headers or {}).get('location')
        if value is None or value=='':record('missing_location',status);return None
        if not isinstance(value,str) or any(ord(c)<33 or ord(c)==127 for c in value):
            record('invalid_destination',status);return None
        try:
            dest=urljoin(step,value);parsed=urlsplit(dest)
            # 0.1.403: Zovo sends some links to plain-HTTP sites (file-me.top, pikafile.com;
            # neither answers over HTTPS with a valid certificate). GameSourceHub does not
            # follow them, but names the site so a person can open the original link.
            if parsed.scheme=='http' and parsed.port in (None,80) and parsed.username is None and parsed.password is None and _host(dest):
                record('destination_not_allowed',status,_host(dest));return None
            valid=parsed.scheme=='https' and parsed.hostname and parsed.username is None and parsed.password is None
            parsed.port  # Reject malformed ports before handing off to the existing allowlist.
        except ValueError:valid=False
        if not valid:record('invalid_destination',status);return None
        if not allow_url(dest):record('destination_not_allowed',status,_host(dest));return None
        record('resolved',status);return dest
    except (requests.Timeout,CurlTimeout,TimeoutError):record('timeout',status);return None
    finally:response.close()
