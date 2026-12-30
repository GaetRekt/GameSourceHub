"""Game launch dates for « recent releases » (0.1.417).

A source page often carries a date that is not the game's: the day the site posted or
updated the release. Seen in production on 1 December 2026: a ROM site dated
« My Lovely Daughter: ReBorn » (released in 2023) on the day of its post, and PC rows mix
the dates declared by each source. Recent releases therefore rank games only by the
launch date IGDB gives for the game (PC) or for the game on that console (ROM). A game
without that date is not shown as a recent release; nothing is guessed from source pages.
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Any

CONTRACT_VERSION = 1
PC_PROVENANCE = 'igdb_first_release_date'
ROM_PROVENANCE = 'igdb_platform_release_date'
SOURCE_PROVENANCE = 'source_declared'
_DATE = re.compile(r'\d{4}-\d{2}-\d{2}')


def valid(value: Any) -> str:
    """``YYYY-MM-DD`` of a plausible date (1970 to one year ahead), else ``''``."""
    raw = str(value or '').strip()[:10]
    if not _DATE.fullmatch(raw):
        return ''
    try:
        date = dt.date.fromisoformat(raw)
    except ValueError:
        return ''
    return raw if dt.date(1970, 1, 1) <= date <= dt.date.today() + dt.timedelta(days=370) else ''


def released(value: Any, today: str | None = None) -> str:
    """The date if the game is out (launch date today or before), else ``''``."""
    date = valid(value)
    return date if date and date <= (today or dt.date.today().isoformat()) else ''


def capabilities(domain: str) -> dict[str, Any]:
    rom = domain == 'rom'
    return {'launchDateContractVersion': CONTRACT_VERSION,
            'launchDateProvenance': ROM_PROVENANCE if rom else PC_PROVENANCE,
            'launchDateMeaning': ('first_release_of_the_game_on_this_console_per_igdb' if rom
                                  else 'first_release_of_the_game_per_igdb'),
            'recentReleasesBasis': 'launch_date_only_never_source_or_catalogue_dates',
            'recentReleasesSort': 'released_desc' if rom else 'new_releases',
            'recentReleasesExcludesUndatedAndUpcoming': True}
