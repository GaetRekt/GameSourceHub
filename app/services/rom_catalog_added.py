"""When each ROM game first appeared in the GameSourceHub catalogue (0.1.385, ROMDeck GSH-ROM-20261127-99).

``catalogAddedAt`` is the start time of the first ROM snapshot build that contained the
game. It is not a release date, nor the date a source published the file. Games already
in the catalogue when tracking started have no date: their status is
``present_at_tracking_start``. Nothing is guessed from source pages or titles.

The register is kept outside the snapshot (``data/identity/rom/catalog-first-seen.json``)
so a rebuild, a rollback or a new snapshot version never resets it. A game whose id
changes keeps the earliest date known for any of its aliases.
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

CONTRACT_VERSION = 1
STATUS_DATED = 'first_seen_in_catalog'
STATUS_BASELINE = 'present_at_tracking_start'
_LOCK = threading.Lock()


def _path() -> Path:
    from app.paths import state_root
    return state_root() / 'data/identity/rom/catalog-first-seen.json'


def load() -> dict:
    try:
        data = json.loads(_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or not isinstance(data.get('games'), dict):
        return {}
    return data


_TRACKING: dict = {'stamp': None, 'value': None}


def tracking_started_at() -> str | None:
    # 0.1.394: every catalogue bootstrap read and parsed the whole register (5.6 MB in
    # production) for this one value; it is now kept until the file changes.
    try:
        st = _path().stat()
    except OSError:
        return None
    stamp = (str(_path()), st.st_mtime_ns, st.st_size)
    if _TRACKING['stamp'] == stamp:
        return _TRACKING['value']
    value = load().get('trackingStartedAt')
    _TRACKING.update(stamp=stamp, value=value)
    return value


def assign(game_ids, aliases, build_started: str, register: dict | None = None) -> tuple[dict, dict]:
    """Return ({game_id: date or None}, updated register) for the games of a new snapshot.

    ``aliases`` maps a former id to its current game id. A game already known keeps its
    date; a game known under an alias takes the earliest known date of those aliases; a
    new game gets ``build_started``. The first build ever marks every game as present at
    the start of tracking (date ``None``).
    """
    register = dict(register if register is not None else load())
    known = dict(register.get('games') or {})
    first_build = not register.get('trackingStartedAt')
    by_game: dict[str, list[str]] = {}
    for alias, gid in (aliases or {}).items():
        if gid:
            by_game.setdefault(gid, []).append(alias)
    out = {}
    for gid in game_ids:
        if gid in known:
            value = known[gid]
        else:
            seen = [known[a] for a in by_game.get(gid, []) if a in known]
            if seen:
                dated = [v for v in seen if v]
                value = min(dated) if dated and len(dated) == len(seen) else None
            else:
                value = None if first_build else build_started
        out[gid] = value
        known[gid] = value
    register = {'contractVersion': CONTRACT_VERSION,
                'trackingStartedAt': register.get('trackingStartedAt') or build_started,
                'games': known}
    return out, register


def save(register: dict) -> None:
    path = _path()
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(register, separators=(',', ':'), sort_keys=True), encoding='utf-8')
        os.replace(tmp, path)


def card_fields(value) -> dict:
    return {'catalogAddedAt': value or None,
            'catalogAddedAtStatus': STATUS_DATED if value else STATUS_BASELINE}


def capabilities() -> dict:
    return {'catalogAddedAtContractVersion': CONTRACT_VERSION,
            'catalogAddedAtMeaning': 'first_rom_snapshot_containing_the_game_not_release_or_source_publication_date',
            'catalogAddedAtStatuses': [STATUS_DATED, STATUS_BASELINE],
            'catalogTrackingStartedAt': tracking_started_at(),
            'addedSortOrder': 'dated_games_newest_first_then_games_present_at_tracking_start_by_title'}
