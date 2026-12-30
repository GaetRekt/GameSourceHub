"""Private source-session input. Never return raw input in errors or diagnostics."""
from __future__ import annotations
import json,re,time,math
from http.cookies import SimpleCookie,CookieError
from urllib.parse import urlsplit

_NAME=re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")

def source_cookies(value,source_url):
    raw=str(value or '').strip()
    if not raw:return []
    if len(raw)>131072:raise ValueError('Session trop volumineuse')
    host=(urlsplit(source_url).hostname or '').lower()
    if not host:raise ValueError('Domaine source manquant')
    entries=[]
    if raw.startswith(('[','{')):
        try:data=json.loads(raw)
        except (ValueError,TypeError):raise ValueError('Export JSON de cookies invalide') from None
        if isinstance(data,dict) and 'cookies' in data:data=data['cookies']
        if isinstance(data,dict):
            if 'name' in data and 'value' in data:data=[data]
            else:data=[{'name':k,'value':v} for k,v in data.items()]
        if not isinstance(data,list):raise ValueError('Liste ou objet de cookies attendu')
        entries=data
    else:
        if '\r' in raw or '\n' in raw:raise ValueError('En-tête de session sur une seule ligne requis')
        raw=re.sub(r'(?i)^cookie\s*:\s*','',raw)
        parsed=SimpleCookie()
        try:parsed.load(raw)
        except CookieError:raise ValueError('En-tête Cookie invalide') from None
        entries=[{'name':k,'value':v.value,'domain':v['domain'] or host,'path':v['path'] or '/','secure':bool(v['secure'])} for k,v in parsed.items()]
    if len(entries)>256:raise ValueError('Trop de cookies dans cet export')
    out={}
    for entry in entries:
        if not isinstance(entry,dict):raise ValueError('Entrée de cookie invalide')
        domain=str(entry.get('domain') or host).strip().lower();bare=domain.lstrip('.')
        if not bare or '.' not in bare or not (host==bare or host.endswith('.'+bare)):continue
        name=entry.get('name');value=entry.get('value')
        if not isinstance(name,str) or not _NAME.fullmatch(name) or not isinstance(value,str) or any(ord(c)<32 or ord(c)==127 for c in value) or ';' in value:raise ValueError('Nom ou valeur de cookie invalide')
        path=str(entry.get('path') or '/')
        if not path.startswith('/') or any(ord(c)<32 or ord(c)==127 for c in path):raise ValueError('Chemin de cookie invalide')
        expiry=entry.get('expirationDate',entry.get('expires'))
        try:expiry=float(expiry) if expiry not in (None,'',-1,'-1') else None
        except (ValueError,TypeError):raise ValueError('Expiration de cookie invalide') from None
        if expiry is not None and not math.isfinite(expiry):raise ValueError('Expiration de cookie invalide')
        if expiry is not None and expiry<=time.time():continue
        cookie={'name':name,'value':value,'domain':domain,'path':path,'secure':bool(entry.get('secure',False))}
        if expiry is not None:cookie['expiry']=int(expiry)
        if isinstance(entry.get('httpOnly'),bool):cookie['httpOnly']=entry['httpOnly']
        same=str(entry.get('sameSite') or '').lower();same={'lax':'Lax','strict':'Strict','none':'None','no_restriction':'None'}.get(same)
        if same:cookie['sameSite']=same
        out[(name,domain,path)]=cookie
    if not out:raise ValueError('Aucun cookie valide pour le domaine de cette source ; vérifier le domaine et l’expiration')
    return list(out.values())


def source_cookie_header(value,url):
    parsed=urlsplit(url);path=parsed.path or '/';out=[]
    for c in source_cookies(value,url):
        if c['secure'] and parsed.scheme!='https':continue
        cp=c['path']
        if path!=cp and not path.startswith(cp if cp.endswith('/') else cp+'/'):continue
        out.append(c['name']+'='+c['value'])
    return '; '.join(out)
