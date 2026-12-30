"""Bounded runtime metadata transport. File bodies remain streamed by probes."""
from contextvars import ContextVar
import ipaddress
import json
import socket
import time
from urllib.parse import urljoin, urlsplit

DEADLINE = ContextVar('resolver_deadline', default=None)
MAX_METADATA_BYTES = 2 * 1024 * 1024


def public_dns(host):
    try:
        addresses = {row[4][0] for row in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)}
        return bool(addresses) and all(_public_ip(a) for a in addresses)
    except (OSError, ValueError):
        return False


def _public_ip(value):
    addr = ipaddress.ip_address(value)
    addr = getattr(addr, 'ipv4_mapped', None) or addr
    return addr.is_global and not addr.is_multicast


def allowed_url(url):
    try:
        if any(ord(c) < 33 or ord(c) == 127 for c in str(url)):
            return False
        p = urlsplit(url)
        if p.scheme not in {'http', 'https'} or not p.hostname or p.username is not None or p.password is not None:
            return False
        if p.port is not None and not 1 <= p.port <= 65535:
            return False
        return public_dns(p.hostname)
    except (ValueError, TypeError):
        return False


def remaining(cap):
    deadline = DEADLINE.get()
    seconds = float(cap) if deadline is None else min(float(cap), deadline - time.monotonic())
    if seconds <= 0:
        raise TimeoutError('Resolver time budget exhausted')
    return seconds


class MetadataResponse:
    def __init__(self, response, content):
        self.status_code = response.status_code
        self.headers = dict(response.headers or {})
        self.url = getattr(response, 'url', '')
        self.content = content
        self.text = content.decode('utf-8', 'replace')

    def json(self):
        return json.loads(self.content)

    def close(self):
        pass


def _read(response):
    iterator = getattr(response, 'iter_content', None)
    if callable(iterator):
        chunks = []; size = 0
        for chunk in iterator(chunk_size=65536):
            remaining(30)
            if not chunk:
                continue
            if isinstance(chunk, str):
                chunk = chunk.encode('utf-8')
            size += len(chunk)
            if size > MAX_METADATA_BYTES:
                raise ValueError('Resolver metadata exceeds size limit')
            chunks.append(chunk)
        return b''.join(chunks)
    # Buffered test/compatibility clients only. Production requests support streams.
    raw = getattr(response, 'content', None)
    if not isinstance(raw, bytes):
        text = getattr(response, 'text', None)
        raw = str(text).encode() if isinstance(text, str) else json.dumps(response.json()).encode()
    if not raw and callable(getattr(response, 'json', None)):
        try: raw = json.dumps(response.json()).encode()
        except (ValueError, TypeError): pass
    if len(raw) > MAX_METADATA_BYTES:
        raise ValueError('Resolver metadata exceeds size limit')
    return raw


def request(session, method, url, **kwargs):
    """Check each hop, never replay a POST/token to another origin, cap metadata."""
    follow = kwargs.pop('allow_redirects', True)
    streamed = kwargs.pop('stream', False)
    timeout = kwargs.pop('timeout', 20)
    if isinstance(timeout, tuple):
        timeout = max(timeout)
    local_deadline = time.monotonic() + remaining(timeout)
    current = url
    for hop in range(6):
        if not allowed_url(current):
            raise ValueError('Unsafe resolver destination')
        seconds = remaining(local_deadline - time.monotonic())
        fn = getattr(session, method.lower())
        call = dict(kwargs, timeout=seconds, allow_redirects=False, stream=True)
        try:
            response = fn(current, **call)
        except TypeError as exc:
            if 'impersonate' not in str(exc):
                raise
            call.pop('impersonate', None)
            response = fn(current, **call)
        keep_open = False
        try:
            status = int(response.status_code)
            headers = {str(k).casefold(): str(v) for k,v in response.headers.items()}
            location = headers.get('location')
            if follow and status in {301,302,303,307,308} and location:
                if hop == 5:
                    raise ValueError('Too many resolver redirects')
                nxt = urljoin(current, location)
                before, after = urlsplit(current), urlsplit(nxt)
                cross = (before.scheme, before.hostname, before.port) != (after.scheme, after.hostname, after.port)
                if cross and method.upper() != 'GET' and method.upper() != 'HEAD':
                    raise ValueError('Cross-origin resolver POST redirect refused')
                if cross:
                    kwargs['headers'] = {k:v for k,v in (kwargs.get('headers') or {}).items()
                                         if k.casefold() not in {'authorization','cookie','origin'}}
                if status == 303 and method.upper() != 'HEAD' or status in {301,302} and method.upper() == 'POST':
                    method = 'GET'
                    kwargs.pop('data', None); kwargs.pop('files', None); kwargs.pop('json', None)
                current = nxt
                continue
            if streamed or method.upper() == 'HEAD':
                keep_open = True
                return response
            return MetadataResponse(response, _read(response))
        finally:
            if not keep_open:
                close = getattr(response, 'close', None)
                if callable(close): close()
    raise ValueError('Too many resolver redirects')


class SafeSession:
    def __init__(self, session):
        self.session = session
        self.cookies = session.cookies if hasattr(session, 'cookies') else None

    def get(self, url, **kwargs):
        return request(self.session, 'GET', url, **kwargs)

    def head(self, url, **kwargs):
        return request(self.session, 'HEAD', url, **kwargs)

    def post(self, url, **kwargs):
        return request(self.session, 'POST', url, **kwargs)

    def close(self):
        close = getattr(self.session, 'close', None)
        if callable(close):
            close()
