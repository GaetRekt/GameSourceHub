"""Payload observations reported by clients for exact releases (0.1.325).

A client that installed a release can report what the payload really contains (GameDeck
GD-GSH-WAW-20261116: a « 1.7 » release that is the original game). The observation is
published next to the release, with its author, date and report id. It is never a
server-side verification and never removes the release.
"""
from __future__ import annotations

import copy
import json
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def _bundle():
    data = json.loads(Path(__file__).with_suffix('.json').read_text())
    index = {}
    for item in data.get('items') or []:
        index.setdefault(item['releaseId'], []).append(item)
    return data, index


def for_release(release_id: str) -> list[dict]:
    return copy.deepcopy(_bundle()[1].get(str(release_id or ''), []))


def for_game(game_id: str) -> list[dict]:
    """0.1.438: observations about a whole game (its current online version)."""
    return [copy.deepcopy(g) for g in _bundle()[0].get('games') or [] if g.get('gameId') == str(game_id or '')]


def online_version(game_id: str, version: str | None) -> dict | None:
    """0.1.438 (GameDeck GD-GSH-WITCH-IT-VERSION-20261203): the version a client saw the game's
    online service expect, against the dotted version this release declares."""
    from app.services.storefront import _dotted_version, _version_tuple
    for game in for_game(game_id):
        if game.get('kind') != 'online_version_observed':
            continue
        expected = _dotted_version(game.get('expectedOnlineVersion'))
        declared = _dotted_version(version)
        behind = (_version_tuple(declared) < _version_tuple(expected)) if declared and expected else None
        return {'contractVersion': 1, 'expectedVersion': expected or None, 'declaredVersion': declared or None,
                'behind': behind, 'basis': 'client_observed_online_version', 'observedOnRelease': game.get('observedOnRelease'),
                'observedBy': game.get('observedBy'), 'observedAt': game.get('observedAt'), 'report': game.get('report'),
                'verified': False}
    return None


def modes_since(game_id: str, version: str | None) -> dict | None:
    """0.1.442 (GameDeck GD-GSH-COOP-SINCE-VERSION-20261203): game modes the publisher added in a
    given version (Retail Company Simulator: online co-op since v1.1.001), against the dotted
    version this release declares. ``availableInThisRelease`` is ``None`` when the release
    declares no comparable version; the payload itself is never checked."""
    from app.services.storefront import _dotted_version, _version_tuple
    for game in for_game(game_id):
        if game.get('kind') != 'game_modes_since_version':
            continue
        since = _dotted_version(game.get('sinceVersion'))
        declared = _dotted_version(version)
        available = (_version_tuple(declared) >= _version_tuple(since)) if declared and since else None
        return {'contractVersion': 1, 'modes': list(game.get('modes') or []), 'sinceVersion': since or None,
                'declaredVersion': declared or None, 'availableInThisRelease': available,
                'basis': 'publisher_announcement', 'announcementAt': game.get('announcementAt'),
                'announcement': game.get('announcement'), 'source': game.get('source'),
                'publisherLatestVersion': game.get('publisherLatestVersion'),
                'publisherLatestVersionAt': game.get('publisherLatestVersionAt'),
                'observedOnRelease': game.get('observedOnRelease'), 'observedBy': game.get('observedBy'),
                'observedAt': game.get('observedAt'), 'report': game.get('report'), 'verified': False}
    return None


def annotate(item: dict) -> dict:
    observations = for_release(item.get('release_id'))
    online = online_version(item.get('canonical_game_id'), item.get('version'))
    if online and isinstance(item.get('onlinePlay'), dict):
        item['onlinePlay'] = {**item['onlinePlay'], 'onlineVersion': online}
    since = modes_since(item.get('canonical_game_id'), item.get('version'))
    if since and isinstance(item.get('onlinePlay'), dict):
        item['onlinePlay'] = {**item['onlinePlay'], 'gameModesSince': since}
    if not observations:
        return item
    item['clientObservations'] = observations
    item['clientObservationsContractVersion'] = 1
    kinds = {o['kind'] for o in observations}
    # 0.1.443 (GameDeck GD-GSH-COOP-SINCE-VERSION, Sker Ritual): online play seen by a client for
    # this exact release, next to the game modes declared by the game.
    online_seen = [o for o in observations if o['kind'] in ('online_play_failed', 'online_play_working')]
    if online_seen and isinstance(item.get('onlinePlay'), dict):
        evidence = list(item['onlinePlay'].get('evidence') or [])
        for o in online_seen:
            evidence.append({'type': 'client_observation', 'result': 'failed' if o['kind'] == 'online_play_failed' else 'working',
                             'error': o.get('error'), 'observedBy': o.get('observedBy'), 'observedAt': o.get('observedAt'),
                             'report': o.get('report'), 'verified': False})
        last = online_seen[-1]
        item['onlinePlay'] = {**item['onlinePlay'], 'evidence': evidence,
                              'clientObserved': 'failed' if last['kind'] == 'online_play_failed' else 'working'}
    # 0.1.438: the same facts as flags, for clients that choose an edition before reading notes.
    item['clientObservationSummary'] = {'payloadIncomplete': 'payload_incomplete' in kinds,
                                        'declaredVersionContradicted': 'declared_version_contradicted' in kinds,
                                        'onlineVersionMismatch': 'online_version_mismatch' in kinds,
                                        'payloadSizeObserved': 'payload_size_observed' in kinds,
                                        'onlinePlayFailed': 'online_play_failed' in kinds, 'verified': False}
    if 'declared_version_contradicted' in kinds and isinstance(item.get('versionInfo'), dict):
        item['versionInfo'] = {**item['versionInfo'], 'contradictedByClientObservation': True, 'verified': False}
    return item


def for_host(host: str, now: float | None = None) -> list[dict]:
    """0.1.326: client-reported transfer health of a download host, until it expires."""
    import time
    from datetime import datetime
    host = str(host or '').casefold().removeprefix('www.')
    now = time.time() if now is None else now
    out = []
    for item in _bundle()[0].get('hosts') or []:
        if host != item['host'] and not host.endswith('.' + item['host']):
            continue
        try:
            if datetime.fromisoformat(item['expiresAt'].replace('Z', '+00:00')).timestamp() <= now:
                continue
        except (KeyError, ValueError):
            continue
        out.append(copy.deepcopy(item))
    return out
