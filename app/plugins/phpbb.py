"""Accounts on phpBB forums (0.1.408): log in once, then keep the session alive.

phpBB keeps a member signed in with three cookies, ``<prefix>_u`` (member id),
``<prefix>_k`` (the « remember me » key) and ``<prefix>_sid`` (the current session).
Each time the board opens a session from the key it **replaces the key** and forgets the
old one. A source that keeps sending the key it was given is signed out after one use,
and a key shared with a browser is invalidated by whichever of the two uses it first.

So a source on a phpBB forum:

- logs in with the member's account once (:func:`login_with_requests` or
  :func:`login_with_browser`); the password is used for that request and never kept;
- reads back the cookies the board sends (:func:`session_values`) and saves them
  (``app.plugins.sdk.save_settings``) as soon as they change, so the next scan has the
  current key.

Nothing here solves a CAPTCHA: a login form that asks for one is refused with
``captcha_required``. 0.1.411: such a forum can use :func:`browser_signin_spec` and
:func:`settings_from_cookies` with ``account_login = "captcha"``: the server's browser fills
the form and the member answers the CAPTCHA in the console.
"""
from __future__ import annotations

import time
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from app.plugins.base import AccountLoginError

PARTS = ('u', 'k', 'sid')
_CAPTCHA = ('.captcha', '[class*="captcha"]', 'iframe[src*="captcha"]', '.g-recaptcha', '.h-captcha', '.cf-turnstile',
            '[data-sitekey]', 'input[name="confirm_code"]', 'input[name="qa_answer"]')


def logged_in(html: str) -> bool:
    """A page seen by a signed-in member (phpBB shows a logout link)."""
    return 'mode=logout' in str(html or '').casefold()


def _host(url: str) -> str:
    return (urlsplit(url).hostname or '').casefold().removeprefix('www.')


def _matches(domain: str, host: str) -> bool:
    domain = str(domain or '').lstrip('.').casefold().removeprefix('www.')
    return bool(domain) and (host == domain or host.endswith('.' + domain) or domain.endswith('.' + host))


def session_values(cookies, prefix: str, host: str, known: dict | None = None) -> dict:
    """``{'u', 'k', 'sid'}`` held for ``host``; a value the board changed wins over ``known``.

    ``cookies`` is a requests cookie jar or the list given by Selenium ``get_cookies()``.
    The same name can be present twice (the cookie set by the source and the one the board
    sent back with another domain): the one that differs from ``known`` is the new one.
    """
    known = known or {}
    host = host.casefold().removeprefix('www.')
    found: dict[str, list[str]] = {part: [] for part in PARTS}
    for cookie in cookies or []:
        if isinstance(cookie, dict):
            name, value, domain = cookie.get('name'), cookie.get('value'), cookie.get('domain')
        else:
            name, value, domain = getattr(cookie, 'name', None), getattr(cookie, 'value', None), getattr(cookie, 'domain', '')
        for part in PARTS:
            if name == f'{prefix}_{part}' and isinstance(value, str) and value and _matches(domain, host):
                found[part].append(value)
    out = {}
    for part in PARTS:
        values = found[part]
        changed = [v for v in values if v != known.get(part)]
        out[part] = changed[-1] if changed else (values[-1] if values else known.get(part, ''))
    return out


def login_form(html: str, page_url: str) -> dict:
    """Action, hidden fields and flags of the board's login form."""
    soup = BeautifulSoup(html or '', 'html.parser')
    form = soup.select_one('form#login')
    if form is None:
        form = next((f for f in soup.select('form') if f.select_one('input[name="username"]')
                     and f.select_one('input[name="password"]')), None)
    if form is None:
        raise AccountLoginError('login_form_missing', 'Formulaire de connexion du forum introuvable (page de vérification ou structure différente).')
    hidden = {i['name']: i.get('value', '') for i in form.select('input[type="hidden"][name]')}
    return {'action': urljoin(page_url, form.get('action') or page_url), 'hidden': hidden,
            'autologin': form.select_one('input[name="autologin"]') is not None,
            'captcha': any(form.select_one(sel) is not None for sel in _CAPTCHA)}


def _refusal(html: str) -> AccountLoginError:
    soup = BeautifulSoup(html or '', 'html.parser')
    if any(soup.select_one(sel) is not None for sel in _CAPTCHA):
        return AccountLoginError('captcha_required', 'Le forum demande une vérification (CAPTCHA) : se connecter une fois '
                                 'depuis un navigateur, attendre quelques minutes, puis réessayer ici.')
    box = soup.select_one('#login .error, .error, .panel .error, #message .error')
    text = ' '.join(box.get_text(' ', strip=True).split())[:240] if box else ''
    return AccountLoginError('login_refused', 'Connexion refusée par le forum' + (f' : {text}' if text else '.'))


def _result(values: dict, prefix: str, autologin: bool) -> dict:
    if not values.get('u') or values.get('u') == '1' or not str(values.get('u')).isdigit():
        raise AccountLoginError('login_refused', 'Connexion refusée par le forum (session de visiteur reçue).')
    if not values.get('k'):
        raise AccountLoginError('no_remember_key', 'Le forum n’a pas donné de clé « Se souvenir de moi »'
                                + ('' if autologin else ' (case absente du formulaire)') +
                                ' : la session ne survivrait pas à la fin de la session du forum.')
    return {'prefix': prefix, **{part: values[part] for part in PARTS}}


def login_with_requests(session, board_url: str, username: str, password: str, *, prefix: str,
                        wait: float = 2.0, timeout: float = 30) -> dict:
    """Sign in with a requests session; returns ``{'prefix', 'u', 'k', 'sid'}``.

    ``board_url`` is any page of the board (its folder holds ``ucp.php``).
    """
    page = urljoin(board_url, 'ucp.php?mode=login')
    host = _host(page)
    response = session.get(page, timeout=timeout, allow_redirects=True)
    if _host(str(response.url)) != host:
        raise AccountLoginError('login_redirected', 'Le forum a redirigé la connexion hors de son domaine.')
    form = login_form(response.text, str(response.url))
    if form['captcha']:
        raise _refusal(response.text)
    if _host(form['action']) != host:
        raise AccountLoginError('login_redirected', 'Le formulaire de connexion envoie hors du domaine du forum.')
    # phpBB refuses a login form sent faster than a person would.
    time.sleep(max(0.0, wait))
    data = {**form['hidden'], 'username': username, 'password': password, 'autologin': 'on', 'login': 'Login'}
    answer = session.post(form['action'], data=data, timeout=timeout, allow_redirects=True)
    values = session_values(session.cookies, prefix, host)
    if not logged_in(answer.text) and (not values.get('u') or values.get('u') == '1'):
        raise _refusal(answer.text)
    return _result(values, prefix, form['autologin'])


def login_with_browser(driver, board_url: str, username: str, password: str, *, prefix: str,
                       timeout: float = 45, check=lambda: None) -> dict:
    """Sign in through a real browser (forums that check JavaScript before any page)."""
    from selenium.webdriver.common.by import By

    page = urljoin(board_url, 'ucp.php?mode=login')
    host = _host(page)
    driver.get(page)
    deadline = time.monotonic() + timeout
    while True:
        check()
        html = driver.page_source
        try:
            form = login_form(html, driver.current_url)
            break
        except AccountLoginError:
            if time.monotonic() > deadline:
                raise
            time.sleep(1)
    if _host(driver.current_url) != host:
        raise AccountLoginError('login_redirected', 'Le forum a redirigé la connexion hors de son domaine.')
    if form['captcha']:
        raise _refusal(html)
    root = 'form#login' if driver.find_elements(By.CSS_SELECTOR, 'form#login') else 'form'
    driver.find_element(By.CSS_SELECTOR, f'{root} input[name="username"]').send_keys(username)
    driver.find_element(By.CSS_SELECTOR, f'{root} input[name="password"]').send_keys(password)
    boxes = driver.find_elements(By.CSS_SELECTOR, f'{root} input[name="autologin"]')
    if boxes and not boxes[0].is_selected():
        boxes[0].click()
    time.sleep(2)
    driver.find_element(By.CSS_SELECTOR, f'{root} input[name="login"], {root} [type="submit"]').click()
    while time.monotonic() < deadline:
        check()
        html = driver.page_source
        values = session_values(driver.get_cookies(), prefix, host)
        if logged_in(html) or (values.get('u') and values.get('u') != '1' and values.get('k')):
            return _result(values, prefix, form['autologin'])
        if 'ucp.php?mode=login' in driver.current_url and BeautifulSoup(html, 'html.parser').select_one('.error'):
            raise _refusal(html)
        time.sleep(1)
    raise _refusal(driver.page_source)


def browser_signin_spec(board_url: str, prefix: str) -> dict:
    """The sign-in form of a phpBB forum, for a sign-in whose CAPTCHA the member answers."""
    page = urljoin(board_url, 'ucp.php?mode=login')
    host = _host(page)

    def signed_in(html: str, cookies) -> bool:
        values = session_values(cookies, prefix, host)
        return logged_in(html) or bool(values.get('u') and values['u'] != '1' and values.get('k'))

    root = 'form#login'
    return {'url': page, 'host': (urlsplit(page).hostname or '').casefold(),
            'username': f'{root} input[name="username"]', 'password': f'{root} input[name="password"]',
            'check': [f'{root} input[name="autologin"]'], 'submit': f'{root} input[name="login"], {root} [type="submit"]',
            'error': f'{root} .error, .panel .error', 'signed_in': signed_in}


def settings_from_cookies(cookies, prefix: str, board_url: str) -> dict:
    """``{'u', 'k', 'sid'}`` of a signed-in member from the browser's cookies, else AccountLoginError."""
    page = urljoin(board_url, 'ucp.php?mode=login')
    return _result(session_values(cookies, prefix, _host(page)), prefix, True)
