"""Steam build of a release, as its source page states it (0.1.436).

GameDeck GD-GSH-STEAM-BUILD-20261203: Dig or Die · SteamRIP « 1.11 build 864 »; the game expects
the ``AppBuildId=2933409`` of its ``SteamAPI.ini``, not the « build 864 » of its label. A Steam
build is published apart from the product version, and only from an explicit field of the source
page, never from the version label:

- SteamRIP « Posted Build N » (``steam_build_posted``) and « Steam Latest N » (``steam_build_latest``);
- FitGirl « BuildID: N » and DODI « Build ID N » (``steam_build_id``). A DODI number that also
  appears in the release title is the label, not a field: it is not published.

GameSourceHub does not open release files: a build only present in the archive (``SteamAPI.ini``)
is not known here. ``verified`` is always false.
"""
from __future__ import annotations

import re
from typing import Any

CONTRACT_VERSION = 1
KEYS = ('steam_build_posted', 'steam_build_latest', 'steam_build_id')
_ID = re.compile(r'\d{5,12}')


def _id(value: Any) -> str | None:
    text = str(value or '').strip()
    return text if _ID.fullmatch(text) else None


def fields(row: dict[str, Any]) -> dict[str, str]:
    """The raw page values kept with a release (download index, catalogue ``extra``)."""
    extra = row.get('extra') if isinstance(row.get('extra'), dict) else {}
    kept = row.get('steam_build') if isinstance(row.get('steam_build'), dict) else {}
    out = {}
    for key in KEYS:
        value = _id(kept.get(key) or extra.get(key))
        if value:
            out[key] = value
    return out


def _label_risk(row: dict[str, Any]) -> bool:
    """0.1.437: only DODI's « Build N » can be the version label itself; FitGirl's « BuildID: N »
    is a field of its page even when the title repeats the number."""
    source = str(row.get('source_id') or row.get('source') or '').strip().casefold()
    return source == 'dodi' or source.startswith('dodi ')


def describe(row: dict[str, Any]) -> dict[str, Any]:
    values = fields(row)
    posted, latest, page_id = values.get('steam_build_posted'), values.get('steam_build_latest'), values.get('steam_build_id')
    title = ' '.join(str(row.get(k) or '') for k in ('title', 'release_title', 'version'))
    build, provenance = None, None
    if posted:
        build, provenance = posted, 'source_page_posted_build'
    elif page_id and not (_label_risk(row) and page_id in _ID.findall(title)):
        build, provenance = page_id, 'source_page_build_id'
    return {'contractVersion': CONTRACT_VERSION, 'buildId': build, 'provenance': provenance,
            'latestBuildId': latest, 'latestProvenance': 'source_page_steam_latest' if latest else None,
            'behindLatest': (build != latest) if build and latest else None,
            'scope': 'steam_app_build', 'fromVersionLabel': False, 'verified': False}
