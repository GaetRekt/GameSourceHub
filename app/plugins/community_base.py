"""Bounded HTML readers shared by explicitly configured community sources."""
from __future__ import annotations
import threading,time
from urllib.parse import urlsplit,urljoin,parse_qsl,urlencode,urlunsplit
import requests
from app import __version__
from app.plugins.base import SourcePlugin,FieldSpec
from app.net import CloudflareChallenge, RequestPacer, has_cloudflare_challenge, polite_request
from app.plugins.community_cookies import source_cookies
from app.services import cloudflare_solver

MAX_REDIRECTS=10


# 0.1.380: page ceilings raised; a complete scan is bounded only by this safety cap.
PAGE_MAX=200000
EXHAUSTIVE_PAGES=100000

class RedirectLoop(RuntimeError):
    """A source page that never settles on a document (loop or too many hops)."""


MAX_HTML=12*1024*1024
# 0.1.445: the fallback Chromium of a scan is closed when no protected page needed it for
# this long (it used to live until the end of a multi-hour scan), and it waits this long for
# one of the server's browser slots before the page fails.
BROWSER_IDLE_SECONDS=120.0
BROWSER_SLOT_WAIT_SECONDS=300.0
# 0.1.454: consecutive pages still protected in Chromium before it is given up for the scan.
BROWSER_GIVE_UP=5
PERSISTENT_PROTECTION='Protection du site persistante : session navigateur valide requise'
SOLVER_COOKIE_MISSES=3  # solver refreshes whose cookies fail in a row before reading every page through it
SOLVER_RETRY_EVERY=100  # in that mode, try the cookies again every N solver pages

def public_url(value):
    import ipaddress
    try:
        p=urlsplit(str(value or ''));host=p.hostname
        if p.scheme not in {'http','https'} or not host or p.username or p.password or host.casefold() in {'localhost','localhost.localdomain'}:return False
        try:return ipaddress.ip_address(host).is_global
        except ValueError:return '.' in host and not host.endswith(('.local','.internal'))
    except ValueError:return False

def clean_page(url):
    p=urlsplit(url)
    return urlunsplit((p.scheme,p.netloc,p.path,urlencode([(k,v) for k,v in parse_qsl(p.query) if k.casefold() not in {'sid','sessionid','token','auth','csrf','csrf_token'}]),''))

def challenged(body):
    t=body[:30000].casefold()
    return any(x in t for x in ["making sure you're not a bot",'<title>oh noes!', 'security check failed','<title>just a moment','anubis_challenge','id="anubis_challenge"'])

def cloudflare_page(body):
    """0.1.453: a Cloudflare check page (not Anubis or another site's own check)."""
    t=body[:65536].casefold()
    return any(x in t for x in ['<title>just a moment','cf-chl-','cf_chl_opt','challenge-error-text'])

class CommunitySource(SourcePlugin):
    # Fallbacks for objects built without __init__; every instance gets its own locks.
    _pages_lock=threading.Lock();_browser_lock=threading.Lock()
    _browser_failures=0;_browser_exhausted=False
    incremental_requires_baseline=True
    incremental_baseline_min_items=1
    full_snapshot_min_items=1
    fields=[FieldSpec('base_url','URL source',default=''),
        FieldSpec('max_pages','Pages relues par mise à jour',kind='number',default=2000,minimum=1,maximum=PAGE_MAX,step=1,
            help='Le scan complet ignore cette limite et va jusqu’à la dernière page (au plus '+format(EXHAUSTIVE_PAGES,',').replace(',',' ')+').'),
        FieldSpec('max_items','Limite de test (0 = sans limite)',kind='number',default=0,minimum=0,maximum=50000,step=1,
            help='Pour essayer une source : s’arrête après ce nombre de jeux. Laisse 0 en usage normal.'),
        FieldSpec('delay_seconds','Intervalle entre requêtes (s)',kind='number',default=.8,minimum=.25,maximum=10,step=.05),
        FieldSpec('browser_fallback','Ouvrir les pages JavaScript avec Chromium',kind='bool',default=True,help='Navigation normale uniquement ; une protection ou connexion persistante fait échouer le scan sans remplacer le catalogue.'),
        FieldSpec('user_agent','Identité HTTP du navigateur (User-Agent)',default='',help='Recopie celui du navigateur d’où viennent tes cookies, si le site lie la session au navigateur.'),
        FieldSpec('cookie_header','Cookies de session (facultatif)',kind='password',secret=True,default='',help='Valeur de l’en-tête Cookie, ou export JSON du navigateur. Seul le domaine source est retenu ; jamais dans les exports ou diagnostics.'),
        FieldSpec('cloudflare_solver_url','Solveur Cloudflare (FlareSolverr ou Byparr)',default='',help='Adresse de ton service FlareSolverr ou Byparr, par exemple http://192.168.1.10:8191, comme le proxy d’indexeur de Prowlarr. Une page bloquée par Cloudflare lui est demandée, puis sa session sert pour les pages suivantes. Vide : réglage global (Sources → Solveur Cloudflare), ou celui trouvé sur le réseau ; « off » : jamais.')]
    default_url=''
    default_user_agent=''
    def __init_subclass__(cls,**kwargs):
        super().__init_subclass__(**kwargs)
        from dataclasses import replace
        cls.fields=[replace(f,default=cls.default_url) if f.key=='base_url' else replace(f,default=cls.default_user_agent) if f.key=='user_agent' else f for f in cls.fields]
    def __init__(self,config,log):
        super().__init__(config,log)
        self.base=str(config.get('base_url') or self.default_url).rstrip('/')
        if not public_url(self.base):raise ValueError('URL source publique HTTP(S) requise')
        agent=config.get('user_agent') or self.default_user_agent
        if not isinstance(agent,str) or len(agent)>512 or any(ord(c)<32 or ord(c)==127 for c in agent):raise ValueError('User-Agent invalide')
        self.user_agent=agent
        self.session=requests.Session();self.session.headers['User-Agent']=agent or f'GameSourceHub/{__version__} community indexer'
        self.private_cookies=source_cookies(config.get('cookie_header'),self.base)
        for c in self.private_cookies:
            self.session.cookies.set(c['name'],c['value'],domain=c['domain'],path=c['path'],secure=c['secure'],expires=c.get('expiry'))
        # 0.1.381: adaptive, so a 429/Retry-After widens the spacing for every worker
        # sharing this source, then relaxes back; parallel readers keep one shared pace.
        self.pacer=RequestPacer(max(.25,min(float(config.get('delay_seconds') or .8),10)),adaptive=True,max_interval=10.0)
        self.driver=None;self.pages=0;self.scan_metrics={}
        self._pages_lock=threading.Lock();self._browser_lock=threading.Lock()
        self._browser_slot=None;self._driver_used_at=0.0
        # 0.1.454: Chromium is given up for the rest of the scan after BROWSER_GIVE_UP
        # protected pages in a row (each one waits ~20 s for a check that never passes).
        self._browser_failures=0;self._browser_exhausted=False
        # 0.1.451: optional FlareSolverr-compatible solver set by the owner.
        self.solver_url=cloudflare_solver.effective_endpoint(config.get('cloudflare_solver_url'))
        self._solver_lock=threading.Lock();self._solver_direct=False;self.solver_pages=0;self._solver_cookies_worked=False
    def same_source(self,url):return public_url(url) and (urlsplit(url).hostname or '').removeprefix('www.')==(urlsplit(self.base).hostname or '').removeprefix('www.')
    def _browser(self,url):
        # One Chromium per source: parallel readers wait for it in turn.
        with self._browser_lock:
            try:return self._browser_unlocked(url)
            finally:self._driver_used_at=time.monotonic()
    def _quit_browser(self):
        """Under ``_browser_lock``: quit this source's Chromium and give its slot back."""
        driver,self.driver=self.driver,None
        slot,self._browser_slot=getattr(self,'_browser_slot',None),None
        try:
            if driver:
                try:driver.quit()
                except Exception:pass
        finally:
            if slot is not None:slot.release()
    def _quit_idle_browser(self,now=None):
        """0.1.445: close a fallback Chromium unused for BROWSER_IDLE_SECONDS (cookies stay in
        the requests session; the next protected page opens a new one)."""
        if not getattr(self,'driver',None):return False
        now=time.monotonic() if now is None else now
        if now-getattr(self,'_driver_used_at',0.0)<BROWSER_IDLE_SECONDS:return False
        if not self._browser_lock.acquire(blocking=False):return False
        try:
            if not self.driver or now-self._driver_used_at<BROWSER_IDLE_SECONDS:return False
            self._quit_browser();return True
        finally:self._browser_lock.release()
    def _browser_unlocked(self,url):
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.chrome.service import Service
        import shutil
        if not self.driver:
            from app.services import browser_slots
            opts=Options()
            for arg in ['--headless=new','--no-sandbox','--disable-dev-shm-usage','--disable-background-networking','--no-first-run']:opts.add_argument(arg)
            browser_slots.apply_lean(opts)
            if self.user_agent:opts.add_argument('--user-agent='+self.user_agent)
            opts.add_experimental_option('prefs',{'profile.managed_default_content_settings.images':2,'download_restrictions':3})
            try:slot=browser_slots.acquire('scan:'+str(getattr(self,'slug','') or self.name),timeout=BROWSER_SLOT_WAIT_SECONDS,cancel_check=self.check_cancelled)
            except browser_slots.BrowserBusy as exc:raise RuntimeError('Navigateur du serveur occupé : page non lue') from exc
            self._browser_slot=slot
            try:self.driver=webdriver.Chrome(service=Service(shutil.which('chromedriver') or '/usr/bin/chromedriver'),options=opts)
            except BaseException:
                self._browser_slot=None;slot.release();raise
            self.driver.set_page_load_timeout(40)
            self.driver.execute_cdp_cmd('Browser.setDownloadBehavior',{'behavior':'deny'})
        self.driver.get(url)
        if self.private_cookies:
            for cookie in self.private_cookies:self.driver.add_cookie(dict(cookie))
            self.driver.get(url)
        for _ in range(20):
            self.check_cancelled();body=self.driver.page_source
            if not challenged(body):break
            time.sleep(1)
        if not self.same_source(self.driver.current_url):raise RuntimeError('Redirection navigateur hors source refusée')
        body=self.driver.page_source
        if challenged(body):raise RuntimeError(PERSISTENT_PROTECTION)
        if len(body.encode())>MAX_HTML:raise RuntimeError('Page source trop volumineuse')
        # Reuse only this source's ordinary browser session, in memory.
        self.session.headers['User-Agent']=self.driver.execute_script('return navigator.userAgent')
        for entry in self.driver.get_cookies():
            domain=str(entry.get('domain') or '').lstrip('.')
            if domain.removeprefix('www.')==(urlsplit(self.base).hostname or '').removeprefix('www.'):
                self.session.cookies.set(entry['name'],entry['value'],domain=domain,path=entry.get('path') or '/',secure=bool(entry.get('secure',False)),expires=entry.get('expiry'))
        current=self.driver.current_url
        # 0.1.445: leave the page so its renderer memory goes back while the scan goes on.
        try:self.driver.get('about:blank')
        except Exception:pass
        return current,body
    def _browser_fallback(self,url):
        """0.1.454: the browser fallback of a protected page, given up after BROWSER_GIVE_UP
        pages in a row still protected. Never a bypass: the page simply fails."""
        if self._browser_exhausted:raise RuntimeError(PERSISTENT_PROTECTION)
        try:got=self._browser(url)
        except RuntimeError as exc:
            text=str(exc)
            if text.startswith('Protection du site persistante') or '403' in text:
                with self._browser_lock:
                    self._browser_failures+=1
                    give_up=self._browser_failures>=BROWSER_GIVE_UP and not self._browser_exhausted
                    if give_up:self._browser_exhausted=True
                if give_up:self.log(f'Navigateur abandonné pour cette source : protection persistante sur {BROWSER_GIVE_UP} pages de suite.')
            raise
        self._page_read()
        return got
    def _page_read(self):
        """A page read without protection: the run of protected pages starts again."""
        if self._browser_failures:
            with self._browser_lock:self._browser_failures=0
    def _get_source_page(self, url):
        response = self.session.get(url, timeout=(10, 30), stream=True, allow_redirects=False)
        if has_cloudflare_challenge(response):
            response.close()
            raise CloudflareChallenge(response.status_code)
        return response

    def _solved(self,url):
        """0.1.451: read ``url`` through the owner's FlareSolverr/Byparr service.

        The solver's cookies and browser identity are kept in the session; ordinary reads
        go on with them (gamepciso, nswgf, dlpsgame, December 2026). When they expire the
        solver is asked again. When a page comes back challenged before any page was read
        with them, they are not enough for this site: the rest of the scan uses the solver."""
        with self._solver_lock:
            if getattr(self,'solver_pages',0) and not self._solver_direct:
                # 0.1.458: one refresh whose cookies fail is not enough to give up the fast path
                # (Ziperto, 29 Dec 2026: after 1,600 pages read at ~1/s, a single failed re-read
                # put the remaining 17,000 pages on the solver, ~5 s each). Three in a row are.
                self._solver_cookie_misses=0 if self._solver_cookies_worked else getattr(self,'_solver_cookie_misses',0)+1
                # Cookies that never worked in this scan: the site does not take them, switch now.
                limit=SOLVER_COOKIE_MISSES if getattr(self,'_solver_cookies_ever_worked',False) else 1
                if self._solver_cookie_misses>=limit:
                    self._solver_direct=True
                    self.log(f'{self.name} : la session du solveur ne suffit pas, pages suivantes lues par le solveur')
            self._solver_cookies_worked=False
        self.check_cancelled()
        self.pacer.wait()
        res=cloudflare_solver.solve(self.solver_url,url,max_bytes=MAX_HTML)
        final=res['url'] or url
        if not self.same_source(final):raise RuntimeError('Redirection hors source ; lien non lu')
        if challenged(res['html']):raise CloudflareChallenge(res['status'] or 403)
        if res['status']>=400:raise RuntimeError(f"HTTP {res['status']} via le solveur Cloudflare")
        host=(urlsplit(self.base).hostname or '').removeprefix('www.')
        with self._solver_lock:
            self.solver_pages+=1
            if res['user_agent']:self.session.headers['User-Agent']=res['user_agent']
            for c in res['cookies']:
                domain=str(c.get('domain') or '').lstrip('.')
                if domain.removeprefix('www.')!=host:continue
                try:self.session.cookies.set(str(c['name']),str(c.get('value') or ''),domain=domain,path=c.get('path') or '/',secure=bool(c.get('secure',False)))
                except Exception:pass
        self.scan_metrics['cloudflare_solver_pages']=self.solver_pages
        if self._solver_direct and self.solver_pages%SOLVER_RETRY_EVERY==0:
            # 0.1.458: now and then, try the solver's cookies again; a site that accepts them
            # again goes back to ordinary reads.
            again=self._reread_after_solve(final)
            if again is not None:
                with self._solver_lock:self._solver_direct=False;self._solver_cookies_worked=True;self._solver_cookie_misses=0
                self.log(f'{self.name} : la session du solveur fonctionne de nouveau, lecture normale reprise')
                return final,again
        if not self._solver_direct:
            # Byparr's browser (Firefox) reformats JSON and XML into its own viewer page:
            # read the page again with the new cookies and keep the site's own bytes.
            again=self._reread_after_solve(final)
            if again is not None:
                self._solver_cookies_worked=True;self._solver_cookie_misses=0;self._solver_cookies_ever_worked=True
                return final,again
        return final,res['html']

    def _reread_after_solve(self,url):
        try:r=self._get_source_page(url)
        except Exception:return None
        try:
            if r.status_code!=200:return None
            kind=r.headers.get('Content-Type','').split(';')[0].lower()
            if kind not in {'text/html','application/xhtml+xml','application/json','text/plain','application/xml','text/xml'}:return None
            data=bytearray()
            for part in r.iter_content(65536):
                data.extend(part)
                if len(data)>MAX_HTML:return None
            body=data.decode(r.encoding or 'utf-8',errors='replace')
            return None if challenged(body) else body
        finally:r.close()

    @staticmethod
    def _cloudflare_refusal(r):
        headers=getattr(r,'headers',{}) or {}
        return 'cloudflare' in str(headers.get('Server','')).casefold() or bool(headers.get('cf-ray'))

    def fetch(self,url):
        self.check_cancelled()
        if not self.same_source(url):raise ValueError('Navigation hors source refusée')
        self._quit_idle_browser()
        with self._pages_lock:self.pages+=1
        if getattr(self,'solver_url','') and self._solver_direct:return self._solved(url)
        return self._fetch_source(url)

    def _try_solver(self,url):
        """0.1.453: the solver's answer, or None when it fails (the usual path goes on)."""
        try:return self._solved(url)
        except cloudflare_solver.SolverError as exc:
            self.log(f'{self.name} : solveur Cloudflare sans résultat ({exc})')
            return None

    def _fetch_source(self,url):
        # 0.1.366: ROMSFUN moves a renamed game page through five 301 hops before the page
        # itself (shadow-of-the-colossus → -r2 → -30296 → -47347 → -54585 → -64993); five
        # answers in total were not enough. A real loop is recognised by a repeated address.
        seen={url}
        for _ in range(MAX_REDIRECTS+1):
            try:r=polite_request(lambda: self._get_source_page(url),self.pacer,attempts=3,log=lambda _s:None,label=self.name)
            except CloudflareChallenge:
                if getattr(self,'solver_url',''):
                    got=self._try_solver(url)
                    if got is not None:return got
                raise
            try:
                if r.status_code in {301,302,303,307,308}:
                    url=urljoin(url,r.headers.get('Location',''))
                    if not self.same_source(url):raise RuntimeError('Redirection hors source ; lien non lu')
                    if url in seen:raise RedirectLoop('Boucle de redirections source')
                    seen.add(url)
                    continue
                if r.status_code in {401,403,503} and getattr(self,'solver_url','') and self._cloudflare_refusal(r):
                    head=b''
                    for part in r.iter_content(65536):
                        head+=part
                        if len(head)>=65536:break
                    if cloudflare_page(head.decode('utf-8',errors='replace')):
                        got=self._try_solver(url)
                        if got is not None:return got
                if r.status_code in {401,403} and self.config.get('browser_fallback',True):return self._browser_fallback(url)
                r.raise_for_status()
                kind=r.headers.get('Content-Type','').split(';')[0].lower()
                if kind not in {'text/html','application/xhtml+xml','application/json','text/plain','application/xml','text/xml'}:raise RuntimeError('Réponse binaire refusée pendant le scan')
                data=bytearray()
                for part in r.iter_content(65536):
                    data.extend(part)
                    if len(data)>MAX_HTML:raise RuntimeError('Page source trop volumineuse')
                body=data.decode(r.encoding or 'utf-8',errors='replace')
                if challenged(body):
                    if getattr(self,'solver_url','') and self._cloudflare_refusal(r) and cloudflare_page(body):
                        got=self._try_solver(url)
                        if got is not None:return got
                    if self.config.get('browser_fallback',True):return self._browser_fallback(url)
                    raise RuntimeError('Protection ou connexion requise par le site')
                if getattr(self,'solver_pages',0):self._solver_cookies_worked=True
                self._page_read()
                return url,body
            finally:r.close()
        raise RedirectLoop('Trop de redirections source')
    def close(self):
        self.session.close()
        self._quit_browser()
    def limits(self):
        # 0.1.380: « Scan complet » (exhaustive_full) reads until the real last page.
        pages=max(1,min(int(self.config.get('max_pages') or 2000),PAGE_MAX))
        if getattr(self,'exhaustive_full',False):pages=max(pages,EXHAUSTIVE_PAGES)
        return pages,max(0,int(self.config.get('max_items') or 0))
    def finish(self,items,*,remaining=False,failed=0):
        self.scan_metrics={'pages_scanned':self.pages,'budget_exhausted':bool(remaining),'failed_pages':failed,'scan_exhaustive':not remaining and not failed}
        self.diag('community_scan_summary',status='partial' if remaining or failed else 'success',items=len(items),**self.scan_metrics)
        if not items:raise RuntimeError('Aucun jeu exploitable ; structure, protection ou connexion à vérifier. Catalogue précédent conservé.')
        if remaining:self.log('Limite atteinte : résultat partiel, snapshot complet précédent à conserver.')
        return items
