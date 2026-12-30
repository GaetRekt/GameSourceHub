"""Sign a source in when its site's form asks a CAPTCHA that the member solves (0.1.411).

The server's browser opens the site's sign-in page and fills in the username and password the
member typed in the console (used for this attempt only: never stored, logged or returned).
The console then shows the member the CAPTCHA box alone, as an image; the member's clicks are
passed to it. Nothing is solved, guessed or bypassed by the server: the CAPTCHA is answered by
the person. Once it is answered, the form is sent and the source keeps the session settings it
declares (its secret cookie fields), as with a plain sign-in.

One browser at a time for the whole server (shared with the « human step » of downloads),
three minutes at most, the page kept on the site's own HTTPS host.
"""
from __future__ import annotations

import hmac
import re
import threading
import time
import uuid
from typing import Any
from urllib.parse import urlsplit

from app.services import human_challenge as human
from app.services.human_challenge import ChallengeError

_SESSIONS: dict[str, 'SignInSession'] = {}


class SignInSession(human.Session):
    """A human_challenge browser bound to one source's sign-in form."""

    def __init__(self, slug: str, spec: dict[str, Any]):
        super().__init__(str(uuid.uuid4()), {'slug': slug}, spec['url'])
        self.slug = slug
        self.spec = spec
        # 0.1.457: the account typed in the console, kept in memory only while a check page
        # (Cloudflare « Just a moment ») hides the form; dropped once typed or at close.
        self._pending: tuple[str, str] | None = None

    def close(self):
        self._pending = None
        super().close()

    def check_origin(self):
        current = urlsplit(self.driver.current_url)
        if current.scheme != 'https' or (current.hostname or '').casefold() != self.spec['host']:
            self.close()
            raise ChallengeError('signin_origin_changed', 422)

    def _form_present(self) -> bool:
        return bool(self.driver.find_elements('css selector', self.spec['password']))

    def _error_shown(self) -> bool:
        """A message the site shows after a refused sign-in (hidden placeholders do not count)."""
        for element in self.driver.find_elements('css selector', self.spec.get('error') or '.error'):
            try:
                if element.is_displayed() and element.text.strip():
                    return True
            except Exception:
                continue
        return False

    def fill(self, username: str, password: str) -> None:
        """Type the member's account into the form; nothing is sent yet.

        0.1.457: when the site shows a check page with a CAPTCHA box before its form (a
        Cloudflare check that does not clear by itself), the account waits in memory: the
        member answers the box in the console like any other, and the form is filled as soon
        as the site shows it. Nothing is answered by the server.
        """
        self.check()
        self.driver.get(self.url)
        self._settle()
        self.check_origin()
        deadline = time.monotonic() + 15
        while not self._form_present():
            if human._widget(self.driver):
                self._pending = (username, password)
                return
            if time.monotonic() > deadline:
                raise ChallengeError('signin_form_missing', 422)
            time.sleep(0.5)
        self._type(username, password)

    def _type(self, username: str, password: str) -> None:
        user = self.driver.find_element('css selector', self.spec['username'])
        secret = self.driver.find_element('css selector', self.spec['password'])
        user.clear(); user.send_keys(username)
        secret.clear(); secret.send_keys(password)
        for selector in self.spec.get('check') or ():
            for box in self.driver.find_elements('css selector', selector):
                if not box.is_selected():
                    box.click()
        # The CAPTCHA box is loaded by a script after the form: give it a moment.
        deadline = time.monotonic() + 10
        while not human._widget(self.driver) and time.monotonic() < deadline and not self.closed.is_set():
            time.sleep(0.5)

    def _after_check_page(self):
        """The form behind a check page: typed once the site shows it, else the check box.

        Returns the box to show while the check page is still there, or None once the form
        has been filled (the usual capture then goes on)."""
        if self._form_present():
            username, password = self._pending
            self._pending = None
            self.had_widget = False  # the check page's box was not the form's
            self._type(username, password)
            return None
        widget = human._widget(self.driver)
        if widget and not (self.had_widget and human._accepted(self.driver)):
            return widget
        # Answered, or the page is changing: wait for the form a little.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not self.closed.is_set():
            time.sleep(0.5)
            self._settle()
            self.check_origin()
            if self._form_present():
                return self._after_check_page()
            widget = human._widget(self.driver)
            if widget and not human._accepted(self.driver):
                return widget
        raise ChallengeError('signin_form_missing', 422)

    def frame(self):
        """The CAPTCHA image to answer, or ``ready_to_send`` once the form can be sent."""
        out = super().frame()
        if out.get('state') == 'continuation_available':
            return {'state': 'ready_to_send', 'expiresInSeconds': max(0, int(human.TTL - (time.monotonic() - self.created)))}
        out.pop('downloadReady', None)
        return out

    def _capture(self):
        """The CAPTCHA box only, or None when the form can be sent."""
        self.check()
        self._settle()
        self.check_origin()
        if self._pending is not None:
            widget = self._after_check_page()
            if widget is not None:
                return self._shot(widget)
        if self.had_widget and human._accepted(self.driver):
            return None
        widget = human._widget(self.driver)
        if not widget:
            if human._accepted(self.driver) or (not self.had_widget and self._form_present()):
                return None
            raise ChallengeError('signin_captcha_missing', 422)
        return self._shot(widget)

    def _shot(self, widget):
        element, provider = widget
        self.driver.execute_script('arguments[0].scrollIntoView({block:"center",inline:"center"});', element)
        rect = human._rect(self.driver, element)
        if rect[0] < 0 or rect[1] < 0 or rect[0] + rect[2] > 1280 or rect[1] + rect[3] > 1000:
            raise ChallengeError('human_widget_unsupported', 422)
        png = element.screenshot_as_png
        if len(png) > 2 * 1024 ** 2:
            raise ChallengeError('human_frame_budget', 422)
        import hashlib
        fingerprint = (element.id, element.get_attribute('src'), tuple(round(v, 2) for v in rect), hashlib.sha256(png).hexdigest())
        self.had_widget = True
        return element, provider, rect, png, fingerprint

    def send(self, timeout: float = 25) -> list[dict]:
        """Send the form and return the browser's cookies once the site has answered."""
        self.check()
        self.check_origin()
        if self._pending is not None or (self.had_widget and not human._accepted(self.driver)):
            raise ChallengeError('signin_captcha_unanswered', 409)
        submit = self.driver.find_elements('css selector', self.spec['submit'])
        if not submit:
            raise ChallengeError('signin_form_missing', 422)
        submit[0].click()
        deadline = time.monotonic() + timeout
        last: list[dict] = []
        while time.monotonic() < deadline and not self.closed.is_set():
            time.sleep(1)
            try:
                self.check_origin()
                last = self.driver.get_cookies()
                html = self.driver.page_source
            except ChallengeError:
                raise
            except Exception:
                continue
            if self.spec['signed_in'](html, last):
                return last
            if self._form_present() and self._error_shown():
                break
        return last


def _session(sid: Any, lease: Any) -> SignInSession:
    session = _SESSIONS.get(sid) if isinstance(sid, str) else None
    if (session is None or session.closed.is_set() or not isinstance(lease, str)
            or not re.fullmatch(r'[A-Za-z0-9_-]{43}', lease) or not hmac.compare_digest(lease, session.lease)):
        raise ChallengeError('signin_session_not_found', 404)
    return session


def start(slug: str, spec: dict[str, Any], username: str, password: str) -> dict:
    """Open the form, type the account in it and return the first CAPTCHA image."""
    with human._LOCK:
        if human._ACTIVE and not human._ACTIVE.closed.is_set():
            raise ChallengeError('human_session_busy', 429)
        session = SignInSession(slug, spec)
        human._ACTIVE = session
    _SESSIONS.clear()
    _SESSIONS[session.sid] = session
    try:
        from app.services.human_network import PublicBrowserProxy
        session.proxy = PublicBrowserProxy()
        session.driver, session.service, session.folder = human._new_browser(session.proxy, session)
        session.fill(username, password)
        frame = session.frame()
    except ChallengeError:
        session.close()
        raise
    except Exception:
        session.close()
        raise ChallengeError('human_browser_unavailable', 503) from None
    return {'sessionId': session.sid, 'lease': session.lease, 'expiresInSeconds': human.TTL, 'frame': frame}


def act(sid: Any, lease: Any, action: str, payload: dict | None = None):
    """``frame`` (fresh image), ``input`` (a click…), ``cancel``; ``send`` is done by the caller."""
    session = _session(sid, lease)
    if action == 'cancel':
        session.close()
        return {'state': 'cancelled'}
    if not session.lock.acquire(blocking=False):
        raise ChallengeError('human_action_busy', 429)
    watchdog = threading.Timer(25, session.close)
    watchdog.daemon = True
    watchdog.start()
    try:
        if action == 'frame':
            return session.frame()
        if action == 'input':
            return session.input(payload or {})
        raise ChallengeError('invalid_human_action', 400)
    except ChallengeError as exc:
        if exc.code in {'human_widget_unsupported', 'human_frame_budget', 'signin_origin_changed', 'signin_captcha_missing'}:
            session.close()
        raise
    except Exception:
        session.close()
        raise ChallengeError('human_browser_unavailable', 503) from None
    finally:
        watchdog.cancel()
        session.lock.release()


def send(sid: Any, lease: Any) -> tuple[str, list[dict]]:
    """Send the form; returns the source's slug and the browser's cookies. Always closes."""
    session = _session(sid, lease)
    if not session.lock.acquire(blocking=False):
        raise ChallengeError('human_action_busy', 429)
    try:
        return session.slug, session.send()
    except ChallengeError:
        raise
    except Exception:
        raise ChallengeError('human_browser_unavailable', 503) from None
    finally:
        session.lock.release()
        session.close()
        _SESSIONS.pop(session.sid, None)
