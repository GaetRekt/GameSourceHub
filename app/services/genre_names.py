"""One name per genre, and tags kept apart from genres (0.1.360, GameDeck GD-GSH-GENRES-20261121).

Sources write genres freely: IGDB names (« Role-playing (RPG) »), Steam names (« RPG »,
« Simulation »), page fragments (« Full Version Pre-Installed Game », « Action Developer: X »)
and descriptive tags (« Singleplayer », « Open World »). Genres are brought back to the
IGDB reference name; other meaningful values go to ``tags``; page fragments are dropped.
"""
from __future__ import annotations

import re

# IGDB reference genres, plus « Action » and « Casual » that most stores use as genres.
GENRES = (
    "Action", "Adventure", "Arcade", "Card & Board Game", "Casual", "Fighting",
    "Hack and slash/Beat 'em up", "Indie", "MOBA", "Music", "Pinball", "Platform",
    "Point-and-click", "Puzzle", "Quiz/Trivia", "Racing", "Real Time Strategy (RTS)",
    "Role-playing (RPG)", "Shooter", "Simulator", "Sport", "Strategy", "Tactical",
    "Turn-based strategy (TBS)", "Visual Novel",
)
_SYNONYMS = {
    "rpg": "Role-playing (RPG)", "role-playing": "Role-playing (RPG)", "role playing": "Role-playing (RPG)",
    "roleplaying": "Role-playing (RPG)", "role-playing game": "Role-playing (RPG)", "action rpg": "Role-playing (RPG)",
    "jrpg": "Role-playing (RPG)", "simulation": "Simulator", "simulations": "Simulator", "sim": "Simulator",
    "sports": "Sport", "shooters": "Shooter", "fps": "Shooter", "first-person shooter": "Shooter",
    "third-person shooter": "Shooter", "first person shooter": "Shooter", "third person shooter": "Shooter", "adventures": "Adventure", "platformer": "Platform", "platformers": "Platform",
    "jump and run": "Platform", "jump 'n' run": "Platform", "logic": "Puzzle", "puzzles": "Puzzle",
    "driving": "Racing", "race": "Racing", "rts": "Real Time Strategy (RTS)", "real time strategy": "Real Time Strategy (RTS)",
    "real-time strategy": "Real Time Strategy (RTS)", "tbs": "Turn-based strategy (TBS)",
    "turn-based strategy": "Turn-based strategy (TBS)", "turn based strategy": "Turn-based strategy (TBS)",
    "tactics": "Tactical", "hack and slash": "Hack and slash/Beat 'em up", "hack & slash": "Hack and slash/Beat 'em up",
    "hack'n'slash": "Hack and slash/Beat 'em up", "beat 'em up": "Hack and slash/Beat 'em up", "beat em up": "Hack and slash/Beat 'em up",
    "point & click": "Point-and-click", "point and click": "Point-and-click", "card game": "Card & Board Game",
    "board game": "Card & Board Game", "card & board": "Card & Board Game", "rhythm": "Music", "quiz": "Quiz/Trivia",
    "trivia": "Quiz/Trivia", "visual novels": "Visual Novel",
}
_CANON = {**{g.casefold(): g for g in GENRES}, **_SYNONYMS}
# Same tag written several ways.
_TAG_NAMES = {
    "first-person": "First-person", "first person": "First-person", "1st person": "First-person", "1st-person": "First-person",
    "third-person": "Third-person", "third person": "Third-person", "3rd person": "Third-person", "3rd-person": "Third-person",
    "open world": "Open World", "open-world": "Open World", "co-op": "Co-Op", "coop": "Co-Op", "co-operative": "Co-Op",
    "cooperative": "Co-Op", "singleplayer": "Singleplayer", "single-player": "Singleplayer", "single player": "Singleplayer",
    "multiplayer": "Multiplayer", "multi-player": "Multiplayer", "sci-fi": "Sci-fi", "science fiction": "Sci-fi",
    "2d": "2D", "3d": "3D", "vr": "VR",
}
_CUT = re.compile(r"\s+(?:Developers?|Publishers?|Release(?:\s+Date)?|Released(?:\s+by)?|Version|Game\s+Size|Size|Platforms?|Uploaded\s+by|Uploader|Repack(?:ed)?\s+by)\s*[:#=]", re.I)
_SPLIT = re.compile(r"\s+[–—-]\s+|[,;|]")
_JUNK = re.compile(r"pre-?installed|free\s+download|\bversion\b|\bbuild\s*\d|\bv\d+\.\d|steamrip|cs\.rin|repack|https?://|\bupdate\b", re.I)
_COMPANY = re.compile(r"(?:\b(?:inc|ltd|llc|gmbh|co|corp|s\.?a|s\.?r\.?l|pty|ag|oy|ab)\.?|studios?|games|entertainment|interactive|software)$", re.I)


def _pieces(value):
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if not text:
        return []
    m = _CUT.search(text)
    if m:
        text = text[:m.start()].strip()
    out = []
    for p in _SPLIT.split(text):
        p = p.strip(" .")
        if not p:
            continue
        # « Action/Adventure » is two genres; « Hack and slash/Beat 'em up » is one IGDB name.
        parts = [x.strip() for x in p.split("/")]
        paren = re.fullmatch(r"(.+?)\s*\((.+)\)", p)
        if "/" in p and p.casefold() not in _CANON and all(x.casefold() in _CANON for x in parts):
            out.extend(parts)
        elif paren and p.casefold() not in _CANON and all(x.strip().casefold() in _CANON for x in paren.groups()):
            out.extend(x.strip() for x in paren.groups())  # « Action (Shooter) »
        else:
            out.append(p)
    return out


def _usable(piece):
    if not 2 <= len(piece) <= 40 or ":" in piece or _JUNK.search(piece):
        return False
    if piece.count("(") != piece.count(")") or re.fullmatch(r"[\d\s().\-]+", piece):
        return False
    return True


def classify(value):
    """Return ('genre', name), ('tag', name) or (None, None) for one cleaned piece."""
    if not _usable(value):
        return None, None
    key = value.casefold()
    if key in _CANON:
        return "genre", _CANON[key]
    if _COMPANY.search(value) and value.casefold() not in _TAG_NAMES:
        return None, None
    name = _TAG_NAMES.get(key) or (value[:1].upper() + value[1:] if value.islower() else value)
    return "tag", name


def split(values, tags=()):
    """Clean genres and tags: one IGDB name per genre, other meaningful values as tags."""
    genres, out_tags, seen_g, seen_t = [], [], set(), set()
    for raw in list(values or []):
        for piece in _pieces(raw):
            kind, name = classify(piece)
            if kind == "genre" and name.casefold() not in seen_g:
                seen_g.add(name.casefold()); genres.append(name)
            elif kind == "tag" and name.casefold() not in seen_t:
                seen_t.add(name.casefold()); out_tags.append(name)
    for raw in list(tags or []):
        for piece in _pieces(raw):
            kind, name = classify(piece)
            if kind and name.casefold() not in seen_t and name.casefold() not in seen_g:
                seen_t.add(name.casefold()); out_tags.append(name)
    return genres[:24], out_tags[:32]


def normalize_items(items):
    """Export pass: rewrite ``genres`` and fill ``tags`` on every catalogue item."""
    changed = moved = dropped = 0
    for item in items:
        before = list(getattr(item, "genres", None) or [])
        if not before and not getattr(item, "tags", None):
            continue
        genres, tags = split(before, getattr(item, "tags", None) or [])
        if genres != before or tags != list(getattr(item, "tags", None) or []):
            changed += 1
        moved += sum(1 for t in tags if t not in (getattr(item, "tags", None) or []))
        dropped += max(0, len(before) - len(genres) - len(tags))
        item.genres = genres
        item.tags = tags
    return {"items_changed": changed, "tags_added": moved, "values_dropped_estimate": dropped}
