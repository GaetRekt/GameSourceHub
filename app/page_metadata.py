from __future__ import annotations

import html
import os
import re
from typing import Any
from urllib.parse import urljoin, urlparse

from app.structured_data import page_entities, node_types

_STEAM_URL_RE = re.compile(r"^https?://(?:store\.steampowered\.com|steamcommunity\.com|steamdb\.info)/app/(\d{1,10})(?:/|$|[?#])", re.I)
_STEAM_EXPLICIT_RE = re.compile(r"\b(?:steam\s*(?:store\s*)?(?:app\s*)?id|steamid)\s*[:#=\-]?\s*(\d{2,10})\b", re.I)
_GOG_URL_RE = re.compile(r"^https?://(?:www\.)?gog\.com/(?:[a-z]{2}/)?game/([a-z0-9][a-z0-9_\-]*)", re.I)
_IGDB_URL_RE = re.compile(r"^https?://(?:www\.)?igdb\.com/games/([a-z0-9][a-z0-9\-]*)", re.I)
_SGDB_URL_RE = re.compile(r"^https?://(?:www\.)?steamgriddb\.com/game/(\d{1,12})(?:/|$|[?#])", re.I)


def _http_url(value: Any, base_url: str = "") -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        full = urljoin(base_url, raw)
        parsed = urlparse(full)
    except Exception:
        return ""
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        return ""
    return full


def _jsonld_names(value: Any) -> list[str]:
    names: list[str] = []
    items = value if isinstance(value, list) else [value]
    for item in items:
        if isinstance(item, str):
            text = re.sub(r"\s+", " ", item).strip()
        elif isinstance(item, dict):
            text = re.sub(r"\s+", " ", str(item.get("name") or item.get("legalName") or "")).strip()
        else:
            text = ""
        if text and text.casefold() not in {x.casefold() for x in names}:
            names.append(text[:128])
        if len(names) >= 8:
            break
    return names


def _is_generic_media(url: str) -> bool:
    try:
        parsed = urlparse(str(url or ""))
    except Exception:
        return True
    host = (parsed.hostname or "").casefold()
    path = (parsed.path or "").casefold()
    if host.endswith("gravatar.com"):
        return True
    if path.endswith("/uploads/pictures/logo1.png"):
        return True
    if re.search(r"(?:logo|favicon|sprite|pixel|1x1|banner-ad|adservice)", path, re.I):
        return True
    return False


def _image_url(img: Any, page_url: str) -> str:
    # Lazy placeholders often have an unusable src while the actual poster lives
    # in data-original/data-srcset. Try every hint instead of discarding the image.
    for attr in ("data-src", "data-lazy-src", "data-original", "src"):
        url = _http_url(img.get(attr), page_url)
        if url and not _is_generic_media(url):
            return url
    choices = []
    for raw in str(img.get("data-srcset") or img.get("srcset") or "").split(",")[:32]:
        parts = raw.strip().split()
        if not parts:
            continue
        url = _http_url(parts[0], page_url)
        if not url or _is_generic_media(url):
            continue
        try:
            weight = float(parts[1][:-1]) if len(parts) > 1 else 0
        except ValueError:
            weight = 0
        choices.append((weight, url))
    return max(choices, default=(0, ""))[1]


def extract_article_cover(soup: Any, page_url: str = "") -> str:
    """First plausible in-article poster, skipping site logos and widgets."""
    try:
        root = soup.select_one(
            "article .entry-content, article, .full-text, .full-news, .entry-content, .post-content, .single-post, main"
        ) or soup
        images = root.find_all("img", limit=40)
    except Exception:
        return ""
    ranked: list[tuple[int, str]] = []
    for img in images:
        if _identity_node_is_untrusted(img):
            continue
        url = _image_url(img, page_url)
        if not url or _is_generic_media(url):
            continue
        classes = " ".join(img.get("class") or []).casefold()
        alt = str(img.get("alt") or "").casefold()
        if re.search(r"logo|avatar|smil|emoji|advert", f"{classes} {alt}"):
            continue
        try:
            width = int(re.sub(r"\D", "", str(img.get("width") or "0")) or 0)
            height = int(re.sub(r"\D", "", str(img.get("height") or "0")) or 0)
        except (TypeError, ValueError):
            width = height = 0
        if (width and width < 120) or (height and height < 120):
            continue
        score = 0
        if "wp-post-image" in classes or "attachment-post-thumbnail" in classes:
            score += 8
        if re.search(r"/uploads/(?:posts|images)/|/wp-content/uploads/", url, re.I):
            score += 4
        if width >= 300 or height >= 300:
            score += 2
        ranked.append((score, url))
    if not ranked:
        return ""
    ranked.sort(key=lambda item: item[0], reverse=True)
    return ranked[0][1]


def extract_article_screenshots(soup: Any, page_url: str = "") -> list[str]:
    """Read only explicit screenshot galleries/sections of the main article."""
    root = soup.select_one("article .entry-content, article, .full-text, .entry-content, .post-content, main")
    if root is None:
        return []
    images = list(root.select(".screenshots img, .gallery img, img[itemprop='screenshot']"))[:40]
    for heading in root.find_all(["h2", "h3", "h4", "strong"], limit=200):
        text = heading.get_text(" ", strip=True)
        if not re.fullmatch(r"\s*(?:screenshots?|captures?(?: d['’]écran)?)(?:\s*\([^)]*\))?\s*:?\s*", text, re.I) or _identity_node_is_untrusted(heading):
            continue
        sibling = heading.find_next_sibling()
        if sibling is None and heading.parent and heading.parent.name == "p":
            sibling = heading.parent.find_next_sibling()
        for _ in range(12):
            if sibling is None or sibling.name in {"h2", "h3", "h4"}:
                break
            images.extend([sibling] if sibling.name == "img" else sibling.find_all("img", limit=40))
            sibling = sibling.find_next_sibling()
        break
    out = []
    for img in images[:80]:
        if _identity_node_is_untrusted(img):
            continue
        url = _image_url(img, page_url)
        link = img.find_parent("a", href=True)
        full = _http_url(link.get("href"), page_url) if link else ""
        if full and re.search(r"\.(?:jpe?g|png|webp|avif)(?:[?#]|$)", full, re.I) and not _is_generic_media(full):
            url = full
        if url and url not in out:
            out.append(url)
        if len(out) >= 12:
            break
    return out


def _collect_image(value: Any, base_url: str, out: list[str]):
    if isinstance(value, str):
        u = _http_url(value, base_url)
        if u and u not in out:
            out.append(u)
    elif isinstance(value, dict):
        for key in ("url", "contentUrl", "thumbnailUrl"):
            if key in value:
                _collect_image(value.get(key), base_url, out)
    elif isinstance(value, list):
        for x in value:
            _collect_image(x, base_url, out)


def _identity_node_is_untrusted(node: Any) -> bool:
    """Exclude navigation/recommendation/comment widgets from identity discovery."""
    blocked = re.compile(r"(?:related|recommend|recent|popular|sidebar|footer|comment|widget|menu|nav|breadcrumb|social)", re.I)
    cur = node
    for _ in range(6):
        if cur is None:
            break
        name = str(getattr(cur, "name", "") or "").casefold()
        if name in {"footer", "nav", "aside"}:
            return True
        try:
            classes = " ".join(cur.get("class") or [])
            ident = str(cur.get("id") or "")
        except Exception:
            classes = ident = ""
        if blocked.search(classes + " " + ident):
            return True
        cur = getattr(cur, "parent", None)
    return False


def _explicit_steam_text_from_main(soup: Any) -> int:
    """Read Steam AppID only from compact, labelled main-content fragments."""
    try:
        root = soup.select_one("article, .entry-content, .post-content, .single-post, main") or soup
        nodes = root.find_all(["p", "li", "div", "span", "td", "tr", "strong", "b"], limit=1800)
    except Exception:
        return 0
    for node in nodes:
        if _identity_node_is_untrusted(node):
            continue
        try:
            text = re.sub(r"\s+", " ", node.get_text(" ", strip=True) or "").strip()
        except Exception:
            continue
        if not text or len(text) > 180:
            continue
        m = _STEAM_EXPLICIT_RE.search(text)
        if m:
            try:
                return int(m.group(1))
            except (TypeError, ValueError):
                pass
    return 0


def extract_page_metadata(soup: Any, page_url: str = "", *, allow_unique_steam_link: bool = True) -> dict[str, Any]:
    """Extract conservative store identity and media from a scraped game page.

    The Steam AppID is accepted from compact labelled main-content metadata, explicit
    machine-readable hints, or (when enabled) one unique contextual Steam link. Links
    inside recommendation/footer/comment widgets are ignored. Images are limited to page-level
    OpenGraph/Twitter/JSON-LD media; arbitrary inline images/logos are intentionally
    ignored.
    """
    external_ids: dict[str, str] = {}
    artwork: dict[str, str] = {}
    screenshots: list[str] = []
    steam_candidates: set[int] = set()
    description = ""
    developers: list[str] = []
    publishers: list[str] = []
    genres: list[str] = []
    platforms: list[str] = []
    release_date = None

    explicit_steam = _explicit_steam_text_from_main(soup)
    steam_identity_source = "explicit_text" if explicit_steam else None

    try:
        anchors = soup.find_all("a", href=True)
    except Exception:
        anchors = []
    for a in anchors:
        href = _http_url(a.get("href"), page_url)
        if not href or _identity_node_is_untrusted(a):
            continue
        sm = _STEAM_URL_RE.search(href)
        if sm:
            try:
                steam_candidates.add(int(sm.group(1)))
            except (TypeError, ValueError):
                pass
        gm = _GOG_URL_RE.search(href)
        if gm and "gog_slug" not in external_ids:
            external_ids["gog_slug"] = gm.group(1)
        im = _IGDB_URL_RE.search(href)
        if im and "igdb_slug" not in external_ids:
            external_ids["igdb_slug"] = im.group(1)
        smg = _SGDB_URL_RE.search(href)
        if smg and "steamgriddb_game_id" not in external_ids:
            external_ids["steamgriddb_game_id"] = smg.group(1)

    # Explicit machine-readable AppID hints are stronger than generic page links.
    # Only Steam-labelled attribute/meta names are accepted; bare data-appid is too
    # common on unrelated widgets and is deliberately ignored.
    for attr in ('data-steam-appid','data-steamid','data-steam-id'):
        try: nodes=soup.find_all(attrs={attr: True})
        except Exception: nodes=[]
        for node in nodes:
            if _identity_node_is_untrusted(node):
                continue
            raw=str(node.get(attr) or '').strip()
            if raw.isdigit(): explicit_steam=int(raw); steam_identity_source="explicit_attribute"; break
        if explicit_steam:break
    for name in ('steam_appid','steam:app_id','steam-appid','steam_appid'):
        try: tag=soup.find('meta',attrs={'name':name}) or soup.find('meta',attrs={'property':name})
        except Exception: tag=None
        raw=str(tag.get('content') or '').strip() if tag else ''
        if raw.isdigit(): explicit_steam=int(raw); steam_identity_source="explicit_meta"; break

    jsonld_images: list[str] = []
    for node in page_entities(soup, page_url):
        identifier=node.get('identifier')
        identifiers=identifier if isinstance(identifier,list) else ([identifier] if identifier else [])
        for ident in identifiers:
            if isinstance(ident,dict):
                prop=str(ident.get('propertyID') or ident.get('name') or '').casefold()
                value=str(ident.get('value') or '').strip()
                if 'steam' in prop and value.isdigit(): explicit_steam=int(value); steam_identity_source='jsonld_identifier'
            elif isinstance(ident,str):
                mm=_STEAM_EXPLICIT_RE.search(ident)
                if mm: explicit_steam=int(mm.group(1)); steam_identity_source='jsonld_identifier'
        for key in ("sameAs", "url"):
            vals = node.get(key)
            if not isinstance(vals, list):
                vals = [vals] if vals else []
            for value in vals:
                href = _http_url(value, page_url)
                if not href:
                    continue
                sm = _STEAM_URL_RE.search(href)
                if sm:
                    try:
                        steam_candidates.add(int(sm.group(1)))
                    except (TypeError, ValueError):
                        pass
                gm = _GOG_URL_RE.search(href)
                if gm and "gog_slug" not in external_ids:
                    external_ids["gog_slug"] = gm.group(1)
                im = _IGDB_URL_RE.search(href)
                if im and "igdb_slug" not in external_ids:
                    external_ids["igdb_slug"] = im.group(1)
                smg = _SGDB_URL_RE.search(href)
                if smg and "steamgriddb_game_id" not in external_ids:
                    external_ids["steamgriddb_game_id"] = smg.group(1)
        if "image" in node:
            _collect_image(node.get("image"), page_url, jsonld_images)
        if "screenshot" in node:
            _collect_image(node.get("screenshot"), page_url, screenshots)
        if node_types(node) & {"videogame", "softwareapplication", "game", "product"}:
            raw_desc = str(node.get("description") or node.get("abstract") or "").strip()
            if raw_desc and len(raw_desc) > len(description):
                description = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw_desc))).strip()[:2000]
            for name in _jsonld_names(node.get("developer") or node.get("creator") or node.get("author")):
                if name not in developers:
                    developers.append(name)
            for name in _jsonld_names(node.get("publisher") or node.get("sourceOrganization")):
                if name not in publishers:
                    publishers.append(name)
            for name in _jsonld_names(node.get("genre")):
                if name not in genres:
                    genres.append(name)
            for name in _jsonld_names(node.get("gamePlatform")):
                if name not in platforms:
                    platforms.append(name)
            if not release_date and node_types(node) & {"videogame", "game"} and node.get("datePublished"):
                from app.site_dates import normalize_date
                release_date = normalize_date(node.get("datePublished"))

    steam_appid = explicit_steam or (next(iter(steam_candidates)) if allow_unique_steam_link and len(steam_candidates) == 1 else 0)
    if steam_appid and not steam_identity_source and allow_unique_steam_link and len(steam_candidates) == 1:
        steam_identity_source = "unique_page_link"
    if steam_appid > 0:
        external_ids["steam_appid"] = str(steam_appid)

    meta_images: list[str] = []
    for prop in ("og:image", "og:image:secure_url", "twitter:image", "twitter:image:src"):
        try:
            tag = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
        except Exception:
            tag = None
        if tag:
            u = _http_url(tag.get("content"), page_url)
            if u and u not in meta_images:
                meta_images.append(u)
    try:
        link = soup.find("link", attrs={"rel": lambda v: v and "image_src" in (v if isinstance(v, list) else [v])})
    except Exception:
        link = None
    if link:
        u = _http_url(link.get("href"), page_url)
        if u and u not in meta_images:
            meta_images.append(u)

    candidates = [u for u in (meta_images + [x for x in jsonld_images if x not in meta_images]) if not _is_generic_media(u)]
    screenshots = [u for u in screenshots if not _is_generic_media(u)]
    if candidates:
        artwork["cover"] = candidates[0]
    if not artwork.get("cover"):
        poster = extract_article_cover(soup, page_url)
        if poster:
            artwork["cover"] = poster
    for u in candidates[1:9]:
        if u not in screenshots:
            screenshots.append(u)
    for url in extract_article_screenshots(soup, page_url):
        if url not in screenshots:
            screenshots.append(url)
    screenshots = [u for u in screenshots if u != artwork.get("cover")][:12]

    if not description:
        for prop in ("og:description", "twitter:description", "description"):
            try:
                tag = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
            except Exception:
                tag = None
            raw = re.sub(r"\s+", " ", str((tag or {}).get("content") or "")).strip()
            if raw:
                description = raw[:2000]
                break

    return {
        "steam_appid": steam_appid or None,
        "external_ids": external_ids,
        "artwork": artwork,
        "screenshots": screenshots,
        "steam_identity_source": steam_identity_source,
        "description": description,
        "developers": developers[:8],
        "publishers": publishers[:8],
        "genres": genres[:12],
        "platforms": platforms[:16],
        "release_date": release_date,
    }


def safe_extract_page_metadata(soup: Any, page_url: str = "", log=None, *, allow_unique_steam_link: bool = True) -> dict[str, Any]:
    """Best-effort wrapper: metadata enrichment must never break a scraper.

    GameSourceHub's primary contract is to keep producing downloads. Identity/media
    is optional enrichment, so every unexpected parser/site shape falls back to an
    empty metadata block. Set GSH_ENRICH_IDENTITY_MEDIA=0 to disable enrichment
    globally without rolling back the scraper.
    """
    enabled=str(os.getenv("GSH_ENRICH_IDENTITY_MEDIA", "1")).strip().casefold() not in {"0","false","no","off"}
    empty = {
        "steam_appid": None, "external_ids": {}, "artwork": {}, "screenshots": [],
        "description": "", "developers": [], "publishers": [], "genres": [],
        "platforms": [], "release_date": None,
    }
    if not enabled:
        return dict(empty)
    try:
        value = extract_page_metadata(soup, page_url, allow_unique_steam_link=allow_unique_steam_link)
        if not isinstance(value, dict):
            return dict(empty)
        merged = dict(empty)
        merged.update(value)
        return merged
    except Exception as exc:
        if log:
            try:
                log(f"⚠️ enrichissement identité/média ignoré: {exc}")
            except Exception:
                pass
        return dict(empty)
