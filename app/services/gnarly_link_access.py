"""Read the configured public index for one exact FileCrypt link. No private session."""
import threading
import time
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from app.catalog import utc_now
from app.services.public_link_access import gnarly_notice

INDEX_PAGE = 'https://rentry.co/gnarly_repacks'
# The index is about 120 KB and changes a few times a day: one fetch serves the
# resolutions of the next minutes instead of one fetch per FileCrypt link.
CACHE_SECONDS = 600
_LOCK = threading.Lock()
_CACHE = {'at': 0.0, 'soup': None}


def _index(session):
    from app.services.link_containers import _session_get
    with _LOCK:
        if _CACHE['soup'] is not None and time.monotonic() - _CACHE['at'] < CACHE_SECONDS:
            return _CACHE['soup']
    response = _session_get(session, INDEX_PAGE, headers={'Accept': 'text/html'}, timeout=12)
    if response.status_code != 200 or len(response.content) > 2*1024**2:
        return None
    soup = BeautifulSoup(response.text, 'html.parser')
    with _LOCK:
        _CACHE.update(at=time.monotonic(), soup=soup)
    return soup


def clear_cache():
    with _LOCK:
        _CACHE.update(at=0.0, soup=None)


def lookup(session, url):
    page = INDEX_PAGE
    try:
        soup = _index(session)
        if soup is None:
            return None
        anchors = [a for a in soup.select('a[href]') if urljoin(page, a['href']) == url]
        if not anchors:
            return None
        observed_at = utc_now()
        notices = [gnarly_notice(soup, anchor, page=page, url=url, observed_at=observed_at) for anchor in anchors]
        # The same container listed twice (observed in the index) keeps its notice only
        # when every listing says the same thing; a disagreement is not resolved by guess.
        if any(notice != notices[0] for notice in notices[1:]):
            return None
        return notices[0]
    except Exception:
        # Never interpolate remote response text or credential values in errors.
        return None
