"""Warm the browse caches once after start (0.1.309).

After each restart the first Discovery/ROM reads paid 1-2 s (cold SQLite pages,
per-revision facet caches) and a client page once got a proxy 502 during that window.
One background pass computes the same cached answers a client would request first.
Read-only; never blocks start-up; GSH_BROWSE_PREWARM=0 disables it.
"""
from __future__ import annotations

import os
import threading
import time

_THREAD: threading.Thread | None = None
STATE: dict = {'ran': False, 'seconds': None, 'errors': []}
# 0.1.445: inputs of the last pass without error. A repeat tick with the same inputs
# does nothing (see _inputs()).
_LAST_INPUTS: list = [None]


# 0.1.349 (GameDeck GD-GSH-DISCOVERY-LATENCY-20261119): GameDeck reads with
# client_domain=gamedeck, a separate cache key, and asks for three facet lists. The
# keys also change at midnight and when the snapshot is rebuilt, so the pass repeats
# (a cache hit costs nothing) instead of running once after start.
_SCOPES = ('', 'gamedeck')
_PC_FACETS = ('genre', 'source', 'platform')
REPEAT_SECONDS = 300


# 0.1.445: steps whose answers are kept only a short time (ROM pages, 60 s) or that scan
# a registry (media counters). A tick whose inputs did not change skips them: re-running
# them recomputed the same pages every 5 minutes for nobody. The other steps keep their
# answers without expiry, a hit costs a lookup; they still run at every tick because
# their caches are bounded and evict by size (storefront 32 entries, ROM families 128,
# ROM facets 256), and an evicted entry must come back here, not in a client request.
_SHORT_LIVED = frozenset({'rom_games_24', 'rom_games_48', 'rom_families_24', 'media_stats'})


def _pass(kept_only: bool = False) -> list[str]:
    from app.services import discovery_store, execution_context as execution, rom_discovery as rom, rom_families, storefront as sf
    # Same keyword sets as the routes in app/main.py, so the cache keys match.
    rom_page = dict(q='', platform='', region='', language='', source='', genre='', available_only=False,
                    has_candidates=False, acquirable_only=False, flag='', sort='title', offset=0,
                    content_type='game', catalog_revision='')
    steps = [
        ('rom_facets', '', lambda: rom.facets(content_type='game', catalog_revision='')),
        ('rom_games_24', '', lambda: rom.games(limit=24, **rom_page)),
        ('rom_games_48', '', lambda: rom.games(limit=48, **rom_page)),
        # 0.1.378: family facets cost 5-8 s per snapshot revision, paid by the first reader.
        ('rom_family_facets', '', lambda: rom_families.facets(content_type='game', catalog_revision='', platform='')),
        # 0.1.394: first pages of the family list (console Parcourir, clients' family home).
        ('rom_families_24', '', lambda: rom_families.games(q='', platform='', source='', genre='', region='', language='',
            available_only=False, has_candidates=False, acquirable_only=False, flag='', sort='title', limit=24,
            offset=0, content_type='game', catalog_revision='')),
        # 0.1.394: registry counters (4 s scan) ready before the Publication page asks.
        ('media_stats', '', _media_stats),
        # 0.1.395: identity counts of a snapshot built before they were stored in it.
        ('rom_identity_counts', '', _rom_identity_counts),
    ]
    for scope in _SCOPES:
        steps.append(('pc_home', scope, lambda: discovery_store.home(section_limit=12)))
        for kind in _PC_FACETS:
            steps.append(('pc_facets_' + kind, scope, lambda kind=kind: sf.facets(kind=kind, limit=50, include_extras=False)))
        steps.append(('pc_categories', scope, lambda: sf.categories(limit=48, include_extras=False)))
    if kept_only:
        steps = [step for step in steps if step[0] not in _SHORT_LIVED]
    errors = []
    for name, scope, step in steps:
        token = execution.select_scope(scope)
        try:
            step()
        except Exception as exc:  # index preparing, missing catalogue... next client request retries
            errors.append(f'{name}{"@" + scope if scope else ""}:{type(exc).__name__}')
        finally:
            execution.reset_scope(token)
    return errors


def _rom_identity_counts() -> None:
    from app.services import rom_identity
    rom_identity._active_counts()


def _media_stats() -> None:
    # 0.1.445: warm the counters only when none are held. Counters older than their 15 s
    # TTL are served and recomputed by the reader that asks (0.1.394); refreshing them
    # here started the 4 s registry scan every 5 minutes for nobody.
    from app.services import media_cache
    if not media_cache.stats_held():
        media_cache.stats()


def _stat(path) -> tuple | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _inputs() -> tuple:
    """0.1.445: what the cached answers of a pass depend on, read with a few stat calls.

    Every key the pass warms contains the storefront or ROM snapshot stamp, the local date
    and the rankings file; the published indexes are in it so that a new catalogue still
    starts the snapshot rebuild from here. Before, the pass ran every 5 minutes whatever
    changed: about 1,400 s of CPU a day on an idle server."""
    from app.services import discovery_rankings, execution_context as execution, rom_discovery as rom, storefront as sf
    import datetime as dt
    return (dt.date.today().isoformat(), _stat(sf._path()), _stat(sf._index_path()), execution.stamp(),
            _stat(rom._path()), rom._source_stamp(), _stat(discovery_rankings._path()))


def _run(delay: float, repeat: bool = False) -> None:
    time.sleep(delay)
    while True:
        try:
            inputs = _inputs()
        except Exception:
            inputs = None
        if inputs is not None and inputs == _LAST_INPUTS[0]:
            # Nothing a client reads first has changed: the short-lived steps are skipped,
            # the kept answers are looked up again (evicted ones come back), and the media
            # counters are warmed only when none are held (registry rebuild, cache clear).
            errors = _pass(kept_only=True)
            try:
                _media_stats()
            except Exception as exc:
                errors.append(f'media_stats:{type(exc).__name__}')
            STATE.update(skipped=STATE.get('skipped', 0) + 1, lastCheckAt=time.time())
            if errors:
                STATE.update(errors=errors)
                _LAST_INPUTS[0] = None  # a full pass at the next tick
        else:
            started = time.monotonic()
            errors = _pass()
            STATE.update(ran=True, seconds=round(time.monotonic() - started, 2), errors=errors,
                         passes=STATE.get('passes', 0) + 1, lastPassAt=time.time(), lastCheckAt=time.time())
            # A pass with an error (index preparing, missing catalogue) is tried again.
            _LAST_INPUTS[0] = inputs if not errors else None
        if not repeat:
            return
        time.sleep(REPEAT_SECONDS)


def start(delay: float = 8.0) -> bool:
    global _THREAD
    if os.getenv('GSH_BROWSE_PREWARM', '1').strip().lower() in {'0', 'false', 'off', 'no'}:
        return False
    if os.getenv('PYTEST_CURRENT_TEST') and os.getenv('GSH_BROWSE_PREWARM') is None:
        return False
    if _THREAD is not None and _THREAD.is_alive():
        return False
    _THREAD = threading.Thread(target=_run, args=(delay, True), name='gsh-browse-prewarm', daemon=True)
    _THREAD.start()
    return True
