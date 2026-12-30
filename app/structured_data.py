"""Bounded JSON-LD selection for the current article/game, never related widgets."""
from __future__ import annotations

import json
import re
from urllib.parse import urljoin, urlsplit, urlunsplit

_TYPES = {"article", "newsarticle", "blogposting", "webpage", "itempage",
          "videogame", "game", "softwareapplication", "product"}
_GAMES = {"videogame", "game", "softwareapplication", "product"}


def node_types(node: dict) -> set[str]:
    raw = node.get("@type") or []
    return {str(x).rstrip("/").rsplit("/", 1)[-1].casefold()
            for x in (raw if isinstance(raw, list) else [raw])}


def _page_key(value, base="") -> str:
    if not isinstance(value, str):
        return ""
    try:
        u = urlsplit(urljoin(base, value))
        if u.scheme not in {"http", "https"} or not u.hostname:
            return ""
        return urlunsplit((u.scheme.casefold(), u.netloc.casefold(), u.path.rstrip("/"), u.query, ""))
    except ValueError:
        return ""


def page_entities(soup, page_url="") -> list[dict]:
    """Resolve top-level/@graph/mainEntity nodes; do not walk arbitrary children.

    A Comment, ItemList, publisher, recommendation, or screenshot may contain a
    perfectly valid game identity/date. Recursively walking every dictionary mixes
    those facts into the current game. Prefer an explicit page/mainEntity binding;
    ambiguous game nodes without such a binding contribute no game metadata.
    """
    roots = []
    for script in soup.find_all("script", attrs={"type": re.compile(r"application/ld\+json", re.I)}, limit=32):
        if any(str(getattr(p, "name", "")) in {"aside", "footer", "nav"} or
               re.search(r"related|recommend|comment|sidebar|widget", str(p.get("class", "")) + str(p.get("id", "")), re.I)
               for p in [script, *list(script.parents)[:8]] if hasattr(p, "get")):
            continue
        raw = script.string or script.get_text("", strip=True)
        if not raw or len(raw) > 2 * 1024 * 1024:
            continue
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        roots.extend(payload if isinstance(payload, list) else [payload])
    nodes = []
    pending = list(reversed(roots))
    while pending and len(nodes) < 512:
        node = pending.pop()
        if not isinstance(node, dict):
            continue
        nodes.append(node)
        graph = node.get("@graph")
        if isinstance(graph, list):
            pending.extend(reversed(graph[:512]))
    by_id = {n["@id"]: n for n in nodes if isinstance(n.get("@id"), str)}
    page = _page_key(page_url)
    if not page:
        tag = soup.select_one('link[rel="canonical"][href]')
        page = _page_key(tag.get("href")) if tag else ""
    def matches(n):
        values = [n.get("url"), n.get("mainEntityOfPage")]
        ident = n.get("@id")
        # Every local graph identifier resolves onto the current page. A fragment
        # such as #related-game is not evidence that this is the principal game.
        if isinstance(ident, str) and ("#" not in ident or not node_types(n) & _GAMES):
            values.append(ident)
        return bool(page) and any(_page_key(v.get("@id") or v.get("url") if isinstance(v, dict) else v, page_url) == page for v in values)
    candidates = [n for n in nodes if node_types(n) & _TYPES]
    bound = [n for n in candidates if matches(n)]
    chosen = list(bound)
    main_games = []
    # mainEntity may be a reference into @graph or an inline object.
    for n in bound or [n for n in candidates if node_types(n) & {"webpage", "itempage", "article", "blogposting", "newsarticle"} and not n.get("url")]:
        values = n.get("mainEntity") or []
        for value in values if isinstance(values, list) else [values]:
            target = by_id.get(value) if isinstance(value, str) else value
            if isinstance(target, dict) and set(target) == {"@id"}:
                target = by_id.get(target["@id"])
            if isinstance(target, dict) and node_types(target) & _TYPES and all(target is not x for x in chosen):
                chosen.append(target)
            if isinstance(target, dict) and node_types(target) & _GAMES:
                main_games.append(target)
    if main_games:
        chosen = [n for n in chosen if not node_types(n) & _GAMES] + main_games
    elif sum(bool(node_types(n) & _GAMES) for n in chosen) > 1:
        chosen = [n for n in chosen if not node_types(n) & _GAMES]
    for family in (_GAMES, _TYPES - _GAMES):
        if any(node_types(n) & family for n in chosen):
            continue
        group = [n for n in candidates if node_types(n) & family]
        if len(group) == 1:
            n = group[0]
            if family == _GAMES and bound:
                heading = soup.find("h1")
                title = re.sub(r"\W+", " ", heading.get_text(" ", strip=True)).strip().casefold() if heading else ""
                name = re.sub(r"\W+", " ", str(n.get("name") or "")).strip().casefold()
                if not name or not (title == name or title.startswith(name + " ")):
                    continue
            # A game on a canonical store URL can legitimately describe this page.
            # An article explicitly bound to another URL cannot.
            if family == _GAMES or not page or not (n.get("url") or n.get("@id")) or matches(n):
                chosen.append(n)
    return chosen[:64]
