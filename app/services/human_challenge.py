"""Short lived, human operated widget sessions bound to one published PC URI.

No caller URL, browser script, cookie export, OCR or automated challenge input.
Sessions are memory-only, one globally. They do not certify a multipart option.
"""
import atexit
import base64
import hashlib
import hmac
import math
import os
import re
import secrets
import shutil
import signal
import tempfile
import threading
import time
from urllib.parse import urlsplit

TTL=180
ACTION_SECONDS=25  # watchdog of one frame/input/resume call
ZOVO_COUNTDOWN_WAIT=14  # Zovo shows its Visit link after a 10 s countdown (observed December 2026)
LEASE_HEADER='X-GSH-Human-Lease'
SESSION_HEADER='X-GSH-Human-Session'
DEVICE_HEADER='X-GSH-Client-Instance'
ROOT='/api/download-resolver/human-challenge'
_LOCK=threading.Lock()
_ACTIVE=None

class ChallengeError(ValueError):
    def __init__(self,code,status=409,detail=None):
        self.code=code;self.status=status;self.detail=dict(detail or {});super().__init__(code)

def capabilities():
    return {'humanChallengeContractVersion':1,'humanChallengeSupported':True,
            'humanChallengeScope':'new_explicit_attempt_same_browser_until_resume_pc_uri',
            'humanChallengePaths':{k:ROOT+'/'+k for k in ('start','frame','input','resume','cancel')},
            'humanChallengeHeaders':{'session':SESSION_HEADER,'lease':LEASE_HEADER,'clientInstance':DEVICE_HEADER},
            'humanChallengeTtlSeconds':TTL,'humanChallengeGlobalConcurrency':1,
            'humanChallengeActions':['click','move','press','release','drag','key'],
            'humanChallengeKeys':['Enter','Space','ArrowUp','ArrowDown','ArrowLeft','ArrowRight','Escape'],
            'humanChallengeProviders':['hcaptcha','recaptcha','turnstile','cutcaptcha'],
            'humanChallengeExternalProvidersVerified':[],
            'humanChallengeOldAttemptResumable':False,'humanChallengeMaximumPointerHoldSeconds':5,
            'humanChallengeBrowserStart':'first_authenticated_frame_request',
            'humanChallengeRequiresFullMethodRepreflight':True,
            'humanChallengeArbitraryUrlSupported':False,'humanChallengeCookieExportSupported':False,
            # 0.1.324 (GameDeck GD-GSH-WAIT/HUMAN)
            'humanChallengeSupportedLinkFamilies':['zovo','filecrypt'],'humanChallengeZovoToFilecrypt':True,
            'humanChallengeManualOnlyHosts':['1fichier.com','megadb.net','buzzheavier.com','bzzhr.to','datanodes.to','fuckingfast.co'],
            'humanChallengeInterstitialWaitSeconds':8,'humanChallengePublicPasswordAutofill':True,
            'humanChallengeTerminalCodes':['human_widget_unsupported','human_authentication_required','human_password_required',
                'human_link_unavailable','human_browser_origin_changed','human_frame_budget',
                'human_destination_needs_person'],
            # The browser waits for Zovo's own countdown, reads where its public Visit step
            # leads (headers only) and opens it itself only when it is a FileCrypt container.
            'humanChallengeZovoCountdownWaitSeconds':ZOVO_COUNTDOWN_WAIT}

def _device(value):
    import uuid
    try:return str(uuid.UUID(value))
    except (ValueError,TypeError,AttributeError):raise ChallengeError('invalid_client_instance',400) from None

def _context(payload):
    from app.services import store_downloads as store
    from app.services.link_containers import is_filecrypt
    from app.services.zovo import is_zovo,is_retired_zovo
    keys=('canonical_game_id','release_id','option_id','uri_id','catalog_revision','source_id','execution_revision')
    if set(payload)!=set(keys) or any(not isinstance(payload.get(k),str) or not 0<len(payload[k])<=256 for k in keys):
        raise ChallengeError('human_context_required',400)
    unit=store.release(payload['release_id'],wait=False,canonical_game_id=payload['canonical_game_id'],
        catalog_revision=payload['catalog_revision'],source_id=payload['source_id'],execution_revision=payload['execution_revision'])
    options=unit.get('download_options',{}).get('options',[])
    option=next((o for o in options if o['id']==payload['option_id']),None)
    if not option or payload['uri_id'] not in {u for g in option['groups'] for u in g['uri_ids']}:
        raise ChallengeError('human_option_uri_mismatch')
    uris=dict(zip(unit['uri_ids'],unit['uris']));uri=uris.get(payload['uri_id'],{})
    url=uri.get('url','')
    from app.services.download_resolution import _probe_target_allowed
    if urlsplit(url).scheme!='https' or not (is_filecrypt(url) or is_zovo(url)):
        raise ChallengeError('human_source_unsupported',422)
    if not _probe_target_allowed(url):raise ChallengeError('human_target_rejected',422)
    if is_retired_zovo(url):raise ChallengeError('human_link_unavailable',410)
    return url,unit

def _new_browser(proxy,owner=None):
    from selenium import webdriver
    from selenium.webdriver.chrome.service import Service
    folder=tempfile.mkdtemp(prefix='gsh-human-')
    os.chmod(folder,0o700)
    options=webdriver.ChromeOptions()
    for arg in ('--headless=new','--no-sandbox','--disable-dev-shm-usage','--disable-gpu',
                '--disable-extensions','--disable-background-networking','--disable-sync','--disable-quic',
                '--disable-default-apps','--no-first-run','--renderer-process-limit=2',
                '--window-size=1280,1000','--force-device-scale-factor=1',
                '--force-webrtc-ip-handling-policy=disable_non_proxied_udp',
                '--proxy-bypass-list=<-loopback>',
                '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
                '--proxy-server='+proxy.address,'--user-data-dir='+folder):options.add_argument(arg)
    options.add_experimental_option('prefs',{'download_restrictions':3,'profile.default_content_setting_values.notifications':2,
        'credentials_enable_service':False,'profile.password_manager_enabled':False})
    class OwnedService(Service):
        def start(self):
            if owner and owner.closed.is_set():raise ChallengeError('human_session_expired',410)
            super().start()
            if owner and owner.closed.is_set():
                _kill_browser(self);raise ChallengeError('human_session_expired',410)
    browser_env={'PATH':os.environ.get('PATH',os.defpath),'LANG':'C.UTF-8','HOME':folder,
                 'XDG_CONFIG_HOME':folder+'/config','XDG_CACHE_HOME':folder+'/cache'}
    service=OwnedService('/usr/bin/chromedriver',log_output=os.devnull,env=browser_env,
                         popen_kw={'start_new_session':True})
    if owner:owner.service=service;owner.folder=folder
    # 0.1.445: one of the server's few browser slots, held until the session closes.
    # No JS heap cap here: the CAPTCHA widgets are the page the member works on.
    from app.services import browser_slots
    browser_slots.apply_lean(options,js_heap=False)
    try:slot=browser_slots.acquire('human',timeout=browser_slots.client_wait_seconds())
    except browser_slots.BrowserBusy:
        shutil.rmtree(folder,ignore_errors=True);raise ChallengeError('human_browser_unavailable',503) from None
    if owner:owner.browser_slot=slot
    try:
        driver=webdriver.Chrome(service=service,options=options)
        driver.set_page_load_timeout(15);driver.set_script_timeout(8)
        driver.execute_cdp_cmd('Browser.setDownloadBehavior',{'behavior':'deny'})
        if not owner:slot.release()  # no session to own it: its caller quits the driver
        return driver,service,folder
    except BaseException:
        _kill_browser(service);shutil.rmtree(folder,ignore_errors=True);slot.release();raise

def _kill_browser(service):
    process=getattr(service,'process',None)
    if process and not getattr(service,'_gsh_group_closed',False):
        service._gsh_group_closed=True
        try:
            if process.poll() is None:os.killpg(process.pid,signal.SIGKILL)
        except (OSError,ProcessLookupError):pass
        try:process.wait(timeout=1)
        except Exception:pass

def _rect(driver,element):
    return driver.execute_script('const r=arguments[0].getBoundingClientRect();return [r.x,r.y,r.width,r.height];',element)

def _widget(driver):
    # Only known provider iframes. Never crop the whole page or a login form.
    candidates=[]
    for element in driver.find_elements('css selector','iframe[src]'):
        if not element.is_displayed():continue
        src=element.get_attribute('src') or '';p=urlsplit(src)
        host=(p.hostname or '').lower();provider=None
        if host=='hcaptcha.com' or host.endswith('.hcaptcha.com'):provider='hcaptcha'
        elif host in ('www.google.com','www.recaptcha.net') and '/recaptcha/' in p.path:provider='recaptcha'
        elif host=='challenges.cloudflare.com':provider='turnstile'
        elif host=='cutcaptcha.com' or host.endswith('.cutcaptcha.com'):provider='cutcaptcha'
        if not provider:continue
        r=_rect(driver,element)
        if all(isinstance(v,(int,float)) and math.isfinite(v) for v in r) and 80<=r[2]<=1200 and 30<=r[3]<=900:
            candidates.append((r[2]*r[3],element,provider))
    if not candidates:return None
    _,element,provider=max(candidates,key=lambda x:x[0]);return element,provider

def _accepted(driver):
    # A response token is only a signal to attempt continuation, never READY.
    return bool(driver.execute_script('return Array.from(document.querySelectorAll("textarea[name=\\"h-captcha-response\\"],textarea[name=\\"g-recaptcha-response\\"],input[name=\\"cf-turnstile-response\\"],input[name=\\"cap_token\\"]")).some(n=>n.value.length>0);'))

class Session:
    def __init__(self,device,context,url):
        self.device=device;self.context=dict(context);self.url=url
        self.sid=secrets.token_urlsafe(24);self.lease=secrets.token_urlsafe(32)
        self.created=time.monotonic();self.closed=threading.Event();self.lock=threading.Lock()
        self.proxy=None;self.driver=None;self.service=None;self.folder=None;self.browser_slot=None
        self.generation=None;self.fingerprint=None;self.held=False;self.had_widget=False;self.held_timer=None
        self.password=None;self.password_tried=False
        self.action_deadline=None;self.zovo_hopped=False
        self.timer=threading.Timer(TTL,self.close);self.timer.daemon=True;self.timer.start()
    def start(self):
        self.check()
        from app.services.human_network import PublicBrowserProxy
        self.proxy=PublicBrowserProxy()
        self.driver,self.service,self.folder=_new_browser(self.proxy,self)
        if self.closed.is_set():self.close();raise ChallengeError('human_session_expired',410)
        self.driver.get(self.url)
        return self.frame()
    def close(self):
        self.closed.set();self.timer.cancel()
        if self.held_timer:self.held_timer.cancel()
        # Owned process group only, not a global browser/process kill.
        if self.service:_kill_browser(self.service)
        if self.proxy:self.proxy.close()
        if self.folder:shutil.rmtree(self.folder,ignore_errors=True)
        if self.browser_slot is not None:self.browser_slot.release()
        self.held=False
    def check(self):
        if self.closed.is_set() or time.monotonic()-self.created>=TTL:
            self.close();raise ChallengeError('human_session_expired',410)
    def check_origin(self):
        from app.services.link_containers import is_filecrypt
        from app.services.zovo import is_zovo
        current=self.driver.current_url
        # 0.1.324 (GameDeck GD-GSH-HUMAN): a Zovo public step may lead to a FileCrypt
        # container; the browser followed it itself, the client never chose the URL.
        if (urlsplit(current).scheme!='https' or not
                ((is_filecrypt(self.url) and is_filecrypt(current)) or
                 (is_zovo(self.url) and (is_zovo(current) or is_filecrypt(current))))):
            self.close();raise ChallengeError('human_browser_origin_changed',422)
    def _settle(self):
        """0.1.324: a managed-challenge interstitial (« Just a moment… ») often clears by
        itself in a regular browser; wait briefly before judging the page. Nothing is
        solved or bypassed here: the page is only observed."""
        deadline=time.monotonic()+8
        while time.monotonic()<deadline and not self.closed.is_set():
            title=(self.driver.title or '').casefold()
            if not ('just a moment' in title or 'un instant' in title or self.driver.find_elements('css selector','#challenge-running,#challenge-stage')):
                return
            time.sleep(0.5)

    def _remaining(self):
        deadline=self.action_deadline or (time.monotonic()+ACTION_SECONDS)
        return deadline-time.monotonic()

    def _zovo_hop(self):
        """On the Zovo page: wait for its own countdown, read where the single public Visit
        step leads (redirect headers only, no page or payload) and let this same browser open
        it only when it is a FileCrypt container. Nothing is clicked on Zovo."""
        from app.services.zovo import ZovoBrowser,is_zovo,page_not_found
        if self.zovo_hopped or not is_zovo(self.driver.current_url):return
        import requests
        from app.services.zovo_public_step import public_visit_url,follow_public_visit
        from app.services.link_containers import is_filecrypt
        from app.services.download_resolution import _probe_target_allowed
        wait_until=time.monotonic()+max(0,min(ZOVO_COUNTDOWN_WAIT,self._remaining()-8))
        step=None
        while not self.closed.is_set():
            state=ZovoBrowser._body_state(self.driver) or {}
            if page_not_found(state.get('lower')) or 'this link is no longer available' in str(state.get('lower') or ''):
                from app.services.link_health import record
                record(self.url,'link_unavailable')
                raise ChallengeError('human_link_unavailable',410)
            if _widget(self.driver):return
            step=public_visit_url(self.url,state)
            if step or time.monotonic()>=wait_until:break
            time.sleep(.5)
        if not step:return
        self.zovo_hopped=True
        diagnostic={}
        with requests.Session() as public:
            public.trust_env=False
            destination=follow_public_visit(public,self.url,step,
                lambda value:bool(is_filecrypt(value) and _probe_target_allowed(value)),
                user_agent='GameSourceHub human session',timeout=6,diagnostic=diagnostic)
        if not destination:
            # Not a container this session can show: name the site, never its address.
            raise ChallengeError('human_destination_needs_person',422,{
                'destinationHost':diagnostic.get('destinationHost'),'publicStepResult':diagnostic.get('status'),
                'followedByGameSourceHub':False,'personRoute':'open_original_link'})
        self.driver.set_page_load_timeout(max(3,min(15,self._remaining()-3)))
        self.driver.get(destination)
        self.driver.set_page_load_timeout(15)

    def _page_text(self):
        try:return (self.driver.execute_script('return document.body?document.body.innerText.slice(0,4000):""') or '').casefold()
        except Exception:return ''

    def _capture(self):
        self.check();self._settle();self.check_origin()
        self._zovo_hop();self._settle();self.check_origin()
        text=self._page_text()
        from app.services.zovo import page_not_found
        if 'this link is no longer available' in text or page_not_found(text):
            from app.services.link_health import record
            record(self.url,'link_unavailable')
            raise ChallengeError('human_link_unavailable',410)
        from app.services.link_containers import is_filecrypt
        password=self.driver.find_elements('css selector','input[type=password]')
        if password and is_filecrypt(self.driver.current_url) and not self.driver.find_elements('css selector','input[type=email]'):
            if self.password and not self.password_tried:
                # Public container password published by the source index (link_access).
                self.password_tried=True
                field=password[0];field.clear();field.send_keys(self.password)
                form=self.driver.execute_script('return arguments[0].form',field)
                if form:self.driver.execute_script('arguments[0].requestSubmit?arguments[0].requestSubmit():arguments[0].submit()',form)
                time.sleep(2);self._settle();self.check_origin()
            else:
                raise ChallengeError('human_password_required',422)
        if self.had_widget and _accepted(self.driver):return None
        if self.driver.find_elements('css selector','input[type=password],input[type=email]'):
            raise ChallengeError('human_authentication_required',422)
        widget=_widget(self.driver)
        if not widget:
            if _accepted(self.driver) and self.had_widget:return None
            if self.driver.find_elements('css selector','input[type=password],input[type=email]'):
                raise ChallengeError('human_authentication_required',422)
            raise ChallengeError('human_widget_unsupported',422)
        element,provider=widget
        self.driver.execute_script('arguments[0].scrollIntoView({block:"center",inline:"center"});',element)
        rect=_rect(self.driver,element)
        if rect[0]<0 or rect[1]<0 or rect[0]+rect[2]>1280 or rect[1]+rect[3]>1000:
            raise ChallengeError('human_widget_unsupported',422)
        png=element.screenshot_as_png
        if len(png)>2*1024**2:raise ChallengeError('human_frame_budget',422)
        fingerprint=(element.id,element.get_attribute('src'),tuple(round(v,2) for v in rect),hashlib.sha256(png).hexdigest())
        self.had_widget=True
        return element,provider,rect,png,fingerprint
    def frame(self):
        captured=self._capture()
        if captured is None:
            self.generation=None
            return {'state':'continuation_available','requiresResume':True,'downloadReady':False}
        element,provider,rect,png,fingerprint=captured
        self.fingerprint=fingerprint;self.generation=secrets.token_urlsafe(18)
        return {'state':'interaction_required','frameId':self.generation,'provider':provider,
            'imageBase64':base64.b64encode(png).decode(),'mediaType':'image/png',
            'width':round(rect[2]),'height':round(rect[3]),'widgetOnly':True,
            'instructionsIncluded':'provider_widget_iframe','expiresInSeconds':max(0,int(TTL-(time.monotonic()-self.created))),
            'downloadReady':False}
    def input(self,payload):
        if not isinstance(payload,dict) or set(payload)-{'frameId','action','x','y','points','key'}:
            raise ChallengeError('invalid_human_action',400)
        frame_id=payload.get('frameId')
        if not self.generation or not isinstance(frame_id,str) or not re.fullmatch(r'[A-Za-z0-9_-]{24}',frame_id) or not hmac.compare_digest(frame_id,self.generation):
            self.release();raise ChallengeError('human_frame_stale')
        captured=self._capture()
        if not captured or captured[-1]!=self.fingerprint:
            self.release();self.generation=None;raise ChallengeError('human_frame_stale')
        element,_,rect,_,_=captured
        from selenium.webdriver.common.actions.action_builder import ActionBuilder
        from selenium.webdriver.common.keys import Keys
        action=payload.get('action');builder=ActionBuilder(self.driver,duration=80)
        def point(x,y):
            if any(isinstance(v,bool) or not isinstance(v,(float,int)) or not math.isfinite(v) or not 0<=v<=1 for v in (x,y)):
                raise ChallengeError('human_pointer_outside_widget',400)
            return int(rect[0]+x*max(1,rect[2]-1)),int(rect[1]+y*max(1,rect[3]-1))
        if action in ('click','move','press','release'):
            x,y=point(payload.get('x'),payload.get('y'));builder.pointer_action.move_to_location(x,y)
            if action=='click':builder.pointer_action.click()
            elif action=='press':builder.pointer_action.pointer_down();self.held=True
            elif action=='release':builder.pointer_action.pointer_up();self.held=False
        elif action=='drag':
            points=payload.get('points')
            if not isinstance(points,list) or not 2<=len(points)<=24:raise ChallengeError('invalid_human_drag',400)
            coords=[point(p[0],p[1]) for p in points if isinstance(p,list) and len(p)==2]
            if len(coords)!=len(points):raise ChallengeError('invalid_human_drag',400)
            builder.pointer_action.move_to_location(*coords[0]);builder.pointer_action.pointer_down()
            for xy in coords[1:]:builder.pointer_action.move_to_location(*xy)
            builder.pointer_action.pointer_up()
        elif action=='key':
            keys={'Tab':Keys.TAB,'Enter':Keys.ENTER,'Space':Keys.SPACE,'ArrowUp':Keys.ARROW_UP,
                  'ArrowDown':Keys.ARROW_DOWN,'ArrowLeft':Keys.ARROW_LEFT,'ArrowRight':Keys.ARROW_RIGHT,'Escape':Keys.ESCAPE}
            key=keys.get(payload.get('key')) if isinstance(payload.get('key'),str) else None
            if key is None:raise ChallengeError('invalid_human_key',400)
            # Keyboard focus must already be inside this provider iframe, never
            # in the surrounding page or browser chrome. Tab cannot escape it.
            focused=self.driver.execute_script('return document.activeElement===arguments[0];',element)
            if not focused:raise ChallengeError('human_widget_focus_required')
            if payload['key']=='Tab':raise ChallengeError('human_tab_navigation_unsupported',422)
            builder.key_action.key_down(key);builder.key_action.key_up(key)
        else:raise ChallengeError('invalid_human_action',400)
        builder.perform()
        if self.held_timer:self.held_timer.cancel()
        if self.held:
            self.held_timer=threading.Timer(5,self.close);self.held_timer.daemon=True;self.held_timer.start()
        return self.frame()
    def release(self):
        if self.driver and self.held:
            try:
                from selenium.webdriver.common.actions.action_builder import ActionBuilder
                ActionBuilder(self.driver).clear_actions()
            except Exception:pass
        self.held=False
        if self.held_timer:self.held_timer.cancel()


def start(device,payload):
    global _ACTIVE
    device=_device(device)
    # Reserve before reading a potentially cold catalogue. Only one browser and
    # one initialization can run, including requests by different devices.
    with _LOCK:
        if _ACTIVE and not _ACTIVE.closed.is_set():raise ChallengeError('human_session_busy',429)
        session=Session(device,payload,'');_ACTIVE=session
    try:
        url,unit=_context(payload);session.url=url
        uri=dict(zip(unit.get('uri_ids') or [],unit.get('uris') or [])).get(payload.get('uri_id'),{})
        access=uri.get('link_access') if isinstance(uri,dict) else None
        if (isinstance(access,dict) and access.get('status')=='provided' and access.get('purpose')=='container_access'
                and access.get('targetUrl')==url and isinstance(access.get('value'),str) and 0<len(access['value'])<=256):
            session.password=access['value']
        # Issue the private cancel lease before starting Chromium. The first
        # authenticated frame request starts it under the operation watchdog,
        # while cancel can already interrupt startup with the known lease.
        return {'schema':'gamesourcehub-human-challenge-v1','sessionId':session.sid,'lease':session.lease,
                'context':session.context,'expiresInSeconds':TTL,
                'frame':{'state':'awaiting_first_frame','downloadReady':False},'startsDownload':False}
    except (ChallengeError,KeyError,RuntimeError,ValueError):session.close();raise
    except Exception:
        session.close();raise ChallengeError('human_browser_unavailable',503) from None

def access(device,sid,lease,action,payload=None):
    device=_device(device)
    with _LOCK:session=_ACTIVE
    if (not session or not isinstance(sid,str) or not isinstance(lease,str)
            or not re.fullmatch(r'[A-Za-z0-9_-]{32}',sid)
            or not re.fullmatch(r'[A-Za-z0-9_-]{43}',lease) or not all((
        hmac.compare_digest(device,session.device),hmac.compare_digest(sid,session.sid),hmac.compare_digest(lease,session.lease)))):
        raise ChallengeError('human_session_not_found',404)
    if action=='cancel':session.close();return {'state':'cancelled','downloadReady':False}
    session.check()
    if not session.lock.acquire(blocking=False):raise ChallengeError('human_action_busy',429)
    watchdog=threading.Timer(ACTION_SECONDS,session.close);watchdog.daemon=True;watchdog.start()
    session.action_deadline=time.monotonic()+ACTION_SECONDS
    try:
        if action=='frame':return session.frame() if session.driver else session.start()
        if not session.driver:raise ChallengeError('human_frame_required')
        if action=='input':return session.input(payload)
        if action=='resume':return _resume(session)
        raise ChallengeError('invalid_human_action',400)
    except ChallengeError as exc:
        if exc.code in {'human_widget_unsupported','human_authentication_required','human_browser_origin_changed','human_frame_budget',
                        'human_link_unavailable','human_password_required','human_destination_needs_person'}:session.close()
        raise
    except Exception as exc:
        from app.services.discovery_errors import SelectionContextMismatch
        if isinstance(exc,(SelectionContextMismatch,KeyError)):
            session.close();raise
        session.close();raise ChallengeError('human_browser_unavailable',503) from None
    finally:watchdog.cancel();session.lock.release()


def _resume(session):
    # Implemented below: the same browser provides container metadata; no
    # authenticated browser storage is transferred into a client request.
    from app.services.human_continuation import resume
    return resume(session)

def close_active():
    with _LOCK:session=_ACTIVE
    if session:session.close()

atexit.register(close_active)
