from __future__ import annotations

import base64
import copy
import hashlib
import html
import json
import re
import sys
from dataclasses import dataclass, field, fields as dataclass_fields, is_dataclass
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import parse_qs, unquote_plus, urlparse, urlsplit, urlunsplit

from app.memo import memoize, memoize_dict

# 0.1.423: link-keyed helpers whose results are reused only between calls close together (same
# link, same item). Over a PC rebuild (353 000 links) their full-size caches held 131 072
# entries each for a hit rate between 0 and 6 %. A small cache keeps those hits.
_SHORT_MEMO = 4096
from app.services.public_link_access import normalize as normalize_link_access

SIZE_RE = re.compile(r"(?<!\d)(\d+(?:[.,]\d+)?)\s*(KiB|MiB|GiB|TiB|KB|MB|GB|TB)(?!\w)", re.I)
LANGUAGE_COUNT_RE = re.compile(r"\bMULTI\s*[-:]?\s*(\d{1,3})\b", re.I)

# Version extraction is intentionally ordered from strongest to weakest evidence.
# LinuxRuleZ titles frequently contain a release year before an explicit ``(v.…)``
# token, so a generic first-parenthesis regex would incorrectly return the year.
_VERSION_NUMERIC_TOKEN = (
    r"\d[0-9A-Za-z]*"
    r"(?:[._+\-][0-9A-Za-z]+)*"
    r"(?:\s*/\s*[0-9A-Za-z][0-9A-Za-z._+\-]*)*"
    r"(?:\s+build\s+\d+)?"
    r"(?:\s+\d{3,})?"
)
_VERSION_EXPLICIT_TOKEN = (
    rf"(?:R[._-]?{_VERSION_NUMERIC_TOKEN}|"
    rf"RC\s*\d+(?:\s+\d+)?|"
    rf"Beta\s+{_VERSION_NUMERIC_TOKEN}|"
    rf"build\s+\d+|"
    rf"{_VERSION_NUMERIC_TOKEN})"
)
_EXPLICIT_VERSION_PATTERNS = (
    re.compile(rf"(?<![A-Za-z0-9])(?:version|ver\.?)\s*[:=#._-]?\s*v?\s*({_VERSION_EXPLICIT_TOKEN})", re.I),
    re.compile(rf"(?<![A-Za-z0-9])v\s*[.:=_-]?\s*({_VERSION_EXPLICIT_TOKEN})", re.I),
    re.compile(r"\bbuild\s*[:=#._-]?\s*([0-9]{3,})\b", re.I),
    re.compile(r"\brev(?:ision)?\s*[:=#._-]?\s*([0-9][0-9A-Za-z._+\-:]*)", re.I),
    re.compile(r"\b(?:update|patch)\s*[:=#._-]?\s*v?([0-9][0-9A-Za-z._+\-:]*)", re.I),
)
_GENERIC_PAREN_VERSION_RE = re.compile(r"\(([^()]{1,64})\)")


_PLAIN_ATOMIC_TYPES = frozenset({type(None), bool, int, float, str})


def _plain_copy(value: Any) -> Any:
    """Deep copy specialised for JSON-like data (``dataclasses.asdict`` semantics).

    Exact list/dict/tuple containers of atomic values are rebuilt directly; nested
    dataclasses become dicts like ``asdict``; anything exotic falls back to
    ``copy.deepcopy``. Several times faster than ``asdict``/``deepcopy`` on the
    catalogue rows, which were a top hotspot of every unified rebuild.
    """
    t = type(value)
    if t in _PLAIN_ATOMIC_TYPES:
        return value
    if t is list:
        return [_plain_copy(x) for x in value]
    if t is dict:
        return {(k if type(k) in _PLAIN_ATOMIC_TYPES else copy.deepcopy(k)): _plain_copy(v) for k, v in value.items()}
    if t is tuple:
        return tuple(_plain_copy(x) for x in value)
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _plain_copy(getattr(value, f.name)) for f in dataclass_fields(value)}
    return copy.deepcopy(value)


def fast_asdict(obj: Any) -> dict[str, Any]:
    return {f.name: _plain_copy(getattr(obj, f.name)) for f in dataclass_fields(obj)}


def _clone_value(value: Any) -> Any:
    """Like ``copy.deepcopy`` for catalogue field values (dataclasses stay objects)."""
    t = type(value)
    if t in _PLAIN_ATOMIC_TYPES:
        return value
    if t is list:
        return [_clone_value(x) for x in value]
    if t is dict:
        return {(k if type(k) in _PLAIN_ATOMIC_TYPES else copy.deepcopy(k)): _clone_value(v) for k, v in value.items()}
    if t is tuple:
        return tuple(_clone_value(x) for x in value)
    return copy.deepcopy(value)


def clone_item(item: "CatalogItem") -> "CatalogItem":
    """Independent copy of a CatalogItem without re-running ``__post_init__``."""
    clone = copy.copy(item)
    for f in dataclass_fields(item):
        value = getattr(item, f.name)
        if f.name == "uris":
            setattr(clone, "uris", [copy.copy(u) if isinstance(u, DownloadURI) else copy.deepcopy(u) for u in value or []])
        elif type(value) not in _PLAIN_ATOMIC_TYPES:
            setattr(clone, f.name, _clone_value(value))
    return clone


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@memoize()
def parse_size_bytes(text: str | None) -> Optional[int]:
    if not text:
        return None
    m = SIZE_RE.search(text)
    if not m:
        return None
    value = float(m.group(1).replace(",", "."))
    unit = m.group(2).upper()
    binary = unit.startswith(("KI", "MI", "GI", "TI"))
    power = {"KB": 1, "KIB": 1, "MB": 2, "MIB": 2, "GB": 3, "GIB": 3, "TB": 4, "TIB": 4}[unit]
    base = 1024 if binary else 1000
    return int(value * (base ** power))


def human_size(value: Optional[int]) -> Optional[str]:
    if value is None:
        return None
    n = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1000
    return None


def _normalize_version_candidate(value: str | None, *, generic: bool = False) -> Optional[str]:
    if not value:
        return None
    value = re.sub(r"\s+", " ", str(value)).strip().strip("()[]{} \t\r\n")
    value = re.sub(r"^(?:v\s*[.:=_-]?\s*)", "", value, flags=re.I)
    value = value.rstrip(".,;: -")
    if not value or not re.search(r"\d", value):
        return None
    # A bare calendar year is release metadata, not a game version. Explicit v2022
    # still survives because this guard is only used for weak parenthesized candidates.
    if generic and re.fullmatch(r"(?:19|20)\d{2}", value):
        return None
    if generic and re.fullmatch(r"\d{1,4}", value):
        return None
    return value[:80]


@memoize()
def extract_version(*texts: str | None) -> Optional[str]:
    """Extract the most specific release/build version from noisy game titles/pages.

    Strong explicit markers (v/version/build/rev/update) always win over weak
    parenthesized numbers. This prevents LinuxRuleZ ``(2022) (v.1.2.3)`` titles
    from being exported with ``2022`` as their version.
    """
    for text in texts:
        if not text:
            continue
        raw = str(text)
        for pattern in _EXPLICIT_VERSION_PATTERNS:
            for m in pattern.finditer(raw):
                value = _normalize_version_candidate(m.group(1))
                if value:
                    return value
        # Last-resort compatibility for titles such as ``Game (1.2.3)``. Require
        # punctuation or a long build-like number so editions/years are not guessed.
        for m in _GENERIC_PAREN_VERSION_RE.finditer(raw):
            candidate = m.group(1).strip()
            if not (re.search(r"[._-]", candidate) or re.fullmatch(r"\d{5,}", candidate)):
                continue
            value = _normalize_version_candidate(candidate, generic=True)
            if value:
                return value
    return None


@memoize()
def extract_language_count(*texts: str | None) -> Optional[int]:
    """Extract Hydra/repack MULTiNN language count without implying multiplayer."""
    for text in texts:
        if not text:
            continue
        m = LANGUAGE_COUNT_RE.search(str(text))
        if not m:
            continue
        try:
            value = int(m.group(1))
        except (TypeError, ValueError):
            continue
        if 1 <= value <= 200:
            return value
    return None


_RELEASE_GROUPS = ("RUNE", "CODEX", "TENOKE", "PLAZA", "EMPRESS", "FLT", "SKIDROW", "RAZOR1911")
_LANGUAGE_NAMES = {
    "fr":"French", "fra":"French", "french":"French", "français":"French", "francais":"French",
    "en":"English", "eng":"English", "english":"English",
    "de":"German", "deu":"German", "ger":"German", "german":"German", "deutsch":"German",
    "es":"Spanish", "spa":"Spanish", "spanish":"Spanish", "español":"Spanish", "espanol":"Spanish",
    "it":"Italian", "ita":"Italian", "italian":"Italian",
    "pt":"Portuguese", "por":"Portuguese", "portuguese":"Portuguese",
    "ru":"Russian", "rus":"Russian", "russian":"Russian",
    "ja":"Japanese", "jpn":"Japanese", "japanese":"Japanese",
    "ko":"Korean", "kor":"Korean", "korean":"Korean",
    "zh":"Chinese", "zho":"Chinese", "chi":"Chinese", "chinese":"Chinese",
}


def normalize_languages(values) -> list[str]:
    out=[]
    for raw in values or []:
        if isinstance(raw, dict): raw = raw.get("code") or raw.get("name") or raw.get("label")
        val=str(raw or '').strip()
        if not val: continue
        name=_LANGUAGE_NAMES.get(val.casefold(), val)
        if name.casefold() not in {x.casefold() for x in out}: out.append(name[:64])
    return out[:64]


def infer_release_metadata(title: str, source: str = "", extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Conservative structured metadata inferred from common Hydra/repack labels.

    These fields are hints for consumers such as GameDeck.  Unknown stays unknown: in
    particular MULTiNN means language count, never multiplayer.
    """
    extra=dict(extra or {})
    text=f"{title or ''} {source or ''}"
    out: dict[str, Any] = {}
    if re.search(r"\b(?:gog|gog\.com|gog[- ]?revived)\b", text, re.I): out["release_store"]="GOG"
    elif re.search(r"\bsteamrip\b", text, re.I): out["release_store"]="SteamRIP"
    if re.search(r"\bgoldberg(?:\s+steam\s+emu(?:lator)?)?\b", text, re.I): out["emulator"]="Goldberg"
    for group in _RELEASE_GROUPS:
        if re.search(rf"(?:\[|\b){re.escape(group)}(?:\]|\b)", text, re.I):
            out["release_group"]=group; break
    lc=extract_language_count(title)
    if lc:
        out["language_count"]=lc; out["multi_language"]=True
    langs=normalize_languages(extra.get("languages") or extra.get("language") or [])
    if langs:
        out["languages"]=langs; out["language_count"]=len(langs); out["multi_language"]=len(langs)>1
    all_dlc=bool(re.search(r"\b(?:all|complete)\s+dlcs?\b|\ball\s+expansions?\b", text, re.I))
    m=re.search(r"\b(\d{1,3})\s+dlcs?\b", text, re.I)
    dlc_count=int(m.group(1)) if m else None
    has_dlc=all_dlc or dlc_count is not None or bool(re.search(r"(?:\+|\bwith\b)\s+(?:[^\[\]]{0,50}\s+)?dlc\b|\bdlcs?\b", text, re.I))
    dlcs=extra.get("dlcs") or extra.get("dlc") or []
    if isinstance(dlcs, str): dlcs=[dlcs]
    dlcs=[str(x.get('name') or x.get('title') or '') if isinstance(x,dict) else str(x) for x in dlcs]
    dlcs=[x.strip()[:160] for x in dlcs if x and x.strip()][:128]
    if dlcs: has_dlc=True; dlc_count=dlc_count or len(dlcs)
    if has_dlc: out["has_dlc"]=True
    if all_dlc: out["all_dlcs"]=True
    if dlc_count is not None: out["dlc_count"]=dlc_count
    if dlcs: out["dlcs"]=dlcs
    bonuses=extra.get("bonuses") or extra.get("bonus") or []
    if isinstance(bonuses, str): bonuses=[bonuses]
    bonuses=[str(x.get('name') or x.get('title') or '') if isinstance(x,dict) else str(x) for x in bonuses]
    bonuses=[x.strip()[:160] for x in bonuses if x and x.strip()][:128]
    has_bonus=bool(bonuses) or bool(re.search(r"\+\s*bonus(?:\s+content)?\b|\bbonus(?:\s+content)?\b", text, re.I))
    if has_bonus: out["has_bonus"]=True
    if bonuses: out["bonuses"]=bonuses; out["bonus_count"]=len(bonuses)
    return out

def _normalize_btih(value: str) -> str:
    """Normalize hexadecimal and base32 BitTorrent v1 infohashes to lowercase hex."""
    raw = (value or "").strip()
    if re.fullmatch(r"[0-9a-fA-F]{40}", raw):
        return raw.lower()
    if re.fullmatch(r"[A-Z2-7a-z2-7]{32}", raw):
        try:
            return base64.b32decode(raw.upper()).hex()
        except Exception:
            pass
    return raw.lower()


def magnet_infohash(uri: str) -> Optional[str]:
    if not (uri or "").lower().startswith("magnet:?"):
        return None
    q = parse_qs(urlparse(uri).query)
    for xt in q.get("xt", []):
        if xt.lower().startswith("urn:btih:"):
            return _normalize_btih(xt.split(":", 2)[-1])
    return None


def magnet_display_name(uri: str) -> Optional[str]:
    """Return the decoded magnet `dn` value when present."""
    if not (uri or "").lower().startswith("magnet:?"):
        return None
    try:
        q = parse_qs(urlparse(uri).query)
        values = q.get("dn") or []
        if values:
            value = html.unescape(unquote_plus(str(values[0]))).strip()
            return value or None
    except Exception:
        pass
    return None


def canonical_direct_url(uri: str) -> str:
    """Canonical identity form for a direct URL without destroying signed parameters.

    Host/scheme casing, default ports, fragments and query parameter ordering are
    normalized. Query parameters themselves are preserved: tokens/signatures are never
    stripped because doing so could merge two genuinely different download URLs.
    """
    raw = html.unescape((uri or "").strip())
    try:
        u = urlsplit(raw)
    except Exception:
        return raw
    if not u.scheme or not u.netloc:
        return raw
    scheme = u.scheme.lower()
    host = (u.hostname or "").lower()
    try:
        port = u.port
    except ValueError:
        port = None
    userinfo = ""
    if u.username is not None:
        userinfo = u.username
        if u.password is not None:
            userinfo += ":" + u.password
        userinfo += "@"
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{userinfo}{host}:{port}"
    else:
        netloc = f"{userinfo}{host}"
    # Sort raw query components without decoding them. This makes ?a=1&b=2 and
    # ?b=2&a=1 equivalent while preserving signed/tokenized values exactly.
    query = "&".join(sorted(x for x in (u.query or "").split("&") if x))
    return urlunsplit((scheme, netloc, u.path or "", query, ""))


@memoize()
def stable_uri_id(uri: str) -> str:
    h = magnet_infohash(uri)
    if h:
        return f"btih:{h}"
    canonical = canonical_direct_url(uri)
    return "url:" + hashlib.sha256(canonical.encode("utf-8", "ignore")).hexdigest()[:32]


@memoize()
def infer_uri_kind(uri: str) -> str:
    low = (uri or "").lower()
    if low.startswith("magnet:"):
        return "magnet"
    if low.endswith(".torrent") or ".torrent?" in low:
        return "torrent"
    if any(ext in low for ext in (".rar", ".7z", ".zip", ".iso", ".part1", ".part01")):
        return "archive"
    return "direct"


# HTTP download pages are not direct payloads.  Historically every non-archive HTTP
# URL inherited kind=direct, which made landing pages from GoFile/Buzzheavier/etc.
# look aria2-ready in the catalogue/admin UI.  Keep the generic kind helper backward
# compatible and apply this stricter resolver classification in DownloadURI.from_url.
_HOSTER_PAGE_DOMAINS = {
    "gofile.io": "gofile",
    "buzzheavier.com": "buzzheavier",
    "bzzhr.to": "buzzheavier",
    "pixeldrain.com": "pixeldrain",
    "pixeldrain.net": "pixeldrain",
    "pixeldra.in": "pixeldrain",
    "pixeldrain.nl": "pixeldrain",
    "pixeldrain.biz": "pixeldrain",
    "pixeldrain.tech": "pixeldrain",
    "pixeldrain.dev": "pixeldrain",
    "mediafire.com": "mediafire",
    "www.mediafire.com": "mediafire",
    "fuckingfast.co": "fuckingfast",
    "www.fuckingfast.co": "fuckingfast",
    # v0.1.189: second official FuckingFast domain (Hydra 4.3).
    "fuckingfast.net": "fuckingfast",
    "www.fuckingfast.net": "fuckingfast",
    "rootz.so": "rootz",
    "www.rootz.so": "rootz",
    "1fichier.com": "1fichier",
    "mega.nz": "mega",
    "workupload.com": "workupload",
    "www.workupload.com": "workupload",
    "megaup.net": "megaup",
    "www.megaup.net": "megaup",
    "krakenfiles.com": "krakenfiles",
    "www.krakenfiles.com": "krakenfiles",
    "filekeeper.net": "filekeeper",
    "www.filekeeper.net": "filekeeper",
    "datanodes.to": "datanodes",
    "www.datanodes.to": "datanodes",
    # Hydra 4.3 can consume VikingFile links directly through its own downloader.
    # GameSourceHub does not use Hydra Cloud/private unlock APIs; since 0.1.361 it
    # follows the share link's public redirects at runtime (ROMDeck GSH-ROM-84).
    "vikingfile.com": "vikingfile",
    "www.vikingfile.com": "vikingfile",
    "vik1ngfile.site": "vikingfile",
    "www.vik1ngfile.site": "vikingfile",
    # 0.1.371 (ROMDeck GSH-ROM-20261123-92): Romsim's BuffDrive (YetiShare) share page.
    "buffdrive.com": "buffdrive",
    "www.buffdrive.com": "buffdrive",
    "swiftuploads.com": "swiftuploads",
    "www.swiftuploads.com": "swiftuploads",
    "up-4ever.net": "up4ever",
    "www.up-4ever.net": "up4ever",
    "file-me.top": "fileme",
    "www.file-me.top": "fileme",
    "megadb.net": "megadb",
    "www.megadb.net": "megadb",
    "qiwi.gg": "qiwi",
    "fileditch.com": "fileditch",
    # PearCrypt's only observed target (Astral, 10/2026): ``/share/<token>`` without
    # filename. Treated as a share page (aria2-first at runtime keeps it fast if the
    # host serves the payload directly).
    "mocha.my": "mocha",
    "www.mocha.my": "mocha",
    "www.fileditch.com": "fileditch",
    "drive.google.com": "google_drive",
    "docs.google.com": "google_drive",
    "drive.usercontent.google.com": "google_drive",
    # Send's share pages (send.cm redirects to send.now): a free form, then the file.
    "send.now": "sendnow",
    "www.send.now": "sendnow",
    "send.cm": "sendnow",
    "www.send.cm": "sendnow",
    "disk.yandex.ru": "yandex_disk",
    "yadi.sk": "yandex_disk",
}


# Link-container sites. Their pages are never payloads: GameDeck must call the
# runtime resolver (FileCrypt DLC decrypt / PearCrypt Chromium). Keep in sync with
# ``app.services.link_containers.FILECRYPT_SUFFIXES`` (checked by a test) without
# importing that module (and BeautifulSoup) from the catalogue core.
_FILECRYPT_HOST_SUFFIXES = ("filecrypt.cc", "filecrypt.to", "filecrypt.co", "filecrypt.org", "filecrypt.is")
_PEARCRYPT_CONTAINER_HOSTS = frozenset({"pearcrypt.lol", "www.pearcrypt.lol"})
_ZOVO_HOSTS = frozenset({"zovo.to", "www.zovo.to"})


@memoize()
def container_resolver_type(uri: str) -> str | None:
    """Return a runtime container resolver id (FileCrypt/PearCrypt/Zovo).

    v0.1.151 and older published every FileCrypt URL found directly on a page
    (AstralGames: 460 links, SteamRIP when scrape-time decrypt is disabled) as
    ``kind=direct``: GameDeck then handed an HTML container page to aria2. PearCrypt
    only qualifies for its ``/container/`` pages, the only shape the runtime accepts.
    """
    try:
        parsed = urlparse(html.unescape(str(uri or "").strip()))
    except Exception:
        return None
    if parsed.scheme.lower() not in {"http", "https"}:
        return None
    host = (parsed.hostname or "").casefold().rstrip(".")
    if not host:
        return None
    if any(host == suffix or host.endswith("." + suffix) for suffix in _FILECRYPT_HOST_SUFFIXES):
        return "filecrypt"
    if host in _PEARCRYPT_CONTAINER_HOSTS and "/container/" in (parsed.path or "").casefold():
        return "pearcrypt"
    if host in _ZOVO_HOSTS:
        return "zovo"
    return None


DOWNLOAD_RESOLVER_ENDPOINT = "/api/download-resolver/resolve"
_RUNTIME_RESOLVER_TYPES = frozenset({"aria2", "hoster", "filecrypt", "pearcrypt", "ankergames", "zovo"})


# 0.1.311 (GameDeck GD-GSH-WAW): these hosts now answer a Cloudflare challenge
# (« Just a moment… », HTTP 403) to /download. The URL keeps its normalized form and
# identity, but it is no longer announced as an executable « ready » transport.
CHALLENGE_PROTECTED_HOSTS = frozenset({"buzzheavier.com", "www.buzzheavier.com", "bzzhr.to", "www.bzzhr.to"})


def _challenge_protected(raw: str) -> bool:
    try:
        return (urlparse(raw).hostname or "").casefold() in CHALLENGE_PROTECTED_HOSTS
    except ValueError:
        return False


def classify_download_readiness(uri: "DownloadURI") -> str:
    """Return the transport state GameDeck should use for one URI.

    ``ready`` means the manifest already contains a transport GameDeck can execute.
    ``runtime`` means GameSourceHub knows how to resolve/probe the stable URL just in
    time. ``resolver`` is kept for legacy/unknown resolver entries. Interactive and
    broken states are runtime verdicts and therefore never guessed in catalog.json.
    """
    raw = str(getattr(uri, "url", "") or "").strip()
    if _challenge_protected(raw):
        return "runtime"
    if getattr(uri, "aria2c_ready", None) is True:
        return "ready"
    if raw.casefold().startswith("magnet:"):
        return "ready"
    kind = str(getattr(uri, "kind", "") or "").casefold()
    resolver = str(getattr(uri, "resolver_type", "") or "").casefold()
    endpoint = str(getattr(uri, "resolver_endpoint", "") or "").strip()
    # A URI can keep its user-facing transport method (for example a DODI
    # "Torrent" shortlink) while still requiring a named runtime resolver.
    if endpoint and resolver in _RUNTIME_RESOLVER_TYPES:
        return "runtime"
    if kind == "resolver":
        return "resolver"
    try:
        parsed = urlparse(raw)
    except Exception:
        return "resolver"
    if parsed.scheme.casefold() in {"http", "https"} and parsed.hostname:
        return "runtime"
    return "resolver"


def apply_download_readiness(uri: "DownloadURI") -> "DownloadURI":
    """Attach the secret-free JIT resolution contract without changing legacy kind."""
    resolver = str(getattr(uri, "resolver_type", "") or "").casefold()
    if str(getattr(uri, "kind", "") or "").casefold() == "resolver" and resolver in _RUNTIME_RESOLVER_TYPES and not getattr(uri, "resolver_endpoint", None):
        # Repair older manifests (notably Anker <=0.1.154) that carried a resolver id
        # but forgot the endpoint GameDeck must call.
        uri.resolver_endpoint = DOWNLOAD_RESOLVER_ENDPOINT
    state = classify_download_readiness(uri)
    uri.download_readiness = state
    if state == "runtime":
        if resolver in _RUNTIME_RESOLVER_TYPES and getattr(uri, "resolver_endpoint", None):
            uri.runtime_resolver_type = uri.resolver_type
            uri.runtime_resolver_endpoint = uri.resolver_endpoint or DOWNLOAD_RESOLVER_ENDPOINT
        elif uri.kind == "resolver":
            uri.runtime_resolver_type = uri.resolver_type or "hoster"
            uri.runtime_resolver_endpoint = uri.resolver_endpoint or DOWNLOAD_RESOLVER_ENDPOINT
        else:
            # A direct-looking URL that was never network-validated is not advertised
            # as READY. GameDeck can ask the generic aria2 probe immediately before use.
            uri.runtime_resolver_type = "aria2"
            uri.runtime_resolver_endpoint = DOWNLOAD_RESOLVER_ENDPOINT
    elif state == "ready":
        uri.runtime_resolver_type = None
        uri.runtime_resolver_endpoint = None
    return uri


def mark_container_resolver(uri: "DownloadURI", resolver_type: str, *, reason: str | None = None) -> "DownloadURI":
    """Apply the runtime-resolver contract shared by every link-container URI."""
    uri.kind = "resolver"
    uri.resolver_type = resolver_type
    uri.resolver_endpoint = DOWNLOAD_RESOLVER_ENDPOINT
    uri.download_engine = None
    uri.aria2c_ready = None
    uri.resolution_reason = reason or uri.resolution_reason or f"{resolver_type}_container_requires_resolution"
    return apply_download_readiness(uri)


_BUZZHEAVIER_DIRECT_PATH = re.compile(r"^/d/[^/?#]+/?$", re.I)
_PIXELDRAIN_SHARE_PATH = re.compile(r"^/(?:u|l|d)/[^/?#]+", re.I)
_PIXELDRAIN_FILE_PATH = re.compile(r"^/u/([^/?#]+)", re.I)

# Hydra 4.3 download-source interoperability.  These are deliberately kept in the
# catalogue core because both exporters and diagnostics need exactly the same answer.
# Debrid providers are intentionally *not* GameSourceHub resolvers: Hydra can offer
# them client-side for magnets, while GSH only describes the source transport.
#
# v0.1.189: Hydra 4.3 recognises a downloader with *case-sensitive string prefixes*
# (src/shared/index.ts ``getDownloadersForUri``), not by host suffix.  0.1.188 matched
# hosts loosely (``www.``/``http://``/``mediafire.com``/``rootz.so``…), exported such
# URLs as ``uriGroups`` and removed them from ``uris``; Hydra's ``normalizeUriGroups``
# then dropped the group and the download disappeared entirely.  The table below is a
# literal port (order included) and export URLs are canonicalised to these prefixes.
_HYDRA_PREFIX_DOWNLOADERS: tuple[tuple[str, str], ...] = (
    ("https://gofile.io", "gofile"),
    ("https://pixeldrain.com", "pixeldrain"),
    ("https://datanodes.to", "datanodes"),
    ("https://www.mediafire.com", "mediafire"),
    ("https://fuckingfast.co", "fuckingfast"),
    ("https://fuckingfast.net", "fuckingfast"),
    ("https://vikingfile.com", "vikingfile"),
    ("https://vik1ngfile.site", "vikingfile"),
    ("https://www.rootz.so", "rootz"),
    ("https://filekeeper.net/", "filekeeper"),
)
# Hydra ``MULTIPART_DOWNLOADERS``: hoster downloaders able to fetch every part of a group.
_HYDRA_MULTIPART_DOWNLOADERS = frozenset({
    "gofile", "pixeldrain", "datanodes", "mediafire", "fuckingfast", "vikingfile", "rootz", "filekeeper",
})
_HYDRA_REALDEBRID_PREFIXES = ("https://1fichier.com", "https://mediafire.com")
_HYDRA_MAGNET_DOWNLOADERS = ("torrent", "hydra", "torbox", "realdebrid", "premiumize", "alldebrid")
# Host spellings GSH scrapers meet in the wild -> the exact host Hydra's prefixes expect.
_HYDRA_CANONICAL_HOSTS = {
    "gofile.io": "gofile.io", "www.gofile.io": "gofile.io",
    "pixeldrain.com": "pixeldrain.com", "www.pixeldrain.com": "pixeldrain.com",
    "datanodes.to": "datanodes.to", "www.datanodes.to": "datanodes.to",
    "mediafire.com": "www.mediafire.com", "www.mediafire.com": "www.mediafire.com",
    "fuckingfast.co": "fuckingfast.co", "www.fuckingfast.co": "fuckingfast.co",
    "fuckingfast.net": "fuckingfast.net", "www.fuckingfast.net": "fuckingfast.net",
    "vikingfile.com": "vikingfile.com", "www.vikingfile.com": "vikingfile.com",
    "vik1ngfile.site": "vik1ngfile.site", "www.vik1ngfile.site": "vik1ngfile.site",
    "rootz.so": "www.rootz.so", "www.rootz.so": "www.rootz.so",
    "filekeeper.net": "filekeeper.net", "www.filekeeper.net": "filekeeper.net",
}
_ARCHIVE_ORG_CANONICAL_HOSTS = {"archive.org", "www.archive.org"}
_ARCHIVE_ORG_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,99}$")
_ARCHIVE_ORG_FILE_RE = re.compile(r"\.[A-Za-z0-9]{1,10}$")


def _archive_org_file_contract_uncached(uri: str) -> dict[str, str] | None:
    from urllib.parse import quote, unquote

    raw = html.unescape(str(uri or "").strip())
    try:
        parsed = urlparse(raw)
    except Exception:
        return None
    if parsed.scheme.casefold() not in {"http", "https"}:
        return None
    path = parsed.path or ""
    # Hydra: a path ending in "/" is a folder listing, never a file.
    if path.endswith("/"):
        return None
    host = (parsed.hostname or "").casefold().rstrip(".")
    # Path segments are percent-decoded only.  ``unquote_plus`` (0.1.188) turned a
    # literal "+" of an archive.org file name into a space and re-encoded it as %20:
    # the canonical URL then pointed at another (missing) file.
    segments = [unquote(x) for x in path.split("/") if x]
    if host in _ARCHIVE_ORG_CANONICAL_HOSTS:
        if len(segments) < 3 or segments[0] != "download":
            return None
        identifier = segments[1]
        file_parts = segments[2:]
    elif host.endswith(".archive.org"):
        try:
            idx = segments.index("items")
        except ValueError:
            return None
        if len(segments) <= idx + 2:
            return None
        identifier = segments[idx + 1]
        file_parts = segments[idx + 2:]
    else:
        return None
    if not identifier or not _ARCHIVE_ORG_IDENTIFIER_RE.fullmatch(identifier):
        return None
    safe_parts = [x for x in file_parts if x not in {".", ".."} and x]
    if not safe_parts:
        return None
    filename = safe_parts[-1]
    if not _ARCHIVE_ORG_FILE_RE.search(filename):
        return None
    encoded_id = quote(identifier, safe="")
    encoded_path = "/".join(quote(part, safe="") for part in safe_parts)
    return {
        "url": f"https://archive.org/download/{encoded_id}/{encoded_path}",
        "filename": filename,
        "identifier": identifier,
    }


@memoize(maxsize=_SHORT_MEMO)
def _archive_org_file_contract_items(uri: str) -> tuple[tuple[str, str], ...] | None:
    out = _archive_org_file_contract_uncached(uri)
    return tuple(out.items()) if out else None


def archive_org_file_contract(uri: str) -> dict[str, str] | None:
    """Return Hydra-compatible canonical metadata for a real archive.org file URL.

    `/details/<id>` pages are intentionally rejected.  Hydra 4.3 accepts canonical
    `/download/<id>/<file>` URLs and archive.org item CDN paths; normalising both here
    also makes the same URL immediately aria2-ready for future GameDeck use.
    (Memoised as a tuple: every caller gets its own dict.)
    """
    items = _archive_org_file_contract_items(uri)
    return dict(items) if items else None


_HYDRA_ALL_PREFIXES = tuple(prefix for prefix, _name in _HYDRA_PREFIX_DOWNLOADERS)
_HYDRA_CANONICAL_HOST_RE = re.compile(
    r"^https?://(?:www\.)?(?:gofile\.io|pixeldrain\.com|datanodes\.to|mediafire\.com|fuckingfast\.(?:co|net)"
    r"|vikingfile\.com|vik1ngfile\.site|rootz\.so|filekeeper\.net)\.?(?=[/:?#]|$)",
    re.I,
)


_HYDRA_PIXELDRAIN_RE = re.compile(
    r"^https?://(?:www\.)?(?:pixeldrain\.(?:com|net|nl|biz|tech|dev)|pixeldra\.in)\.?"
    r"/(?:u/([A-Za-z0-9_-]{1,128})/?(?:[?#].*)?|api/file/([A-Za-z0-9_-]{1,128})(?:\?download)?)$",
    re.I,
)


def hydra_export_url(uri: str) -> str:
    raw = str(uri or "").strip()
    # PixelDrain: GSH publishes the aria2-ready API endpoint for GameDeck, but Hydra's
    # PixelDrain downloader only accepts the ``/u/<id>`` share page (it calls the API
    # itself) and rejected every PixelDrain link of hydra.json before v0.1.189.
    if "pixeldra" in raw[:40].casefold():
        m = _HYDRA_PIXELDRAIN_RE.match(raw)
        if m:
            return f"https://pixeldrain.com/u/{m.group(1) or m.group(2)}"
    # Fast path (v0.1.189): almost every exported URL is already in Hydra's spelling or
    # is not a multipart hoster at all; only those matching the host regex are parsed.
    if not raw or raw.startswith(_HYDRA_ALL_PREFIXES) or not _HYDRA_CANONICAL_HOST_RE.match(raw):
        return raw
    return _hydra_export_url_slow(raw)


@memoize()
def _hydra_export_url_slow(uri: str) -> str:
    """Spell a known multipart hoster URL the way Hydra 4.3's prefixes expect.

    Only the scheme and the host spelling of the hosters listed in
    ``_HYDRA_CANONICAL_HOSTS`` change; path, query and fragment are kept verbatim.
    Anything else (magnets, archive.org, unknown hosts) is returned unchanged.
    """
    raw = str(uri or "").strip()
    if not raw or raw[:7].casefold() == "magnet:":
        return raw
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw
    if parts.scheme.casefold() not in {"http", "https"} or parts.username or parts.password or parts.port:
        return raw
    host = (parts.hostname or "").casefold().rstrip(".")
    canonical = _HYDRA_CANONICAL_HOSTS.get(host)
    if not canonical:
        return raw
    path = parts.path or "/"
    return urlunsplit(("https", canonical, path, parts.query, parts.fragment))


def hydra_downloaders_for_uri(uri: str) -> tuple[str, ...]:
    """Literal port of Hydra 4.3 ``getDownloadersForUri`` (names, not enum numbers).

    Callers that describe GSH's own export pass the URL through ``hydra_export_url``
    first; the answer is then exactly what a Hydra 4.3 client will do with it.
    """
    raw = str(uri or "")
    for prefix, name in _HYDRA_PREFIX_DOWNLOADERS:
        if raw.startswith(prefix):
            return (name,)
    if raw.startswith(("http://", "https://")) and _archive_org_file_contract_items(raw.strip()):
        return ("archiveorg",)
    if raw.startswith(_HYDRA_REALDEBRID_PREFIXES):
        return ("realdebrid",)
    if raw.startswith("magnet:"):
        return _HYDRA_MAGNET_DOWNLOADERS
    return ()


def hydra_multipart_hoster_for_uri(uri: str) -> str | None:
    """Hydra multipart downloader for this exact URL spelling, if any."""
    raw = str(uri or "")
    if not raw.startswith(_HYDRA_ALL_PREFIXES):
        return None
    for prefix, name in _HYDRA_PREFIX_DOWNLOADERS:
        if raw.startswith(prefix):
            return name if name in _HYDRA_MULTIPART_DOWNLOADERS else None
    return None


def _hydra_uri_groups_from_topology(
    topology: dict[str, Any] | None, uris: list["DownloadURI"] | None, allowed_urls: set[str] | None = None,
    uri_ids: list[str] | None = None,
) -> list[list[str]]:
    """Transpose GameSourceHub part/mirror groups into Hydra 4.3 `uriGroups`.

    GSH represents multipart as required *parts* with mirrors per part. Hydra expects
    one group per hoster, containing that hoster's parts in order. Only complete/
    non-partial sets and hosters Hydra can actually download are emitted; URLs are
    returned in their Hydra export spelling (``hydra_export_url``).
    """
    if not isinstance(topology, dict) or not topology.get("multipart_option_count"):
        return []
    rows = [u for u in list(uris or []) if isinstance(u, DownloadURI) and str(u.url or "").strip()]
    candidates = [(u, hydra_export_url(u.url)) for u in rows]
    if sum(1 for _u, url in candidates if hydra_multipart_hoster_for_uri(url)) < 2:
        return []
    by_id: dict[str, list[tuple[DownloadURI, str]]] = {}
    if uri_ids is not None and len(uri_ids) == len(uris or []) and len(rows) == len(uri_ids):
        identities = list(uri_ids)  # already computed by manifest_dict for the same list
    else:
        identities = [_download_uri_identity(u) for u in rows]
    for (uri, url), uri_id in zip(candidates, identities):
        if hydra_multipart_hoster_for_uri(url):
            by_id.setdefault(str(uri_id), []).append((uri, url))
    out: list[list[str]] = []
    seen: set[tuple[str, ...]] = set()
    for option in topology.get("options") or []:
        if not isinstance(option, dict) or not option.get("multipart"):
            continue
        if str(option.get("completeness") or "unknown") == "partial":
            continue
        groups = [g for g in option.get("groups") or [] if isinstance(g, dict) and g.get("part_index") is not None]
        groups.sort(key=lambda g: int(g.get("part_index") or 0))
        indices = [int(g.get("part_index") or 0) for g in groups]
        if len(groups) < 2 or not indices or indices != list(range(1, max(indices) + 1)):
            continue
        per_hoster: dict[str, dict[int, str]] = {}
        for group in groups:
            part_index = int(group.get("part_index") or 0)
            for uri_id in group.get("uri_ids") or []:
                for uri, url in by_id.get(str(uri_id), []):
                    if allowed_urls is not None and uri.url not in allowed_urls:
                        continue
                    hoster = hydra_multipart_hoster_for_uri(url)
                    if hoster:
                        per_hoster.setdefault(hoster, {}).setdefault(part_index, url)
        required = set(indices)
        for hoster in sorted(per_hoster):
            parts = per_hoster[hoster]
            if set(parts) != required:
                continue
            urls = tuple(parts[index] for index in indices)
            if len(urls) > 1 and len(set(urls)) == len(urls) and urls not in seen:
                seen.add(urls)
                out.append(list(urls))
    return out


def _hydra_uri_groups_from_uris(uris: list["DownloadURI"] | None) -> list[list[str]]:
    rows = [u for u in list(uris or []) if isinstance(u, DownloadURI) and str(u.url or "").strip()]
    if sum(1 for u in rows if hydra_multipart_hoster_for_uri(hydra_export_url(u.url))) < 2:
        return []
    return _hydra_uri_groups_from_topology(build_download_options(rows), rows)


def _validated_explicit_hydra_uri_groups(value: Any, allowed_urls: set[str]) -> list[list[str]]:
    """Sanitise groups imported from a Hydra source before re-exporting them.

    ``allowed_urls`` holds the item's URLs; groups are returned in Hydra export spelling.
    """
    if not isinstance(value, list):
        return []
    out: list[list[str]] = []
    seen: set[tuple[str, ...]] = set()
    for raw_group in value[:128]:
        if not isinstance(raw_group, list) or len(raw_group) < 2 or len(raw_group) > 512:
            continue
        group: list[str] = []
        for raw in raw_group:
            url = str(raw or "").strip()
            if not url or url not in allowed_urls:
                continue
            url = hydra_export_url(url)
            if url not in group:
                group.append(url)
        if len(group) < 2:
            continue
        # Hydra requires every part in a group to share one multipart-capable downloader
        # (``getUriGroupDownloaders``), judged on the exact URL spelling.
        hosters = {hydra_multipart_hoster_for_uri(url) for url in group}
        if len(hosters) != 1 or None in hosters:
            continue
        key = tuple(group)
        if key not in seen:
            seen.add(key)
            out.append(group)
    return out


@memoize()
def download_hoster_page_type(uri: str) -> str | None:
    """Return the hoster id when *uri* is a web landing/share page.

    Direct CDN/API paths remain direct.  This is intentionally conservative: a false
    resolver costs one lightweight resolution call, while a false direct link causes
    GameDeck/aria2 to download HTML or open a provider home page.
    """
    try:
        parsed = urlparse(html.unescape(str(uri or "").strip()))
    except Exception:
        return None
    if parsed.scheme.lower() not in {"http", "https"}:
        return None
    host = (parsed.hostname or "").casefold().rstrip(".")
    path = parsed.path or "/"
    low_path = path.casefold()

    # Explicit raw/download endpoints.
    if host.startswith("download") and host.endswith(".mediafire.com"):
        return None
    if host.startswith("store") and host.endswith(".gofile.io"):
        return None
    if "gofile.io" in host and "/download/" in low_path:
        return None
    if host.startswith("fileditchfiles."):
        return None
    if host in {"fuckingfast.co", "www.fuckingfast.co", "fuckingfast.net", "www.fuckingfast.net"} and low_path.startswith("/dl/"):
        return None
    if host in {"rootz.so", "www.rootz.so"} and low_path.startswith("/api/files/proxy-download/"):
        return None
    if host.endswith(".vikingfile.com") and host != "www.vikingfile.com" and low_path.startswith("/download/"):
        return None  # 0.1.361: CDN file a VikingFile share link redirects to.
    if host in {"buzzheavier.com", "bzzhr.to"} and (low_path.endswith("/download") or _BUZZHEAVIER_DIRECT_PATH.match(path)):
        return None
    if host.startswith("pixeldrain") or host == "pixeldra.in":
        if low_path.startswith("/api/file/"):
            return None
        if _PIXELDRAIN_SHARE_PATH.match(path):
            return "pixeldrain"
    # FileCrypt/PearCrypt have dedicated resolver types (``container_resolver_type``).
    if "filecrypt." in host or "pearcrypt." in host:
        return None
    if host in {"mocha.my", "www.mocha.my"} and not low_path.startswith("/share/"):
        return None

    if host in _HOSTER_PAGE_DOMAINS:
        return _HOSTER_PAGE_DOMAINS[host]
    for domain, kind in _HOSTER_PAGE_DOMAINS.items():
        if host.endswith("." + domain):
            return kind
    return None


@memoize(maxsize=_SHORT_MEMO)
def static_hoster_download_candidate(uri: str) -> str | None:
    """Return a deterministic download endpoint for hosters that expose one.

    The returned URL still needs a runtime probe; it is never considered verified by
    construction alone.
    """
    kind = download_hoster_page_type(uri)
    if not kind:
        return None
    parsed = urlparse(str(uri or "").strip())
    host = parsed.hostname or ""
    path = parsed.path or "/"
    if kind == "buzzheavier":
        bits = [x for x in path.split("/") if x]
        if len(bits) == 1:
            return f"{parsed.scheme or 'https'}://{host}/{bits[0]}/download"
    if kind == "pixeldrain":
        m = _PIXELDRAIN_FILE_PATH.match(path)
        if m:
            return f"https://pixeldrain.com/api/file/{m.group(1)}?download"
    return None


def aria2_static_contract(uri: str) -> dict[str, Any] | None:
    """Return a *secret-free* aria2 contract when an URL can be normalized offline.

    Only transformations that are deterministic from the public URL are allowed here.
    Dynamic cookies/tokens stay in ``/api/download-resolver/resolve`` and are never
    persisted in the public catalogue.  Called for every URI of every release when
    manifests are loaded and when the library is built, hence the memoized core
    (callers always receive a fresh dict).
    """
    items = _aria2_static_contract_items(str(uri or ""))
    return dict(items) if items is not None else None


@memoize(maxsize=_SHORT_MEMO)
def _aria2_static_contract_items(uri: str) -> tuple[tuple[str, Any], ...] | None:
    contract = _aria2_static_contract_uncached(uri)
    return tuple(contract.items()) if contract is not None else None


def _aria2_static_contract_uncached(uri: str) -> dict[str, Any] | None:
    raw = html.unescape(str(uri or "").strip())
    if not raw or raw.lower().startswith("magnet:"):
        return None
    if container_resolver_type(raw):
        return None
    archive_contract = archive_org_file_contract(raw)
    if archive_contract:
        return {
            "url": archive_contract["url"],
            "source_url": raw if archive_contract["url"] != raw else None,
            "download_engine": "aria2c",
            "aria2c_ready": True,
            "reason": "archive_org_file",
        }
    candidate = static_hoster_download_candidate(raw)
    if candidate:
        return {
            "url": candidate,
            "source_url": raw,
            "download_engine": "aria2c",
            "aria2c_ready": True,
            "reason": "static_hoster_download_endpoint",
        }
    if download_hoster_page_type(raw):
        # v0.1.159: ``datanodes.to/<code>/Game.rar`` or ``megadb.net/<code>/Game.rar``
        # is a landing page whose path merely ends with the file name. Matching the
        # archive extension below published it READY and aria2 downloaded HTML.
        return None
    # Explicit archive/payload URLs are safe to hand to aria2 directly; availability
    # is still checked by the downloader at execution time.
    if _DOWNLOAD_FILE_RE.search(raw) or infer_uri_kind(raw) in {"archive", "torrent"}:
        return {
            "url": raw,
            "source_url": None,
            "download_engine": "aria2c",
            "aria2c_ready": True,
            "reason": "explicit_payload_url",
        }
    return None


_DOWNLOAD_FILENAME_KEYS = ("f", "file", "filename", "name", "path", "download")
_DOWNLOAD_FILE_RE = re.compile(r"\.(?:rar|7z|zip|iso|torrent)(?:$|[?#])|\.part\d{1,4}\.rar(?:$|[?#])", re.I)
_GENERIC_DOWNLOAD_BASENAMES = {"", "file.php", "download.php", "index.php", "get.php", "dl.php"}


@memoize(maxsize=_SHORT_MEMO)
def published_filename(filename: Any, label: Any) -> tuple[str | None, str | None]:
    """Name of the file a link gives, for clients: never a host's share identifier.

    0.1.432 (GameDeck GD-GSH-VOLUME-NAMES-20261202): a PixelDrain link
    ``/api/file/6rxCtShy?download`` was published with ``filename`` « 6rxCtShy » while its
    source label said « Sons.Of.The.Forest.Build.03102025-OFME.part1.rar · pixeldrain.com »;
    7-Zip could not find the next volume. When the name taken from the URL is not an
    archive name and the label, before its « · host » part, is one, that name is published
    (source ``source_label``). Otherwise the name is left as it was (``None`` source)."""
    name = str(filename or "").strip()
    if name and _DOWNLOAD_FILE_RE.search(name):
        return name, None
    candidate = str(label or "").split(" · ", 1)[0].strip()
    if (candidate and len(candidate) <= 255 and _DOWNLOAD_FILE_RE.search(candidate)
            and not re.search(r"[/\\]|^[a-z][a-z0-9+.-]*:", candidate, re.I)):
        return candidate, "source_label"
    return (name or None), None


def infer_filename_from_url(url: str) -> Optional[str]:
    """Infer a useful payload filename, including download.php?f=/path/Game.rar URLs.

    Several mirrors (notably fileditchfiles.me) hide the actual filename in a query
    parameter.  Keeping only ``file.php`` loses the evidence needed for package
    classification and produces poor diagnostics.
    """
    raw = html.unescape(str(url or "").strip())
    if raw.lower().startswith("magnet:"):
        return magnet_display_name(raw)
    try:
        parsed = urlparse(raw)
    except Exception:
        return None
    path_name = unquote_plus((parsed.path or "").rsplit("/", 1)[-1]).strip()
    query = parse_qs(parsed.query or "", keep_blank_values=False)
    candidates: list[str] = []
    for key in _DOWNLOAD_FILENAME_KEYS:
        for value in query.get(key, []):
            decoded = unquote_plus(str(value or "")).strip()
            if decoded:
                candidates.append(decoded.rsplit("/", 1)[-1])
    for candidate in candidates:
        if _DOWNLOAD_FILE_RE.search(candidate):
            return candidate
    if path_name and path_name.casefold() not in _GENERIC_DOWNLOAD_BASENAMES:
        return path_name
    return candidates[0] if candidates else (path_name or None)


def _is_known_junk_media_url(url: str, source: str = "") -> bool:
    try:
        parsed = urlparse(str(url or ""))
    except Exception:
        return True
    host = (parsed.hostname or "").casefold()
    path = (parsed.path or "").casefold()
    source_key = (source or "").casefold()
    if host.endswith("gravatar.com") or (host.endswith("wp.com") and "gravatar" in path):
        return True
    if "online-fix" in source_key and (
        path.endswith("/uploads/pictures/logo1.png")
        or path.endswith("/uploads/pictures/logo.png")
        or path.endswith("/uploads/pictures/online-fix.png")
    ):
        return True
    return False


def _is_steamrip_junk_download_url(url: str) -> bool:
    """Reject SteamRIP site/navigation/media URLs mistaken for payload mirrors.

    SteamRIP's own domain contains catalogue/game pages, not the archive payload.  A
    legacy Hydra row that exported ``https://steamrip.com`` therefore must never be
    presented as a direct download.
    """
    try:
        parsed = urlparse(str(url or ""))
    except Exception:
        return False
    host = (parsed.hostname or "").casefold().rstrip('.')
    if host == "steamrip.com" or host.endswith(".steamrip.com"):
        return True
    return False

def _is_onlinefix_junk_download_url(url: str) -> bool:
    """Reject known storefront/affiliate URLs that legacy /ext/ resolution accepted."""
    try:
        parsed = urlparse(str(url or ""))
    except Exception:
        return False
    host = (parsed.hostname or "").casefold().rstrip(".")
    return host == "plati.market" or host.endswith(".plati.market")


@memoize()
def clean_base_title(title: str) -> str:
    s = html.unescape(str(title or ""))
    # Some Hydra generators double-encode entities. Two bounded passes are enough
    # without turning arbitrary ampersands into something unexpected.
    s = html.unescape(s)
    s = re.sub(r"\s+", " ", s.strip())
    s = re.sub(r"\s+(?:Free\s+Download|Download)(?=\s*(?:\(|\[|$))", "", s, flags=re.I)
    return s.strip(" -|_")


PACKAGE_TYPES = {
    "full_game", "update", "hotfix", "dlc", "language_pack",
    "bonus_content", "dependency", "unknown",
}

_PACKAGE_ALIASES = {
    "full": "full_game", "game": "full_game", "fullgame": "full_game", "full_game": "full_game",
    "complete": "full_game", "standalone": "full_game", "base_game": "full_game",
    "patch": "update", "upgrade": "update", "update": "update",
    "hotfix": "hotfix", "fix": "hotfix",
    "dlc": "dlc", "expansion": "dlc",
    "lang": "language_pack", "language": "language_pack", "language_pack": "language_pack",
    "bonus": "bonus_content", "bonus_content": "bonus_content",
    "runtime": "dependency", "redist": "dependency", "dependency": "dependency",
    "unknown": "unknown",
}


_SOURCE_ALIASES = {
    "steamrip": ("steamrip", "SteamRIP"),
    "steamripcom": ("steamrip", "SteamRIP"),
    "onlinefix": ("online-fix", "Online-Fix.me"),
    "onlinefixme": ("online-fix", "Online-Fix.me"),
    "gogrev": ("gog-rev", "GoG Revived"),
    "gogrevived": ("gog-rev", "GoG Revived"),
    "torrminatorr": ("torrminatorr", "Torrminatorr / LinuxRuleZ"),
    "linuxrulez": ("torrminatorr", "Torrminatorr / LinuxRuleZ"),
    "fitgirl": ("fitgirl", "FitGirl"),
    "dodi": ("dodi", "DODI"),
}

@memoize()
def canonical_source_identity(value: str | None) -> tuple[str, str]:
    """Return a stable source id + display name without inventing provenance.

    Only well-known aliases are collapsed. Unknown/custom Hydra feeds keep a
    deterministic id derived from their own label and retain their display name.
    """
    raw = str(value or "").strip() or "Unknown"
    key = re.sub(r"[^a-z0-9]+", "", raw.casefold())
    known = _SOURCE_ALIASES.get(key)
    if known:
        return known
    slug = re.sub(r"[^a-z0-9]+", "-", raw.casefold()).strip("-") or "unknown"
    return slug, raw

def normalize_package_type(value: Any) -> str:
    raw = str(value or "").strip().casefold().replace("-", "_").replace(" ", "_")
    if raw in PACKAGE_TYPES:
        return raw
    return _PACKAGE_ALIASES.get(raw, "unknown")


def _package_text(*parts: str | None) -> str:
    return re.sub(r"\s+", " ", " ".join(str(x or "") for x in parts)).strip()


def _clean_update_version_token(value: str | None) -> Optional[str]:
    if not value:
        return None
    token = str(value).strip().rstrip(".,;:)")
    token = re.sub(r"(?:\.part\d+)?\.(?:7z|zip|rar|iso|torrent)$", "", token, flags=re.I)
    token = token.rstrip("._-")
    return token or None


def _extract_update_versions(text: str) -> tuple[Optional[str], Optional[str]]:
    """Return (target_version, requires_version) from an update/patch label when explicit."""
    text = text or ""
    pair = re.search(
        r"\b(?:from|requires?|base(?:\s+version)?|pour|depuis)\s*v?([0-9][0-9A-Za-z._+\-:]*)"
        r"\s*(?:-|–|—|→|->|to|vers)\s*v?([0-9][0-9A-Za-z._+\-:]*)",
        text, re.I,
    )
    if pair:
        return _clean_update_version_token(pair.group(2)), _clean_update_version_token(pair.group(1))
    requires = None
    m = re.search(
        r"\b(?:requires?|from|base(?:\s+version)?|for\s+(?:game\s+)?version|nécessite|depuis)\s*[:=]?\s*v?([0-9][0-9A-Za-z._+\-:]*)",
        text, re.I,
    )
    if m:
        requires = _clean_update_version_token(m.group(1))
    target = None
    m = re.search(
        r"\b(?:update|patch|hot\s*fix|hotfix|mise\s+à\s+jour|обновлен(?:ие|ия)|патч)"
        r"[\s._-]*(?:to|vers|version|v|[:=\-])?[\s._-]*v?([0-9][0-9A-Za-z._+\-:]*)",
        text, re.I,
    )
    if m:
        target = _clean_update_version_token(m.group(1))
    return target, requires


@memoize_dict()
def classify_download_package(
    *,
    label: str | None = None,
    filename: str | None = None,
    context: str | None = None,
    item_title: str | None = None,
    explicit_type: str | None = None,
) -> dict[str, Any]:
    """Conservatively classify one downloadable payload.

    The decision is per URI, not per game page: a page may expose a full game and one or
    more standalone updates at the same time. Ambiguous payloads stay ``unknown``.
    Direct evidence from the link label/filename wins over nearby section text.
    """
    explicit = normalize_package_type(explicit_type)
    if explicit != "unknown":
        combined = _package_text(label, filename, context, item_title)
        target, requires = _extract_update_versions(combined)
        needs_existing = explicit != "full_game"
        return {
            "package_type": explicit,
            "requires_existing_game": needs_existing,
            "install_mode": "existing_game_dir" if needs_existing else "standalone",
            "target_version": target,
            "requires_version": requires,
            "package_confidence": "high",
            "classification_reason": "explicit_metadata",
        }

    direct = _package_text(label, filename)
    nearby = _package_text(context)
    title_only = _package_text(item_title)

    full_markers = (
        r"\bfull\s+game\b", r"\bcomplete\s+game\b", r"\bbase\s+game\b",
        r"\bjeu\s+complet\b", r"\bpre[- ]?installed\b", r"\bportable\b",
        r"\brepack\b", r"\bdownload\s+(?:the\s+)?game\b", r"\bgame\s+download\b",
    )
    included_update_markers = (
        r"\bupdate(?:s)?\s+included\b", r"\bincludes?\s+(?:the\s+)?(?:latest\s+)?update\b",
        r"\bincluding\s+(?:the\s+)?(?:latest\s+)?update\b", r"\bwith\s+(?:the\s+)?(?:latest\s+)?update\b",
        r"\bupdated\s+to\s+v?[0-9]", r"\ball\s+updates?\s+included\b",
    )
    rules: list[tuple[str, tuple[str, ...], str]] = [
        ("hotfix", (
            r"\bhot\s*fix\b", r"\bhotfix\b", r"\bfix\s+only\b",
            r"(?:^|[._\-\s])fix[._\-\s]+repair(?:[._\-\s]|$)",
            r"(?:^|[._\-\s])repair[._\-\s]+fix(?:[._\-\s]|$)",
        ), "hotfix_marker"),
        ("language_pack", (r"\blanguage\s+pack\b", r"\blang(?:uage)?\s+pack\b", r"\bvoice\s+pack\b", r"\blocali[sz]ation\s+pack\b", r"\brussifier\b", r"\bруссификатор\b", r"\bозвучк[аи]\b"), "language_pack_marker"),
        ("dependency", (r"\bvcredist\b", r"\bvisual\s+c\+\+\b", r"\bdirectx\b", r"\bphysx\b", r"\b\.net\s+(?:runtime|framework)\b", r"\bredist(?:ributable)?s?\b", r"\bdependencies\b"), "dependency_marker"),
        ("bonus_content", (r"\bbonus\s+content\b", r"\bsoundtrack\b", r"\bost\b", r"\bartbook\b", r"\bwallpapers?\b"), "bonus_marker"),
        ("dlc", (r"\bdlc\s+only\b", r"\bdlc\s+pack\b", r"\bexpansion\s+(?:only|pack)\b", r"\bstandalone\s+dlc\b"), "dlc_marker"),
        ("update", (r"\bupdate\s+only\b", r"\bpatch\s+only\b", r"\bupdate\b", r"\bpatch\b", r"\bupgrade\b", r"\bmise\s+à\s+jour\b", r"\bобновлен(?:ие|ия)\b", r"\bпатч\b"), "update_marker"),
    ]

    # A complete repack often mentions included DLC/OST/bonus files in the same
    # filename.  In that shape, the old sidecar-first order incorrectly labelled the
    # *whole* torrent as bonus_content.  A direct full-game marker (notably ``repack``)
    # wins when the title is not an explicit update-only or standalone mod-pack shape.
    direct_has_full = bool(direct and any(re.search(p, direct, re.I) for p in full_markers))
    direct_update_only = bool(direct and re.search(
        r"(?:\ball[ -]?in[ -]?one\s+update\b|\bupdate\s+from\b|"
        r"\b(?:update|patch|hot\s*fix|hotfix)\s+only\b|^\s*(?:update|patch|hot\s*fix|hotfix)\b)",
        direct, re.I,
    ))
    direct_bare_mod_pack = bool(direct and re.search(r"\b(?:mod\s*pack|modpack)\b", direct, re.I)) and not bool(
        direct and re.search(r"\+[^+]{0,80}\b(?:mod\s*pack|modpack)\b", direct, re.I)
    )
    if direct_has_full and not direct_update_only and not direct_bare_mod_pack:
        return {
            "package_type": "full_game", "requires_existing_game": False, "install_mode": "standalone",
            "target_version": None, "requires_version": None, "package_confidence": "high",
            "classification_reason": "direct_full_game_marker",
        }

    # A button/file called "Update 1.2" is stronger evidence than a surrounding
    # "Download Game" heading. This is the important SteamRIP mixed-page case.
    for package_type, patterns, reason in rules:
        if direct and any(re.search(p, direct, re.I) for p in patterns):
            target, requires = _extract_update_versions(_package_text(direct, nearby))
            return {
                "package_type": package_type, "requires_existing_game": True, "install_mode": "existing_game_dir",
                "target_version": target, "requires_version": requires, "package_confidence": "high",
                "classification_reason": f"direct_{reason}",
            }

    nearby_has_full = any(re.search(p, nearby, re.I) for p in full_markers)
    nearby_has_included = any(re.search(p, nearby, re.I) for p in included_update_markers)
    nearby_sidecar = None
    for package_type, patterns, reason in rules:
        if nearby and any(re.search(p, nearby, re.I) for p in patterns):
            nearby_sidecar = (package_type, reason)
            break

    # "Full game / update included" is a complete build. If nearby text contains both
    # an independent update marker and a full-game marker without an inclusion phrase,
    # do not guess which section owns the link.
    if nearby_has_included:
        return {
            "package_type": "full_game", "requires_existing_game": False, "install_mode": "standalone",
            "target_version": None, "requires_version": None, "package_confidence": "high",
            "classification_reason": "update_included_in_full_game",
        }
    if nearby_has_full and nearby_sidecar:
        return {
            "package_type": "unknown", "requires_existing_game": None, "install_mode": None,
            "target_version": None, "requires_version": None, "package_confidence": None,
            "classification_reason": "conflicting_local_markers",
        }
    if nearby_sidecar:
        package_type, reason = nearby_sidecar
        target, requires = _extract_update_versions(nearby)
        return {
            "package_type": package_type, "requires_existing_game": True, "install_mode": "existing_game_dir",
            "target_version": target, "requires_version": requires, "package_confidence": "high",
            "classification_reason": f"section_{reason}",
        }
    if nearby_has_full:
        return {
            "package_type": "full_game", "requires_existing_game": False, "install_mode": "standalone",
            "target_version": None, "requires_version": None, "package_confidence": "high",
            "classification_reason": "section_full_game_marker",
        }

    # The item title is weaker evidence because it describes the release as a whole.
    # Only explicit "update/patch/hotfix" constructions are accepted from it.
    title_update = re.search(
        r"\b(?:update|patch|hot\s*fix|hotfix|mise\s+à\s+jour)"
        r"(?:\s+(?:only\b|v?\d)|\s*[:=\-])",
        title_only, re.I,
    )
    if title_update and not any(re.search(p, title_only, re.I) for p in included_update_markers):
        typ = "hotfix" if re.search(r"hot\s*fix|hotfix", title_only, re.I) else "update"
        target, requires = _extract_update_versions(title_only)
        return {
            "package_type": typ, "requires_existing_game": True, "install_mode": "existing_game_dir",
            "target_version": target, "requires_version": requires, "package_confidence": "medium",
            "classification_reason": "release_title_update_marker",
        }

    return {
        "package_type": "unknown", "requires_existing_game": None, "install_mode": None,
        "target_version": None, "requires_version": None, "package_confidence": None,
        "classification_reason": None,
    }


# 0.1.424: no per-instance attribute dict. A PC rebuild holds about 350 000 links and 87 000
# releases; CatalogItem has 73 fields, beyond the 30 keys Python shares between instances, so
# every release carried a whole dict of its own (about 1.5 KB).
class _DownloadURISlots:
    """Slots of the per-request marks set on a link (not dataclass fields): its role in a download
    contract (``download_contract``) and a size taken from a magnet's length hint (``store_downloads``)."""
    __slots__ = ("_contract_role", "_magnet_length_hint")


@dataclass(slots=True)
class DownloadURI(_DownloadURISlots):
    url: str
    kind: str = "direct"
    label: Optional[str] = None
    size_bytes: Optional[int] = None
    host: Optional[str] = None
    filename: Optional[str] = None
    checksum: Optional[str] = None
    package_type: str = "unknown"
    requires_existing_game: Optional[bool] = None
    install_mode: Optional[str] = None
    target_version: Optional[str] = None
    requires_version: Optional[str] = None
    package_confidence: Optional[str] = None
    classification_reason: Optional[str] = None
    # Dynamic container/resolver metadata. These fields are intentionally non-secret:
    # cookies/headers are materialized only by the runtime resolver API.
    resolver_type: Optional[str] = None
    resolver_endpoint: Optional[str] = None
    resolution_reason: Optional[str] = None
    # v0.1.143: public, secret-free downloader contract. ``source_url`` preserves the
    # original hoster/share URL when we can deterministically publish a better aria2
    # endpoint (Buzzheavier/Pixeldrain). Cookies/tokens never live in the manifest.
    source_url: Optional[str] = None
    download_engine: Optional[str] = None
    aria2c_ready: Optional[bool] = None
    # v0.1.155: explicit GameDeck transport state. Dynamic tokens/cookies are still
    # never persisted; runtime_* only tells the client which JIT endpoint to call.
    download_readiness: Optional[str] = None
    runtime_resolver_type: Optional[str] = None
    runtime_resolver_endpoint: Optional[str] = None
    link_access: Optional[dict] = None

    def classify_package(self, *, context: str | None = None, item_title: str | None = None, explicit_type: str | None = None):
        result = classify_download_package(
            label=self.label, filename=self.filename, context=context, item_title=item_title,
            explicit_type=explicit_type or self.package_type,
        )
        # Explicit/previous structured metadata is authoritative. Otherwise only fill
        # unknown fields, which keeps a source-provided requires/target version intact.
        if self.package_type == "unknown" or explicit_type:
            self.package_type = result["package_type"]
        if self.requires_existing_game is None:
            self.requires_existing_game = result["requires_existing_game"]
        if self.install_mode is None:
            self.install_mode = result["install_mode"]
        if self.target_version is None:
            self.target_version = result["target_version"]
        if self.requires_version is None:
            self.requires_version = result["requires_version"]
        if self.package_confidence is None:
            self.package_confidence = result["package_confidence"]
        if self.classification_reason is None:
            self.classification_reason = result["classification_reason"]
        return self

    @classmethod
    def from_url(
        cls, url: str, label: str | None = None, size_bytes: int | None = None, *,
        context: str | None = None, item_title: str | None = None, package_type: str | None = None,
        target_version: str | None = None, requires_version: str | None = None,
        requires_existing_game: bool | None = None, install_mode: str | None = None,
    ):
        url = html.unescape(str(url or "").strip())
        host = None
        if not url.lower().startswith("magnet:"):
            try:
                host = urlparse(url).hostname
            except Exception:
                pass
        filename = infer_filename_from_url(url)
        obj = cls(
            url=url, kind=infer_uri_kind(url), label=label, size_bytes=size_bytes, host=host, filename=filename,
            package_type=normalize_package_type(package_type), requires_existing_game=requires_existing_game,
            install_mode=install_mode, target_version=target_version, requires_version=requires_version,
        )
        container = container_resolver_type(url)
        aria2_contract = None if container else aria2_static_contract(url)
        if container:
            mark_container_resolver(obj, container)
        elif aria2_contract and aria2_contract.get("url") != url:
            # Publish deterministic aria2 endpoints directly so existing GameDeck
            # clients can download them without learning a new field. Keep provenance
            # in source_url for diagnostics/admin.
            obj.source_url = url
            obj.url = str(aria2_contract["url"])
            obj.host = urlparse(obj.url).hostname
            obj.filename = infer_filename_from_url(obj.url) or obj.filename
            obj.kind = infer_uri_kind(obj.url)
            obj.download_engine = "aria2c"
            obj.aria2c_ready = True
            obj.resolution_reason = str(aria2_contract.get("reason") or "static_aria2_endpoint")
        else:
            hoster_page = download_hoster_page_type(url)
            if hoster_page:
                obj.kind = "resolver"
                obj.resolver_type = "hoster"
                obj.resolver_endpoint = "/api/download-resolver/resolve"
                obj.resolution_reason = "hoster_landing_requires_resolution"
            elif aria2_contract:
                obj.download_engine = "aria2c"
                obj.aria2c_ready = True
                obj.resolution_reason = obj.resolution_reason or str(aria2_contract.get("reason") or "explicit_payload_url")
        apply_download_readiness(obj)
        obj.classify_package(context=context, item_title=item_title, explicit_type=package_type)
        return obj


# v0.1.174: rich, source-agnostic download topology for GameDeck.  Legacy ``uris``
# remain the canonical transport list; this contract only describes how those URIs
# relate to each other (alternative methods, multipart requirements and mirrors).
_DOWNLOAD_OPTIONS_SCHEMA = "gamesourcehub-download-options-v1"
_DOWNLOAD_METHOD_ORDER = {"direct": 0, "torrent": 1, "resolver": 2}
_READINESS_ORDER = {"ready": 0, "runtime": 1, "resolver": 2, "unavailable": 3}
_GENERIC_PAYLOAD_NAMES = {
    "download", "file", "mirror", "direct", "torrent", "magnet", "link",
    "download file", "download link", "click here", "скачать",
}
_MULTIPART_PART_RE = re.compile(
    r"(?i)(?:^|[^A-Za-z0-9])part[._\-\s]*0*(\d{1,4})"
    r"(?:[._\-\s]*(?:of|/)[._\-\s]*0*(\d{1,4}))?(?=$|[^A-Za-z0-9])"
)
_MULTIPART_FRACTION_RE = re.compile(
    r"(?i)(?:^|[^A-Za-z0-9])0*(\d{1,4})\s*(?:of|/)\s*0*(\d{1,4})(?=$|[^A-Za-z0-9])"
)
_MULTIPART_SPLIT_RE = re.compile(r"(?i)(\.(?:7z|zip|rar))\.0*(\d{3,4})(?=$|[?#])")


def _download_method(uri: "DownloadURI") -> str:
    raw = str(getattr(uri, "url", "") or "").strip().casefold()
    kind = str(getattr(uri, "kind", "") or "").strip().casefold()
    if raw.startswith("magnet:") or kind in {"magnet", "torrent"} or ".torrent" in raw:
        return "torrent"
    if kind == "resolver":
        return "resolver"
    return "direct"


def _normalise_payload_name(value: str | None) -> str:
    text = unquote_plus(str(value or "")).casefold().strip()
    if not text:
        return ""
    text = re.sub(r"[?#].*$", "", text)
    text = re.sub(r"\\s+", " ", text)
    text = re.sub(r"[^a-z0-9]+", " ", text).strip()
    return text


def _legacy_zovo_position_label(uri: "DownloadURI") -> bool:
    """Old DODI labels numbered paragraph links, not declared archive parts."""
    return (str(getattr(uri, 'resolver_type', '') or getattr(uri, 'runtime_resolver_type', '')).casefold() == 'zovo'
            and not getattr(uri, 'filename', None)
            and bool(re.fullmatch(r'(?i)(?:DODI|FileKeeper|DataNodes|elamigos Update|RUNE Update)\s+\d{1,4}/\d{1,4}', str(getattr(uri, 'label', '') or '').strip())))


def _mask_title_part_number(text: str, title: str | None) -> str:
    """Mask a title's own sequel number, preserving later archive suffixes."""
    for marker in _MULTIPART_PART_RE.finditer(str(title or '')):
        if marker.group(2): continue
        tokens = re.findall(r'[^\W_]+', str(title)[:marker.end()], re.UNICODE)
        if len(tokens) < 2: continue
        pattern = r'(?<![A-Za-z0-9])' + r'[\W_]*'.join(re.escape(t) for t in tokens) + r'(?=$|[^A-Za-z0-9])'
        text = re.sub(pattern, ' <title> ', text, count=1, flags=re.I)
    return text


def _multipart_descriptor(uri: "DownloadURI", *, title: str | None = None) -> dict[str, Any]:
    """Infer part number / family without turning arbitrary numeric filenames into parts."""
    resolver_type = str(getattr(uri, "resolver_type", None) or "").casefold()
    inferred = None if resolver_type in {"zovo"} else infer_filename_from_url(getattr(uri, "url", ""))
    filename = str(getattr(uri, "filename", None) or inferred or "").strip()
    label = str(getattr(uri, "label", None) or "").strip()
    candidates = [x for x in (filename, None if _legacy_zovo_position_label(uri) else label) if x]
    # Torrent names do not declare multiple required torrent transfers.
    if _download_method(uri) == 'torrent': candidates = []
    index: int | None = None
    total: int | None = None
    matched_text = ""
    family_source = filename or label

    for original_text in candidates:
        text = _mask_title_part_number(original_text, title)
        split = _MULTIPART_SPLIT_RE.search(text)
        if split and index is None:
            index = int(split.group(2)); matched_text = split.group(0); family_source = text
            continue
        matches = list(_MULTIPART_PART_RE.finditer(text))
        archive = [m for m in matches if re.fullmatch(r'(?i)\.(?:rar|zip|7z)', text[m.end():])]
        m = archive[-1] if archive else (matches[0] if matches else None)
        if m:
            found_index = int(m.group(1))
            found_total = int(m.group(2)) if m.group(2) else None
            if index is None:
                index = found_index
                matched_text = m.group(0)
                family_source = text
            if found_index == index and total is None and found_total is not None:
                total = found_total
            continue
        # Seasons/dates embedded in a title are not bare volume declarations.
        m = _MULTIPART_FRACTION_RE.search(text) if re.fullmatch(r'(?i)\s*[\[(]?\s*\d{1,4}\s*(?:of|/)\s*\d{1,4}\s*[\])]?\s*', text) else None
        if m:
            found_index, found_total = int(m.group(1)), int(m.group(2))
            if index is None:
                index = found_index
                matched_text = m.group(0)
                family_source = text
            if found_index == index and total is None:
                total = found_total
            continue
        m = _MULTIPART_SPLIT_RE.search(text)
        if m and index is None:
            # .7z.001/.zip.001/.rar.001 use one-based split numbers.
            index = int(m.group(2))
            matched_text = m.group(0)
            family_source = text

    if index is not None and index <= 0:
        index = None
    if total is not None and (total <= 0 or (index is not None and total < index)):
        total = None

    family_text = family_source
    if index is not None:
        family_text = _MULTIPART_PART_RE.sub(" <part> ", family_text)
        family_text = _MULTIPART_FRACTION_RE.sub(" <part> ", family_text)
        family_text = _MULTIPART_SPLIT_RE.sub(lambda m: f"{m.group(1)}.<part>", family_text)
    family_key = _normalise_payload_name(family_text)
    # Labels such as "Part 1" become only "part" after normalisation.  Within one
    # release/package/method they still belong to one multipart family, but do not let
    # a generic non-part label merge unrelated payloads.
    if index is not None and (not family_key or family_key in {"part", "part rar", "part zip", "part 7z"}):
        family_key = "multipart"

    return {
        "index": index,
        "total": total,
        "family_key": family_key,
        "filename": filename or None,
        "matched": matched_text or None,
    }


def _payload_family_key(uri: "DownloadURI", part: dict[str, Any]) -> str:
    checksum = str(getattr(uri, "checksum", None) or "").strip().casefold()
    # Checksums identify one exact part/file, not the whole multipart family. For
    # multipart payloads the filename family must win so part 1 + part 2 stay together.
    if part.get("index") is not None and part.get("family_key"):
        return "name:" + str(part["family_key"])
    if checksum:
        return "checksum:" + checksum
    filename = str(part.get("filename") or "").strip()
    normalized = _normalise_payload_name(filename)
    if normalized and normalized not in _GENERIC_PAYLOAD_NAMES:
        return "name:" + normalized
    raw = str(getattr(uri, "url", "") or "")
    infohash = magnet_infohash(raw)
    if infohash:
        return "btih:" + infohash
    # An opaque interstitial can contain a whole file set or one mirror. Its
    # paragraph position/label cannot prove byte equivalence with another link.
    if str(getattr(uri, 'resolver_type', '')).casefold() == 'zovo' and _download_method(uri) != 'torrent':
        return _download_uri_identity(uri)
    label = _normalise_payload_name(getattr(uri, "label", None))
    if label and label not in _GENERIC_PAYLOAD_NAMES and len(label) >= 6:
        return "label:" + label
    return _download_uri_identity(uri)


def _group_best_readiness(uri_rows: list[tuple["DownloadURI", str]]) -> str:
    states = {classify_download_readiness(uri) for uri, _uri_id in uri_rows}
    for state in ("ready", "runtime", "resolver"):
        if state in states:
            return state
    return "unavailable"


def _option_readiness(groups: list[dict[str, Any]]) -> str:
    """Readiness of a plan is the worst required part, not the best URI globally."""
    states = [str(g.get("readiness") or "unavailable") for g in groups if g.get("required", True)]
    if not states:
        return "unavailable"
    worst = max(states, key=lambda x: _READINESS_ORDER.get(x, 99))
    return worst if worst in _READINESS_ORDER else "unavailable"


# 0.1.454: download plans computed during one export, by release (``download_options_cache``).
# The PC export builds each release's plan once for catalog.json and once more for the index
# (``manifest_dict``); the second call takes the plan kept by the first. Off outside an export.
_DOWNLOAD_OPTIONS_CACHE: list[dict[int, tuple[Any, dict[str, Any]]] | None] = [None]


class download_options_cache:
    """Context manager: keep the download plans built by ``manifest_dict`` until the end of
    the block (one export). A plan is reused only for the same release (``id``) whose title
    and every link field are unchanged, and each use gets its own copy."""

    def __enter__(self):
        self._previous = _DOWNLOAD_OPTIONS_CACHE[0]
        _DOWNLOAD_OPTIONS_CACHE[0] = {}
        return self

    def __exit__(self, *exc):
        _DOWNLOAD_OPTIONS_CACHE[0] = self._previous
        return False


def _download_options_signature(uris: Any, title: Any) -> tuple:
    """Everything ``build_download_options`` reads: the title and every field of every link
    (with the two per-request marks a link may carry)."""
    rows = []
    for uri in list(uris or []):
        if isinstance(uri, DownloadURI):
            rows.append(tuple(getattr(uri, name) for name in _DOWNLOAD_URI_FIELD_NAMES)
                        + (getattr(uri, "_contract_role", None), getattr(uri, "_magnet_length_hint", None)))
        else:
            rows.append((type(uri), uri))
    return (title, tuple(rows))


def _cached_download_options(owner: int, uris: Any, title: Any) -> dict[str, Any]:
    cache = _DOWNLOAD_OPTIONS_CACHE[0]
    if cache is None:
        return build_download_options(uris, title=title)
    signature = _download_options_signature(uris, title)
    kept = cache.pop(owner, None)
    if kept is not None and kept[0] == signature:
        # Kept private since it was built (``_plain_copy`` below): the caller owns it now.
        return kept[1]
    value = build_download_options(uris, title=title)
    cache[owner] = (signature, _plain_copy(value))
    return value


def build_download_options(uris: list["DownloadURI"] | None, *, title: str | None = None) -> dict[str, Any]:
    """Build a compact GameDeck download-plan contract from the legacy URI list.

    The contract is deliberately reference-based: mirrors point at ``uri_ids`` instead
    of duplicating full URL metadata, keeping a 400+ MiB catalogue growth bounded.
    Grouping is conservative; uncertain payloads remain separate alternatives rather
    than risking that GameDeck skips a required file.
    """
    rows: list[tuple[DownloadURI, str, str, str, dict[str, Any]]] = []
    for uri in list(uris or []):
        if not isinstance(uri, DownloadURI) or not str(uri.url or "").strip():
            continue
        uri_id = _download_uri_identity(uri)
        package_type = normalize_package_type(getattr(uri, "package_type", None))
        method = _download_method(uri)
        part = _multipart_descriptor(uri, title=title)
        family = _payload_family_key(uri, part)
        rows.append((uri, uri_id, package_type, method, {**part, "family": family}))

    option_buckets: dict[tuple[str, str, str], list[tuple[DownloadURI, str, dict[str, Any]]]] = {}
    seen_members = set()
    for uri, uri_id, package_type, method, part in rows:
        bucket = (package_type, method, str(part["family"]))
        identity = (*bucket, uri_id)
        if identity in seen_members: continue
        seen_members.add(identity)
        option_buckets.setdefault(bucket, []).append((uri, uri_id, part))

    options: list[dict[str, Any]] = []
    for (package_type, method, family), members in option_buckets.items():
        part_indices = sorted({int(part["index"]) for _u, _id, part in members if part.get("index") is not None})
        multipart = bool(part_indices)
        declared_totals = sorted({int(part["total"]) for _u, _id, part in members if part.get("total") is not None})
        declared_total = declared_totals[-1] if declared_totals else None

        group_buckets: dict[str, list[tuple[DownloadURI, str, dict[str, Any]]]] = {}
        for uri, uri_id, part in members:
            if multipart and part.get("index") is not None:
                group_key = f"part:{int(part['index'])}"
            else:
                group_key = "payload"
            group_buckets.setdefault(group_key, []).append((uri, uri_id, part))

        groups: list[dict[str, Any]] = []
        for group_key, group_members in sorted(
            group_buckets.items(),
            key=lambda kv: (0, int(kv[0].split(":", 1)[1])) if kv[0].startswith("part:") else (1, 0),
        ):
            index = group_members[0][2].get("index")
            uri_rows = [(x[0], x[1]) for x in group_members]
            group: dict[str, Any] = {
                "required": True,
                "readiness": _group_best_readiness(uri_rows),
                "uri_ids": [uri_id for _uri, uri_id in uri_rows],
            }
            if index is not None:
                group["part_index"] = int(index)
            groups.append(group)

        if multipart:
            expected = declared_total
            if expected is not None:
                found = set(part_indices)
                completeness = "complete" if set(range(1, expected + 1)).issubset(found) else "partial"
                missing_parts = [x for x in range(1, expected + 1) if x not in found]
            else:
                completeness = "unknown"
                missing_parts = []
        else:
            completeness = "complete"
            missing_parts = []

        option_seed = f"{package_type}|{method}|{family}"
        option_id = "opt:" + hashlib.sha256(option_seed.encode("utf-8", "ignore")).hexdigest()[:16]
        readiness = _option_readiness(groups)
        issues = []
        if len(declared_totals) > 1: issues.append('conflicting_part_totals')
        for group in groups:
            candidates = [u for u, uid, _part in members if uid in group['uri_ids']]
            sizes = {u.size_bytes for u in candidates if isinstance(u.size_bytes,int) and not isinstance(u.size_bytes,bool) and u.size_bytes > 0}
            checksums = {str(u.checksum).strip().casefold() for u in candidates if u.checksum}
            if len(sizes) > 1 or len(checksums) > 1:
                group['issues'] = ['conflicting_mirror_metadata']
                issues.append('conflicting_mirror_metadata')
        if issues: readiness = 'unavailable'
        option: dict[str, Any] = {
            "id": option_id,
            "package_type": package_type,
            "method": method,
            "readiness": readiness,
            "groups": groups,
        }
        # Sparse encoding: absent values carry safe defaults (multipart=false,
        # completeness=complete, no missing parts). This matters on 30k+ item
        # catalogues where repeating null/false/[] fields costs tens of MiB.
        if multipart:
            option["multipart"] = True
            option["completeness"] = completeness
            if declared_total is not None:
                option["declared_part_total"] = declared_total
            if missing_parts:
                option["missing_parts"] = missing_parts
        mirror_groups = sum(1 for g in groups if len(g.get("uri_ids") or []) > 1)
        if mirror_groups:
            option["mirror_group_count"] = mirror_groups
        if multipart or mirror_groups:
            from app.services.download_topology import group_identity
            option['selection_policy'] = 'all_required_groups_one_candidate_each'
            for group in groups:
                group['id'] = group_identity(option_id, group)
                group['selection'] = 'one'
        if issues:
            option['issues'] = sorted(set(issues))
            option['selection_blocked'] = True
        options.append(option)

    def preference(option: dict[str, Any]) -> tuple[int, int, int, str]:
        package = str(option.get("package_type") or "unknown")
        package_rank = 0 if package == "full_game" else (1 if package in {"update", "hotfix"} else 2)
        # Sparse contract default: non-multipart options omit ``completeness`` and
        # are complete by definition. Treating the missing field as ``unknown`` made
        # a runtime multipart plan outrank a READY magnet/torrent alternative.
        completeness = str(option.get("completeness") or "complete")
        completeness_rank = {"complete": 0, "unknown": 1, "partial": 9}.get(completeness, 5)
        method = str(option.get("method") or "resolver")
        readiness = str(option.get("readiness") or "unavailable")
        if method == "direct" and readiness == "ready": transport_rank = 0
        elif method == "torrent" and readiness == "ready": transport_rank = 1
        elif method == "direct" and readiness == "runtime": transport_rank = 2
        elif method == "torrent" and readiness == "runtime": transport_rank = 3
        elif method == "resolver" and readiness in {"ready", "runtime"}: transport_rank = 4
        else: transport_rank = 10 + _DOWNLOAD_METHOD_ORDER.get(method, 9) + _READINESS_ORDER.get(readiness, 9)
        return package_rank, completeness_rank, transport_rank, str(option.get("id") or "")

    options.sort(key=preference)

    best = next((x for x in options if x.get("package_type") == "full_game" and x.get("completeness") != "partial" and x.get("readiness") != "unavailable"), None)
    if best is None:
        best = next((x for x in options if x.get("completeness") != "partial" and x.get("readiness") != "unavailable"), None)
    return {
        "schema": _DOWNLOAD_OPTIONS_SCHEMA,
        "contract_version": 1,
        "legacy_uris_preserved": True,
        "best_option_id": best.get("id") if best else None,
        "ordered_by_preference": True,
        "option_count": len(options),
        "multipart_option_count": sum(1 for x in options if x.get("multipart")),
        "partial_multipart_option_count": sum(1 for x in options if x.get("multipart") and x.get("completeness") == "partial"),
        "mirror_group_count": sum(int(x.get("mirror_group_count") or 0) for x in options),
        "options": options,
    }


_DEDUPE_TITLE_STOPWORDS = {
    "the", "of", "and", "a", "an", "edition", "game", "online", "fix",
    "build", "version", "deluxe", "complete", "definitive", "ultimate",
}


def _release_title_key(value: str | None) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", clean_base_title(str(value or "")).casefold()))


def _release_title_tokens(value: str | None) -> set[str]:
    return {
        token for token in re.findall(r"[a-z0-9]+", clean_base_title(str(value or "")).casefold())
        if token not in _DEDUPE_TITLE_STOPWORDS and (len(token) >= 3 or token.isdigit())
    }


def _release_title_compact(value: str | None) -> str:
    return "".join(re.findall(r"[a-z0-9]+", str(value or "").casefold()))


def _strong_release_keys(item: Any) -> set[str]:
    keys: set[str] = set()
    try:
        if valid_steam_appid(getattr(item, "steam_appid", None)):
            keys.add(f"steam:{int(item.steam_appid)}")
    except Exception:
        pass
    ids = getattr(item, "external_ids", None)
    if isinstance(ids, dict):
        for name in ("steam_appid", "igdb_id", "gog_product_id"):
            value = str(ids.get(name) or "").strip()
            if value:
                keys.add(f"{name}:{value}")
    extra = getattr(item, "extra", None)
    if isinstance(extra, dict):
        identity = extra.get("identity") if isinstance(extra.get("identity"), dict) else {}
        canonical = str(identity.get("canonical_game_id") or extra.get("canonical_game_id") or "").strip()
        if canonical:
            keys.add("canonical:" + canonical)
    return keys


def _release_variant_key(item: Any) -> str:
    variant = str(getattr(item, "release_variant", None) or "").strip().casefold().replace("-", "_")
    if variant:
        return variant
    hv = getattr(item, "hypervisor_bypass", None)
    if hv is True:
        return "hypervisor"
    if hv is False:
        return "standard"
    return "unknown"


def _release_compatibility_keys(item: Any) -> set[str]:
    """Cheap keys proving two rows may represent the same release/game family."""
    variant = _release_variant_key(item)
    keys = {f"{key}|variant:{variant}" for key in _strong_release_keys(item)}
    page = str(getattr(item, "page_url", "") or "").strip()
    if page:
        keys.add(f"page:{page}|variant:{variant}")
    title = _release_title_key(getattr(item, "title", ""))
    if title and title not in {"unknown", "untitled"}:
        keys.add(f"title:{title}|variant:{variant}")
    return keys


def _plausible_shared_magnet_release(a: Any, b: Any) -> bool:
    """Refuse obviously foreign game titles even when a magnet infohash overlaps.

    Torrent hash equality is usually strong evidence for identical *payload*, but
    recycled/default hashes in provider feeds must not silently merge two different
    game identities. Preserve reasonable title variants (e.g. "Game old/new") and
    retain both records when the titles are clearly unrelated.
    """
    ka, kb = _strong_release_keys(a), _strong_release_keys(b)
    for prefix in ('steam:', 'steam_appid:', 'igdb_id:', 'gog_product_id:', 'canonical:pc:steam:', 'canonical:pc:igdb:'):
        left = {x for x in ka if x.startswith(prefix)}
        right = {x for x in kb if x.startswith(prefix)}
        if left and right and left.isdisjoint(right):
            return False
    left_tokens = _release_title_tokens(getattr(a, 'title', ''))
    right_tokens = _release_title_tokens(getattr(b, 'title', ''))
    # Require a substantial disjoint title, not just a changed variant suffix.
    if left_tokens and right_tokens and left_tokens.isdisjoint(right_tokens) and len(left_tokens | right_tokens) >= 3:
        return False
    return True


def _repair_historical_cross_title_merge(item: Any) -> int:
    """Drop clearly foreign URIs from old rows that record incompatible merge origins.

    <=0.1.173 could union two source rows solely because one URI overlapped.  If that
    URI was a generic sidecar/mirror, all transports of both games were then mixed.
    ``extra.origins`` gives us explicit proof of such a historical merge.  We only
    remove URIs whose filename/label strongly names a *different* origin title; opaque
    links remain untouched to avoid destructive guessing.
    """
    extra = getattr(item, "extra", None)
    if not isinstance(extra, dict):
        return 0
    origins = extra.get("origins") if isinstance(extra.get("origins"), list) else []
    origin_titles = []
    for origin in origins:
        if not isinstance(origin, dict):
            continue
        title = str(origin.get("title") or "").strip()
        if title and _release_title_key(title) not in {_release_title_key(x) for x in origin_titles}:
            origin_titles.append(title)
    if len(origin_titles) < 2:
        return 0
    current_title = str(getattr(item, "title", "") or "")
    current_key = _release_title_key(current_title)
    current_tokens = _release_title_tokens(current_title)
    current_compact = _release_title_compact(current_title)
    foreign = [
        (title, _release_title_tokens(title), _release_title_compact(title))
        for title in origin_titles if _release_title_key(title) != current_key
    ]
    foreign = [(title, tokens, compact) for title, tokens, compact in foreign if tokens or len(compact) >= 8]
    if (not current_tokens and len(current_compact) < 8) or not foreign:
        return 0

    kept = []
    removed = []
    for uri in list(getattr(item, "uris", None) or []):
        raw_text = " ".join(filter(None, [
            str(getattr(uri, "label", None) or ""),
            str(getattr(uri, "filename", None) or ""),
            str(magnet_display_name(getattr(uri, "url", "")) or ""),
        ]))
        tokens = _release_title_tokens(raw_text)
        raw_compact = _release_title_compact(raw_text)
        if not tokens and not raw_compact:
            kept.append(uri)
            continue
        current_hits = len(tokens & current_tokens)
        current_score = current_hits / max(1, len(current_tokens)) if current_tokens else 0.0
        if len(current_compact) >= 8 and current_compact in raw_compact:
            current_score = max(current_score, 1.0)
        best_foreign_title = None
        best_foreign_hits = 0
        best_foreign_score = 0.0
        best_foreign_compact = False
        for title, ftokens, fcompact in foreign:
            hits = len(tokens & ftokens)
            score = hits / max(1, len(ftokens)) if ftokens else 0.0
            compact_hit = len(fcompact) >= 8 and fcompact in raw_compact
            if compact_hit:
                score = max(score, 1.0)
            if score > best_foreign_score or (score == best_foreign_score and hits > best_foreign_hits):
                best_foreign_title, best_foreign_hits, best_foreign_score = title, hits, score
                best_foreign_compact = compact_hit
        strong_foreign = best_foreign_compact or (best_foreign_hits >= 2 and best_foreign_score >= 0.60)
        if strong_foreign and best_foreign_score >= current_score + 0.35:
            removed.append((uri, best_foreign_title))
        else:
            kept.append(uri)
    if not removed or not kept:
        return 0
    item.uris = kept
    extra["cross_title_merge_repair_v174"] = {
        "removed_uris": len(removed),
        "foreign_titles": sorted({str(title) for _uri, title in removed if title})[:12],
    }
    item.extra = extra
    return len(removed)


class _CatalogItemSlots:
    """Slot of the derived Hydra URL groups cached on a release (not a dataclass field)."""
    __slots__ = ("_gsh_hydra_groups",)


_DOWNLOAD_URI_FIELD_NAMES = tuple(f.name for f in dataclass_fields(DownloadURI))


@dataclass(slots=True)
class CatalogItem(_CatalogItemSlots):
    source: str
    title: str
    page_url: str
    uris: list[DownloadURI]
    version: Optional[str] = None
    size_bytes: Optional[int] = None
    size_text: Optional[str] = None
    multiplayer: Optional[bool] = None
    coop: Optional[bool] = None
    language_count: Optional[int] = None
    languages: list[str] = field(default_factory=list)
    multi_language: Optional[bool] = None
    release_store: Optional[str] = None
    release_group: Optional[str] = None
    emulator: Optional[str] = None
    # Release/runtime variant metadata.  Hypervisor bypass repacks are materially
    # different payloads from a normal crack/repack even when they target the same
    # game/version, so keep the variant at the manifest root for GameDeck and make
    # dedupe variant-aware.
    release_variant: Optional[str] = None
    hypervisor_bypass: Optional[bool] = None
    hypervisor_required: Optional[bool] = None
    hypervisor_provider: Optional[str] = None
    hypervisor_cpu_support: list[str] = field(default_factory=list)
    hypervisor_guide_url: Optional[str] = None
    hypervisor_requires_virtualization: Optional[bool] = None
    hypervisor_requires_reboot: Optional[bool] = None
    hypervisor_requires_test_signing: Optional[bool] = None
    has_dlc: Optional[bool] = None
    all_dlcs: Optional[bool] = None
    dlc_count: Optional[int] = None
    dlcs: list[str] = field(default_factory=list)
    has_bonus: Optional[bool] = None
    bonus_count: Optional[int] = None
    bonuses: list[str] = field(default_factory=list)
    steam_appid: Optional[int] = None
    external_ids: dict[str, str] = field(default_factory=dict)
    artwork: dict[str, str] = field(default_factory=dict)
    artworks: list[str] = field(default_factory=list)
    screenshots: list[str] = field(default_factory=list)
    source_added_at: Optional[str] = None
    play_via: list[str] = field(default_factory=list)
    platforms: list[str] = field(default_factory=list)
    # 0.1.416: systems the files of this release are for, declared by the source extension
    # (« windows », « linux », « macos »). Read by ``payload_platforms`` before the core rules.
    declared_payload_platforms: list[str] = field(default_factory=list)
    genres: list[str] = field(default_factory=list)
    # 0.1.360 (GameDeck GD-GSH-GENRES): descriptive values that are not genres.
    tags: list[str] = field(default_factory=list)
    developers: list[str] = field(default_factory=list)
    publishers: list[str] = field(default_factory=list)
    # Rich canonical-game metadata resolved by stable IGDB id.  Keeping these at the
    # manifest root makes catalog.json self-sufficient for GameDeck: the Decky client
    # never needs Twitch credentials or a second metadata lookup.
    game_modes: list[str] = field(default_factory=list)
    themes: list[str] = field(default_factory=list)
    franchises: list[str] = field(default_factory=list)
    collections: list[str] = field(default_factory=list)
    player_perspectives: list[str] = field(default_factory=list)
    alternative_names: list[str] = field(default_factory=list)
    language_supports: list[dict[str, str]] = field(default_factory=list)
    websites: list[dict[str, Any]] = field(default_factory=list)
    videos: list[dict[str, str]] = field(default_factory=list)
    multiplayer_details: dict[str, Any] = field(default_factory=dict)
    rating: Optional[float] = None
    rating_count: Optional[int] = None
    aggregated_rating: Optional[float] = None
    aggregated_rating_count: Optional[int] = None
    total_rating: Optional[float] = None
    total_rating_count: Optional[int] = None
    game_type: Optional[str] = None
    game_status: Optional[str] = None
    igdb_url: Optional[str] = None
    parent_game_id: Optional[str] = None
    description: Optional[str] = None
    archive_password: Optional[str] = None
    coop_slots: Optional[int] = None
    multi_slots: Optional[int] = None
    release_date: Optional[str] = None
    published_at: Optional[str] = None
    updated_at: Optional[str] = None
    scraped_at: str = field(default_factory=utc_now)
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        # Preserve the provider release title before display-title cleanup. Identity
        # resolution needs emulator/platform markers (Yuzu/Ryujinx/RPCS3/Dolphin,
        # release years, aliases) that clean_base_title intentionally removes.
        # Keeping it in extra is backward-compatible and also improves diagnostics.
        _source_title = str(self.title or "").strip()
        self.extra = dict(self.extra or {})
        if _source_title:
            self.extra.setdefault("source_title", _source_title)

        # v0.1.181: recover the release variant from old manifests/titles too.  This
        # intentionally looks only at the provider release title (not description or
        # arbitrary page text) to avoid false positives from generic Hypervisor guides.
        raw_source_title = str(self.extra.get("source_title") or _source_title or "")
        if self.hypervisor_bypass is None and re.search(
            r"(?:\(\s*hypervisor\s*\)|\bhypervisor\s+bypass\b|\bhypervisor\s+repack\b)",
            raw_source_title,
            re.I,
        ):
            self.hypervisor_bypass = True
        variant = str(self.release_variant or "").strip().casefold().replace("-", "_")
        if not variant:
            variant = "hypervisor" if self.hypervisor_bypass is True else ("standard" if self.hypervisor_bypass is False else "")
        self.release_variant = variant or None
        if self.release_variant == "hypervisor" and self.hypervisor_bypass is None:
            self.hypervisor_bypass = True
        if self.hypervisor_bypass is True and self.hypervisor_required is None:
            self.hypervisor_required = True
        if self.hypervisor_provider is not None:
            self.hypervisor_provider = re.sub(r"\s+", " ", str(self.hypervisor_provider)).strip()[:80] or None
        cpu_support: list[str] = []
        for raw_cpu in self.hypervisor_cpu_support or []:
            value = str(raw_cpu or "").strip().casefold()
            if value in {"intel", "intel_vt_x", "vt-x", "vt_x"}:
                value = "intel"
            elif value in {"amd", "amd_v", "amd-v", "svm"}:
                value = "amd"
            if value and value not in cpu_support:
                cpu_support.append(value[:40])
        self.hypervisor_cpu_support = cpu_support[:8]
        if self.hypervisor_guide_url is not None:
            self.hypervisor_guide_url = str(self.hypervisor_guide_url).strip()[:2048] or None
        self.title = clean_base_title(self.title)
        if self.size_bytes is None and self.size_text:
            self.size_bytes = parse_size_bytes(self.size_text)
        if self.size_text is None and self.size_bytes is not None:
            self.size_text = human_size(self.size_bytes)
        if self.version is None:
            self.version = extract_version(self.title)
        if self.language_count is None:
            inferred_languages = extract_language_count(self.title)
            if inferred_languages is not None:
                self.language_count = inferred_languages
                self.extra = dict(self.extra or {})
                self.extra.setdefault("language_count_source", "title_multi_tag")
        elif not isinstance(self.language_count, int) or not (1 <= self.language_count <= 200):
            self.language_count = None
        inferred = infer_release_metadata(self.title, self.source, self.extra)
        if not self.languages and inferred.get("languages"): self.languages = list(inferred["languages"])
        else: self.languages = normalize_languages(self.languages)
        if self.language_count is None and inferred.get("language_count"): self.language_count = int(inferred["language_count"])
        if self.multi_language is None:
            self.multi_language = bool(inferred.get("multi_language")) if inferred.get("multi_language") is not None else (True if (self.language_count or 0) > 1 else None)
        for attr in ("release_store","release_group","emulator"):
            if not getattr(self, attr) and inferred.get(attr): setattr(self, attr, inferred[attr])
        if self.has_dlc is None and inferred.get("has_dlc") is not None: self.has_dlc = bool(inferred.get("has_dlc"))
        if self.all_dlcs is None and inferred.get("all_dlcs") is not None: self.all_dlcs = bool(inferred.get("all_dlcs"))
        if self.dlc_count is None and inferred.get("dlc_count") is not None: self.dlc_count = int(inferred.get("dlc_count"))
        if not self.dlcs and inferred.get("dlcs"): self.dlcs = list(inferred["dlcs"])
        if self.has_bonus is None and inferred.get("has_bonus") is not None: self.has_bonus = bool(inferred.get("has_bonus"))
        if self.bonus_count is None and inferred.get("bonus_count") is not None: self.bonus_count = int(inferred.get("bonus_count"))
        if not self.bonuses and inferred.get("bonuses"): self.bonuses = list(inferred["bonuses"])
        if self.source_added_at is None: self.source_added_at = self.published_at or self.updated_at
        def _names(value) -> list[str]:
            if isinstance(value, str):
                seq = [value]
            else:
                seq = list(value or [])
            out: list[str] = []
            for x in seq:
                text = str(x).strip()[:128]
                if text and text.casefold() not in {y.casefold() for y in out}:
                    out.append(text)
            return out
        self.developers = _names(self.developers)[:8]
        self.publishers = _names(self.publishers)[:8]
        self.game_modes = _names(self.game_modes)[:16]
        self.themes = _names(self.themes)[:24]
        self.franchises = _names(self.franchises)[:16]
        self.collections = _names(self.collections)[:16]
        self.player_perspectives = _names(self.player_perspectives)[:16]
        self.alternative_names = _names(self.alternative_names)[:32]
        self.artworks = _names(self.artworks)[:12]
        clean_language_supports: list[dict[str, str]] = []
        seen_language_supports: set[tuple[str, str]] = set()
        for row in self.language_supports or []:
            if not isinstance(row, dict):
                continue
            language = str(row.get("language") or "").strip()[:80]
            support = str(row.get("support_type") or row.get("type") or "").strip()[:80]
            locale = str(row.get("locale") or "").strip()[:32]
            key = (language.casefold(), support.casefold())
            if not language or key in seen_language_supports:
                continue
            seen_language_supports.add(key)
            clean_language_supports.append(_SHARED_ROWS.get(("language", language, support, locale), lambda: {"language": language, "support_type": support, "locale": locale}))
            if len(clean_language_supports) >= 96:
                break
        self.language_supports = clean_language_supports
        clean_websites: list[dict[str, Any]] = []
        seen_websites: set[str] = set()
        for row in self.websites or []:
            if not isinstance(row, dict):
                continue
            url = str(row.get("url") or "").strip()[:1000]
            if not url or url in seen_websites:
                continue
            seen_websites.add(url)
            site_type = str(row.get("type") or "").strip()[:80] or None
            trusted = bool(row.get("trusted")) if row.get("trusted") is not None else None
            clean_websites.append(_SHARED_ROWS.get(("website", url, site_type, trusted),
                                                   lambda: {"url": url, "type": site_type, "trusted": trusted}))
            if len(clean_websites) >= 24:
                break
        self.websites = clean_websites
        clean_videos: list[dict[str, str]] = []
        seen_videos: set[str] = set()
        for row in self.videos or []:
            if not isinstance(row, dict):
                continue
            video_id = str(row.get("video_id") or "").strip()[:128]
            if not video_id or video_id in seen_videos:
                continue
            seen_videos.add(video_id)
            video_name = str(row.get("name") or "").strip()[:160]
            clean_videos.append(_SHARED_ROWS.get(("video", video_id, video_name), lambda: {"video_id": video_id, "name": video_name}))
            if len(clean_videos) >= 12:
                break
        self.videos = clean_videos
        self.multiplayer_details = dict(self.multiplayer_details or {}) if isinstance(self.multiplayer_details, dict) else {}
        def _score(value):
            try:
                number = float(value)
            except (TypeError, ValueError):
                return None
            return round(max(0.0, min(100.0, number)), 3)
        def _count(value):
            try:
                number = int(value)
            except (TypeError, ValueError):
                return None
            return number if number >= 0 else None
        self.rating = _score(self.rating)
        self.aggregated_rating = _score(self.aggregated_rating)
        self.total_rating = _score(self.total_rating)
        self.rating_count = _count(self.rating_count)
        self.aggregated_rating_count = _count(self.aggregated_rating_count)
        self.total_rating_count = _count(self.total_rating_count)
        self.game_type = str(self.game_type or "").strip()[:80] or None
        self.game_status = str(self.game_status or "").strip()[:80] or None
        self.igdb_url = str(self.igdb_url or "").strip()[:1000] or None
        self.parent_game_id = str(self.parent_game_id or "").strip()[:64] or None
        if self.description:
            self.description = re.sub(r"\s+", " ", str(self.description)).strip()[:2000] or None
        # 0.1.313 (GameDeck GD-GSH-BO2): « Repack Size: from 8.4 GB [Selective Download] »
        # is a minimum selection; keep that meaning in size_text, which every export carries.
        if (self.size_text and self.description and not str(self.size_text).strip().lower().startswith("from ")
                and re.search(r"(?i)\brepack\s+size\s*:\s*from\s+[0-9]", self.description)):
            self.size_text = "from " + str(self.size_text).strip()
        raw_ids=self.external_ids if isinstance(self.external_ids,dict) else {}
        self.external_ids = {str(k)[:64]: str(v)[:256] for k, v in raw_ids.items() if str(k).strip() and str(v).strip()}
        identity_source_key = self.source.casefold()
        if "steamrip" in identity_source_key:
            # SteamRIP titles themselves often carry explicit + Co-op / + Multiplayer
            # markers. <=0.1.30 did not consistently structure them, so repair old
            # manifests locally when rebuilding exports. Absence of a marker stays
            # unknown rather than being inferred as False.
            mode_repaired = False
            if self.coop is None and re.search(r"\bco[\s-]?op\b", self.title, re.I):
                self.coop = True
                mode_repaired = True
            if self.multiplayer is None and re.search(r"\bmultiplayer\b", self.title, re.I):
                self.multiplayer = True
                mode_repaired = True
            if mode_repaired:
                self.extra = dict(self.extra or {})
                self.extra.setdefault("mode_source", "steamrip_title")
        if "gog revived" in identity_source_key or identity_source_key == "gog-rev":
            # Repair <=0.1.20 rows where generic page metadata could capture a linked
            # bundle/related GOG slug instead of the authoritative BCU game identity.
            product_id = str((self.extra or {}).get("productId") or "").strip()
            if product_id:
                self.external_ids["gog_product_id"] = product_id[:256]
            try:
                m = re.search(r"/games/([^/?#]+)/?", urlparse(self.page_url or "").path, re.I)
            except Exception:
                m = None
            if m:
                self.external_ids["gog_slug"] = m.group(1)[:256]
        if self.steam_appid is None:
            for key in ("steam_appid", "steam", "steam_store_appid", "steam_store"):
                try:
                    candidate = int(self.external_ids.get(key) or 0)
                except (TypeError, ValueError):
                    candidate = 0
                if candidate > 0:
                    self.steam_appid = candidate
                    break
        try:
            if self.steam_appid is not None:
                self.steam_appid = int(self.steam_appid)
                if self.steam_appid <= 0: self.steam_appid = None
        except (TypeError, ValueError): self.steam_appid = None

        # SteamRIP <=0.1.30 did not record provenance for size/Steam identity and
        # Full scans proved those fields could come from system requirements or
        # related-game widgets. Existing values therefore cannot be distinguished
        # safely from false positives. Prefer missing metadata to incorrect metadata;
        # a new scan on >=0.1.31 repopulates only explicitly sourced values.
        try:
            _steamrip_page_host = (urlparse(self.page_url or "").hostname or "").casefold()
        except Exception:
            _steamrip_page_host = ""
        native_steamrip_page = "steamrip" in identity_source_key and (
            _steamrip_page_host == "steamrip.com" or _steamrip_page_host.endswith(".steamrip.com")
        )
        if native_steamrip_page:
            extra = dict(self.extra or {})
            if (self.size_bytes is not None or self.size_text) and not extra.get("size_source"):
                extra.setdefault("legacy_size_bytes", self.size_bytes)
                if self.size_text:
                    extra.setdefault("legacy_size_text", self.size_text)
                extra.setdefault("size_validation", "rejected_legacy_unprovenanced_steamrip_size")
                self.size_bytes = None
                self.size_text = None
            if self.steam_appid and not extra.get("steam_identity_source"):
                extra.setdefault("legacy_steam_appid", self.steam_appid)
                extra.setdefault("steam_identity_validation", "rejected_legacy_unprovenanced_steamrip_identity")
                self.steam_appid = None
                for key in ("steam_appid", "steam", "steam_store_appid", "steam_store"):
                    self.external_ids.pop(key, None)
            self.extra = extra

        if self.steam_appid:
            self.external_ids.setdefault("steam_appid", str(self.steam_appid))
        raw_art=self.artwork
        art={}
        extra_shots=[]
        if isinstance(raw_art,dict):
            aliases={'poster':'cover','image':'cover','background':'hero','banner':'header'}
            for key,value in raw_art.items():
                k=aliases.get(str(key).casefold(),str(key).casefold())
                v=str(value or '').strip()
                if k in {'cover','hero','logo','header','icon'} and v.startswith(('https://','http://')) and not _is_known_junk_media_url(v, self.source):art[k]=v
        elif isinstance(raw_art,str):
            if raw_art.startswith(('https://','http://')) and not _is_known_junk_media_url(raw_art, self.source):art['cover']=raw_art
        elif isinstance(raw_art,(list,tuple)):
            urls=[str(v or '').strip() for v in raw_art if str(v or '').strip().startswith(('https://','http://')) and not _is_known_junk_media_url(str(v or '').strip(), self.source)]
            if urls:art['cover']=urls[0];extra_shots=urls[1:]
        self.artwork=art
        shot_values=self.screenshots if isinstance(self.screenshots,(list,tuple)) else ([self.screenshots] if isinstance(self.screenshots,str) else [])
        shots=[]
        for value in [*shot_values,*extra_shots]:
            v=str(value or '').strip()
            if v.startswith(('https://','http://')) and not _is_known_junk_media_url(v, self.source) and v not in shots and v not in self.artwork.values():shots.append(v)
        self.screenshots=shots[:24]
        original_version = None
        if self.version is not None:
            original_version = str(self.version).strip().rstrip(".,;:")
            cleaned_version = original_version
            if cleaned_version and not re.search(r"\d", cleaned_version):
                self.extra = dict(self.extra or {})
                self.extra.setdefault("raw_version", cleaned_version)
                self.extra.setdefault("version_validation", "rejected_no_digit")
                self.version = None
            else:
                # Older GameSourceHub builds could mistake ``(2022)`` for the version
                # before reaching a later explicit ``(v.1.2.3)`` token. Repair those
                # rows transparently when loading an existing manifest.
                derived = extract_version(self.title)
                if cleaned_version and re.fullmatch(r"(?:19|20)\d{2}", cleaned_version):
                    self.extra = dict(self.extra or {})
                    self.extra.setdefault("raw_version", cleaned_version)
                    if derived and derived != cleaned_version:
                        self.extra.setdefault("version_validation", "replaced_release_year")
                        cleaned_version = derived
                    elif "steamrip" in self.source.casefold() and not derived:
                        # <=0.1.20 could pick a release/copyright year from the page body
                        # when the SteamRIP title itself carried no version marker. Such
                        # values are weak evidence and are safer to discard on migration.
                        self.extra.setdefault("version_validation", "rejected_source_year")
                        cleaned_version = ""
                    elif re.search(rf"\({re.escape(cleaned_version)}\)", self.title):
                        self.extra.setdefault("version_validation", "rejected_release_year")
                        cleaned_version = ""
                self.version = cleaned_version or None

        # <=0.1.30 Full scans could inherit system/runtime versions from the entire
        # SteamRIP page body (notably DirectX 9.0c/10/11/12 and Windows 21H1/H2).
        # New scans record an explicit version_source. When loading an older manifest,
        # discard only these characteristic values if the game title itself provides
        # no version evidence. This lets "Reconstruire les exports" repair old state
        # without requiring a network rescan.
        if native_steamrip_page and self.version and not (self.extra or {}).get("version_source"):
            title_version = extract_version(self.title)
            legacy_value = str(self.version).strip()
            if (
                not title_version
                and re.fullmatch(r"(?:9(?:\.0c?)?|10|11|12|2[0-9]H[12])", legacy_value, re.I)
            ):
                self.extra = dict(self.extra or {})
                self.extra.setdefault("raw_version", legacy_value)
                self.extra.setdefault("version_validation", "rejected_steamrip_system_requirement")
                self.version = None

        version_was_repaired = bool(
            original_version is not None
            and (self.version or "") != original_version
        )

        # Package classification is per URI, with source contracts applied before the
        # generic title fallback. BCU GoG magnets are complete builds. SteamRIP's main
        # payload is a pre-installed/full game unless the link/filename/local section
        # explicitly identifies a standalone update/DLC. A release title like
        # ``(Update 15)`` describes the bundled revision and is *not* update-only.
        source_key = self.source.casefold()
        if "steamrip" in source_key:
            before_uris = list(self.uris)
            self.uris = [u for u in self.uris if not (isinstance(u, DownloadURI) and _is_steamrip_junk_download_url(u.url))]
            removed_junk = len(before_uris) - len(self.uris)
            if removed_junk:
                self.extra = dict(self.extra or {})
                self.extra["removed_junk_download_uris"] = int((self.extra or {}).get("removed_junk_download_uris") or 0) + removed_junk
        elif "online-fix" in source_key or "online-fix.me" in source_key:
            before_uris = list(self.uris)
            self.uris = [u for u in self.uris if not (isinstance(u, DownloadURI) and _is_onlinefix_junk_download_url(u.url))]
            removed_junk = len(before_uris) - len(self.uris)
            if removed_junk:
                self.extra = dict(self.extra or {})
                self.extra["removed_junk_download_uris"] = int((self.extra or {}).get("removed_junk_download_uris") or 0) + removed_junk
        # v0.1.170 migration: Hydra DODI/FitGirl rows created by older builds could
        # classify a complete repack as ``bonus_content`` merely because the release
        # title said ``+ Bonus Content``.  Re-evaluate only legacy Hydra repack
        # magnets whose sidecar wording is explicitly additive (``+ Bonus...``).
        # This lets a local "rebuild exports" repair durable manifests without a
        # network rescan while leaving true update/DLC-only rows conservative.
        _hydra_feed_id = str((self.extra or {}).get("hydra_feed_source_id") or "").casefold()
        _legacy_repack_bundle = bool((self.extra or {}).get("hydra_import")) and _hydra_feed_id in {"dodi", "fitgirl"}
        for uri in self.uris:
            if not isinstance(uri, DownloadURI):
                continue
            if _legacy_repack_bundle and uri.kind in {"magnet", "torrent"}:
                _pkg_text = _package_text(uri.label, uri.filename, self.extra.get("hydra_raw_title"), self.title)
                _stale_sidecar = normalize_package_type(uri.package_type) in {"bonus_content", "dlc", "language_pack", "dependency"}
                _additive_sidecar = bool(re.search(
                    r"\+\s*(?:(?:all\s+)?dlcs?[^+]{0,80}\+\s*)?(?:bonus(?:\s+content|\s+soundtrack)?|soundtrack|ost|artbook|wallpapers?)\b",
                    _pkg_text, re.I,
                ))
                if _stale_sidecar and _additive_sidecar and re.search(r"\brepack\b", _pkg_text, re.I):
                    _fresh = classify_download_package(
                        label=uri.label, filename=uri.filename, item_title=self.title, explicit_type=None,
                    )
                    if _fresh.get("package_type") == "full_game":
                        uri.package_type = "full_game"
                        uri.requires_existing_game = False
                        uri.install_mode = "standalone"
                        uri.target_version = None
                        uri.requires_version = None
                        uri.package_confidence = "high"
                        uri.classification_reason = "hydra_repack_bundle_migration_v170"
                        self.extra["package_migration_v170"] = True
            if not isinstance(uri, DownloadURI):
                continue
            inferred_filename = None if str(uri.resolver_type or "").casefold() in {"zovo"} else infer_filename_from_url(uri.url)
            if inferred_filename and (not uri.filename or str(uri.filename).casefold() in _GENERIC_DOWNLOAD_BASENAMES):
                uri.filename = inferred_filename
            # Keep URI target_version aligned when migrating a manifest whose item-level
            # version was repaired (notably LinuxRuleZ release-year false positives).
            if (
                version_was_repaired
                and uri.target_version is not None
                and str(uri.target_version).strip().rstrip(".,;:") == original_version
            ):
                uri.target_version = self.version
            if "gog revived" in source_key or source_key == "gog-rev":
                uri.package_type = "full_game"
                uri.requires_existing_game = False
                uri.install_mode = "standalone"
                uri.package_confidence = "high"
                uri.classification_reason = "gog_bcu_full_build_contract"
            elif "online-fix" in source_key or "online-fix.me" in source_key:
                evidence = f"{uri.label or ''} {uri.filename or ''}".casefold()
                sidecar = bool(re.search(r"(?:^|[._\-\s])(?:update|patch|hotfix|dlc|fix|repair)(?:[._\-\s]|$)", evidence))
                if "-ofme" in evidence and not sidecar:
                    uri.package_type = "full_game"
                    uri.requires_existing_game = False
                    uri.install_mode = "standalone"
                    uri.package_confidence = "high"
                    uri.classification_reason = "onlinefix_ofme_full_bundle"
                elif uri.package_type == "unknown":
                    uri.classify_package(item_title=None)
            elif "steamrip" in source_key:
                if uri.package_type == "update" and uri.classification_reason == "release_title_update_marker":
                    # Migration of false positives produced by <=0.1.20.
                    uri.package_type = "unknown"
                    uri.requires_existing_game = None
                    uri.install_mode = None
                    uri.target_version = None
                    uri.package_confidence = None
                    uri.classification_reason = None
                if uri.package_type == "unknown":
                    uri.classify_package(item_title=None)
                if uri.package_type == "unknown":
                    uri.package_type = "full_game"
                    uri.requires_existing_game = False
                    uri.install_mode = "standalone"
                    uri.package_confidence = "medium"
                    uri.classification_reason = "steamrip_default_full_build"
            else:
                uri.classify_package(item_title=self.title)
            # A standalone full-game payload cannot logically require a pre-existing
            # game version. Older sidecar classifications sometimes left a numeric
            # value here (for example the size from ``(From 58.9 GB)``) after a
            # migration to full_game. Keep the exported contract internally coherent.
            if uri.package_type == "full_game" and uri.requires_existing_game is False and uri.install_mode == "standalone":
                uri.requires_version = None
            if uri.package_type in {"update", "hotfix"} and not uri.target_version and self.version:
                uri.target_version = self.version

        _repair_historical_cross_title_merge(self)

    @property
    def capabilities_label(self) -> str:
        if self.coop is True and self.multiplayer is True:
            return "COOP+MULTI"
        if self.coop is True:
            return "COOP"
        if self.multiplayer is True:
            return "MULTI"
        if self.coop is False and self.multiplayer is False:
            return "SOLO"
        return "MODE:?"

    def version_label(self) -> Optional[str]:
        if not self.version:
            return None
        v = str(self.version).strip()
        if not v:
            return None
        if re.match(r"^v(?:\.|\d)", v, re.I):
            return v
        if re.match(r"^\d", v):
            return f"v.{v}"
        if re.match(r"^(?:build|hotfix|release|update)\b", v, re.I):
            return v
        return f"Version: {v}"

    def title_with_version(self) -> str:
        label = self.version_label()
        if not label:
            return self.title
        raw_version = str(self.version).strip()
        if raw_version and raw_version.casefold() in self.title.casefold():
            return self.title
        return f"{self.title} ({label})"

    def package_summary(self) -> dict[str, Any]:
        types: list[str] = []
        for uri in self.uris:
            typ = normalize_package_type(getattr(uri, "package_type", None))
            if typ not in types:
                types.append(typ)
        has_full = "full_game" in types
        has_update = any(x in {"update", "hotfix"} for x in types)
        known = [x for x in types if x != "unknown"]
        update_only = bool(self.uris) and all(normalize_package_type(u.package_type) in {"update", "hotfix"} for u in self.uris)
        if has_full:
            primary = "full_game"
        elif update_only:
            primary = "update"
        elif len(set(known)) == 1 and "unknown" not in types:
            primary = known[0]
        else:
            primary = "unknown"
        if has_full and has_update:
            installability = "full_or_update"
        elif has_full:
            installability = "full"
        elif update_only:
            installability = "update"
        else:
            installability = "unknown"
        return {
            "package_types": types or ["unknown"],
            "primary_package_type": primary,
            "full_game_available": has_full,
            "update_available": has_update,
            "update_only": update_only,
            "mixed_packages": len(types) > 1,
            "installability": installability,
        }

    def _hydra_uris(self) -> list[DownloadURI]:
        """Avoid presenting a known patch/DLC as an alternate full-game mirror.

        The structured manifest retains every URI. Legacy Hydra has no per-URI metadata,
        so when a full/unknown game payload exists we omit explicitly classified sidecars
        from that compatibility export. Update-only releases remain exported and are marked
        in the title.
        """
        full = [u for u in self.uris if u.package_type == "full_game"]
        unknown = [u for u in self.uris if u.package_type == "unknown"]
        if full:
            return full + unknown
        if unknown and any(u.package_type != "unknown" for u in self.uris):
            return unknown
        return list(self.uris)

    def enriched_title(self) -> str:
        tags = [self.source]
        if self.version:
            tags.append(self.version_label() or str(self.version))
        if self.size_text:
            tags.append(self.size_text)
        summary = self.package_summary()
        if summary["full_game_available"] and summary["update_available"]:
            tags.append("FULL+UPDATE")
        elif summary["update_only"]:
            tags.append("UPDATE ONLY")
        elif summary["primary_package_type"] not in {"full_game", "unknown"}:
            tags.append(summary["primary_package_type"].replace("_", " ").upper())
        tags.append(self.capabilities_label)
        return self.title + " " + " ".join(f"[{x}]" for x in tags)

    def content_kind(self) -> str:
        """GameDeck install-safety label: full | update | unknown."""
        summary = self.package_summary()
        if summary.get("update_only"):
            return "update"
        if summary.get("full_game_available"):
            return "full"
        return "unknown"

    def download_readiness_summary(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for uri in self.uris:
            state = classify_download_readiness(uri)
            counts[state] = counts.get(state, 0) + 1
        if counts.get("ready"):
            best = "ready"
        elif counts.get("runtime"):
            best = "runtime"
        elif counts.get("resolver"):
            best = "resolver"
        else:
            best = "unavailable"
        return {
            "best": best,
            "ready": bool(counts.get("ready")),
            "runtime_resolvable": bool(counts.get("ready") or counts.get("runtime")),
            "counts": counts,
            "uri_count": len(self.uris),
            "resolver_endpoint": DOWNLOAD_RESOLVER_ENDPOINT if counts.get("runtime") else None,
        }

    def manifest_dict(self) -> dict[str, Any]:
        d = fast_asdict(self)
        source_id, source_name = canonical_source_identity(self.source)
        if source_name != self.source:
            extra0 = dict(d.get("extra") or {})
            extra0.setdefault("source_original", self.source)
            d["extra"] = extra0
        d["source"] = source_name
        d["source_id"] = source_id
        # 0.1.346 (GameDeck GD-GSH-CATALOG-IDENTITY-20261118): the exported catalog carries
        # the same published source identity as the API lists (no inference, no conflict
        # knowledge here: a conflict is only detected against the unit at read time).
        from app.services.source_provenance import source_identity
        d["sourceIdentityContractVersion"] = 1
        d["sourceIdentity"] = source_identity(source_id, source_name)
        # 0.1.395 (GameDeck GD-GSH-PLATFORMS-20261128): ``platforms`` mixes the systems of the
        # game with those of this release. ``payload_platforms`` says what the files of this
        # release are for, by the same function as the list of a game's releases; it is an
        # empty list when the source does not declare it.
        from app.services.version_evidence import payload_platforms
        # 0.1.414: every entry is certified by the provider (owner's decision), in the files too.
        from app.services.provider_certification import row_certificate
        d.update(row_certificate())
        d["payloadPlatformsContractVersion"] = 1
        d["payload_platforms"] = payload_platforms({"source": source_name, "release_variant": self.release_variant,
                                                    "declared_payload_platforms": self.declared_payload_platforms})
        d["capability"] = self.capabilities_label
        # 0.1.433 (GameDeck GD-GSH-MULTI-FLAG-RAVENSWATCH-20261202): ``coop``/``multiplayer`` are
        # the game's modes; these fields say whether this release itself declares online play.
        from app.services.online_play import catalog_fields as online_play_fields
        d.update(online_play_fields(d))
        d["uri_ids"] = [_download_uri_identity(u) for u in self.uris]
        d["package_summary"] = self.package_summary()
        d["content_kind"] = self.content_kind()
        d["download_summary"] = self.download_readiness_summary()
        d["download_options"] = _cached_download_options(id(self), self.uris, self.title)
        self._remember_hydra_topology(d["download_options"], d.get("uri_ids"))
        if self.hypervisor_bypass is True or self.release_variant == "hypervisor":
            hv = {
                "required": True if self.hypervisor_required is None else bool(self.hypervisor_required),
                "provider": self.hypervisor_provider,
                "cpu_support": list(self.hypervisor_cpu_support or []),
                "requires_virtualization": self.hypervisor_requires_virtualization,
                "requires_reboot": self.hypervisor_requires_reboot,
                "requires_test_signing": self.hypervisor_requires_test_signing,
                "guide_url": self.hypervisor_guide_url,
            }
            d["launch_requirements"] = {"hypervisor_bypass": {k: v for k, v in hv.items() if v not in (None, [], "")}}
        source_date = self.updated_at or self.published_at or self.release_date
        d["hydra_date"] = source_date
        d["hydra_date_kind"] = "updated_at" if self.updated_at else ("published_at" if self.published_at else ("release_date" if self.release_date else None))
        extra = dict(d.get("extra") or {})
        if self.archive_password:
            extra.setdefault("archive_password", self.archive_password)
        if self.coop_slots is not None:
            extra.setdefault("coop_slots", self.coop_slots)
        if self.multi_slots is not None:
            extra.setdefault("multi_slots", self.multi_slots)
        extra.setdefault("content_kind", d["content_kind"])
        if d["package_summary"].get("update_only"):
            extra["update_only"] = True
        if d["package_summary"].get("full_game_available"):
            extra["full_game"] = True
        if self.description:
            extra.setdefault("description", self.description)
        d["extra"] = extra
        # v0.1.94: expose residual identity/content classification at the root so
        # GameDeck/admin consumers do not need to inspect implementation-specific extra.
        for key in ("identity_class", "identity_class_reason", "content_role",
                    "base_game_identity", "mod_identity", "includes_base_game", "requires_base_game"):
            if extra.get(key) is not None:
                d[key] = extra.get(key)
        # v0.1.65: promote the canonical identity contract to the manifest root so
        # consumers do not need to know GameSourceHub's internal ``extra.identity``
        # layout.  Keep ``external_ids`` as the extensible source of truth while
        # mirroring IGDB for simple clients (GameDeck/ROMDeck/third-party tools).
        identity = extra.get("identity") if isinstance(extra.get("identity"), dict) else {}
        for key in ("canonical_game_id", "canonical_title", "display_title", "release_id", "match_method", "confidence", "binding_version"):
            if identity.get(key) is not None:
                d[key] = identity.get(key)
        if identity.get("ambiguous"):
            d["identity_ambiguous"] = True
        ids = dict(d.get("external_ids") or {})
        if self.steam_appid:
            ids.setdefault("steam_appid", str(self.steam_appid))
        if ids:
            d["external_ids"] = ids
        igdb_id = str(ids.get("igdb_id") or "").strip()
        if igdb_id:
            d["igdb_id"] = igdb_id
        return d

    def _hydra_groups_key(self) -> tuple[Any, ...]:
        return tuple(u.url for u in self.uris), id((self.extra or {}).get("hydra_uri_groups"))

    def _remember_hydra_topology(self, topology: dict[str, Any], uri_ids: list[str] | None = None) -> None:
        """Derive the (small) Hydra groups from the GameDeck topology already built.

        v0.1.189: the catalogue export computes ``build_download_options(self.uris)``
        for every release; 0.1.188 rebuilt the same topology twice more per release for
        ``hydra.json`` and ``hydra-enriched.json`` (≈30 s extra per 20 000 releases).
        Only the derived URL groups are kept on the item, never the topology itself.
        """
        try:
            hydra_uris = self._hydra_uris()
            allowed = {u.url for u in hydra_uris}
            derived = _hydra_uri_groups_from_topology(topology, self.uris, allowed, uri_ids)
            self._gsh_hydra_groups = (self._hydra_groups_key(), self._merge_hydra_groups(hydra_uris, derived))
        except Exception:
            self._gsh_hydra_groups = None

    def _merge_hydra_groups(self, hydra_uris: list[DownloadURI], derived: list[list[str]]) -> list[list[str]]:
        allowed_urls = {str(u.url or "").strip() for u in hydra_uris if str(u.url or "").strip()}
        explicit_groups = _validated_explicit_hydra_uri_groups(
            (self.extra or {}).get("hydra_uri_groups"), allowed_urls
        )
        uri_groups: list[list[str]] = []
        seen_groups: set[tuple[str, ...]] = set()
        used: set[str] = set()
        for group in [*explicit_groups, *derived]:
            key = tuple(group)
            # A URL may lead at most one group: Hydra identifies a group by its first
            # part and lists that part in ``uris``.
            if key in seen_groups or group[0] in used:
                continue
            seen_groups.add(key)
            used.add(group[0])
            uri_groups.append(group)
        return uri_groups

    def _hydra_uri_groups(self, hydra_uris: list[DownloadURI]) -> list[list[str]]:
        cached = getattr(self, "_gsh_hydra_groups", None)
        key = self._hydra_groups_key()
        if cached and cached[0] == key:
            return cached[1]
        derived = _hydra_uri_groups_from_uris(hydra_uris)
        groups = self._merge_hydra_groups(hydra_uris, derived)
        self._gsh_hydra_groups = (key, groups)
        return groups

    def hydra_dict(self, enriched: bool = False) -> dict[str, Any]:
        summary = self.package_summary()
        title = self.enriched_title() if enriched else self.title_with_version()
        if not enriched and summary["update_only"] and "update" not in title.casefold():
            title += " [UPDATE ONLY]"
        hydra_uris = self._hydra_uris()
        uri_groups = self._hydra_uri_groups(hydra_uris)
        grouped_urls = {url for group in uri_groups for url in group}
        export_uris: list[str] = []
        for u in hydra_uris:
            url = hydra_export_url(u.url)
            # Hydra 4.3 requires grouped parts to live in uriGroups rather than also
            # appearing as standalone alternatives in uris. Older clients could not
            # safely download these multipart hosters anyway.
            if url and url not in grouped_urls and url not in export_uris:
                export_uris.append(url)
        d = {
            "title": title,
            "uris": export_uris,
        }
        if uri_groups:
            d["uriGroups"] = uri_groups
        source_date = self.updated_at or self.published_at or self.release_date
        if source_date:
            d["uploadDate"] = source_date
        if self.size_text:
            d["fileSize"] = self.size_text
        # Hydra proper stays minimal.  The explicitly "enriched" export may carry
        # GameSourceHub hints; consumers that do not know them simply ignore them.
        if enriched:
            if self.steam_appid:
                d["steam_appid"] = self.steam_appid
            if self.external_ids:
                d["external_ids"] = dict(self.external_ids)
            identity = (self.extra or {}).get("identity") if isinstance(self.extra, dict) else None
            if isinstance(identity, dict):
                for key in ("canonical_game_id", "canonical_title", "release_id", "match_method", "confidence", "binding_version"):
                    if identity.get(key) is not None:
                        d[key] = identity.get(key)
                if identity.get("ambiguous"):
                    d["identity_ambiguous"] = True
            if self.artwork:
                d["artwork"] = dict(self.artwork)
            if self.screenshots:
                d["screenshots"] = list(self.screenshots)[:24]
            if self.genres:
                d["genres"] = list(self.genres)[:24]
            if self.tags:
                d["tags"] = list(self.tags)[:32]
            if self.archive_password:
                d["archive_password"] = self.archive_password
            if self.coop_slots is not None:
                d["coop_slots"] = self.coop_slots
            if self.multi_slots is not None:
                d["multi_slots"] = self.multi_slots
            if self.release_store:
                d["release_store"] = self.release_store
            if self.play_via:
                d["play_via"] = list(self.play_via)[:16]
            d["download_summary"] = self.download_readiness_summary()
        return d


def _uri_preference(u: DownloadURI) -> tuple[int, int, int, int]:
    # For equivalent URIs keep the variant with the richest structured metadata first.
    structured = sum([
        normalize_package_type(u.package_type) != "unknown",
        u.requires_existing_game is not None,
        bool(u.target_version),
        bool(u.requires_version),
        bool(u.filename),
        bool(u.checksum),
        bool(u.resolver_type),
        bool(u.resolver_endpoint),
    ])
    return (structured, 1 if u.label else 0, 1 if u.size_bytes is not None else 0, len(u.url or ""))


def _download_uri_identity(u: DownloadURI) -> str:
    return _download_uri_identity_key(str(getattr(u, "kind", "") or ""), str(u.url or ""))


@memoize()
def _download_uri_identity_key(kind: str, url: str) -> str:
    """Stable identity for URIs *inside one release*.

    Dynamic resolver actions often share the same page URL and differ only by the
    fragment (for example ``#download-resolver-123``).  The generic stable URI
    normalizer intentionally strips fragments for real downloads, so using it here
    used to collapse distinct resolver buttons into one.  Resolver fragments are
    therefore part of their local identity.
    """
    if kind.casefold() == "resolver":
        raw = html.unescape(url.strip())
        return "resolver:" + hashlib.sha256(raw.encode("utf-8", "ignore")).hexdigest()[:32]
    return stable_uri_id(url)


_LOW_CONFIDENCE_DEDUPE_HOSTS = {
    "discord.gg", "discord.com", "www.discord.com",
    "w3.org", "www.w3.org", "a.bonker.dev",
}


def _cross_item_uri_identity(u: DownloadURI) -> str | None:
    if not u or not u.url:
        return None
    return _cross_item_uri_key(str(getattr(u, "kind", "") or ""), str(u.url or ""))


@memoize(maxsize=_SHORT_MEMO)
def _cross_item_uri_key(kind: str, url: str) -> str | None:
    """Return a key only when one URI is strong evidence of the same release.

    Resolver/container actions are *not* payload identities and must never merge two
    games.  Likewise generic/social/schema links accidentally scraped from challenge
    pages are too weak to dedupe releases.  This is deliberately conservative: keeping
    a duplicate is cheaper than corrupting thousands of unrelated titles.
    """
    if kind.casefold() == "resolver":
        return None
    raw = url.strip()
    if raw.lower().startswith("magnet:"):
        return stable_uri_id(raw)
    try:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").casefold().rstrip(".")
        path = str(parsed.path or "")
    except Exception:
        return None
    if not host or "." not in host or host in _LOW_CONFIDENCE_DEDUPE_HOSTS:
        return None
    if host.endswith(".w3.org") or host.endswith(".discord.com"):
        return None
    if not path or path == "/":
        return None
    return stable_uri_id(raw)


def dedupe_uris(uris: list[DownloadURI]) -> tuple[list[DownloadURI], int]:
    best: dict[str, DownloadURI] = {}
    order: list[str] = []
    for u in uris:
        if not u or not u.url:
            continue
        ident = _download_uri_identity(u)
        if ident not in best:
            best[ident] = u
            order.append(ident)
        elif _uri_preference(u) > _uri_preference(best[ident]):
            best[ident] = u
    return [best[x] for x in order], max(0, len([u for u in uris if u and u.url]) - len(order))


def _date_ts(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def _metadata_score(item: CatalogItem) -> int:
    return sum(
        [
            bool(item.version),
            item.size_bytes is not None or bool(item.size_text),
            item.multiplayer is not None,
            item.coop is not None,
            item.language_count is not None,
            bool(item.published_at),
            bool(item.updated_at),
            bool(item.release_date),
            bool(item.page_url),
            bool(item.steam_appid),
            bool(item.external_ids),
            bool(item.artwork),
            bool(item.play_via),
            bool(item.platforms),
        ]
    )


def _item_preference(item: CatalogItem, index: int) -> tuple[int, float, int, int]:
    try:
        priority = int((item.extra or {}).get("source_priority", 1000))
    except Exception:
        priority = 1000
    latest = max(_date_ts(item.published_at), _date_ts(item.updated_at), _date_ts(item.release_date))
    # Prefer the freshest/richest metadata first (native scrapers usually know more
    # than imported Hydra feeds), then use configured feed order only as a tie-breaker.
    return (latest, _metadata_score(item), -priority, -index)


def _merge_group(group: list[tuple[int, CatalogItem]], *, owned: bool = False) -> CatalogItem:
    """Merge one duplicate group.

    ``owned=True`` means every item in ``group`` is a private deep copy created by
    :func:`merge_duplicate_items`; the winner can then be updated in place instead of
    being deep-copied a second time (this halves the cost of unified dedupe).
    """
    winner_idx, winner = max(group, key=lambda pair: _item_preference(pair[1], pair[0]))
    merged = winner if owned else copy.deepcopy(winner)
    all_uris: list[DownloadURI] = []
    for _, item in group:
        all_uris.extend(item.uris if owned else copy.deepcopy(item.uris))
    merged.uris, _ = dedupe_uris(all_uris)

    fields = (
        "version", "size_bytes", "size_text", "language_count", "release_date", "published_at", "updated_at",
        "archive_password", "coop_slots", "multi_slots", "release_variant", "hypervisor_bypass",
        "hypervisor_required", "hypervisor_provider", "hypervisor_guide_url", "hypervisor_requires_virtualization",
        "hypervisor_requires_reboot", "hypervisor_requires_test_signing",
    )
    for attr in fields:
        if getattr(merged, attr) is None:
            for _, item in group:
                value = getattr(item, attr)
                if value is not None:
                    setattr(merged, attr, copy.deepcopy(value))
                    break

    conflicts: dict[str, list[Any]] = {}
    for attr in ("multiplayer", "coop", "language_count"):
        values = [getattr(item, attr) for _, item in group if getattr(item, attr) is not None]
        distinct = []
        for value in values:
            if value not in distinct:
                distinct.append(value)
        if getattr(merged, attr) is None and len(distinct) == 1:
            setattr(merged, attr, distinct[0])
        elif len(distinct) > 1:
            conflicts[attr] = distinct

    for attr in (
        "play_via", "platforms", "genres", "tags", "developers", "publishers",
        "game_modes", "themes", "franchises", "collections",
        "player_perspectives", "alternative_names", "hypervisor_cpu_support",
    ):
        values = []
        for _, item in group:
            for value in getattr(item, attr) or []:
                if value not in values:
                    values.append(value)
        setattr(merged, attr, values)

    merged_external = dict(merged.external_ids or {})
    merged_artwork = dict(merged.artwork or {})
    merged_artworks = list(merged.artworks or [])
    merged_screenshots = list(merged.screenshots or [])
    for _, item in group:
        for key, value in (item.external_ids or {}).items():
            merged_external.setdefault(str(key), str(value))
        for key, value in (item.artwork or {}).items():
            merged_artwork.setdefault(str(key), str(value))
        for value in item.artworks or []:
            if value not in merged_artworks:
                merged_artworks.append(value)
        for value in item.screenshots or []:
            if value not in merged_screenshots:
                merged_screenshots.append(value)
    merged.external_ids = merged_external
    merged.artwork = merged_artwork
    merged.artworks = merged_artworks[:12]
    merged.screenshots = merged_screenshots[:24]
    website_by_url: dict[str, dict[str, Any]] = {}
    video_by_id: dict[str, dict[str, str]] = {}
    language_support_map: dict[tuple[str, str], dict[str, str]] = {}
    multiplayer_details: dict[str, Any] = dict(merged.multiplayer_details or {})
    for _, item in group:
        for row in item.language_supports or []:
            if isinstance(row, dict) and row.get("language"):
                lk = (str(row.get("language") or "").casefold(), str(row.get("support_type") or "").casefold())
                language_support_map.setdefault(lk, shared_row("language", row))
        for row in item.websites or []:
            if isinstance(row, dict) and row.get("url"):
                website_by_url.setdefault(str(row["url"]), shared_row("website", row))
        for row in item.videos or []:
            if isinstance(row, dict) and row.get("video_id"):
                video_by_id.setdefault(str(row["video_id"]), shared_row("video", row))
        for key, value in (item.multiplayer_details or {}).items():
            if value is not None and key not in multiplayer_details:
                multiplayer_details[key] = copy.deepcopy(value)
    merged.language_supports = list(language_support_map.values())[:96]
    merged.websites = list(website_by_url.values())[:24]
    merged.videos = list(video_by_id.values())[:12]
    merged.multiplayer_details = multiplayer_details
    for attr in (
        "rating", "rating_count", "aggregated_rating", "aggregated_rating_count",
        "total_rating", "total_rating_count", "game_type", "game_status",
        "igdb_url", "parent_game_id",
    ):
        if getattr(merged, attr) is None:
            for _, item in group:
                value = getattr(item, attr)
                if value is not None:
                    setattr(merged, attr, copy.deepcopy(value))
                    break
    descriptions = [str(item.description or "").strip() for _, item in group if str(item.description or "").strip()]
    if descriptions:
        merged.description = max(descriptions, key=len)[:2000]

    merged_extra = dict(merged.extra or {})
    source_names: list[str] = []
    origins: list[dict[str, Any]] = []
    seen_origins: set[str] = set()
    for _, item in group:
        if item.source and item.source not in source_names:
            source_names.append(item.source)
        extra = item.extra or {}
        origin = {
            "source": item.source,
            "feed_name": extra.get("hydra_feed_name"),
            "feed_url": extra.get("hydra_feed_url"),
            "title": item.title,
            "page_url": item.page_url or None,
        }
        key = json.dumps(origin, sort_keys=True, ensure_ascii=False)
        if key not in seen_origins:
            seen_origins.add(key)
            origins.append(origin)
    if len(group) > 1:
        merged_extra["merged_count"] = len(group)
        merged_extra["merged_sources"] = source_names
        merged_extra["origins"] = origins
    if conflicts:
        merged_extra["metadata_conflicts"] = conflicts
    merged.extra = merged_extra
    return merged


def _same_source_release_keys(item: CatalogItem) -> list[str]:
    """Conservative identity keys for duplicate pages/mirrors of the same release.

    A title alone is deliberately insufficient: sources such as SteamRIP retain older
    builds on separate pages. We require a concrete version/build and keep the source
    in the key so two different repack providers are never merged merely because they
    point at the same store game/version.
    """
    version = re.sub(r"\s+", " ", str(item.version or "").strip()).casefold()
    if not version:
        return []
    source = re.sub(r"\s+", " ", str(item.source or "").strip()).casefold()
    if not source:
        return []
    title = re.sub(r"\s+", " ", clean_base_title(item.title)).strip().casefold()
    if not title:
        return []
    # Do not dedupe on store IDs alone. Different editions/releases can share a Steam
    # app id, and page metadata occasionally exposes a bundle/related GOG slug. Exact
    # normalized title + exact version is intentionally conservative.
    variant = _release_variant_key(item)
    return [f"src-title-version:{source}:{title}:{version}:variant:{variant}"]


# Structural validity of store identifiers.  Steam AppIDs are small integers (the
# highest public ones are below 5 000 000 in 2026); GOG product ids are 10-digit
# integers (the oldest products start at 1207658xxx).  A value outside these ranges
# is always a parsing accident — typically a GOG id, an HLTB id or a number taken
# from a URL ending up in the wrong field — and must never reach the identity
# pipeline, where it would be propagated to siblings and crosswalked to IGDB.
STEAM_APPID_MAX = 10_000_000
GOG_PRODUCT_ID_MIN = 1_000_000_000
GOG_PRODUCT_ID_MAX = 9_999_999_999
_STEAM_ID_KEYS = ("steam_appid", "steam", "steam_store_appid", "steam_store")
_GOG_ID_KEYS = ("gog_product_id", "gog")


def _int_or_none(value: Any) -> int | None:
    text = str(value if value is not None else "").strip()
    if not text or not text.isascii() or not text.isdigit():
        return None
    try:
        return int(text)
    except ValueError:
        return None


def valid_steam_appid(value: Any) -> bool:
    number = _int_or_none(value)
    return number is not None and 0 < number < STEAM_APPID_MAX


def valid_gog_product_id(value: Any) -> bool:
    number = _int_or_none(value)
    return number is not None and GOG_PRODUCT_ID_MIN <= number <= GOG_PRODUCT_ID_MAX


def invalid_store_id_keys(ids: dict[str, Any] | None) -> list[str]:
    """Return the keys of ``ids`` holding a structurally impossible store id."""
    if not isinstance(ids, dict):
        return []
    bad: list[str] = []
    for key in _STEAM_ID_KEYS:
        if key in ids and str(ids.get(key) or "").strip() and not valid_steam_appid(ids.get(key)):
            bad.append(key)
    for key in _GOG_ID_KEYS:
        if key in ids and str(ids.get(key) or "").strip() and not valid_gog_product_id(ids.get(key)):
            bad.append(key)
    return bad


def sanitize_store_ids(ids: dict[str, Any] | None) -> dict[str, Any]:
    """Copy of ``ids`` without structurally impossible Steam/GOG identifiers."""
    if not isinstance(ids, dict):
        return {}
    bad = invalid_store_id_keys(ids)
    if not bad:
        return dict(ids)
    return {k: v for k, v in ids.items() if k not in bad}


def sanitize_invalid_store_ids(items: list[CatalogItem]) -> int:
    """Remove impossible Steam/GOG ids from source rows (in place).

    Examples seen in real catalogues: a GoG Revived BCU record whose ``productId`` is
    ``5`` or a Steam AppID, a page whose "Steam" link points to a 24-million id.  The
    removed values are recorded in ``extra["invalid_store_ids"]``; the download entry
    itself is never dropped.  Returns the number of affected rows.
    """
    affected = 0
    for item in items:
        ids = item.external_ids if isinstance(item.external_ids, dict) else {}
        bad = invalid_store_id_keys(ids)
        removed: dict[str, str] = {str(k): str(ids.get(k)) for k in bad}
        bad_attr = item.steam_appid not in (None, "", 0) and not valid_steam_appid(item.steam_appid)
        if bad_attr:
            removed.setdefault("steam_appid", str(item.steam_appid))
        if not removed:
            continue
        if bad:
            item.external_ids = {k: v for k, v in ids.items() if k not in bad}
        if bad_attr:
            item.steam_appid = None
        item.extra = dict(item.extra or {})
        item.extra["invalid_store_ids"] = removed
        affected += 1
    return affected


def sanitize_steam_identity_conflicts(items: list[CatalogItem]) -> int:
    """Drop ambiguous Steam AppIDs shared by different titles in one source.

    A single store id cannot safely identify two different catalog titles. Older
    page-level enrichment could accidentally pick a related/recommendation Steam link.
    Conflicting IDs are removed from all affected rows and recorded in ``extra``; the
    download entry itself is never dropped. Exact same-title duplicates are left alone.

    Structurally impossible Steam/GOG ids are removed first (not counted in the
    returned conflict total, see :func:`sanitize_invalid_store_ids`).
    """
    sanitize_invalid_store_ids(items)
    groups: dict[tuple[str, int], list[CatalogItem]] = {}
    for item in items:
        try:
            appid = int(item.steam_appid or 0)
        except (TypeError, ValueError):
            appid = 0
        if appid <= 0:
            continue
        source = str(item.source or "").strip().casefold()
        groups.setdefault((source, appid), []).append(item)

    affected = 0
    for (_source, appid), rows in groups.items():
        if len(rows) < 2:
            continue
        titles = {re.sub(r"\s+", " ", str(x.title or "").strip()).casefold() for x in rows}
        if len(titles) <= 1:
            continue
        for item in rows:
            item.extra = dict(item.extra or {})
            item.extra["steam_identity_conflict"] = {"appid": appid, "titles": sorted(titles)[:8]}
            item.steam_appid = None
            item.external_ids = dict(item.external_ids or {})
            item.external_ids.pop("steam_appid", None)
            item.external_ids.pop("steam", None)
            item.external_ids.pop("steam_store_appid", None)
            item.external_ids.pop("steam_store", None)
            affected += 1
    return affected

def merge_duplicate_items(items: list[CatalogItem], *, clone_items: bool = True) -> tuple[list[CatalogItem], dict[str, int]]:
    """Merge proven duplicate releases while preserving historical versions.

    URI identity remains strongest. As a second conservative path, duplicate pages from
    the *same source* may merge when they share a concrete game identity/title **and the
    same version/build**. Same-title releases with different versions stay separate.
    """
    prepared: list[CatalogItem] = []
    duplicate_uris_removed = 0
    input_uris = 0
    for item in items:
        # v0.1.184: unified rebuild owns its final identity-enriched rows and can
        # transfer them into dedupe instead of cloning the entire catalogue.  Keep
        # cloning as the default for source exports/callers that expect inputs to stay
        # immutable.  On 35k+ mirror-rich libraries the old unconditional clone could
        # add several GiB exactly at the 98-99% identity boundary.
        if clone_items:
            clone = clone_item(item) if isinstance(item, CatalogItem) else copy.deepcopy(item)
        else:
            clone = item
        input_uris += len([u for u in clone.uris if u and u.url])
        clone.uris, removed = dedupe_uris(clone.uris)
        duplicate_uris_removed += removed
        if clone.uris:
            prepared.append(clone)

    n = len(prepared)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    # URI -> compatibility-key -> first row. This keeps shared generic sidecars
    # linear even if hundreds of unrelated games reference the exact same URL.
    owner: dict[str, dict[str, int]] = {}
    release_owner: dict[str, int] = {}
    for i, item in enumerate(prepared):
        compatibility_keys = _release_compatibility_keys(item)
        for u in item.uris:
            ident = _cross_item_uri_identity(u)
            if not ident:
                continue
            previous = owner.setdefault(ident, {})
            if str(getattr(u, "kind", "") or "").casefold() == "magnet":
                # v0.1.210: a shared generic/corrupt infohash must not merge
                # unrelated game titles (observed in FitGirl audit). The prior
                # unconditional first-owner union was too permissive.
                candidates = dict.fromkeys(previous.values())
                compatible = next((candidate for candidate in candidates
                                   if _plausible_shared_magnet_release(item, prepared[candidate])), None)
            else:
                compatible = next((previous[key] for key in compatibility_keys if key in previous), None)
            if compatible is not None:
                union(i, compatible)
            for key in compatibility_keys:
                previous.setdefault(key, i)
        for ident in _same_source_release_keys(item):
            if ident in release_owner:
                union(i, release_owner[ident])
            else:
                release_owner[ident] = i

    groups: dict[int, list[tuple[int, CatalogItem]]] = {}
    for i, item in enumerate(prepared):
        groups.setdefault(find(i), []).append((i, item))

    merged_with_index: list[tuple[int, CatalogItem]] = []
    largest_cluster_items = 0
    largest_cluster_distinct_titles = 0
    largest_cluster_sample: list[str] = []
    for group in groups.values():
        first_idx = min(i for i, _ in group)
        distinct_titles = sorted({re.sub(r"\s+", " ", str(item.title or "").strip()).casefold() for _, item in group if str(item.title or "").strip()})
        if len(group) > largest_cluster_items or (len(group) == largest_cluster_items and len(distinct_titles) > largest_cluster_distinct_titles):
            largest_cluster_items = len(group)
            largest_cluster_distinct_titles = len(distinct_titles)
            largest_cluster_sample = distinct_titles[:12]
        merged_with_index.append((first_idx, _merge_group(group, owned=True)))
    merged_with_index.sort(key=lambda pair: pair[0])
    out = [item for _, item in merged_with_index]
    output_uris = sum(len(x.uris) for x in out)
    # URI overlap across two records can add additional duplicate URI removals beyond
    # duplicates that already existed inside one record.
    duplicate_uris_removed = max(duplicate_uris_removed, input_uris - output_uris)
    return out, {
        "input_items": len(items),
        "output_items": len(out),
        "duplicate_items_merged": max(0, len(prepared) - len(out)),
        "input_uris": input_uris,
        "output_uris": output_uris,
        "duplicate_uris_removed": max(0, duplicate_uris_removed),
        "largest_cluster_items": largest_cluster_items,
        "largest_cluster_distinct_titles": largest_cluster_distinct_titles,
        "largest_cluster_sample": largest_cluster_sample,
    }


def dedupe_items(items: list[CatalogItem]) -> list[CatalogItem]:
    return merge_duplicate_items(items)[0]


# Fixtures of the test-suite that reached a real installation (a test run outside
# the isolated GSH_ROOT, before v0.1.89). Their synthetic info-hash cannot be a real
# torrent; the durable incremental baseline kept re-publishing them forever.
_SYNTHETIC_BTIH = frozenset({"0123456789abcdef0123456789abcdef01234567"})
_BTIH_RE = re.compile(r"xt=urn:btih:([0-9a-z]+)", re.I)


def is_known_test_fixture(item: Any) -> bool:
    title = str(getattr(item, "title", "") or "").strip().casefold()
    if not title.startswith("example game"):
        return False
    uris = list(getattr(item, "uris", None) or [])
    if not uris:
        return False
    for uri in uris:
        match = _BTIH_RE.search(unquote_plus(str(getattr(uri, "url", "") or "")))
        if not match or match.group(1).casefold() not in _SYNTHETIC_BTIH:
            return False
    return True


# 0.1.423: short categorical strings repeated across the catalogue (« resolver »,
# « hoster_landing_requires_resolution », « Windows », « English »…). JSON parsing makes a new
# string object for every occurrence; the PC rebuild held about 87 000 releases and 330 000
# download links, and their categorical fields took several hundred MiB. Loading shares one
# object per distinct value. Values, order and output do not change.
_SHARED_URI_FIELDS = (
    "kind", "host", "package_type", "install_mode", "package_confidence", "classification_reason",
    "resolver_type", "resolver_endpoint", "resolution_reason", "download_engine", "download_readiness",
    "runtime_resolver_type", "runtime_resolver_endpoint", "target_version", "requires_version",
)
_SHARED_LIST_FIELDS = (
    "languages", "platforms", "declared_payload_platforms", "genres", "tags", "developers", "publishers",
    "game_modes", "themes", "franchises", "collections", "player_perspectives", "play_via", "hypervisor_cpu_support",
)
_SHARED_SCALAR_FIELDS = (
    "source", "release_store", "release_group", "emulator", "release_variant", "hypervisor_provider",
    "game_type", "game_status", "size_text", "version",
)
_SHARED_MAX_LENGTH = 80


class _SharedRows:
    """0.1.424: one dict per distinct small descriptive row, shared by every release that has it.

    Source manifests carry IGDB's language support, websites and videos on each release: about
    1.4 million language rows (« English / Audio / en-US »…) and 670 000 website rows in the PC
    catalogue, rebuilt as new dicts by every release's cleaning. They are a few hundred distinct
    language rows and one row per game website. Rows are never changed in place (cleaning and
    merging build new lists, exports copy them), so identical rows can be one object. Emptied
    with the normalisation caches; bounded.
    """

    def __init__(self, limit: int = 500_000):
        self.limit = limit
        self._rows: dict[tuple, dict] = {}
        self.hits = self.misses = 0

    def get(self, key: tuple, build) -> dict:
        row = self._rows.get(key)
        if row is None:
            if len(self._rows) >= self.limit:
                self._rows.clear()
            row = self._rows[key] = build()
            self.misses += 1
        else:
            self.hits += 1
        return row

    def cache_clear(self) -> None:
        self._rows.clear()
        self.hits = self.misses = 0

    def cache_info(self):
        from functools import _CacheInfo
        return _CacheInfo(self.hits, self.misses, self.limit, len(self._rows))


_SHARED_ROWS = _SharedRows()


def shared_row(kind: str, row: dict) -> dict:
    """The shared copy of a small descriptive row (same keys and values, same order); a row whose
    values cannot be hashed gets its own copy, as before."""
    try:
        key = (kind, tuple(row.items()))
        hash(key)
    except TypeError:
        return dict(row)
    return _SHARED_ROWS.get(key, lambda: dict(row))
_SHARED_ROWS.__qualname__ = "catalog._SHARED_ROWS"
_SHARED_ROWS.__module__ = "app.catalog"
from app import memo as _memo  # noqa: E402
_memo._register(_SHARED_ROWS)


def _shared(value: Any) -> Any:
    if type(value) is str and len(value) <= _SHARED_MAX_LENGTH:
        return sys.intern(value)
    return value


def _share_tree(value: Any, depth: int = 0) -> Any:
    """The same value with its dict keys and short strings shared, nested containers included.

    Releases parsed one at a time (streamed manifests) do not share the keys of their dicts the
    way one ``json.loads`` of a whole document does; every ``extra`` would hold its own copy of
    the same key names."""
    t = type(value)
    if t is str:
        return sys.intern(value) if len(value) <= _SHARED_MAX_LENGTH else value
    if depth >= 6:
        return value
    if t is dict:
        return {(sys.intern(k) if type(k) is str else k): _share_tree(v, depth + 1) for k, v in value.items()}
    if t is list:
        return [_share_tree(x, depth + 1) for x in value]
    return value


def share_item_strings(item: "CatalogItem") -> "CatalogItem":
    """Share the short categorical strings of a loaded release (0.1.423); returns the item."""
    for name in _SHARED_SCALAR_FIELDS:
        value = getattr(item, name, None)
        if type(value) is str:
            setattr(item, name, _shared(value))
    for name in _SHARED_LIST_FIELDS:
        value = getattr(item, name, None)
        if type(value) is list and value:
            setattr(item, name, [_shared(x) for x in value])
    for uri in item.uris or ():
        for name in _SHARED_URI_FIELDS:
            value = getattr(uri, name, None)
            if type(value) is str:
                setattr(uri, name, _shared(value))
        if isinstance(uri.link_access, dict):
            uri.link_access = _share_tree(uri.link_access)
    # language_supports, websites and videos rows are shared one level up (_SHARED_ROWS, 0.1.424).
    for name in ("extra", "external_ids", "artwork", "multiplayer_details"):
        value = getattr(item, name, None)
        if type(value) in (dict, list) and value:
            setattr(item, name, _share_tree(value))
    return item


_MANIFEST_RELEASES_LAST = re.compile(rb"\n  \]\n\}\s*$")


def materialise_manifest(path: str) -> tuple[dict[str, Any], list["CatalogItem"]]:
    """Header and releases of one source manifest (0.1.454, run in a worker process of the PC
    rebuild). Same layout checks as ``exporter._load_manifest_document``: anything else raises
    and the rebuild reads that source itself."""
    from pathlib import Path
    from app.services.catalog_audit import iter_catalog_items
    target = Path(path)
    header, rows = iter_catalog_items(target, validate_tail=True)
    if not header or "items" in header or header.get("schema") != "gamesourcehub-manifest-v1":
        raise ValueError("unexpected manifest header")
    with target.open("rb") as handle:
        handle.seek(max(0, target.stat().st_size - 64))
        if not _MANIFEST_RELEASES_LAST.search(handle.read()):
            raise ValueError("release array is not the last key")
    return dict(header), [item_from_manifest_dict(row) for row in rows]


def item_from_manifest_dict(d: dict[str, Any]) -> CatalogItem:
    # Client catalogues omit redundant extra aliases. Restore the internal shape
    # before identity/recovery code reads it; never mutate the caller's row.
    d = dict(d)
    extra = dict(d.get("extra") or {})
    for key in ("source_id", "content_kind", "identity_class", "identity_class_reason",
                "content_role", "base_game_identity", "mod_identity", "includes_base_game", "requires_base_game"):
        if key in d and d[key] is not None:
            extra.setdefault(key, d[key])
    identity = dict(extra.get("identity") or {})
    for key in ("canonical_game_id", "canonical_title", "display_title", "release_id",
                "match_method", "confidence", "binding_version"):
        if key in d and d[key] is not None:
            identity.setdefault(key, d[key])
    if "identity_ambiguous" in d:
        identity.setdefault("ambiguous", d["identity_ambiguous"])
    if identity:
        extra["identity"] = identity
    d["extra"] = extra
    uris = []
    for u in d.get("uris") or []:
        if isinstance(u, str):
            uris.append(DownloadURI.from_url(u))
        elif isinstance(u, dict) and u.get("url"):
            uri = DownloadURI(
                url=u["url"],
                kind=u.get("kind") or infer_uri_kind(u["url"]),
                label=u.get("label"),
                size_bytes=u.get("size_bytes"),
                host=u.get("host"),
                filename=u.get("filename") or u.get("name"),
                checksum=u.get("checksum") or u.get("sha256") or u.get("sha512"),
                package_type=normalize_package_type(u.get("package_type") or u.get("content_type") or u.get("release_type")),
                requires_existing_game=u.get("requires_existing_game"),
                install_mode=u.get("install_mode"),
                target_version=u.get("target_version") or u.get("version"),
                requires_version=u.get("requires_version") or u.get("base_version"),
                package_confidence=u.get("package_confidence"),
                classification_reason=u.get("classification_reason"),
                resolver_type=u.get("resolver_type") or u.get("resolver"),
                resolver_endpoint=u.get("resolver_endpoint"),
                resolution_reason=u.get("resolution_reason"),
                source_url=u.get("source_url"),
                download_engine=u.get("download_engine"),
                aria2c_ready=u.get("aria2c_ready"),
                download_readiness=u.get("download_readiness"),
                runtime_resolver_type=u.get("runtime_resolver_type"),
                runtime_resolver_endpoint=u.get("runtime_resolver_endpoint"),
                link_access=normalize_link_access(u.get('link_access'), u['url']),
            )
            # Repair <=0.1.142 manifests. Deterministic hoster endpoints are promoted
            # to aria2-ready direct URLs; dynamic landing pages remain resolvers.
            # v0.1.152: link-container pages stored as direct (<=0.1.151) become
            # runtime resolvers again, whatever the source.
            container = container_resolver_type(uri.url) if uri.kind in {"direct", "resolver", "archive"} else None
            if container:
                if uri.kind != "resolver" or uri.resolver_type != container or not uri.resolver_endpoint:
                    mark_container_resolver(uri, container, reason=uri.resolution_reason or "container_contract_repaired_v0152")
            elif uri.kind in {"direct", "resolver", "archive"} and download_hoster_page_type(uri.url):
                contract = aria2_static_contract(uri.url)
                if contract and contract.get("url") != uri.url:
                    uri.source_url = uri.source_url or uri.url
                    uri.url = str(contract["url"])
                    uri.host = urlparse(uri.url).hostname
                    uri.filename = infer_filename_from_url(uri.url) or uri.filename
                    uri.kind = infer_uri_kind(uri.url)
                    uri.download_engine = "aria2c"
                    uri.aria2c_ready = True
                    uri.resolver_type = None
                    uri.resolver_endpoint = None
                    uri.resolution_reason = "static_hoster_download_endpoint"
                else:
                    uri.kind = "resolver"
                    uri.resolver_type = "hoster"
                    uri.resolver_endpoint = "/api/download-resolver/resolve"
                    if uri.resolution_reason in {None, "", "explicit_payload_url"}:
                        uri.resolution_reason = "hoster_landing_requires_resolution"
                    # v0.1.159: a landing page is never an executable payload contract,
                    # whatever an older manifest persisted (kind=archive/aria2c_ready).
                    uri.download_engine = None
                    uri.aria2c_ready = None
                    if str(uri.download_readiness or "").casefold() == "ready":
                        uri.download_readiness = None
            elif aria2_static_contract(uri.url):
                uri.download_engine = uri.download_engine or "aria2c"
                if uri.aria2c_ready is None:
                    uri.aria2c_ready = True
            apply_download_readiness(uri)
            uri.classify_package(item_title=d.get("title"))
            uris.append(uri)
    return share_item_strings(CatalogItem(
        source=d.get("source") or "Unknown", title=d.get("title") or "Unknown",
        page_url=d.get("page_url") or "", uris=uris, version=d.get("version"),
        size_bytes=d.get("size_bytes"), size_text=d.get("size_text"),
        multiplayer=d.get("multiplayer"), coop=d.get("coop"), language_count=d.get("language_count"),
        languages=d.get("languages") or [], multi_language=d.get("multi_language"), release_store=d.get("release_store"),
        release_group=d.get("release_group"), emulator=d.get("emulator"),
        release_variant=d.get("release_variant"), hypervisor_bypass=d.get("hypervisor_bypass"),
        hypervisor_required=d.get("hypervisor_required"), hypervisor_provider=d.get("hypervisor_provider"),
        hypervisor_cpu_support=d.get("hypervisor_cpu_support") or [], hypervisor_guide_url=d.get("hypervisor_guide_url"),
        hypervisor_requires_virtualization=d.get("hypervisor_requires_virtualization"),
        hypervisor_requires_reboot=d.get("hypervisor_requires_reboot"),
        hypervisor_requires_test_signing=d.get("hypervisor_requires_test_signing"),
        has_dlc=d.get("has_dlc"), all_dlcs=d.get("all_dlcs"),
        dlc_count=d.get("dlc_count"), dlcs=d.get("dlcs") or [], has_bonus=d.get("has_bonus"), bonus_count=d.get("bonus_count"),
        bonuses=d.get("bonuses") or [], steam_appid=d.get("steam_appid"), external_ids=d.get("external_ids") or {},
        artwork=d.get("artwork") or {}, artworks=d.get("artworks") or [], screenshots=d.get("screenshots") or [], source_added_at=d.get("source_added_at"),
        play_via=d.get("play_via") or [], platforms=d.get("platforms") or [],
        declared_payload_platforms=list(d.get("declared_payload_platforms") or []),
        genres=d.get("genres") or list((d.get("extra") or {}).get("genres") or []),
        tags=list(d.get("tags") or []),
        developers=d.get("developers") or list((d.get("extra") or {}).get("developers") or []),
        publishers=d.get("publishers") or list((d.get("extra") or {}).get("publishers") or []),
        game_modes=d.get("game_modes") or [], themes=d.get("themes") or [],
        franchises=d.get("franchises") or [], collections=d.get("collections") or [],
        player_perspectives=d.get("player_perspectives") or [], alternative_names=d.get("alternative_names") or [],
        language_supports=d.get("language_supports") or [], websites=d.get("websites") or [], videos=d.get("videos") or [],
        multiplayer_details=d.get("multiplayer_details") or {},
        rating=d.get("rating"), rating_count=d.get("rating_count"),
        aggregated_rating=d.get("aggregated_rating"), aggregated_rating_count=d.get("aggregated_rating_count"),
        total_rating=d.get("total_rating"), total_rating_count=d.get("total_rating_count"),
        game_type=d.get("game_type"), game_status=d.get("game_status"), igdb_url=d.get("igdb_url"),
        parent_game_id=d.get("parent_game_id"),
        description=d.get("description") or (d.get("extra") or {}).get("description") or (d.get("extra") or {}).get("summary"),
        archive_password=d.get("archive_password") or (d.get("extra") or {}).get("archive_password"),
        coop_slots=d.get("coop_slots") if d.get("coop_slots") is not None else (d.get("extra") or {}).get("coop_slots"),
        multi_slots=d.get("multi_slots") if d.get("multi_slots") is not None else (d.get("extra") or {}).get("multi_slots"),
        release_date=d.get("release_date"), published_at=d.get("published_at"), updated_at=d.get("updated_at"),
        scraped_at=d.get("scraped_at") or utc_now(), extra=d.get("extra") or {},
    ))
