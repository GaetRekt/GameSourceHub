"""Release year a source states on its page, for games still without identity (0.1.398).

Several games share a name at IGDB. A release year stated by the source separates them, and
some sources only state it on the page, not in the title. Game PC ISO does: each article has a
« Release » row. Its collector keeps that year since 0.1.398, but the versions collected before
do not have it and a complete scan of that source reads about 38 000 articles.

Identity only needs the year of the games it could not identify, a few hundred. Their pages are
read once with the source's own reader (same address check, same pace, same identity), a bounded
number per pass, and the answer is kept: the year, or the fact that the page states none.

Nothing here decides an identity. The year only reaches the title lookup as evidence.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Iterable

from app import db
from app.paths import STATE_ROOT
from app.services.identity_titles import _item_source_title

CACHE_PATH = Path(STATE_ROOT) / "data" / "identity-cache" / "source-release-years.json"
CACHE_VERSION = 1
YEAR_TTL = 365 * 86400          # a stated year does not change
NONE_TTL = 30 * 86400           # the page states none: look again in a month
DEFAULT_PAGES_PER_PASS = 800
MAX_SECONDS_PER_PASS = 900
MAX_CONSECUTIVE_FAILURES = 8
_YEAR_TAIL = re.compile(r"\((?:19|20)\d{2}\)\s*$")


def _valid_year(value: Any) -> int | None:
    try:
        year = int(value)
    except (TypeError, ValueError):
        return None
    return year if 1970 <= year <= time.gmtime().tm_year + 1 else None


def _read_cache() -> dict[str, dict[str, Any]]:
    from app.services.identity_providers import _read_json
    raw = _read_json(CACHE_PATH)
    pages = raw.get("pages") if isinstance(raw, dict) and raw.get("version") == CACHE_VERSION else None
    return pages if isinstance(pages, dict) else {}


def _write_cache(pages: dict[str, dict[str, Any]]) -> None:
    from app.services.identity_providers import _write_json_atomic
    _write_json_atomic(CACHE_PATH, {"version": CACHE_VERSION, "pages": pages})


def _fresh(entry: Any, now: float) -> bool:
    if not isinstance(entry, dict):
        return False
    ttl = YEAR_TTL if _valid_year(entry.get("year")) else NONE_TTL
    return now - float(entry.get("checked_at") or 0) < ttl


def _readers() -> dict[str, tuple[str, Any]]:
    """Source name → (slug, collector class) for collectors that can read a year from a page."""
    from app.plugins import PLUGINS
    return {
        str(getattr(cls, "name", "")): (slug, cls)
        for slug, cls in PLUGINS.items()
        if callable(getattr(cls, "page_release_year", None)) and getattr(cls, "name", "")
    }


def _scan_running(slug: str) -> bool:
    try:
        from app.services import runner
        return bool(runner.is_running(slug))
    except Exception:
        return False


def _item_year(item: Any) -> int | None:
    extra = getattr(item, "extra", None)
    return _valid_year(extra.get("source_release_year")) if isinstance(extra, dict) else None


def stated_year(item: Any, pages: dict[str, dict[str, Any]] | None = None) -> int | None:
    """Year the source states for this version: kept by the collector, else read from its page."""
    year = _item_year(item)
    if year:
        return year
    url = str(getattr(item, "page_url", "") or "")
    if not url:
        return None
    entry = (pages if pages is not None else _read_cache()).get(url)
    return _valid_year(entry.get("year")) if isinstance(entry, dict) else None


def evidence_title(rows: list[Any], pages: dict[str, dict[str, Any]] | None = None) -> str:
    """Source title of a group, followed by the stated year when the title does not end with one."""
    title = _item_source_title(rows[0]) if rows else ""
    if not title or _YEAR_TAIL.search(title):
        return title
    pages = pages if pages is not None else _read_cache()
    for item in rows:
        year = stated_year(item, pages)
        if year:
            return f"{title} ({year})"
    return title


def pages_per_pass() -> int:
    """Pages read per identity pass; ``GSH_SOURCE_YEAR_PAGES=0`` turns the reading off."""
    try:
        return max(0, min(int(os.getenv("GSH_SOURCE_YEAR_PAGES", str(DEFAULT_PAGES_PER_PASS))), 20000))
    except ValueError:
        return DEFAULT_PAGES_PER_PASS


def ensure(groups: Iterable[list[Any]], *, log: Callable[[str], None] | None = None,
           limit: int | None = None) -> dict[str, Any]:
    """Read the stated year of the groups that lack one, at most ``limit`` pages.

    ``groups`` are the versions of each game still without identity. A group needs one year:
    its first page that gives one is enough. A page that cannot be read is tried again at the
    next pass; one that states no year is kept for a month. Never raises: identity goes on
    without the year.
    """
    stats = {"wanted": 0, "read": 0, "years": 0, "none": 0, "failed": 0, "left": 0, "skipped_disabled": 0, "skipped_running": 0}
    limit = pages_per_pass() if limit is None else max(0, int(limit))
    try:
        readers = _readers()
    except Exception:
        return stats
    if not readers:
        return stats
    now = time.time()
    pages = _read_cache()
    wanted: dict[str, list[str]] = {}
    for rows in groups:
        if any(_item_year(item) for item in rows):
            continue
        candidates = [item for item in rows if str(getattr(item, "source", "") or "") in readers and getattr(item, "page_url", None)]
        if not candidates or any(_valid_year((pages.get(str(item.page_url)) or {}).get("year")) for item in candidates):
            continue
        for item in candidates:
            url = str(item.page_url)
            if not _fresh(pages.get(url), now):
                wanted.setdefault(str(item.source), [])
                if url not in wanted[str(item.source)]:
                    wanted[str(item.source)].append(url)
                break                                  # one page per game and per pass
    stats["wanted"] = sum(len(urls) for urls in wanted.values())
    if not stats["wanted"] or limit <= 0:
        stats["left"] = stats["wanted"]
        return stats
    deadline = time.monotonic() + MAX_SECONDS_PER_PASS
    changed = False
    for source, urls in wanted.items():
        slug, cls = readers[source]
        if _scan_running(slug):
            # The scan of this source is reading the site now: do not add a second reader.
            stats["skipped_running"] += len(urls)
            continue
        try:
            stored = db.get_source_config(slug)
            if not stored.get("enabled", True):
                stats["skipped_disabled"] += len(urls)
                continue
            config = dict(stored.get("config") or {})
            config["browser_fallback"] = False        # a plain page read, never a browser
            reader = cls(config, lambda _line: None)
        except Exception:
            stats["failed"] += len(urls)
            continue
        if log:
            log(f"Année de sortie : {min(len(urls), limit - stats['read'])} page(s) {source} à lire")
        failures = 0
        try:
            for url in urls:
                if stats["read"] >= limit or time.monotonic() > deadline or failures >= MAX_CONSECUTIVE_FAILURES:
                    break
                stats["read"] += 1
                try:
                    _page, body = reader.fetch(url)
                    year = _valid_year(cls.page_release_year(body))
                except Exception:
                    failures += 1
                    stats["failed"] += 1
                    continue
                failures = 0
                pages[url] = {"year": year, "checked_at": int(now), "source": slug}
                changed = True
                stats["years" if year else "none"] += 1
        finally:
            try:
                reader.close()
            except Exception:
                pass
    stats["left"] = max(0, stats["wanted"] - stats["years"] - stats["none"] - stats["skipped_disabled"])
    if changed:
        try:
            _write_cache(pages)
        except Exception:
            pass
    if log and stats["read"]:
        log(f"Année de sortie : {stats['years']} trouvée(s), {stats['none']} page(s) sans année, "
            f"{stats['failed']} en échec, {stats['left']} restante(s)")
    return stats
