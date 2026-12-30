"""Helpers shared by source extensions (0.1.407).

Source extensions import what they need from ``app.plugins`` (``base``, ``community_base``,
``community_cookies``, ``_detail_scan``, this module) and from the core catalogue modules
(``app.catalog``, ``app.rom_catalog``, ``app.net``). These helpers were defined in the
source modules themselves and shared between several of them; they moved here unchanged
when the sources left the core.
"""
from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlsplit

from app.catalog import DownloadURI, download_hoster_page_type, infer_uri_kind
from app.plugins.community_base import public_url
from app.rom_catalog import rom_artifact
from app.services.link_containers import is_filecrypt

SDK_VERSION = 1


@dataclass(frozen=True)
class ClickResolver:
    """Resolution of a source's own links when a client asks for them (``/api/download-resolver``).

    ``matches(mode, url)`` says whether this resolver handles the request; ``resolve(payload,
    opened)`` returns the resolver result (``opened`` collects HTTP sessions to close).
    ``stage`` places it in the core chain: ``early`` before every generic mode,
    ``after_browser`` after the generic « browser » mode.
    """
    id: str
    stage: str
    matches: Callable[[str, str], bool]
    resolve: Callable[[dict, list], dict]

    def __post_init__(self):
        if self.stage not in {'early', 'after_browser'}:
            raise ValueError('ClickResolver.stage : early ou after_browser')

_SIZE_RE = re.compile(r'(?i)\b([0-9]+(?:[.,][0-9]+)?)\s*(B|KB|KiB|MB|MiB|GB|GiB|TB|TiB)\b')

FILE_EXTS = {
    '.zip','.7z','.rar','.chd','.iso','.cue','.bin','.rvz','.wbfs','.wad','.nds','.3ds','.cia',
    '.gba','.gbc','.gb','.nes','.fds','.sfc','.smc','.n64','.z64','.v64','.md','.gen','.gg','.sms',
    '.pce','.a26','.a78','.lnx','.ngc','.ngp','.ws','.wsc','.pbp','.cso','.gcz','.xci','.nsp','.apk',
}


def size_bytes(text: str) -> int | None:
    """Bytes of the first size written in ``text`` (« 1.2 GB », « 700 MiB »), or ``None``."""
    m = _SIZE_RE.search(text or '')
    if not m:
        return None
    n = float(m.group(1).replace(',', '.')); u = m.group(2).lower()
    mult = {'b': 1, 'kb': 1000, 'kib': 1024, 'mb': 1000**2, 'mib': 1024**2, 'gb': 1000**3, 'gib': 1024**3,
            'tb': 1000**4, 'tib': 1024**4}[u]
    value = n * mult
    return int(value) if 0 < value <= 10**15 else None


def file_suffix(url: str) -> str:
    """Lower-case extension of the last path segment of ``url`` (« .zip »), or ``''``."""
    name = urllib.parse.urlsplit(url).path.rsplit('/', 1)[-1]
    return '.' + name.rsplit('.', 1)[-1].lower() if '.' in name else ''


def rom_link(url, *, source, page, package='full_game', size=None):
    """ROM artifact for a public link; share pages and containers are resolved later."""
    if not public_url(url):
        return None
    a = rom_artifact(url, source=source, page_url=page, size_bytes=size)
    path = urlsplit(url).path; host = (urlsplit(url).hostname or '').casefold(); hoster = download_hoster_page_type(url)
    container = 'filecrypt' if is_filecrypt(url) else hoster
    # A share page is not a binary file, including fileq's .html endpoint.
    if container or host in {'vikingfile.com', 'fileq.net', 'datavaults.co'} or not any(path.lower().endswith(ext) for ext in FILE_EXTS):
        a.update(direct=False, requires_resolution=True, resolver_type=container or 'browser',
                 resolver_endpoint='/api/download-resolver/resolve')
    a.update(package_type=package, size_verified=False)
    return a


def download_uri(url, label, *, package='unknown', size=None):
    """PC download link; hoster pages and containers are resolved when a client asks."""
    if not (url.startswith('magnet:?') or public_url(url)):
        return None
    hoster = download_hoster_page_type(url)
    container = 'filecrypt' if is_filecrypt(url) else hoster
    if not container and (urlsplit(url).hostname or '').casefold() in {'cloud.mail.ru', 'fileq.net', 'datavaults.co', 'vikingfile.com', 'transfer.it', 'akirabox.com'}:
        container = 'browser'
    if (urlsplit(url).hostname or '').casefold() == 'appnetica.com' and urlsplit(url).path.startswith('/file/'):
        container = 'appnetica'
    uri = DownloadURI(url=url, label=label[:300], kind='resolver' if container else infer_uri_kind(url), size_bytes=size,
                      package_type=package)
    if container:
        uri.resolver_type = container; uri.resolver_endpoint = '/api/download-resolver/resolve'
        uri.download_readiness = 'runtime'; uri.runtime_resolver_type = container; uri.runtime_resolver_endpoint = uri.resolver_endpoint
        uri.aria2c_ready = False; uri.resolution_reason = 'source_link_requires_runtime_resolution'
    uri.classify_package(explicit_type=package if package != 'unknown' else None)
    return uri


def save_settings(slug: str, patch: dict[str, Any]) -> None:
    """Merge ``patch`` into the saved settings of a source (0.1.408).

    Used by a source to keep what a site sends back during a scan, such as a forum session
    whose key the site replaces at each use. The source stays enabled or disabled as it was.
    """
    from app import db
    if not patch:
        return
    state = db.get_source_config(slug)
    config = dict(state.get('config') or {})
    if all(config.get(k) == v for k, v in patch.items()):
        return
    config.update(patch)
    db.set_source_config(slug, bool(state.get('enabled', True)), config)


def title_id_kind(title_id: str | None) -> str | None:
    """Nintendo Switch title ID role: base ``…000``, update ``…800``, DLC otherwise.

    A base game ends in 000 and its update in 800 on the same first 13 digits; add-on
    content uses the next application block (fourth digit from the end ≥ 1).
    """
    if not title_id or not re.fullmatch(r'01[0-9A-Fa-f]{14}', title_id):
        return None
    tail = title_id[-3:].upper()
    if tail == '000':
        return 'base'
    if tail == '800':
        return 'update'
    return 'dlc'


def base_title_id(title_id: str | None) -> str | None:
    """Base game title ID of a base, update or DLC title ID (Switch numbering)."""
    kind = title_id_kind(title_id)
    if kind is None:
        return None
    tid = title_id.upper()
    if kind in {'base', 'update'}:
        return tid[:13] + '000'
    # DLC: application block + 1 on the 13th digit, then 000.
    block = int(tid[:13], 16) - 1
    return format(block, '013X') + '000'
