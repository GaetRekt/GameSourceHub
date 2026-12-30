"""Digest of a release's exact download addresses (0.1.441, GameDeck GD-GSH-INDEX-503-20261203).

GameDeck asked twice that a release stay downloadable while the download index is rebuilt.
The previous index may only be served for a release whose links did not change: the game
index publishes this digest per release, the previous download index recomputes it from its
own row, and a release is served from the previous index only when both are equal. The
digest covers the exact address strings (fragments and queries included), never their
order; it says nothing about whether a link still works.
"""
from __future__ import annotations

import hashlib
from typing import Any

PREFIX = 'v1:'


def digest(uris: Any) -> str | None:
    if not isinstance(uris, list) or not uris:
        return None
    urls = []
    for uri in uris[:1000]:
        url = uri if isinstance(uri, str) else uri.get('url') if isinstance(uri, dict) else None
        if not isinstance(url, str) or not url:
            return None
        urls.append(url)
    raw = '\n'.join(sorted(urls)).encode('utf-8', 'surrogatepass')
    return PREFIX + hashlib.sha256(raw).hexdigest()[:32]
