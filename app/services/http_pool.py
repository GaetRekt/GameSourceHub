"""0.1.445: reused HTTPS connections for provider calls made one after another.

``requests.post(...)`` opens a new session, TCP connection and TLS handshake on every call:
about 19,000 IGDB requests in one heavy rebuild (0.1.430), plus Steam artwork checks. A
session per thread keeps the connection open between calls. Cookies are refused, so every
call sends what a fresh ``requests.post`` sent. Tests that replace ``requests.get``/``post``
keep their replacement: the pooled path is taken only for the real functions.
"""
from __future__ import annotations

import http.cookiejar
import threading

import requests
from requests.adapters import HTTPAdapter

_LOCK = threading.Lock()
_SESSIONS: list[tuple[threading.Thread, requests.Session]] = []
_LOCAL = threading.local()
_GENERATION = [0]


def genuine(*names: str) -> bool:
    """Whether ``requests.<name>`` are still the library's own functions (``requests.api``):
    a test that replaced one keeps its replacement, whenever this module was imported."""
    import requests.api
    return all(getattr(requests, name, None) is getattr(requests.api, name, object()) for name in names)


def new_session() -> requests.Session:
    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=4, pool_maxsize=8)
    session.mount('https://', adapter)
    session.mount('http://', adapter)
    session.cookies.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
    return session


def session() -> requests.Session:
    """This thread's session; threads that ended have theirs closed."""
    held = getattr(_LOCAL, 'held', None)
    if held is not None and held[0] == _GENERATION[0]:
        return held[1]
    current = new_session()
    with _LOCK:
        _LOCAL.held = (_GENERATION[0], current)
        dead = [s for t, s in _SESSIONS if not t.is_alive()]
        _SESSIONS[:] = [(t, s) for t, s in _SESSIONS if t.is_alive()]
        _SESSIONS.append((threading.current_thread(), current))
    for old in dead:
        try:
            old.close()
        except Exception:
            pass
    return current


def close_all() -> int:
    """Close every session (end of an identity pass); the next call opens a new one."""
    with _LOCK:
        held = [s for _, s in _SESSIONS]
        _SESSIONS.clear()
        _GENERATION[0] += 1
    for item in held:
        try:
            item.close()
        except Exception:
            pass
    return len(held)


class PooledRequests:
    """Stands for the ``requests`` module: get/post/head through this thread's session."""

    def __getattr__(self, name):
        return getattr(requests, name)

    def get(self, url, **kwargs):
        return session().get(url, **kwargs)

    def post(self, url, data=None, json=None, **kwargs):
        return session().post(url, data=data, json=json, **kwargs)

    def head(self, url, **kwargs):
        kwargs.setdefault('allow_redirects', False)
        return session().head(url, **kwargs)


POOLED = PooledRequests()
