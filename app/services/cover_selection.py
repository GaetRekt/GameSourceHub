"""Local cover-role checks; never fetch images while building store pages."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import re
import sqlite3
from urllib.parse import urlsplit

from app.paths import state_root


def is_known_non_cover(url: str, width=None, height=None) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return True
    host, path = (parsed.hostname or '').casefold(), parsed.path.casefold()
    if host in {'img.youtube.com', 'i.ytimg.com'}:
        return True
    # 0.1.415: Steam's current asset names too (hashed folders, `_2x` and `_alt_assets_N` variants,
    # hero and page backgrounds), all landscape.
    if re.search(r'(?:^|[/_\-])(?:header(?:_\d+x\d+)?(?:_2x)?|capsule_616x353(?:_alt_assets_\d+)?(?:_2x)?|capsule_184x69'
                 r'|capsule_231x87(?:_2x)?|hero_capsule(?:_2x)?|library_hero(?:_2x)?|page_bg[a-z0-9_]*)\.(?:jpg|png|webp)$', path):
        return True
    if '/screenshots/' in path or '/t_screenshot_' in path or re.search(r'/ss_[a-f0-9]+\.', path):
        return True
    try:
        w, h = int(width or 0), int(height or 0)
    except (ValueError, TypeError, OverflowError):
        w = h = 0
    return bool(w > 0 and h > 0 and (w / h > 1.10 or w / h < 0.45))


def select_cover(artwork: dict, *, manual=False, dimensions=None) -> str:
    if manual:
        return artwork.get('cover') or artwork.get('igdb_cover') or ''
    for key in ('igdb_cover', 'cover'):
        url = artwork.get(key) or ''
        if not url:
            continue
        w, h = dimensions(url) if dimensions else (None, None)
        if not is_known_non_cover(url, w, h):
            return url
    return ''


@contextmanager
def cover_dimensions():
    """One read-only connection per streamed build, no registry writes or downloads."""
    con = None
    try:
        path = state_root() / 'data/media-cache/media.sqlite'
        if path.is_file():
            con = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=0.2)
    except sqlite3.Error:
        pass
    def lookup(url):
        if con is not None:
            try:
                row = con.execute('SELECT width,height FROM assets WHERE asset_key=?',
                                  (hashlib.sha256(url.encode('utf-8')).hexdigest(),)).fetchone()
                if row:
                    return row
            except sqlite3.Error:
                pass
        return None, None
    try:
        yield lookup
    finally:
        if con is not None:
            con.close()


# 0.1.376 (GameDeck GD-GSH-COVERS-20261125): the owner expects vertical covers from
# GameSourceHub. A cover is trusted as a portrait only when its address says so (an IGDB
# cover size or Steam's 600x900 library capsule); any other source image has an unknown
# shape until its dimensions are known.
def is_trusted_portrait(url: str) -> bool:
    try:
        parsed = urlsplit(str(url or ''))
    except ValueError:
        return False
    host, path = (parsed.hostname or '').casefold(), parsed.path.casefold()
    if host == 'images.igdb.com':
        return '/t_cover' in path
    if host.endswith('steamstatic.com') or host.endswith('steampowered.com'):
        # 0.1.415: recent apps name their 600x900 capsule ``<hash>/library_capsule(_2x).jpg``.
        return 'library_600x900' in path or bool(re.search(r'/library_capsule(?:_2x)?\.(?:jpg|png|webp)$', path))
    return False


def is_measured_portrait(url: str, width=None, height=None) -> bool:
    """A source image the media registry has measured as a box-cover shape."""
    try:
        w, h = int(width or 0), int(height or 0)
    except (ValueError, TypeError, OverflowError):
        return False
    return bool(w > 0 and h > 0 and 0.45 <= w / h <= 0.9)


def provenance(url: str) -> str | None:
    if not url:
        return None
    try:
        host = (urlsplit(str(url)).hostname or '').casefold()
    except ValueError:
        return 'source'
    if host == 'images.igdb.com':
        return 'igdb'
    if host.endswith('steamstatic.com') or host.endswith('steampowered.com'):
        return 'steam'
    return 'source'


def settle_cover(art: dict, dims) -> str | None:
    """Apply the cover rules in place and return what changed (None when nothing).

    1. An IGDB cover replaces a source image that is not a trusted portrait (screenshot,
       banner, image-host picture of unknown shape); the source image stays in
       ``source_cover``.
    2. With no IGDB cover, a source image known to be horizontal moves to ``header`` and
       ``cover`` stays empty, so a client does not crop it as a box cover.
    3. ``cover_provenance`` says where the published cover comes from.
    """
    if not isinstance(art, dict):
        return None
    cover, igdb_cover = str(art.get('cover') or ''), str(art.get('igdb_cover') or '')
    changed = None
    measured = dims(cover) if cover else (None, None)
    portrait = bool(cover) and (is_trusted_portrait(cover) or is_measured_portrait(cover, *measured))
    if cover and igdb_cover and cover != igdb_cover and not portrait:
        art.setdefault('source_cover', cover)
        art['cover'] = cover = igdb_cover
        changed = 'igdb_cover_preferred'
    elif cover and not igdb_cover and not portrait and is_known_non_cover(cover, *measured):
        if not art.get('header'):
            art['header'] = cover
        art.setdefault('source_cover', cover)
        art['cover'] = cover = ''
        changed = 'landscape_moved_to_header'
    art['cover_provenance'] = provenance(cover)
    art['cover_shape_verified'] = bool(cover) and (is_trusted_portrait(cover) or is_measured_portrait(cover, *dims(cover)))
    return changed
