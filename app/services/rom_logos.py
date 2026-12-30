"""Read the optional, locally imported ROM logo index on game details."""
from __future__ import annotations

import sqlite3
import unicodedata
from contextlib import closing

from app.paths import state_root

SCHEMA = """
CREATE TABLE titles(
    platform TEXT, title TEXT, provider TEXT, game_id TEXT,
    PRIMARY KEY(platform, title, provider, game_id)
) WITHOUT ROWID;
CREATE TABLE logos(
    provider TEXT, game_id TEXT, region TEXT, url TEXT,
    PRIMARY KEY(provider, game_id, region, url)
) WITHOUT ROWID;
PRAGMA user_version=1;
"""


def title_key(title: str) -> str:
    chars = unicodedata.normalize("NFC", title.casefold())
    return " ".join("".join(c if c.isalnum() else " " for c in chars).split())


def index_path():
    return state_root() / "data/identity/rom/logos.sqlite3"


def for_game(platform: str, titles: list[str | None], regions: list[str]) -> dict | None:
    keys = list(dict.fromkeys(title_key(title) for title in titles[:24] if isinstance(title, str)))
    keys = [key for key in keys if key]
    if not keys:
        return None
    try:
        with closing(sqlite3.connect(index_path().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            if db.execute("PRAGMA user_version").fetchone()[0] != 1:
                return None
            slots = ",".join("?" for _ in keys)
            games = db.execute(
                f"SELECT DISTINCT provider,game_id FROM titles WHERE platform=? AND title IN ({slots}) LIMIT 2",
                [platform, *keys],
            ).fetchall()
            if len(games) != 1:
                return None
            provider, game_id = games[0]
            options = db.execute(
                "SELECT region,url FROM logos WHERE provider=? AND game_id=? ORDER BY region,url LIMIT 80", games[0]
            ).fetchall()
    except (OSError, sqlite3.Error):
        return None

    unique_regions = {r.casefold() for r in regions}
    aliases = {"usa": "north america", "uk": "europe"}
    wanted = {aliases.get(r, r) for r in unique_regions}
    regional = [(region, url) for region, url in options if region in wanted]
    generic = [(region, url) for region, url in options if region in {"", "world"}]
    candidates = regional if len(wanted) == 1 and regional else generic
    if not candidates:
        return None
    region, url = min(candidates, key=lambda value: (value[0] != "world", value[1]))
    return {"url": url, "provider": provider, "providerGameId": game_id, "region": region or None,
            "matching": "unique_title_and_platform", "platformIdentityVerified": True}
