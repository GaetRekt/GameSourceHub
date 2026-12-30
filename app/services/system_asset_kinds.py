"""Emulator support files are not BIOS (0.1.306, ROMDeck GSH-ROM-20261115-54).

RetroBIOS profiles also list shaders, interface icons, upscaling tables, IOP modules,
writable flash images and cheat archives. They were typed ``bios``, so a player looking
for a PS2 BIOS browsed 191 entries of which a large share were shaders and icons.
Reclassified at read time (no cached snapshot rewritten, IDs unchanged); the upstream
type stays visible in ``upstreamContentType``.
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath

_EXT = {'.svg', '.png', '.jpg', '.jpeg', '.ico', '.webp', '.glsl', '.slang', '.slangp', '.hlsl', '.fx',
        '.h', '.hpp', '.metal', '.spv', '.frag', '.vert', '.cg', '.cgp', '.irx', '.cht', '.flash'}
_DIR = re.compile(r'(^|/)(resources|shaders|icons|fullscreenui|upscale|cheats?|textures|fonts)(/|$)', re.I)
_NAME = re.compile(r'cheat|(^|/)flash\.dat$', re.I)


def support_reason(path: str, title: str = '') -> str | None:
    p = str(path or '').strip().lower()
    if not p:
        return None
    if PurePosixPath(p).suffix in _EXT:
        return 'support_file_extension'
    if _DIR.search(p):
        return 'support_file_directory'
    if _NAME.search(p) or 'cheat' in str(title or '').lower():
        return 'support_file_name'
    return None


def refine(item: dict) -> dict:
    if item.get('contentType') != 'bios':
        return item
    reason = support_reason(item.get('expectedPath') or '', item.get('title') or '')
    if reason:
        item.update(upstreamContentType='bios', contentType='support_files',
                    contentTypeReclassification={'from': 'bios', 'to': 'support_files', 'reason': reason, 'version': 1})
    return item
