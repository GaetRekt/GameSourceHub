from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Optional

from bs4 import BeautifulSoup

from app.structured_data import page_entities, node_types

RU_MONTHS = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4,
    "мая": 5, "июня": 6, "июля": 7, "августа": 8,
    "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
}
EN_MONTH_FORMATS = ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y")


def _iso(dt: datetime, *, keep_time: bool = True) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc).replace(microsecond=0)
    if not keep_time:
        dt = dt.replace(hour=0, minute=0, second=0)
    return dt.isoformat().replace("+00:00", "Z")


def normalize_date(value: str | None) -> Optional[str]:
    """Normalize common site date formats to an ISO-8601 UTC-ish representation.

    If the source gives a date without a timezone, we preserve the wall-clock value and
    mark it as UTC for a stable machine-readable Hydra timestamp. When only a date is
    known, midnight is used deliberately rather than inventing a time of day.
    """
    if not value:
        return None
    s = re.sub(r"\s+", " ", str(value)).strip()
    if not s:
        return None

    # ISO 8601 / RFC3339 from meta tags / JSON-LD.
    iso_candidate = s.replace("Z", "+00:00")
    try:
        return _iso(datetime.fromisoformat(iso_candidate))
    except ValueError:
        pass

    # dd.mm.yyyy[, hh:mm] or dd/mm/yyyy.
    m = re.search(r"\b(\d{1,2})[./](\d{1,2})[./](20\d{2})(?:\s*[, ]\s*(\d{1,2}):(\d{2}))?\b", s)
    if m:
        day, month, year = map(int, m.group(1, 2, 3))
        hour = int(m.group(4) or 0)
        minute = int(m.group(5) or 0)
        if month > 12 and 1 <= day <= 12:
            day, month = month, day
        try:
            return _iso(datetime(year, month, day, hour, minute), keep_time=bool(m.group(4)))
        except ValueError:
            return None

    # Russian long date used by Online-Fix.
    m = re.search(
        r"\b(\d{1,2})\s+(января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)\s+(20\d{2})(?:\s*,\s*(\d{1,2}):(\d{2}))?\b",
        s,
        flags=re.I,
    )
    if m:
        day = int(m.group(1)); month = RU_MONTHS[m.group(2).lower()]; year = int(m.group(3))
        hour = int(m.group(4) or 0); minute = int(m.group(5) or 0)
        try:
            return _iso(datetime(year, month, day, hour, minute), keep_time=bool(m.group(4)))
        except ValueError:
            return None

    # English dates such as "Oct 17, 2025".
    cleaned = re.sub(r"\s+", " ", s).strip(" .")
    for fmt in EN_MONTH_FORMATS:
        try:
            return _iso(datetime.strptime(cleaned, fmt), keep_time=False)
        except ValueError:
            continue

    # yyyy-mm-dd when from visible text, without a time.
    m = re.search(r"\b(20\d{2})-(\d{2})-(\d{2})\b", s)
    if m:
        try:
            return _iso(datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))), keep_time=False)
        except ValueError:
            return None
    return None


def extract_structured_dates(soup: BeautifulSoup) -> tuple[Optional[str], Optional[str]]:
    """Return (published_at, updated_at) from standard metadata/JSON-LD/time tags."""
    published = None
    updated = None

    published_selectors = (
        ('meta[property="article:published_time"]', "content"),
        ('meta[name="date"]', "content"),
        ('meta[name="datePublished"]', "content"),
        ('meta[itemprop="datePublished"]', "content"),
    )
    updated_selectors = (
        ('meta[property="article:modified_time"]', "content"),
        ('meta[name="last-modified"]', "content"),
        ('meta[name="dateModified"]', "content"),
        ('meta[itemprop="dateModified"]', "content"),
    )
    for selector, attr in published_selectors:
        tag = soup.select_one(selector)
        if tag and tag.get(attr):
            published = normalize_date(tag.get(attr))
            if published:
                break
    for selector, attr in updated_selectors:
        tag = soup.select_one(selector)
        if tag and tag.get(attr):
            updated = normalize_date(tag.get(attr))
            if updated:
                break

    # A game's release date and a comment date are not article publication dates.
    for node in page_entities(soup):
        if node_types(node) & {"videogame", "game", "softwareapplication", "product"}:
            continue
        if published is None and node.get("datePublished"):
            published = normalize_date(node.get("datePublished"))
        if updated is None and node.get("dateModified"):
            updated = normalize_date(node.get("dateModified"))
        if published and updated:
            break

    if published is None:
        # Prefer time tags clearly marked as publication dates.
        for t in soup.select('time[datetime]'):
            from app.page_metadata import _identity_node_is_untrusted
            if _identity_node_is_untrusted(t):
                continue
            cls = " ".join(t.get("class") or []).lower()
            itemprop = str(t.get("itemprop") or "").lower()
            if any(x in cls for x in ("publish", "posted", "entry-date")) or "datepublished" in itemprop:
                published = normalize_date(t.get("datetime"))
                if published:
                    break
    if updated is None:
        for t in soup.select('time[datetime]'):
            from app.page_metadata import _identity_node_is_untrusted
            if _identity_node_is_untrusted(t):
                continue
            cls = " ".join(t.get("class") or []).lower()
            itemprop = str(t.get("itemprop") or "").lower()
            if any(x in cls for x in ("modified", "updated")) or "datemodified" in itemprop:
                updated = normalize_date(t.get("datetime"))
                if updated:
                    break
    return published, updated


def extract_onlinefix_dates(soup: BeautifulSoup) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Return (published_at_on_site, updated_at_on_site, game_release_date)."""
    published, updated = extract_structured_dates(soup)
    text = " ".join(soup.stripped_strings)

    release = None
    m = re.search(r"(?:Релиз\s+игры|Game\s+release)\s*:\s*(\d{1,2}[./]\d{1,2}[./]20\d{2})", text, re.I)
    if m:
        release = normalize_date(m.group(1))

    # Site update notice, e.g. "Обновлено 15 августа 2026, 12:35".
    if updated is None:
        m = re.search(
            r"(?:Обновлено|Updated?)\s+((?:\d{1,2}\s+[А-Яа-яA-Za-z]+\s+20\d{2})(?:\s*,\s*\d{1,2}:\d{2})?)",
            text,
            re.I,
        )
        if m:
            updated = normalize_date(m.group(1))

    # DLE/Online-Fix commonly renders the article publication date as a natural-language
    # date near the article header. This intentionally ignores numeric "Game release" dates.
    if published is None:
        m = re.search(
            r"\b(\d{1,2}\s+(?:января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)\s+20\d{2}(?:\s*,\s*\d{1,2}:\d{2})?)\b",
            text,
            re.I,
        )
        if m:
            published = normalize_date(m.group(1))
    return published, updated, release


def extract_gogrev_dates(soup: BeautifulSoup) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Return (page_published_at, archive_updated_at, game_release_date)."""
    published, structured_updated = extract_structured_dates(soup)
    text = " ".join(soup.stripped_strings)
    release = None
    archive_update = structured_updated

    m = re.search(r"\bReleased\s+([A-Za-z]{3,9}\s+\d{1,2},\s+20\d{2})\b", text, re.I)
    if m:
        release = normalize_date(m.group(1))
    m = re.search(r"\bArchive\s+Update\s+([A-Za-z]{3,9}\s+\d{1,2},\s+20\d{2})\b", text, re.I)
    if m:
        archive_update = normalize_date(m.group(1)) or archive_update
    return published, archive_update, release
