"""Online play that a release itself declares (0.1.433).

GameDeck GD-GSH-MULTI-FLAG-RAVENSWATCH-20261202: Ravenswatch · SteamRIP was offered for playing
together because its row carried ``coop: true`` and ``multiplayer: true``; the copy reaches the
menus but never joins a session (EOS 401). Those two fields come from the game's IGDB modes,
merged into every release of the game (``identity_providers``): they describe the game, not the
copy. A copy plays online only when it ships a network fix, or when its source says so in the
release itself.

This module only reads what the source published for the release:

- ``online_fix_source``: the release comes from Online-Fix, whose releases are network fixes;
- ``online_fix_files``: one of its files is named as an online or LAN fix
  (« …_Fix_Repair_Steam_Generic.rar », « Online Fix », « LanFix »);
- ``release_title_marker``: the source title annotates the release with online play
  (« + Co-op », « (+Multiplayer) », « [Online-Fix] », « (LAN/Bots) », « + Online Multiplayer »).
  A marker counts only after « + », « & », « / », « ( », « [ » or « | » and only when it closes
  that annotation, so game names stay out (« Co-op Kaiju Horror Cooking », « SWORD ART ONLINE »,
  « Civilization II (Multiplayer Gold Edition) », « Build 1013.20/Online 1.72 »).

Nothing here has been run: ``functionalVerified`` is always false, and a declaration is not a
guarantee that the game's online services accept the copy.
"""
from __future__ import annotations

import re
from typing import Any

CONTRACT_VERSION = 1
ONLINE_FIX_SOURCE_IDS = frozenset({'online-fix'})

_MARKER = re.compile(
    r'(?i)[+&/(\[|]\s*('
    r'online[\s._-]?fix|lan[\s._-]?fix|'
    r'(?:online|lan)\s+(?:multi[\s-]?play(?:er)?|multilayer|co[\s-]?op|mp|server)|'
    r'co[\s-]?op(?:\s+mods?)?|multi[\s-]?player(?:\s+with\s+bots)?|online|lan'
    r')(?=\s*(?:$|[+,)\]/|&\[(]|-\s|–))')
_FIX_FILE = re.compile(r'(?i)(?<![a-z0-9])(?:online|lan)[\s._-]?fix(?![a-z])|_Fix_Repair_')
_ONLINE_FIX = re.compile(r'(?i)online[\s._-]?fix|_Fix_Repair_')


def _marker_modes(marker: str) -> set[str]:
    text = re.sub(r'[\s._-]+', ' ', marker.casefold())
    modes = set()
    if text.startswith('online'):
        modes.add('online')
    if text.startswith('lan'):
        modes.add('lan')
    if 'co op' in text or 'coop' in text:
        modes.add('coop')
    if 'multi' in text or text.endswith(' mp'):
        modes.add('multiplayer')
    return modes


def evidence(row: dict[str, Any]) -> list[dict[str, Any]]:
    """What the release itself states about online play, in a fixed order."""
    found: list[dict[str, Any]] = []
    source_id = str(row.get('source_id') or '').strip().casefold()
    if not source_id and row.get('source'):
        from app.catalog import canonical_source_identity
        source_id = str(canonical_source_identity(str(row.get('source')))[0] or '').casefold()
    if source_id in ONLINE_FIX_SOURCE_IDS:
        found.append({'type': 'online_fix_source', 'sourceId': source_id, 'verified': False})
    files: list[str] = []
    for uri in row.get('uris') or []:
        if not isinstance(uri, dict):
            continue
        for key in ('filename', 'label'):
            name = str(uri.get(key) or '')
            if _FIX_FILE.search(name):
                files.append(name[:160])
                break
    if files:
        found.append({'type': 'online_fix_files', 'files': sorted(set(files))[:4], 'verified': False})
    markers: list[str] = []
    seen: set[str] = set()
    for key in ('title', 'release_title'):
        for match in _MARKER.finditer(str(row.get(key) or '')):
            norm = re.sub(r'[\s._-]+', ' ', match.group(1).casefold())
            if norm not in seen:
                seen.add(norm)
                markers.append(match.group(1)[:40])
    if markers:
        found.append({'type': 'release_title_marker', 'markers': markers[:4], 'verified': False})
    return found


def _network_fix(found: list[dict[str, Any]]) -> str | None:
    texts = []
    for item in found:
        if item['type'] == 'online_fix_source':
            return 'online_fix'
        texts += item.get('files') or []
        texts += item.get('markers') or []
    if any(_ONLINE_FIX.search(t) for t in texts):
        return 'online_fix'
    if any(re.search(r'(?i)lan[\s._-]?fix', t) for t in texts):
        return 'lan_fix'
    return None


def describe(row: dict[str, Any], *, scope: str = 'source_title_and_files') -> dict[str, Any]:
    """Public ``onlinePlay`` object of a release (download detail and release list)."""
    found = evidence(row)
    fix = _network_fix(found)
    modes: set[str] = set()
    for item in found:
        for marker in item.get('markers') or []:
            modes |= _marker_modes(marker)
    if fix == 'online_fix':
        modes.add('online')
    elif fix == 'lan_fix':
        modes.add('lan')
    return {'contractVersion': CONTRACT_VERSION,
            'releaseDeclared': bool(found),
            'networkFix': fix,
            'declaredModes': sorted(modes),
            'evidence': found,
            'evidenceScope': scope,
            'functionalVerified': False,
            # ``coop``/``multiplayer`` of the release rows are the game's modes.
            'gameModesScope': 'game'}


def catalog_fields(row: dict[str, Any]) -> dict[str, Any]:
    """Short fields of a catalogue row: declared or not, the kinds of evidence, Online-Fix."""
    found = evidence(row)
    out: dict[str, Any] = {'online_play_declared': bool(found)}
    if found:
        out['online_play_evidence'] = [item['type'] for item in found]
        if _network_fix(found) == 'online_fix':
            out['online_fix_available'] = True
    return out
