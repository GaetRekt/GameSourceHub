from __future__ import annotations

import base64
import copy
import email.utils
import hashlib
import html
import json
import ipaddress
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from requests.exceptions import RequestException
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, parse_qsl, quote, unquote, urljoin, urlparse

from app import db
from app.net import UPSTREAM_CLOUDFLARE_CHALLENGE, CloudflareChallenge, has_cloudflare_challenge
from app.catalog import (
    DownloadURI, apply_download_readiness, build_download_options,
    download_hoster_page_type, infer_filename_from_url, infer_uri_kind, normalize_package_type,
    static_hoster_download_candidate,
)
from app.services.link_containers import is_pearcrypt as _is_pearcrypt
from app import source_packages
from app.services.link_containers import is_filecrypt, resolve_filecrypt
from app.services.multiup import is_multiup, resolve_multiup
from app.services.zovo_public_step import follow_public_visit
from app.services.zovo import ZovoBrowser, destination_allowed as zovo_destination_allowed, is_zovo, parse_allowed_hosts
from app.services.free_hoster import FreeDownloadBrowser, hoster_type as free_wait_hoster_type
from app.services import hoster_flows, resolver_transport
from curl_cffi import requests as curl_requests

SCHEMA = "gamesourcehub-download-resolution-v1"
ENDPOINT = "/api/download-resolver/resolve"
_DEFAULT_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/128 Safari/537.36"
_ARCHIVE_RE = re.compile(r"\.(?:7z|zip|rar|iso|torrent|exe|msi|bin|img|xz|gz|bz2)(?:$|[?#])|\.part\d{1,4}\.rar(?:$|[?#])", re.I)
_DIRECT_CONTENT_TYPES = (
    "application/octet-stream", "application/zip", "application/x-7z-compressed",
    "application/x-rar-compressed", "application/vnd.rar", "application/x-bittorrent",
    "application/x-iso9660-image", "binary/octet-stream",
)


def _bounded_env_float(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(low, min(value, high))


def _bounded_env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(float(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        value = default
    return max(low, min(value, high))


_HOSTER_CACHE_TTL_SECONDS = _bounded_env_float("GSH_HOSTER_CACHE_TTL", 120.0, 0.0, 900.0)
_HOSTER_CIRCUIT_FAILURES = _bounded_env_int("GSH_HOSTER_CIRCUIT_FAILURES", 5, 2, 20)
_HOSTER_CIRCUIT_SECONDS = _bounded_env_float("GSH_HOSTER_CIRCUIT_SECONDS", 120.0, 5.0, 1800.0)
_FREE_HOSTER_BROWSER_ENABLED = str(os.getenv("GSH_FREE_HOSTER_BROWSER_ENABLED", "1")).strip().casefold() not in {"0", "false", "no", "off"}
_FREE_HOSTER_BROWSER_TIMEOUT = _bounded_env_float("GSH_FREE_HOSTER_BROWSER_TIMEOUT", 40.0, 10.0, 120.0)
_FREE_HOSTER_BROWSER_CLICKS = _bounded_env_int("GSH_FREE_HOSTER_BROWSER_CLICKS", 5, 1, 10)
# FileKeeper: page + countdown (≤30 s, like Hydra) + form POST, inside GameDeck's 90 s wait.
_FILEKEEPER_BUDGET_SECONDS = 55.0
# GoFile: keep recursive/paginated folder expansion bounded for GameDeck and ARM SBCs.
_GOFILE_RESOLVE_BUDGET_SECONDS = 60.0
_GOFILE_MAX_PAGES_PER_FOLDER = 16
_GOFILE_MAX_FOLDERS = 64
_GOFILE_MAX_LINKS = 256
_HOSTER_RUNTIME_LOCK = threading.RLock()
_HOSTER_RESULT_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_HOSTER_RUNTIME_STATS: dict[str, dict[str, Any]] = {}
_HOSTER_CIRCUITS: dict[str, dict[str, Any]] = {}
_GOFILE_TOKEN_LOCK = threading.RLock()
_GOFILE_GUEST_TOKEN: dict[str, Any] = {"token": None, "created_at": 0.0}
HOSTER_ADAPTERS: dict[str, dict[str, Any]] = {
    # Public, autonomous flows only. The Datanodes private unlock API is
    # intentionally excluded; generic HTML/probe fallback may still classify them.
    "gofile": {"mode": "jit_api", "public": True},
    "pixeldrain": {"mode": "deterministic", "public": True},
    "buzzheavier": {"mode": "deterministic", "public": True},
    "mediafire": {"mode": "jit_html", "public": True},
    "fuckingfast": {"mode": "jit_html", "public": True, "htmx_go": True},
    "filekeeper": {"mode": "jit_form", "public": True, "countdown": True},
    "swiftuploads": {"mode": "jit_free_browser", "public": True, "countdown": True},
    "up4ever": {"mode": "jit_free_browser", "public": True, "countdown": True},
    "fileme": {"mode": "jit_free_browser", "public": True, "countdown": True},
    "rootz": {"mode": "jit_public_api", "public": True},
    # 0.1.361 (ROMDeck GSH-ROM-84): public share link answering plain redirects to the file.
    "vikingfile": {"mode": "jit_redirect_chain", "public": True},
    # 0.1.371 (ROMDeck GSH-ROM-20261123-92): public page, one download button, redirect.
    "buffdrive": {"mode": "jit_button_redirect", "public": True},
    "mocha": {"mode": "jit_public_api", "public": True},
    # Send (send.now / send.cm): the page's own free form, one redirect to the file.
    "sendnow": {"mode": "jit_form", "public": True},
    # Public Google Drive file: download endpoint and its « Download anyway » form.
    "google_drive": {"mode": "jit_form", "public": True},
    # MegaUp: page read; its download step sits behind a Cloudflare check (interactive).
    "megaup": {"mode": "jit_html", "public": True, "download_step_challenge": True},
}


def _hoster_stats_row(hoster: str) -> dict[str, Any]:
    return _HOSTER_RUNTIME_STATS.setdefault(hoster, {
        "requests": 0, "resolved": 0, "unresolved": 0, "cache_hits": 0,
        "transient_failures": 0, "circuit_open_hits": 0,
    })


def hoster_runtime_metrics() -> dict[str, Any]:
    """Secret-free in-memory health snapshot for diagnostics/admin capabilities."""
    now = time.monotonic()
    with _HOSTER_RUNTIME_LOCK:
        hosters: dict[str, Any] = {}
        for hoster in sorted(set(_HOSTER_RUNTIME_STATS) | set(_HOSTER_CIRCUITS)):
            row = dict(_HOSTER_RUNTIME_STATS.get(hoster) or {})
            circuit = _HOSTER_CIRCUITS.get(hoster) or {}
            open_for = max(0.0, float(circuit.get("open_until") or 0.0) - now)
            row.update({
                "consecutive_transient_failures": int(circuit.get("failures") or 0),
                "circuit_open": open_for > 0,
                "circuit_retry_after_seconds": round(open_for, 1),
            })
            hosters[hoster] = row
        return {
            "cache_ttl_seconds": _HOSTER_CACHE_TTL_SECONDS,
            "circuit_failure_threshold": _HOSTER_CIRCUIT_FAILURES,
            "circuit_open_seconds": _HOSTER_CIRCUIT_SECONDS,
            "hosters": hosters,
        }


def _reset_hoster_runtime_state_for_tests() -> None:
    with _HOSTER_RUNTIME_LOCK:
        _HOSTER_RESULT_CACHE.clear(); _HOSTER_RUNTIME_STATS.clear(); _HOSTER_CIRCUITS.clear()
    with _GOFILE_TOKEN_LOCK:
        _GOFILE_GUEST_TOKEN.update(token=None, created_at=0.0)
    hoster_flows.reset_for_tests()


def _hoster_cache_get(hoster: str, url: str) -> dict[str, Any] | None:
    from app.services.link_health import RECHECK
    if RECHECK.get():return None
    if _HOSTER_CACHE_TTL_SECONDS <= 0:
        return None
    now = time.monotonic()
    key = (hoster, url)
    with _HOSTER_RUNTIME_LOCK:
        row = _HOSTER_RESULT_CACHE.get(key)
        if not row:
            return None
        expires_at, payload = row
        if expires_at <= now:
            _HOSTER_RESULT_CACHE.pop(key, None)
            return None
        _hoster_stats_row(hoster)["cache_hits"] += 1
        out = copy.deepcopy(payload)
        out["cache_hit"] = True
        return out


def _hoster_cache_put(hoster: str, url: str, payload: dict[str, Any]) -> None:
    # Never freeze a known-incomplete folder expansion (notably GoFile pagination)
    # into the short runtime cache. A later click should get a chance to finish it.
    if (_HOSTER_CACHE_TTL_SECONDS <= 0 or not payload.get("urls")
            or payload.get("listing_truncated") or payload.get("listing_complete") is False):
        return
    with _HOSTER_RUNTIME_LOCK:
        # Bound memory independently of catalogue size. This cache only smooths repeated
        # GameDeck clicks / concurrent container chaining; it is not durable state.
        if len(_HOSTER_RESULT_CACHE) >= 512:
            oldest = min(_HOSTER_RESULT_CACHE.items(), key=lambda item: item[1][0])[0]
            _HOSTER_RESULT_CACHE.pop(oldest, None)
        ttl = _HOSTER_CACHE_TTL_SECONDS
        for candidate in payload.get("urls") or []:
            expiry = ((payload.get("target_metadata") or {}).get(candidate) or {}).get("expires_at") or _infer_expiry(candidate)
            if expiry:
                try:
                    ttl = min(ttl, datetime.fromisoformat(str(expiry).replace("Z", "+00:00")).timestamp() - time.time() - 5)
                except (TypeError, ValueError):
                    continue
        if ttl > 0:
            _HOSTER_RESULT_CACHE[(hoster, url)] = (time.monotonic() + ttl, copy.deepcopy(payload))


def _hoster_circuit_remaining(hoster: str) -> float:
    now = time.monotonic()
    with _HOSTER_RUNTIME_LOCK:
        state = _HOSTER_CIRCUITS.get(hoster) or {}
        remaining = max(0.0, float(state.get("open_until") or 0.0) - now)
        if remaining > 0:
            _hoster_stats_row(hoster)["circuit_open_hits"] += 1
        elif state.get("open_until"):
            state["open_until"] = 0.0
            state["failures"] = 0
        return remaining


def _hoster_record(hoster: str, *, resolved: bool = False, transient_failure: bool = False) -> None:
    with _HOSTER_RUNTIME_LOCK:
        stats = _hoster_stats_row(hoster)
        stats["requests"] += 1
        stats["resolved" if resolved else "unresolved"] += 1
        state = _HOSTER_CIRCUITS.setdefault(hoster, {"failures": 0, "open_until": 0.0})
        if resolved:
            state["failures"] = 0; state["open_until"] = 0.0
            return
        if transient_failure:
            stats["transient_failures"] += 1
            state["failures"] = int(state.get("failures") or 0) + 1
            if state["failures"] >= _HOSTER_CIRCUIT_FAILURES:
                state["open_until"] = time.monotonic() + _HOSTER_CIRCUIT_SECONDS


def capabilities() -> dict[str, Any]:
    from app.services.zovo_public_step import DIAGNOSTIC_CODES
    from app.services.human_challenge import capabilities as human_capabilities
    from app.services.hoster_registry import registry as hoster_registry
    return {
        **human_capabilities(),
        "hosterRegistry": hoster_registry(),
        "zovoPublicStepDiagnosticContractVersion": 1,
        "zovoPublicStepDiagnosticStatuses": list(DIAGNOSTIC_CODES),
        "zovoPublicStepCountMeaning": "attempts_not_successful_resolutions",
        "schema": SCHEMA,
        "contract_version": 2,
        "interactionReasonContractVersion": 1,
        "interactionOverridesReady": True,
        "browserSessionHandoffSupported": False,
        "runtimeObservationScope": "current_attempt",
        "endpoint": ENDPOINT,
        "download_readiness": {
            "catalog_states": ["ready", "runtime", "resolver"],
            "runtime_states": ["ready", "resolver", "interactive", "broken"],
            "ready": "GameDeck peut exécuter immédiatement le contrat publié.",
            "runtime": "GameDeck doit appeler le resolver juste avant le téléchargement.",
            "interactive": "Une protection/captcha/login empêche une résolution automatique.",
        },
        "download_options": {
            "schema": "gamesourcehub-download-options-v1",
            "contract_version": 1,
            "legacy_uris_preserved": True,
            "methods": ["direct", "torrent", "resolver"],
            "multipart": True,
            "mirrors": True,
            "runtime_targets": True,
            "display_contract_version": 1,
            "required_groups_choose_one_mirror": True,
        },
        "resolution_limits": {"metadata_max_bytes": resolver_transport.MAX_METADATA_BYTES,
                              "runtime_http_budget_seconds": _RUNTIME_RESOLUTION_BUDGET_SECONDS,
                              "incomplete_listing_code": "incomplete_listing",
                              "unverified_is_ready": False},
        "hoster_adapters": {
            "registry": copy.deepcopy(HOSTER_ADAPTERS),
            "local_public": list(HOSTER_ADAPTERS),
            "jit_only": [name for name, spec in HOSTER_ADAPTERS.items() if str(spec.get("mode")).startswith("jit_")],
            "not_implemented_private_unlock": ["datanodes"],
            "mirror_lists": ["multiup"],
            "interactive_only": ["fitgirl_paste", "browser"],
            "runtime_health": hoster_runtime_metrics(),
            "free_tier_browser": {
                "enabled": _FREE_HOSTER_BROWSER_ENABLED,
                "hosters": ["swiftuploads", "up4ever", "fileme"],
                "countdown": True,
                "free_download_click": True,
                "captcha_bypass": False,
                "payload_detection": [".torrent", "application/x-bittorrent", "Content-Disposition"],
            },
        },
        "resolvers": [
            {
                "id": "pearcrypt",
                "sources": ["astralgames"],
                "input": "https://pearcrypt.lol/container/...",
                "supports_headers": True,
                "supports_cookies": True,
                "supports_expiry": True,
                "supports_filename": True,
                "supports_multiple_targets": True,
                "aria2c_contract": True,
                "scrape_time_resolution": True,
                "chains_hoster_pages": True,
                "shared_scan_cache": True,
            },
            {
                "id": "filecrypt",
                "sources": ["steamrip", "astralgames", "online-fix", "gnarly", "cs-rin"],
                "input": "https://*.filecrypt.*/Container/...",
                "supports_headers": True,
                "supports_cookies": False,
                "supports_expiry": True,
                "supports_filename": True,
                "supports_multiple_targets": True,
                "aria2c_contract": True,
                "scrape_time_resolution": True,
                "chains_hoster_pages": True,
            },
            {
                "id": "ankergames",
                "sources": ["ankergames"],
                "input": "https://ankergames.net/game/...#download-resolver-<id>",
                "supports_headers": True,
                "supports_cookies": True,
                "supports_expiry": True,
                "supports_filename": True,
                "supports_multiple_targets": True,
                "aria2c_contract": True,
                "scrape_time_resolution": False,
                "strategy": "jit-page-action-discovery",
            },
            {
                "id": "hoster",
                "sources": ["steamrip", "online-fix", "ankergames", "astralgames", "fitgirl", "dodi", "hydra"],
                "input": "GoFile/Buzzheavier/Pixeldrain/MediaFire/etc. share page",
                "supports_headers": True,
                "supports_cookies": True,
                "supports_expiry": True,
                "supports_filename": True,
                "supports_multiple_targets": True,
                "aria2c_contract": True,
                "scrape_time_resolution": False,
                "strategy": "aria2-first-resolver-second",
                "aria2c_execution": "client",
                "safe_redirect_validation": True,
            },
            {
                "id": "zovo",
                "sources": ["dodi"],
                "input": "https://zovo.to/<short-id>",
                "supports_headers": True,
                "supports_cookies": True,
                "supports_expiry": True,
                "supports_filename": True,
                "supports_multiple_targets": True,
                "aria2c_contract": True,
                "scrape_time_resolution": False,
                "strategy": "jit-safe-dom-shortlink-resolution",
                "safety": "downloads-disabled + destination allowlist; unknown redirects stay interactive",
            },
            {
                "id": "aria2",
                "sources": ["*"],
                "input": "any public http(s) download candidate",
                "supports_headers": True,
                "supports_cookies": True,
                "supports_expiry": True,
                "supports_filename": True,
                "supports_multiple_targets": False,
                "aria2c_contract": True,
                "scrape_time_resolution": False,
                "strategy": "safe-http-probe-to-aria2-contract",
                "aria2c_execution": "client",
                "safe_redirect_validation": True,
                "server_dry_run_opt_in": "GSH_ARIA2_SERVER_PROBE",
            }
        ] + [
            {"id":"appnetica","sources":["appnetica"],"input":"https://appnetica.com/file/...",
             "runtime_redirect":True,"scrape_time_resolution":False,"chains_hoster_pages":True,
             "cloud_mail_automatic":True,"interactive_fallback":True},
            {"id":"romsfun","sources":["rom-romsfun"],"input":"https://romsfun.com/download/<game>-<id>/<file>",
             "runtime_redirect":True,"scrape_time_resolution":False,"chains_hoster_pages":True,
             "interactive_fallback":True,"sourceSessionForwarded":False,"requiresVerifiedProbe":True},
            {"id":"browser","sources":["appnetica","cs-rin","rom-axekin","rom-romsfun"],
             "automatic_download":False,"interactive_required":True,"scrape_time_resolution":False},
        ],
    }


_INTERNAL_SUFFIXES = (
    ".local", ".localdomain", ".lan", ".home", ".home.arpa", ".internal", ".intranet",
    ".corp", ".private", ".localhost",
)
_MAX_REDIRECTS = 5
_PROBE_BUDGET_SECONDS = 45.0
def _ip_is_public(value: str) -> bool:
    try:
        addr = ipaddress.ip_address(str(value).strip("[]").split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    # ``is_global`` also rejects CGNAT (100.64/10), documentation and benchmark ranges
    # that the previous private/loopback/link-local checks let through.
    return bool(addr.is_global) and not addr.is_multicast


def _safe_public_http_url(url: str) -> bool:
    """Syntactic check: http(s), a public-looking host, never a literal internal IP."""
    try:
        parsed = urlparse(str(url or ""))
    except Exception:
        return False
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or any(ord(c) < 33 or ord(c) == 127 for c in str(url))):
        return False
    try:
        if parsed.port is not None and not 1 <= parsed.port <= 65535:
            return False
    except ValueError:
        return False
    host = parsed.hostname.casefold().rstrip(".")
    if host in {"localhost", "localhost.localdomain"} or "." not in host and ":" not in host:
        return False
    if any(host.endswith(suffix) for suffix in _INTERNAL_SUFFIXES):
        return False
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return True
    return _ip_is_public(host)


def _resolves_to_public(host: str) -> bool:
    """DNS check performed right before every outbound probe hop.

    A public-looking name (or a DNS-rebinding domain) can resolve to the LAN; the
    probe must never reach the user's router, NAS or GameSourceHub itself.
    """
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except Exception:
        return False
    addresses = {info[4][0] for info in infos if info and info[4]}
    return bool(addresses) and all(_ip_is_public(a) for a in addresses)


def _probe_target_allowed(url: str) -> bool:
    if not _safe_public_http_url(url):
        return False
    host = (urlparse(url).hostname or "").strip("[]")
    return _resolves_to_public(host)


def _filename_from_content_disposition(value: str | None) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    m = re.search(r"filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;]+)", text, re.I)
    if m:
        name = unquote(m.group(1).strip().strip('"'))
        return name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1] or None
    m = re.search(r"filename\s*=\s*(?:\"([^\"]+)\"|([^;]+))", text, re.I)
    if not m:
        return None
    name = (m.group(1) or m.group(2) or "").strip().strip('"')
    return name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1] or None


def _infer_expiry(url: str, headers: dict[str, Any] | None = None) -> str | None:
    """Best-effort signed-URL expiry without inventing one when the provider is silent."""
    now = int(time.time())
    try:
        query = {str(k).casefold(): v for k, v in parse_qs(urlparse(url).query).items()}
    except Exception:
        query = {}

    def unix_value(keys: tuple[str, ...]) -> int | None:
        for key in keys:
            vals = query.get(key.casefold()) or []
            for raw in vals:
                try:
                    value = int(float(raw))
                except Exception:
                    continue
                if value > now - 86400 and value < now + 366 * 86400 * 10:
                    return value
        return None

    unix = unix_value(("expires", "expiry", "expire", "expiration", "exp"))
    if unix:
        return datetime.fromtimestamp(unix, tz=timezone.utc).isoformat().replace("+00:00", "Z")

    # AWS/S3 style signed URLs: X-Amz-Date + X-Amz-Expires seconds.
    date_vals = query.get("x-amz-date") or []
    sec_vals = query.get("x-amz-expires") or []
    if date_vals and sec_vals:
        try:
            base = datetime.strptime(date_vals[0], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            seconds = int(sec_vals[0])
            if 0 < seconds <= 7 * 86400:
                return datetime.fromtimestamp(base.timestamp() + seconds, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        except Exception:
            pass

    # HTTP Expires is useful when a CDN exposes it explicitly.
    if headers:
        exp = next((v for k, v in headers.items() if str(k).casefold() == "expires"), None)
        if exp:
            try:
                dt = email.utils.parsedate_to_datetime(str(exp))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                # ``Expires`` equal to (or before) the response time is the cache's
                # « do not store » (Google Drive sends Expires == Date on every file);
                # it said nothing about the link and turned live files into « expired ».
                if dt.timestamp() > now + 60:
                    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            except Exception:
                pass
    return None


def _observed_retry_after(headers: dict[str, Any]) -> int | None:
    from app.services.download_contract import retry_delay
    raw = next((v for k, v in headers.items() if str(k).casefold() == "retry-after"), None)
    if raw is None: return None
    delay = retry_delay({"retry_after": raw})
    if delay is not None: return delay
    try:
        seconds = email.utils.parsedate_to_datetime(str(raw)).timestamp() - time.time()
        return retry_delay({"retry_after": max(0, seconds)})
    except (TypeError, ValueError, OverflowError): return None


def _cookie_rows_for_url(session: Any, url: str) -> list[dict[str, Any]]:
    """Return only cookies whose declared domain matches the *final* host.

    PearCrypt/Cloudflare cookies must never be forwarded to an unrelated file host.
    """
    try:
        host = (urlparse(url).hostname or "").casefold().rstrip(".")
    except Exception:
        return []
    if not host:
        return []
    parsed = urlparse(url)
    request_path = parsed.path or "/"
    jar = getattr(session, "cookies", None)
    if jar is None:
        return []
    out: list[dict[str, Any]] = []
    # curl_cffi Cookies exposes the underlying stdlib CookieJar as `.jar`;
    # requests/httpx-like jars may already be directly iterable.
    raw_jar = getattr(jar, "jar", None) or jar
    try:
        iterator = list(raw_jar)
    except Exception:
        iterator = []
    for cookie in iterator:
        # Ignore mapping-style iterators yielding names instead of Cookie objects.
        if isinstance(cookie, str):
            continue
        name = str(getattr(cookie, "name", "") or "")
        value = str(getattr(cookie, "value", "") or "")
        domain = str(getattr(cookie, "domain", "") or "").casefold().lstrip(".").rstrip(".")
        path = str(getattr(cookie, "path", "/") or "/")
        if not name or not value:
            continue
        if not domain or not (host == domain or host.endswith("." + domain)):
            continue
        if getattr(cookie, "domain_specified", True) is False and host != domain:
            continue
        if getattr(cookie, "secure", False) and parsed.scheme != "https":
            continue
        if not (request_path == path or request_path.startswith(path.rstrip("/") + "/")):
            continue
        expiry = getattr(cookie, "expires", None)
        try:
            if expiry is not None and float(expiry) <= time.time():
                continue
        except (TypeError, ValueError, OverflowError):
            continue
        if any(ord(c) < 32 or ord(c) == 127 for c in name + value) or any(c in name + value for c in ";\r\n"):
            continue
        row: dict[str, Any] = {"name": name, "value": value, "domain": domain, "path": path, "secure": bool(getattr(cookie, "secure", False))}
        expires = getattr(cookie, "expires", None)
        if expires:
            try:
                row["expires_at"] = datetime.fromtimestamp(float(expires), tz=timezone.utc).isoformat().replace("+00:00", "Z")
            except Exception:
                pass
        out.append(row)
    return out


def _cookie_header(rows: list[dict[str, Any]]) -> str | None:
    pairs = [f"{x['name']}={x['value']}" for x in rows if x.get("name") and x.get("value")]
    return "; ".join(pairs) if pairs else None


def _close_quietly(obj: Any) -> None:
    """Release a (streamed) response or an HTTP session; never raises."""
    closer = getattr(obj, "close", None)
    if callable(closer):
        try:
            closer()
        except Exception:
            pass


def _clean_header_value(value: Any, default: str, *, limit: int = 512) -> str:
    """Caller-supplied User-Agent/Referer: no CR/LF (header injection), bounded size."""
    text = str(value or "").strip()
    if not text or "\r" in text or "\n" in text or len(text) > limit:
        return default
    return text


def _headers_for_hop(headers: dict[str, str], original: str, current: str) -> dict[str, str]:
    a, b = urlparse(original), urlparse(current)
    if (a.scheme, a.hostname, a.port) == (b.scheme, b.hostname, b.port):
        return dict(headers)
    return {k: v for k, v in headers.items() if k.casefold() not in {"authorization", "cookie", "origin"}}


def _ranged_get(session: Any, url: str, headers: dict[str, str], timeout: float) -> Any | None:
    """One-byte ranged GET used when a host refuses HEAD.

    The request is always *streamed* so that a server ignoring ``Range`` cannot make
    the resolver download a multi-gigabyte payload; a client without streaming support
    is not used at all (the previous non-streamed fallback buffered the whole body).
    """
    get = getattr(session, "get", None)
    if not callable(get):
        return None
    range_headers = dict(headers)
    range_headers["Range"] = "bytes=0-0"
    try:
        return get(url, headers=range_headers, impersonate="chrome", timeout=timeout, allow_redirects=False, stream=True)
    except TypeError:
        try:
            return get(url, headers=range_headers, timeout=timeout, allow_redirects=False, stream=True)
        except TypeError:
            return None


def _read_capped(response: Any, cap: int) -> str:
    """Read at most *cap* bytes of a (streamed) response body as text."""
    iterator = getattr(response, "iter_content", None)
    if callable(iterator):
        chunks: list[bytes] = []
        size = 0
        try:
            for chunk in iterator(chunk_size=65536):
                resolver_transport.remaining(30)
                if not chunk:
                    continue
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8", "replace")
                chunks.append(bytes(chunk[: cap - size]))
                size += len(chunks[-1])
                if size >= cap:
                    break
            return b"".join(chunks).decode("utf-8", "replace")
        except TypeError:
            pass
    raw = getattr(response, "content", None)
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw[:cap]).decode("utf-8", "replace")
    return str(getattr(response, "text", "") or "")[:cap]


def _read_capped_bytes(response: Any, cap: int) -> bytes:
    """Read at most *cap* bytes without ever buffering a large response."""
    iterator = getattr(response, "iter_content", None)
    if callable(iterator):
        chunks: list[bytes] = []
        size = 0
        try:
            for chunk in iterator(chunk_size=min(65536, cap)):
                resolver_transport.remaining(30)
                if not chunk:
                    continue
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8", "replace")
                part = bytes(chunk[: max(0, cap - size)])
                chunks.append(part)
                size += len(part)
                if size >= cap:
                    break
            return b"".join(chunks)
        except TypeError:
            pass
    raw = getattr(response, "content", None)
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw[:cap])
    return str(getattr(response, "text", "") or "").encode("utf-8", "replace")[:cap]


def _payload_magic(data: bytes) -> str | None:
    if not data:
        return None
    if data.startswith(b"PK\x03\x04") or data.startswith(b"PK\x05\x06") or data.startswith(b"PK\x07\x08"):
        return "zip"
    if data.startswith(b"7z\xbc\xaf'\x1c"):
        return "7z"
    if data.startswith(b"Rar!\x1a\x07"):
        return "rar"
    if data.startswith(b"\x1f\x8b"):
        return "gzip"
    if data.startswith(b"MZ"):
        return "pe"
    if data.startswith(b"d8:announce") or data.startswith(b"d13:announce-list"):
        return "bittorrent"
    return None


def _payload_sample_verdict(data: bytes, content_type: str | None = None) -> dict[str, Any]:
    """Classify the first bytes of a candidate payload.

    This is a negative safety check, not a requirement that every format has a known
    magic number. It mainly prevents HTML/JSON challenge/error pages from being handed
    to GameDeck merely because the URL or headers looked file-like.
    """
    raw = bytes(data or b"")
    head = raw[:4096]
    stripped = head.lstrip()
    low = stripped[:512].lower()
    ctype = str(content_type or "").split(";", 1)[0].strip().casefold()
    magic = _payload_magic(head)
    looks_html = (
        ctype.startswith("text/html")
        or low.startswith((b"<!doctype html", b"<html", b"<head", b"<body"))
        or b"<html" in low[:256]
    )
    looks_json_error = False
    if ctype in {"application/json", "text/json"} or stripped[:1] in {b"{", b"["}:
        try:
            obj = json.loads(stripped.decode("utf-8", "replace"))
            text = json.dumps(obj, ensure_ascii=False).casefold()
            looks_json_error = any(token in text for token in ("error", "captcha", "challenge", "forbidden", "unauthorized", "login"))
        except Exception:
            looks_json_error = False
    text_low = low.decode("utf-8", "ignore")
    challenge = looks_html and any(token in text_low for token in ("cloudflare", "captcha", "just a moment", "access denied", "sign in", "login"))
    return {
        "attempted": bool(raw),
        "sample_bytes": len(raw),
        "magic": magic,
        "looks_html": bool(looks_html),
        "looks_json_error": bool(looks_json_error),
        "challenge": bool(challenge),
        "ok": bool(raw) and not looks_html and not looks_json_error,
    }


def _sample_payload(session: Any, url: str, headers: dict[str, str], *, deadline: float | None = None, cap: int = 4096) -> dict[str, Any]:
    """Fetch only the first few KiB with Range and validate every redirect hop."""
    info: dict[str, Any] = {"attempted": False, "ok": False}
    get = getattr(session, "get", None)
    if not callable(get):
        return {**info, "reason": "get_not_supported"}
    if not _probe_target_allowed(url):
        return {**info, "blocked": True, "reason": "unsafe_or_local_target"}
    current = url
    for hop in range(_MAX_REDIRECTS + 1):
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {**info, "reason": "probe_budget_exhausted", "final_url": current}
            timeout = max(0.1, min(15.0, remaining))
        else:
            timeout = 15.0
        sample_headers = _headers_for_hop(headers, url, current)
        sample_headers["Range"] = f"bytes=0-{max(0, cap - 1)}"
        kwargs = {"headers": sample_headers, "timeout": timeout, "allow_redirects": False, "stream": True}
        try:
            try:
                response = get(current, impersonate="chrome", **kwargs)
            except TypeError:
                response = get(current, **kwargs)
        except TypeError:
            return {**info, "reason": "stream_not_supported", "final_url": current}
        except Exception as exc:
            return {**info, "reason": "sample_failed", "error_type": type(exc).__name__, "final_url": current}
        info["attempted"] = True
        try:
            status = int(getattr(response, "status_code", 0) or 0)
            if has_cloudflare_challenge(response):
                return {**info, "challenge": True, "status_code": status, "final_url": current,
                        "reason": UPSTREAM_CLOUDFLARE_CHALLENGE}
            rh = _response_headers(response)
            low_headers = {str(k).casefold(): str(v) for k, v in rh.items()}
            location = str(low_headers.get("location") or "").strip()
            if status in {301, 302, 303, 307, 308} and location:
                if hop >= _MAX_REDIRECTS:
                    return {**info, "reason": "too_many_redirects", "status_code": status}
                nxt = urljoin(current, location)
                if not _probe_target_allowed(nxt):
                    return {**info, "blocked": True, "reason": "unsafe_redirect_target", "status_code": status}
                current = nxt
                continue
            if status not in {200, 206}:
                return {**info, "ok": False, "status_code": status, "reason": "sample_http_error", "final_url": current, "retry_after_seconds": _observed_retry_after(low_headers)}
            data = _read_capped_bytes(response, cap)
            verdict = _payload_sample_verdict(data, low_headers.get("content-type"))
            verdict.update(status_code=status, final_url=current, reason="sample_ok" if verdict.get("ok") else "sample_rejected")
            return verdict
        except Exception as exc:
            return {**info, "reason": "sample_failed", "error_type": type(exc).__name__, "final_url": current}
        finally:
            _close_quietly(response)
    return {**info, "reason": "too_many_redirects", "final_url": current}


# 0.1.461: the reachability probe retries a transient answer twice (1 s, then 2 s, or the
# host's Retry-After when it is 5 s or less; a longer one is reported as it is) instead of
# giving up on one 503. Only this probe retries.
_PROBE_RETRY_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
_PROBE_EXTRA_ATTEMPTS = 2
_PROBE_RETRY_AFTER_CAP_SECONDS = 5.0
_PROBE_SLEEP = time.sleep  # replaced by a fake in tests: no real sleeping


def _probe(session: Any, url: str, headers: dict[str, str], *, deadline: float | None = None) -> dict[str, Any]:
    """Reachability probe with bounded retries on transient HTTP answers."""
    info = _probe_once(session, url, headers, deadline=deadline)
    attempts = 1
    while (attempts <= _PROBE_EXTRA_ATTEMPTS and not info.get("ok")
           and info.get("status_code") in _PROBE_RETRY_STATUSES):
        wait = float(attempts)
        observed = info.get("retry_after_seconds")
        if isinstance(observed, (int, float)) and not isinstance(observed, bool) and observed > 0:
            if observed > _PROBE_RETRY_AFTER_CAP_SECONDS:
                break  # the host asks for a longer pause: report it, never hammer it
            wait = float(observed)
        if deadline is not None and time.monotonic() + wait + 0.5 >= deadline:
            break  # no time left for another attempt: keep the last answer
        _PROBE_SLEEP(wait)
        info = _probe_once(session, url, headers, deadline=deadline)
        attempts += 1
    if attempts > 1:
        info["attempts"] = attempts
    return info


def _probe_once(session: Any, url: str, headers: dict[str, str], *, deadline: float | None = None) -> dict[str, Any]:
    """HEAD-only probe: never downloads the payload body.

    Redirects are followed manually so that *every* hop is re-validated (scheme, host
    and resolved addresses). v0.1.121 let the HTTP client follow redirects blindly, so
    a third-party link could bounce the probe to http://127.0.0.1 or the LAN.
    """
    info: dict[str, Any] = {"attempted": False, "ok": False}
    if deadline is not None and time.monotonic() >= deadline:
        info["reason"] = "probe_budget_exhausted"
        return info
    if not _probe_target_allowed(url):
        info.update(blocked=True, reason="unsafe_or_local_target")
        return info
    head = getattr(session, "head", None)
    if not callable(head):
        info["reason"] = "head_not_supported"
        return info
    info["attempted"] = True
    try:
        current = url
        response = None
        for hop in range(_MAX_REDIRECTS + 1):
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    info.update(reason="probe_budget_exhausted", final_url=current)
                    return info
                timeout = max(0.1, min(15.0, remaining))
            else:
                timeout = 15.0
            try:
                response = head(current, headers=_headers_for_hop(headers, url, current), impersonate="chrome", timeout=timeout, allow_redirects=False)
            except TypeError:
                response = head(current, headers=_headers_for_hop(headers, url, current), timeout=timeout, allow_redirects=False)
            status = int(getattr(response, "status_code", 0) or 0)
            # Several file hosts reject HEAD while accepting a ranged GET.  Retry with
            # one byte only; never allow the resolver probe to pull the payload body.
            if status in {403, 405, 501} and not has_cloudflare_challenge(response):
                ranged = _ranged_get(session, current, _headers_for_hop(headers, url, current), timeout)
                if ranged is not None:
                    _close_quietly(response)
                    response = ranged
                    status = int(getattr(response, "status_code", 0) or 0)
            # Headers are parsed; release the connection (a streamed GET would
            # otherwise keep its transfer/handle alive until garbage collection).
            _close_quietly(response)
            if has_cloudflare_challenge(response):
                info.update(reason=UPSTREAM_CLOUDFLARE_CHALLENGE, status_code=status, final_url=current)
                return info
            location = str(dict(getattr(response, "headers", {}) or {}).get("Location")
                           or dict(getattr(response, "headers", {}) or {}).get("location") or "").strip()
            if status in {301, 302, 303, 307, 308} and location:
                if hop >= _MAX_REDIRECTS:
                    info.update(reason="too_many_redirects", status_code=status)
                    return info
                nxt = urljoin(current, location)
                if not _probe_target_allowed(nxt):
                    info.update(blocked=True, reason="unsafe_redirect_target", status_code=status)
                    return info
                current = nxt
                continue
            break
        status = int(getattr(response, "status_code", 0) or 0)
        rh = {str(k): str(v) for k, v in dict(getattr(response, "headers", {}) or {}).items()}
        # curl_cffi exposes header names in lower case: exact-case lookups never
        # matched, so the Content-Disposition filename (Buzzheavier, Pixeldrain API…),
        # Content-Type and Content-Length were always missing from real probes.
        low = {k.casefold(): v for k, v in rh.items()}
        final = current if current != url else str(getattr(response, "url", "") or url)
        info.update(ok=status in {200, 206}, status_code=status, headers=rh, final_url=final)
        info["retry_after_seconds"] = _observed_retry_after(low)
        if low.get("content-type"):
            info["content_type"] = low.get("content-type")
        if low.get("content-length"):
            try:
                length = int(low.get("content-length"))
                if length > 0: info["content_length"] = length
            except Exception:
                pass
        if status == 206:
            # Content-Length describes the sampled range, never the whole payload.
            info.pop("content_length", None)
            m = re.fullmatch(r"bytes\s+\d+-\d+/(\d+)", (low.get("content-range") or "").strip(), re.I)
            if m and int(m.group(1)) > 0:
                info["content_length"] = int(m.group(1))
        filename = _filename_from_content_disposition(low.get("content-disposition"))
        if filename:
            info["filename"] = filename
    except Exception as exc:
        info.update(error_type=type(exc).__name__, reason="head_failed")
    return info


def _env_true(name: str) -> bool:
    return str(os.getenv(name, "") or "").strip().casefold() in {"1", "true", "yes", "on"}


def _aria2_binary() -> str | None:
    """Return aria2c only for the explicitly opted-in *server-side* verifier.

    GameDeck remains the normal aria2 executor.  A server subprocess is disabled by
    default because aria2 follows redirects outside our Python per-hop SSRF guard.
    It is also forcibly disabled when the resolver endpoint is public.
    """
    if not _env_true("GSH_ARIA2_SERVER_PROBE") or _env_true("GSH_PUBLIC_RESOLVER"):
        return None
    return shutil.which("aria2c")


def _aria2_dry_run(
    url: str, *, headers: dict[str, str] | None = None, user_agent: str | None = None,
    referer: str | None = None, deadline: float | None = None,
) -> dict[str, Any]:
    """Ask aria2c whether it can consume *url* without downloading the payload.

    The URL must already have passed GameSourceHub's per-hop SSRF-safe HTTP probe.
    Arguments are passed as an argv list (never through a shell) and CR/LF-bearing
    header values are rejected.  This check is transport-only: callers must still
    validate Content-Type/Disposition so an HTML landing page is never advertised as
    a direct download merely because aria2 can fetch it.
    """
    binary = _aria2_binary()
    if not binary:
        return {"available": False, "attempted": False, "ok": False, "reason": "aria2c_not_installed"}
    if not _probe_target_allowed(url):
        return {"available": True, "attempted": False, "ok": False, "reason": "unsafe_url"}

    timeout = 12.0
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"available": True, "attempted": False, "ok": False, "reason": "probe_budget_exhausted"}
        timeout = max(1.0, min(timeout, remaining))

    argv = [
        binary,
        "--no-conf=true",  # ignore any aria2.conf of the service account
        "--dry-run=true",
        "--summary-interval=0",
        "--console-log-level=warn",
        "--download-result=hide",
        "--max-tries=1",
        "--retry-wait=0",
        "--connect-timeout=10",
        "--timeout=10",
        "--check-certificate=true",
    ]
    if user_agent and "\r" not in user_agent and "\n" not in user_agent:
        argv.append(f"--user-agent={user_agent}")
    if referer and "\r" not in referer and "\n" not in referer:
        argv.append(f"--referer={referer}")
    for key, value in (headers or {}).items():
        k, v = str(key).strip(), str(value).strip()
        if not k or any(ch in k + v for ch in ("\r", "\n")):
            continue
        if k.casefold() in {"user-agent", "referer"}:
            continue
        argv.append(f"--header={k}: {v}")
    argv.append(url)

    started = time.monotonic()
    try:
        proc = subprocess.run(
            argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            timeout=timeout, check=False, shell=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "available": True, "attempted": True, "ok": False,
            "reason": "aria2c_timeout", "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
    except Exception as exc:
        return {
            "available": True, "attempted": True, "ok": False,
            "reason": "aria2c_error", "error_type": type(exc).__name__,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
    return {
        "available": True, "attempted": True, "ok": proc.returncode == 0,
        "reason": "ok" if proc.returncode == 0 else "aria2c_rejected",
        "returncode": int(proc.returncode),
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }


def _aria2_ready(url: str, probe: dict[str, Any]) -> bool:
    if not _safe_public_http_url(url) or probe.get("blocked") or not probe.get("ok"):
        return False
    sample = probe.get("payload_sample") if isinstance(probe.get("payload_sample"), dict) else None
    if sample and (sample.get("blocked") or sample.get("reason") in {"sample_failed", "sample_http_error", "probe_budget_exhausted", "too_many_redirects"} or sample.get("attempted") and not sample.get("ok")):
        return False
    if probe.get("ok"):
        headers = {str(k).casefold(): str(v) for k, v in (probe.get("headers") or {}).items()}
        content_type = headers.get("content-type", "").split(";", 1)[0].strip().casefold()
        disposition = headers.get("content-disposition", "")
        if content_type in {"text/html", "application/xhtml+xml", "application/json", "text/json"}:
            return False
        if "attachment" in disposition.casefold() or _filename_from_content_disposition(disposition):
            return True
        if content_type in _DIRECT_CONTENT_TYPES or content_type.startswith("application/x-"):
            return True
        if content_type.startswith("text/html"):
            return False
        if sample and sample.get("ok") and sample.get("magic"):
            return True
    # A concrete HTTP failure (403/404/5xx, etc.) overrides filename heuristics.
    # Heuristics are only a fallback when no network verdict could be obtained.
    if probe.get("attempted") and probe.get("status_code"):
        return False
    return False


def _target(session: Any, url: str, *, container_url: str, user_agent: str, probe: bool, deadline: float | None = None, extra_headers: dict[str, str] | None = None) -> dict[str, Any]:
    headers = {"User-Agent": user_agent, "Referer": container_url}
    for key, value in dict(extra_headers or {}).items():
        name = str(key or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", name) or name.casefold() in {"host", "content-length", "cookie"}:
            continue
        clean = _clean_header_value(value, "", limit=4096)
        if clean:
            headers[name] = clean
    # aria2-first is a *client transport contract*: GameSourceHub validates the URL
    # itself so every redirect remains behind the SSRF guard, then gives GameDeck's
    # aria2 the exact final URL/context. Running a separate aria2 subprocess here would
    # let that process follow redirects outside our per-hop validation.
    if probe and deadline is not None and time.monotonic() > deadline:
        probe_info = {"attempted": False, "ok": False, "reason": "probe_budget_exhausted"}
    else:
        probe_info = _probe(session, url, headers, deadline=deadline) if probe else {"attempted": False, "ok": False, "reason": "disabled"}
    final_url = str(probe_info.get("final_url") or url)
    # v0.1.155: verify the first bytes just before publishing a READY contract. This
    # catches Cloudflare/login/error HTML hidden behind file-looking URLs and headers.
    if probe and probe_info.get("ok") and _safe_public_http_url(final_url):
        payload_sample = _sample_payload(session, final_url, headers, deadline=deadline)
        probe_info["payload_sample"] = payload_sample
        if payload_sample.get("final_url"):
            final_url = str(payload_sample.get("final_url"))
    headers = _headers_for_hop(headers, url, final_url)
    cookies = _cookie_rows_for_url(session, final_url)
    response_headers = probe_info.get("headers") or {}
    filename = probe_info.get("filename") or infer_filename_from_url(final_url) or None
    expires_at = _infer_expiry(final_url, response_headers)
    cookie_header = _cookie_header(cookies)
    aria2_headers = dict(headers)
    if cookie_header:
        aria2_headers["Cookie"] = cookie_header
    http_payload_ready = _aria2_ready(final_url, probe_info)
    if expires_at:
        try:
            if datetime.fromisoformat(expires_at.replace("Z", "+00:00")).timestamp() <= time.time():
                http_payload_ready = False
                probe_info["reason"] = "link_expired"
        except ValueError:
            pass
    aria2_check = (
        _aria2_dry_run(
            final_url, headers=aria2_headers, user_agent=user_agent,
            referer=container_url, deadline=deadline,
        )
        if probe and http_payload_ready
        else {"available": bool(_aria2_binary()), "attempted": False, "ok": False, "reason": "probe_not_ready"}
    )
    # When aria2 exists in this runtime, a concrete rejection wins.  If it is absent
    # (e.g. a source-only development environment), retain the validated client-side
    # contract so GameDeck's own aria2c can consume it.
    if aria2_check.get("available") and aria2_check.get("attempted"):
        ready = bool(aria2_check.get("ok") and http_payload_ready)
    else:
        ready = bool(http_payload_ready)
    request = {
        "method": "GET",
        "url": final_url,
        "headers": headers,
        "cookies": cookies,
        "filename": filename,
        "expires_at": expires_at,
    }
    if cookie_header:
        request["cookie_header"] = cookie_header
    aria_headers = [f"{k}: {v}" for k, v in headers.items()]
    if cookie_header:
        aria_headers.append(f"Cookie: {cookie_header}")
    return {
        "final_url": final_url,
        "host": urlparse(final_url).hostname,
        "filename": filename,
        "headers": headers,
        "cookies": cookies,
        "expires_at": expires_at,
        "aria2c_ready": ready,
        "download_engine": "aria2c" if ready else None,
        "aria2c": {
            "ready": ready, "url": final_url, "headers": aria_headers, "out": filename,
            "validated_by": ("aria2_dry_run+safe_http_probe" if aria2_check.get("attempted") else "safe_http_probe") if probe_info.get("ok") else None,
            "execute_on": "client", "dry_run": aria2_check,
        },
        "content_type": probe_info.get("content_type"),
        "content_length": probe_info.get("content_length"),
        "payload_sample": probe_info.get("payload_sample"),
        "probe": {k: v for k, v in probe_info.items() if k not in {"headers", "payload_sample"}},
        "download_request": request,
    }



def _response_headers(response: Any) -> dict[str, str]:
    return {str(k): str(v) for k, v in dict(getattr(response, "headers", {}) or {}).items()}


def _safe_get_text(session: Any, url: str, headers: dict[str, str], *, timeout: float = 20.0, max_redirects: int = 3) -> tuple[int, str, str]:
    """Fetch a bounded HTML landing page after validating every redirect hop.

    Bodies are always streamed and capped before decoding. Redirects are followed only
    when the next URL passes the same SSRF guard, which makes common hoster canonical
    redirects transparent without allowing an external page to bounce the resolver to
    a private/local address. Raise CloudflareChallenge on a confirmed verification response.
    """
    get = getattr(session, "get", None)
    if not callable(get):
        return 0, "", url
    current = str(url or "")
    max_redirects = max(0, min(int(max_redirects or 0), 5))
    for hop in range(max_redirects + 1):
        if not _probe_target_allowed(current):
            return 0, "", current
        kwargs = {"headers": _headers_for_hop(headers, url, current), "timeout": timeout, "allow_redirects": False, "stream": True}
        try:
            response = get(current, impersonate="chrome", **kwargs)
        except TypeError:
            try:
                response = get(current, **kwargs)
            except TypeError:
                # Never fall back to an unstreamed GET here. A resolver wrapper that
                # does not support streaming could otherwise buffer an arbitrarily
                # large file before the 1 MB parser cap gets a chance to run.
                return 0, "", current
        try:
            status = int(getattr(response, "status_code", 0) or 0)
            if has_cloudflare_challenge(response):
                raise CloudflareChallenge(status)
            rh = _response_headers(response)
            response_url = str(getattr(response, "url", "") or current)
            if response_url != current and not _probe_target_allowed(response_url):
                return status, "", current
            location = str(rh.get("Location") or rh.get("location") or "").strip()
            if status in {301, 302, 303, 307, 308} and location:
                nxt = urljoin(response_url, location)
                if not _probe_target_allowed(nxt):
                    return status, "", response_url
                if hop >= max_redirects:
                    return status, "", nxt
                current = nxt
                continue
            ctype = str(rh.get("Content-Type") or rh.get("content-type") or "").casefold()
            if ctype and "html" not in ctype and not ctype.startswith("text/"):
                return status, "", response_url
            return status, _read_capped(response, 1_000_000), response_url
        finally:
            _close_quietly(response)
    return 0, "", current


def _unique_public_urls(values: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in values:
        value = html.unescape(str(raw or "").strip()).replace("\\/", "/")
        if not value or value in seen or not _safe_public_http_url(value):
            continue
        seen.add(value)
        out.append(value)
    return out


def _extract_mediafire_candidates(text: str) -> list[str]:
    """Strict MediaFire extraction, aligned with Hydra's public-page flow.

    Accept the official download button, dynamic ``downloadN.mediafire.com`` payloads
    and MediaFire's own ``?dkey=`` pre-download URL.  Ad/off-site hrefs are ignored.
    """
    out: list[str] = []
    raw = html.unescape(str(text or "")).replace("\\/", "/")
    for m in re.finditer(r'<a[^>]+id=["\']downloadButton["\'][^>]+href=["\']([^"\']+)', raw, re.I):
        out.append(m.group(1))
    for m in re.finditer(r'<a[^>]+href=["\']([^"\']+)["\'][^>]+id=["\']downloadButton["\']', raw, re.I):
        out.append(m.group(1))
    for m in re.finditer(r'data-scrambled-url=["\']([^"\']+)', raw, re.I):
        try:
            decoded = base64.b64decode(html.unescape(m.group(1))).decode("utf-8", "replace").strip()
        except Exception:
            continue
        if decoded:
            out.append(decoded)
    # Hydra's two strict patterns: a MediaFire dkey pre-download URL or the dynamic
    # download CDN. Keep them same-provider only; generic hrefs are deliberately not used.
    for m in re.finditer(r'(?P<url>(?:https?:)?//(?:www\.)?mediafire\.com/(?:file|view|download)/[^"\'?]+\?dkey=[^"\']+)', raw, re.I):
        value = m.group("url")
        out.append("https:" + value if value.startswith("//") else value)
    for m in re.finditer(r'(?P<url>https?://download\d+\.mediafire\.com/[^"\']+)', raw, re.I):
        out.append(m.group("url"))
    return _unique_public_urls(out)


def _extract_fuckingfast_candidates(text: str) -> list[str]:
    """Extract only FuckingFast's own public /dl/ target from its landing page."""
    raw = html.unescape(str(text or "")).replace("\\/", "/")
    out: list[str] = []
    for m in re.finditer(r'window\.open\(\s*["\'](https://(?:www\.)?fuckingfast\.(?:co|net)/dl/[^"\']+)["\']', raw, re.I):
        out.append(m.group(1))
    # Some revisions use a normal anchor instead of window.open; preserve the same
    # domain/path invariant rather than accepting arbitrary external links.
    for m in re.finditer(r'href=["\'](https://(?:www\.)?fuckingfast\.(?:co|net)/dl/[^"\']+)["\']', raw, re.I):
        out.append(m.group(1))
    return _unique_public_urls(out)


def _extract_rootz_page_token(text: str) -> str | None:
    raw = str(text or "")
    patterns = (
        r'\\?["\']pageToken\\?["\']\s*:\s*\\?["\']([^"\\]+)',
        r'["\']pageToken["\']\s*:\s*["\']([^"\']+)',
    )
    for pattern in patterns:
        m = re.search(pattern, raw, re.I)
        if not m:
            continue
        token = html.unescape(m.group(1)).replace('\\"', '"').strip()
        if token and len(token) <= 1024 and not any(ord(ch) < 32 for ch in token):
            return token
    return None


def _resolve_rootz(session: Any, url: str, headers: dict[str, str]) -> dict[str, Any]:
    """Resolve Rootz's public short-link API without bypassing access controls."""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").casefold().rstrip(".")
        parts = [x for x in (parsed.path or "").split("/") if x]
        if host not in {"rootz.so", "www.rootz.so"} or len(parts) < 2 or parts[0].casefold() != "d":
            return {"status": "unresolved", "urls": []}
        short_id = parts[1]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", short_id):
            return {"status": "unresolved", "urls": []}
        page_url = f"https://www.rootz.so/d/{quote(short_id, safe='')}"
        status, text, _final_page = _safe_get_text(session, page_url, {**headers, "Accept": "text/html"})
        if not text:
            transient = status == 429 or status >= 500
            return {"status": "unresolved", "urls": [], "http_status": status, "transient_failure": transient, "challenge": status in {401, 403}}
        token = _extract_rootz_page_token(text)
        if not token:
            low = text[:150000].casefold()
            interactive = any(x in low for x in ("captcha", "just a moment", "cloudflare", "access denied"))
            return {"status": "interactive_required" if interactive else "unresolved", "urls": [], "http_status": status, "challenge": interactive}
        api_url = f"https://www.rootz.so/api/files/download-by-short?shortId={quote(short_id, safe='')}"
        if not _probe_target_allowed(api_url):
            return {"status": "unresolved", "urls": []}
        get = getattr(session, "get", None)
        if not callable(get):
            return {"status": "unresolved", "urls": []}
        api_headers = {**headers, "Accept": "application/json", "Referer": page_url, "X-Page-Token": token}
        kwargs = {"headers": api_headers, "timeout": 20, "allow_redirects": False}
        try:
            response = get(api_url, impersonate="chrome", **kwargs)
        except TypeError:
            response = get(api_url, **kwargs)
        try:
            code = int(getattr(response, "status_code", 0) or 0)
            if has_cloudflare_challenge(response):
                return hoster_flows.cloudflare_challenge_result(code)
            payload = response.json() if hasattr(response, "json") else {}
        finally:
            _close_quietly(response)
        if code == 404:
            return {"status": "broken", "urls": [], "http_status": code}
        if code == 429 or code >= 500:
            return {"status": "unresolved", "urls": [], "http_status": code, "transient_failure": True}
        if not isinstance(payload, dict) or payload.get("success") is not True:
            return {"status": "unresolved", "urls": [], "http_status": code}
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        if data.get("passwordProtected") is True:
            return {"status": "interactive_required", "urls": [], "http_status": code, "challenge": True, "reason": "password_protected"}
        if data.get("downloadAllowed") is False:
            return {"status": "interactive_required", "urls": [], "http_status": code, "challenge": True, "reason": "download_not_allowed"}
        status_name = str(data.get("status") or "active").casefold()
        if status_name not in {"", "active"}:
            return {"status": "broken", "urls": [], "http_status": code, "reason": f"file_{status_name}"}
        file_id = str(data.get("fileId") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", file_id):
            return {"status": "unresolved", "urls": [], "http_status": code}
        target = f"https://www.rootz.so/api/files/proxy-download/{quote(file_id, safe='')}"
        metadata: dict[str, Any] = {}
        filename = str(data.get("fileName") or "").strip()
        if filename:
            metadata["filename"] = filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
        expires_at = str(data.get("expiresAt") or "").strip()
        if expires_at:
            metadata["expires_at"] = expires_at
        size = data.get("size")
        if isinstance(size, (int, float)) and size >= 0:
            metadata["content_length_hint"] = int(size)
        metadata["headers"] = {"X-Page-Token": token, "Referer": page_url}
        return {"status": "resolved", "urls": [target], "http_status": code, "target_metadata": {target: metadata}}
    except CloudflareChallenge as exc:
        return hoster_flows.cloudflare_challenge_result(exc.status_code)
    except Exception:
        return {"status": "unresolved", "urls": [], "transient_failure": True}

def _extract_generic_hoster_candidates(container_url: str, text: str) -> list[str]:
    """Conservative HTML extraction for known file-host landing pages.

    Only archive-looking URLs, raw CDN hosts, or explicit download endpoints are
    accepted.  Generic off-site links are ignored to avoid ad/affiliate contamination.
    """
    out: list[str] = []
    for m in re.finditer(r'href=["\']([^"\']+)["\']', text or "", re.I):
        raw = html.unescape(m.group(1)).strip()
        if not raw or raw.startswith(("javascript:", "mailto:", "#")):
            continue
        full = urljoin(container_url, raw)
        try:
            p = urlparse(full)
        except Exception:
            continue
        host = (p.hostname or "").casefold()
        low = full.casefold()
        if _ARCHIVE_RE.search(low):
            out.append(full)
            continue
        if host.startswith("download") and host.endswith(".mediafire.com"):
            out.append(full)
            continue
        if host.startswith("store") and host.endswith(".gofile.io") and "/download/" in (p.path or ""):
            out.append(full)
            continue
        if host.startswith("fileditchfiles."):
            out.append(full)
            continue
        if host in {"buzzheavier.com", "bzzhr.to"} and (p.path or "").casefold().endswith("/download"):
            out.append(full)
            continue
        if host.startswith("pixeldrain") and (p.path or "").casefold().startswith("/api/file/"):
            out.append(full)
            continue
        if re.search(r"/(?:force-)?download(?:/|\?|$)", (p.path or "") + ("?" + p.query if p.query else ""), re.I):
            # Explicit same-host download endpoints are allowed only for known hosters.
            if download_hoster_page_type(container_url):
                out.append(full)
    return _unique_public_urls(out)


def _gofile_api_headers(session: Any, headers: dict[str, str], account_token: str) -> dict[str, str]:
    """GoFile API headers incl. Hydra 4.3's ``X-Website-Token`` (v0.1.189).

    GoFile rejects account creation and content listing without this token since
    2025; 0.1.188 sent neither the token nor ``X-BL`` and always failed closed.
    """
    user_agent = str(headers.get("User-Agent") or _DEFAULT_UA)
    salt = hoster_flows.gofile_salt(session, user_agent=user_agent, allow=_probe_target_allowed)
    out = {
        **{k: v for k, v in headers.items() if k.casefold() not in {"referer", "authorization"}},
        "User-Agent": user_agent,
        "Accept": "application/json",
        "Origin": "https://gofile.io",
        "Referer": "https://gofile.io/",
        "X-BL": hoster_flows.GOFILE_LANGUAGE,
        "X-Website-Token": hoster_flows.gofile_website_token(account_token, user_agent=user_agent, salt=salt),
    }
    if account_token:
        out["Authorization"] = f"Bearer {account_token}"
    return out


def _gofile_guest_token(
    session: Any, headers: dict[str, str], *, force_refresh: bool = False, guest_only: bool = False,
) -> str | None:
    """Short-lived in-memory guest token; never persisted in catalogue or logs.

    ``guest_only`` (v0.1.159) is used for the download cookie handed to GameDeck: an
    operator-configured ``GSH_GOFILE_TOKEN`` may belong to a real account and is
    never returned to resolver callers.
    """
    configured = str(os.getenv("GSH_GOFILE_TOKEN") or "").strip()
    if configured and not guest_only:
        return configured
    with _GOFILE_TOKEN_LOCK:
        token = str(_GOFILE_GUEST_TOKEN.get("token") or "").strip()
        age = max(0.0, time.monotonic() - float(_GOFILE_GUEST_TOKEN.get("created_at") or 0.0))
        if token and not force_refresh and age < 3600.0:
            return token
    post = getattr(session, "post", None)
    if not callable(post):
        return None
    try:
        headers = _gofile_api_headers(session, headers, "")
        try:
            response = post("https://api.gofile.io/accounts", headers=headers, timeout=15, impersonate="chrome")
        except TypeError:
            response = post("https://api.gofile.io/accounts", headers=headers, timeout=15)
        try:
            data = response.json() if hasattr(response, "json") else {}
        finally:
            _close_quietly(response)
        token = str(((data or {}).get("data") or {}).get("token") or "").strip()
        _GOFILE_GUEST_TOKEN["last_status"] = int(getattr(response, "status_code", 0) or 0)
        if token:
            with _GOFILE_TOKEN_LOCK:
                _GOFILE_GUEST_TOKEN.update(token=token, created_at=time.monotonic())
            return token
    except Exception:
        pass
    return None


def _gofile_status_result(code: int, payload: dict[str, Any], *, context: str) -> dict[str, Any] | None:
    """Translate GoFile API access/status failures into resolver semantics.

    Returning ``None`` means the payload can be traversed.  Password-protected content
    is interactive (never guessed/bypassed); rate limits remain retryable; missing or
    expired content is broken.  Auth errors are tagged so the caller can refresh a
    guest token once without exposing an operator token.
    """
    status = str((payload or {}).get("status") or "").strip().casefold()
    data = (payload or {}).get("data") if isinstance((payload or {}).get("data"), dict) else {}
    if code <= 0 and not payload:
        return {"status": "unresolved", "urls": [], "transient_failure": True, "http_status": code,
                "error": "GoFile request did not complete"}
    auth_error = code in {401, 403} or status in {
        "error-wrongtoken", "error-notauthenticated", "error-badtoken", "error-notpremium",
    }
    if auth_error:
        # error-notPremium is also what GoFile answers to a stale website-token salt.
        return {"status": "unresolved", "urls": [], "auth_error": True, "http_status": code,
                "reason": "website_token_rejected", "error": "GoFile token rejected"}
    if code == 429 or status == "error-ratelimit":
        return {"status": "unresolved", "urls": [], "transient_failure": True, "http_status": code,
                "reason": "rate_limited", "error": "GoFile rate limit"}
    if code >= 500:
        return {"status": "unresolved", "urls": [], "transient_failure": True, "http_status": code,
                "error": f"GoFile returned HTTP {code}"}
    if code >= 400 and not status:
        return {"status": "unresolved", "urls": [], "http_status": code,
                "error": f"GoFile returned HTTP {code}"}
    if status in {"error-passwordrequired", "error-passwordwrong"}:
        return {"status": "interactive_required", "urls": [], "password_required": True,
                "http_status": code, "error": f"GoFile content {context} requires a password"}
    if status == "error-notfound" or code == 404:
        return {"status": "broken", "urls": [], "http_status": code, "reason": "file_removed",
                "error": f"GoFile content {context} was not found"}
    if status and status != "ok":
        return {"status": "unresolved", "urls": [], "http_status": code,
                "transient_failure": code >= 500,
                "error": f"GoFile API returned {status}"}
    if data and data.get("canAccess") is False:
        password_status = str(data.get("passwordStatus") or "").casefold()
        if data.get("password") is True or password_status in {"passwordrequired", "passwordwrong"}:
            return {"status": "interactive_required", "urls": [], "password_required": True,
                    "http_status": code, "error": f"GoFile content {context} is password protected"}
        if data.get("public") is False:
            return {"status": "interactive_required", "urls": [], "authentication_required": True,
                    "http_status": code, "error": f"GoFile content {context} is private"}
        expire = data.get("expire")
        if isinstance(expire, (int, float)) and expire > 0 and expire <= time.time():
            return {"status": "broken", "urls": [], "expired": True, "http_status": code,
                    "error": f"GoFile content {context} has expired"}
        return {"status": "unresolved", "urls": [], "http_status": code,
                "error": f"GoFile content {context} is not accessible"}
    return None


_SHA256_HEX = re.compile(r"[0-9a-fA-F]{64}")


def _gofile_link_password(url: str) -> str | None:
    """Password published in a GoFile share link (``?password=``), as the contents API wants it.

    GoFile's web client sends the SHA-256 hex of the typed password; a link may already
    carry that hash (64 hex characters), which is passed through. Only a password present
    in the link is used: none is ever guessed.
    """
    try:
        values = parse_qs(urlparse(str(url or "")).query, keep_blank_values=False).get("password") or []
    except Exception:
        return None
    raw = str(values[0]) if values else ""
    if not raw or len(raw) > 1024:
        return None
    if _SHA256_HEX.fullmatch(raw):
        return raw.lower()
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _gofile_content_page(
    session: Any, content_id: str, token: str, headers: dict[str, str], *, page: int, deadline: float,
    password_hash: str | None = None,
) -> tuple[int, dict[str, Any]]:
    get = getattr(session, "get", None)
    if not callable(get) or time.monotonic() >= deadline:
        return 0, {}
    api_headers = _gofile_api_headers(session, headers, token)
    api_url = (
        f"https://api.gofile.io/contents/{content_id}"
        f"?cache=true&page={page}&pageSize=1000&sortField=createTime&sortDirection=-1"
    )
    if password_hash and _SHA256_HEX.fullmatch(password_hash):
        api_url += "&password=" + password_hash
    timeout = max(0.5, min(20.0, deadline - time.monotonic()))
    try:
        res = get(api_url, headers=api_headers, timeout=timeout, impersonate="chrome")
    except TypeError:
        res = get(api_url, headers=api_headers, timeout=timeout)
    try:
        code = int(getattr(res, "status_code", 0) or 0)
        payload = res.json() if hasattr(res, "json") else {}
        return code, payload if isinstance(payload, dict) else {}
    finally:
        _close_quietly(res)


def _resolve_gofile_details(session: Any, url: str, headers: dict[str, str]) -> dict[str, Any]:
    """Resolve a public GoFile tree with pagination, nested folders and hard budgets.

    v0.1.189 fixed GoFile's website token but only read page 1 and only traversed folder
    objects embedded in that response.  A valid large/nested folder could therefore be
    reported as resolved while silently omitting parts.  v0.1.190 follows GoFile's
    public ``metadata.totalPages`` and child folder IDs, while bounding pages, folders,
    links and wall-clock time so an ARM/SBC resolver cannot run away.
    """
    try:
        parsed = urlparse(url)
        m = re.search(r"/(?:d|download)/([^/?#]+)", parsed.path or "", re.I)
        if not m:
            return {"status": "unresolved", "urls": []}
        content_id = m.group(1)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", content_id):
            return {"status": "unresolved", "urls": []}
        if not callable(getattr(session, "get", None)):
            return {"status": "unresolved", "urls": []}

        deadline = time.monotonic() + _GOFILE_RESOLVE_BUDGET_SECONDS
        # 0.1.461: a share link may publish its password (``?password=``); it is sent the way
        # GoFile's own client does (SHA-256 hex). Without one, a protected share stays
        # « password_required ».
        password_hash = _gofile_link_password(url)
        for attempt in range(2):
            _GOFILE_GUEST_TOKEN["last_status"] = None
            token = _gofile_guest_token(session, headers, force_refresh=attempt > 0)
            if not token:
                limited = _GOFILE_GUEST_TOKEN.get("last_status") == 429
                return {"status": "unresolved", "urls": [], "transient_failure": True,
                        "reason": "rate_limited" if limited else "upstream_unavailable",
                        **({"http_status": 429} if limited else {}),
                        "error": "GoFile guest token unavailable"}

            found: list[str] = []
            found_set: set[str] = set()
            folders: list[str] = [content_id]
            queued: set[str] = {content_id}
            visited: set[str] = set()
            pages_read = 0
            auth_retry = False
            truncated = False

            while folders and len(visited) < _GOFILE_MAX_FOLDERS and len(found) < _GOFILE_MAX_LINKS:
                if time.monotonic() >= deadline:
                    truncated = True
                    break
                folder_id = folders.pop(0)
                if folder_id in visited:
                    continue
                visited.add(folder_id)

                page = 1
                total_pages = 1
                while page <= total_pages and page <= _GOFILE_MAX_PAGES_PER_FOLDER:
                    if time.monotonic() >= deadline or len(found) >= _GOFILE_MAX_LINKS:
                        truncated = True
                        break
                    code, payload = _gofile_content_page(
                        session, folder_id, token, headers, page=page, deadline=deadline,
                        password_hash=password_hash,
                    )
                    pages_read += 1
                    failure = _gofile_status_result(code, payload, context=folder_id)
                    if failure and password_hash and failure.get("password_required"):
                        failure["reason"] = "password_rejected"
                        failure["link_password_sent"] = True
                    if failure:
                        if failure.pop("auth_error", False) and attempt == 0:
                            auth_retry = True
                            break
                        failure.update({"pages_read": pages_read, "folders_read": len(visited)})
                        return failure

                    root = (payload or {}).get("data") or {}
                    metadata = (payload or {}).get("metadata") or {}
                    try:
                        advertised_pages = int(metadata.get("totalPages") or 1)
                    except (TypeError, ValueError):
                        advertised_pages = 1
                    advertised_pages = max(1, advertised_pages)
                    if advertised_pages > _GOFILE_MAX_PAGES_PER_FOLDER:
                        truncated = True
                    total_pages = min(advertised_pages, _GOFILE_MAX_PAGES_PER_FOLDER)

                    nodes: list[dict[str, Any]] = []
                    if isinstance(root, dict):
                        nodes.append(root)
                        children = root.get("children") or root.get("contents") or root.get("childs") or {}
                        if isinstance(children, dict):
                            nodes.extend(v for v in children.values() if isinstance(v, dict))
                        elif isinstance(children, list):
                            nodes.extend(v for v in children if isinstance(v, dict))

                    for node in nodes:
                        node_type = str(node.get("type") or "").casefold()
                        if node.get("canAccess") is False:
                            # Do not publish inaccessible child links as complete. The parent
                            # may still have usable files, but the tree is observably partial.
                            truncated = True
                            continue
                        link = str(node.get("link") or node.get("directLink") or "").strip()
                        if link and link not in found_set:
                            found.append(link); found_set.add(link)
                            if len(found) >= _GOFILE_MAX_LINKS:
                                truncated = True
                                break
                        if node_type == "folder":
                            node_id = str(node.get("id") or "").strip()
                            if (node_id and node_id not in queued and node_id not in visited
                                    and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", node_id)):
                                if len(queued) < _GOFILE_MAX_FOLDERS:
                                    folders.append(node_id); queued.add(node_id)
                                else:
                                    truncated = True
                    page += 1
                if auth_retry:
                    break

            if auth_retry:
                continue
            if folders:
                truncated = True
            urls = _unique_public_urls(found)
            return {
                "status": "resolved" if urls else "unresolved",
                "urls": urls,
                "pages_read": pages_read,
                "folders_read": len(visited),
                "listing_complete": not truncated,
                "listing_truncated": truncated,
            }
        return {"status": "unresolved", "urls": [], "error": "GoFile token refresh failed"}
    except Exception:
        return {"status": "unresolved", "urls": [], "transient_failure": True,
                "error": "GoFile resolver failed"}


def _resolve_gofile(session: Any, url: str, headers: dict[str, str]) -> list[str]:
    """Compatibility wrapper returning only resolved GoFile URLs."""
    return list(_resolve_gofile_details(session, url, headers).get("urls") or [])

_CHALLENGE_MARKERS = (
    "captcha", "cf-turnstile", "challenge-platform/h/", "cf_chl_", "just a moment", "access denied", "login required",
)


def _host_matches(url: str, domain: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").casefold().rstrip(".")
    except Exception:
        return False
    domain = domain.casefold().lstrip(".")
    return bool(host) and (host == domain or host.endswith("." + domain))


def _apply_hoster_target_cookies(session: Any, raw: dict[str, Any], candidate: str) -> None:
    """Seed runtime cookies an adapter declared for one target into the session jar.

    ``_target`` reads cookies back from the jar (domain-matched to the final host), so
    they reach the probe and GameDeck's aria2c, never another host.
    """
    meta = (raw.get("target_metadata") or {}).get(candidate) if isinstance(raw.get("target_metadata"), dict) else None
    jar = getattr(session, "cookies", None)
    if not isinstance(meta, dict) or jar is None or not hasattr(jar, "set"):
        return
    for row in meta.get("cookies") or []:
        if not isinstance(row, dict):
            continue
        name, value = str(row.get("name") or ""), str(row.get("value") or "")
        domain = str(row.get("domain") or "").casefold().lstrip(".")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name) or not value or any(ord(c) < 33 or c in ";," for c in value):
            continue
        if not domain or not _host_matches(candidate, domain):
            continue
        try:
            jar.set(name, value, domain="." + domain, path=str(row.get("path") or "/"))
        except Exception:
            continue


def _hoster_child_target(
    session: Any, raw: dict[str, Any], candidate: str, *, container_url: str, user_agent: str, probe: bool,
    deadline: float | None,
) -> dict[str, Any]:
    _apply_hoster_target_cookies(session, raw, candidate)
    extra = _hoster_target_headers(raw, candidate)
    if extra:
        target = _target(
            session, candidate, container_url=container_url, user_agent=user_agent, probe=probe, deadline=deadline,
            extra_headers=extra,
        )
    else:
        target = _target(session, candidate, container_url=container_url, user_agent=user_agent, probe=probe, deadline=deadline)
    return _apply_hoster_target_metadata(target, raw, candidate)


def _hoster_target_headers(raw: dict[str, Any], candidate: str) -> dict[str, str]:
    meta = (raw.get("target_metadata") or {}).get(candidate) if isinstance(raw.get("target_metadata"), dict) else None
    if not isinstance(meta, dict) or not isinstance(meta.get("headers"), dict):
        return {}
    return {str(k): str(v) for k, v in meta["headers"].items()}


def _apply_hoster_target_metadata(target: dict[str, Any], raw: dict[str, Any], candidate: str) -> dict[str, Any]:
    meta = (raw.get("target_metadata") or {}).get(candidate) if isinstance(raw.get("target_metadata"), dict) else None
    if not isinstance(meta, dict):
        return target
    if meta.get("filename") and not target.get("filename"):
        target["filename"] = _filename_from_content_disposition('attachment; filename="' + str(meta["filename"]).replace('"', '') + '"')
        if isinstance(target.get("download_request"), dict): target["download_request"]["filename"] = target["filename"]
        if isinstance(target.get("aria2c"), dict): target["aria2c"]["out"] = target["filename"]
    if meta.get("expires_at") and not target.get("expires_at"):
        target["expires_at"] = str(meta["expires_at"])
        if isinstance(target.get("download_request"), dict): target["download_request"]["expires_at"] = target["expires_at"]
    if meta.get("content_length_hint") is not None and target.get("content_length") in {None, 0}:
        target["content_length_hint"] = meta.get("content_length_hint")
    declared = str(meta.get("declared_sha256") or "").strip().casefold()
    if re.fullmatch(r"[0-9a-f]{64}", declared) and not target.get("host_declared_sha256"):
        # What the host's page/API states about the file; GameSourceHub never hashed it.
        target["host_declared_sha256"] = declared
        target["host_declared_sha256_verified"] = False
    return target


def _resolve_mocha(session: Any, url: str, headers: dict[str, str]) -> dict[str, Any]:
    """Mocha's public share -> download-manager JSON flow; no password/unlock API."""
    path = urlparse(url).path
    match = re.fullmatch(r"/share/([A-Za-z0-9_-]{1,160})/?", path)
    if not match or not _host_matches(url, "mocha.my"):
        return {"status": "unsupported", "urls": []}
    endpoint = "https://mocha.my/api/shares/" + match.group(1)
    safe = session if isinstance(session, resolver_transport.SafeSession) else resolver_transport.SafeSession(session)

    def read_json(address):
        response = safe.get(address, headers={**headers, "Accept": "application/json"}, timeout=15, allow_redirects=False)
        try:
            code = int(response.status_code)
            retry = _observed_retry_after(dict(response.headers or {}))
            if code in {401, 403}:
                return {}, {"status": "interactive_required", "authentication_required": True, "http_status": code}
            if code in {404, 410}:
                return {}, {"status": "broken", "http_status": code}
            if code == 429 or code >= 500:
                return {}, {"status": "rate_limited" if code == 429 else "upstream_timeout", "transient_failure": True,
                            "http_status": code, "retry_after_seconds": retry}
            if code != 200: return {}, {"status": "unresolved", "http_status": code}
            try: payload = response.json()
            except (ValueError, TypeError): return {}, {"status": "unresolved", "http_status": code}
            return (payload if isinstance(payload, dict) else {}), None
        finally: _close_quietly(response)

    payload, failure = read_json(endpoint)
    if failure: return {**failure, "urls": []}
    share = payload.get("publicShare") or payload.get("share")
    if not isinstance(share, dict): return {"status": "unresolved", "urls": []}
    if share.get("dmcaLocked") or share.get("isActive") is False or share.get("status") == "failed":
        return {"status": "broken", "urls": [], "reason": "share_unavailable"}
    if share.get("passwordProtected"):
        return {"status": "interactive_required", "password_required": True, "urls": []}
    if share.get("isFolder"):
        return {"status": "unresolved", "urls": [], "listing_complete": False, "reason": "folder_not_expanded"}
    if share.get("status") != "ready":
        return {"status": "unresolved", "urls": [], "transient_failure": True, "reason": "share_not_ready"}
    expiry = share.get("expiresAt")
    if expiry:
        try:
            if datetime.fromisoformat(str(expiry).replace("Z", "+00:00")).timestamp() <= time.time():
                return {"status": "broken", "urls": [], "expired": True}
        except (ValueError, TypeError): pass
    # Same endpoint used by Mocha's public "download manager" action. It returns
    # JSON only; the binary URL is preflighted later through the normal target flow.
    payload, failure = read_json(endpoint + "/download?format=json")
    if failure: return {**failure, "urls": []}
    candidate = payload.get("url")
    if not isinstance(candidate, str) or not _safe_public_http_url(candidate):
        return {"status": "unresolved", "urls": []}
    meta = {}
    filename = share.get("originalName")
    if isinstance(filename, str) and filename and not any(ord(c) < 32 for c in filename):
        meta["filename"] = filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    size = share.get("fileSize")
    if isinstance(size, int) and not isinstance(size, bool) and 0 < size <= 2**63-1:
        meta["content_length_hint"] = size
    return {"status": "resolved", "urls": [candidate], "target_metadata": {candidate: meta}}


_VIKINGFILE_START_HOSTS = frozenset({"vikingfile.com"})
_VIKINGFILE_ID = re.compile(r"[A-Za-z0-9]{4,64}")
_VIKINGFILE_UA = "GameSourceHub"


def _vikingfile_host(host: str) -> bool:
    host = (host or "").casefold().rstrip(".")
    return host == "vikingfile.com" or host.endswith(".vikingfile.com")


# 0.1.369 (ROMDeck GSH-ROM-20261122-89): VikingFile now hands the file out from OVH Object
# Storage: ``/d/<id>/<name>`` answers 302 to a presigned ``https://<bucket>.s3.<region>.io.
# cloud.ovh.net/<key>?response-content-disposition=…&X-Amz-Signature=…`` (48 h), observed
# from the server and the PC on 22 November 2026.
_VIKINGFILE_STORAGE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\.s3\.[a-z0-9-]{2,20}\.io\.cloud\.ovh\.net")


def _vikingfile_storage_target(url: str) -> dict[str, Any] | None:
    """Presigned OVH storage URL issued by VikingFile, with its announced file name."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").casefold().rstrip(".")
    if parsed.scheme != "https" or not _VIKINGFILE_STORAGE.fullmatch(host):
        return None
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    if not query.get("X-Amz-Signature") or not _safe_public_http_url(url):
        return None
    meta: dict[str, Any] = {"storage": "ovh_object_storage", "storage_host": host}
    disposition = query.get("response-content-disposition") or ""
    m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', disposition)
    if m:
        name = unquote(m.group(1)).strip()
        if name and not any(ord(c) < 32 for c in name) and "/" not in name and "\\" not in name:
            meta["filename"] = name[:255]
    try:
        meta["expires_seconds"] = int(query.get("X-Amz-Expires") or 0) or None
    except ValueError:
        pass
    return meta


_BUFFDRIVE_ID = re.compile(r"[A-Za-z0-9]{1,32}")
_BUFFDRIVE_FILE_HOST = re.compile(r"fs[0-9]{1,3}\.buffdrive\.xyz")


def _resolve_buffdrive(session: Any, url: str, headers: dict[str, str]) -> dict[str, Any]:
    """0.1.371 (ROMDeck GSH-ROM-20261123-92): BuffDrive (YetiShare) public share page.

    ``https://buffdrive.com/<id>`` shows one « download » button pointing to
    ``https://buffdrive.com/<id>?pt=<token>``, which answers 302 to
    ``https://fs<N>.buffdrive.xyz/<id>/<name>?download_token=…``. Observed on 23 November
    2026 with no CAPTCHA, wait or account; the file URL also answered a range request from
    another address and without cookie. Only that button is followed, and only to a file on
    an ``fs<N>.buffdrive.xyz`` host; anything else stops the flow.
    """
    try:
        parsed = urlparse(url)
    except Exception:
        return {"status": "unsupported", "urls": []}
    host = (parsed.hostname or "").casefold().rstrip(".").removeprefix("www.")
    parts = [x for x in (parsed.path or "").split("/") if x]
    if parsed.scheme != "https" or host != "buffdrive.com" or len(parts) != 1 or not _BUFFDRIVE_ID.fullmatch(parts[0]):
        return {"status": "unsupported", "urls": []}
    file_id = parts[0]
    safe = session if isinstance(session, resolver_transport.SafeSession) else resolver_transport.SafeSession(session)
    hop_headers = {"User-Agent": headers.get("User-Agent") or "GameSourceHub", "Accept": "text/html,*/*"}
    response = safe.get(url, headers=hop_headers, timeout=15, allow_redirects=False)
    try:
        code = int(response.status_code)
        text = getattr(response, "text", "") or ""
    finally:
        _close_quietly(response)
    if code in {404, 410}:
        return {"status": "broken", "urls": [], "http_status": code}
    if code != 200:
        return {"status": "unresolved", "urls": [], "http_status": code,
                **({"transient_failure": True} if code == 429 or code >= 500 else {})}
    low = text[:200000].casefold()
    if any(x in low for x in _CHALLENGE_MARKERS) or "captcha" in low:
        return {"status": "interactive_required", "urls": [], "http_status": code, "challenge": True, "reason": "captcha_page"}
    buttons = sorted(set(re.findall(r"https://(?:www\.)?buffdrive\.com/" + re.escape(file_id) + r"\?pt=[A-Za-z0-9%_.=-]{8,400}", text)))
    if len(buttons) != 1:
        return {"status": "unresolved", "urls": [], "reason": "download_button_not_found" if not buttons else "several_download_buttons"}
    response = safe.get(buttons[0], headers={**hop_headers, "Referer": url}, timeout=15, allow_redirects=False)
    try:
        code = int(response.status_code)
        location = str(dict(response.headers or {}).get("Location") or dict(response.headers or {}).get("location") or "")
    finally:
        _close_quietly(response)
    if code not in {301, 302, 303, 307, 308} or not location:
        return {"status": "unresolved", "urls": [], "http_status": code, "reason": "no_redirect_to_file"}
    target = urljoin(buttons[0], location)
    tp = urlparse(target)
    t_host = (tp.hostname or "").casefold().rstrip(".")
    t_parts = [x for x in (tp.path or "").split("/") if x]
    if tp.scheme != "https" or not _BUFFDRIVE_FILE_HOST.fullmatch(t_host) or len(t_parts) != 2 or t_parts[0] != file_id \
            or "download_token=" not in (tp.query or "") or not _safe_public_http_url(target):
        return {"status": "unresolved", "urls": [], "reason": "unexpected_redirect_host", "redirect_host": t_host[:120]}
    name = unquote(t_parts[1])
    meta: dict[str, Any] = {"redirects_followed": 1, "button_followed": True}
    if name and not any(ord(c) < 32 for c in name) and "/" not in name and "\\" not in name:
        meta["filename"] = name[:255]
    return {"status": "resolved", "urls": [target], "target_metadata": {target: meta}, "redirects_followed": 1}


def _resolve_vikingfile(session: Any, url: str, headers: dict[str, str]) -> dict[str, Any]:
    """0.1.361 (ROMDeck GSH-ROM-20261121-84): VikingFile's public share link.

    ``https://vikingfile.com/f/<id>`` answers 302 to ``/d/<id2>/<name>``, which answers
    302 to ``https://<cdn>.vikingfile.com/download/<id3>/<name>?md5=…&expires=…`` (about
    48 h, byte ranges accepted), observed on 21 November 2026 from the server with no
    cookie and no page. Only redirects are followed, each hop must stay on
    ``vikingfile.com``; a missing file redirects to a look-alike domain, which is refused
    and reported, never followed. A page (checkbox, challenge) stops the flow: nothing on
    it is pressed or answered.
    """
    try:
        parsed = urlparse(url)
    except Exception:
        return {"status": "unsupported", "urls": []}
    host = (parsed.hostname or "").casefold().rstrip(".")
    parts = [x for x in (parsed.path or "").split("/") if x]
    if parsed.scheme != "https" or host not in _VIKINGFILE_START_HOSTS or len(parts) < 2 \
            or parts[0] not in {"f", "d"} or not _VIKINGFILE_ID.fullmatch(parts[1]):
        return {"status": "unsupported", "urls": []}
    safe = session if isinstance(session, resolver_transport.SafeSession) else resolver_transport.SafeSession(session)
    # 0.1.362: the share link answers the file only to a visit without Referer. With the
    # link itself as Referer it redirects to the uploader's site (axekin.com), observed in
    # production on 21 November 2026. The client is named plainly, no browser identity.
    hop_headers = {"User-Agent": _VIKINGFILE_UA, "Accept": "*/*"}
    current = url
    hops = 0
    for _ in range(4):
        response = safe.get(current, headers=hop_headers, timeout=15, allow_redirects=False)
        try:
            code = int(response.status_code)
            resp_headers = {str(k).casefold(): str(v) for k, v in dict(response.headers or {}).items()}
            text = getattr(response, "text", "") or ""
        finally:
            _close_quietly(response)
        if code in {301, 302, 303, 307, 308} and resp_headers.get("location"):
            nxt = urljoin(current, resp_headers["location"])
            nxt_host = (urlparse(nxt).hostname or "").casefold().rstrip(".")
            hops += 1
            storage = _vikingfile_storage_target(nxt) if hops >= 2 else None
            if storage is not None:
                storage["redirects_followed"] = hops
                return {"status": "resolved", "urls": [nxt], "target_metadata": {nxt: storage}, "redirects_followed": hops}
            if not _vikingfile_host(nxt_host):
                if "vik" in nxt_host and "f" in nxt_host:
                    return {"status": "broken", "urls": [], "http_status": code, "reason": "missing_file_lookalike_redirect",
                            "redirect_host": nxt_host[:120], "redirects_followed": hops - 1}
                return {"status": "unresolved", "urls": [], "http_status": code, "reason": "unexpected_redirect_host",
                        "redirect_host": nxt_host[:120], "redirects_followed": hops - 1}
            if urlparse(nxt).path.casefold().startswith("/download/") and nxt_host != "vikingfile.com":
                if not _safe_public_http_url(nxt):
                    return {"status": "unresolved", "urls": []}
                name = unquote(urlparse(nxt).path.rsplit("/", 1)[-1])
                meta = {"redirects_followed": hops}
                if name and not any(ord(c) < 32 for c in name) and "/" not in name and "\\" not in name:
                    meta["filename"] = name[:255]
                return {"status": "resolved", "urls": [nxt], "target_metadata": {nxt: meta}, "redirects_followed": hops}
            current = nxt
            continue
        if code in {404, 410}:
            return {"status": "broken", "urls": [], "http_status": code}
        if code == 429 or code >= 500:
            return {"status": "unresolved", "urls": [], "http_status": code, "transient_failure": True,
                    "retry_after_seconds": _observed_retry_after(resp_headers)}
        low = text[:150000].casefold()
        if any(x in low for x in _CHALLENGE_MARKERS) or "checkbox" in low or code in {401, 403}:
            return {"status": "interactive_required", "urls": [], "http_status": code, "challenge": True,
                    "reason": "human_checkbox_page"}
        return {"status": "unresolved", "urls": [], "http_status": code, "reason": "no_redirect_to_file"}
    return {"status": "unresolved", "urls": [], "reason": "too_many_redirects"}


_HOSTER_FLOW_BUDGET_SECONDS = 45.0
_HOSTER_FLOW_RESOLVERS: dict[str, Any] = {
    "sendnow": hoster_flows.resolve_sendnow,
    "google_drive": hoster_flows.resolve_google_drive,
    "megaup": hoster_flows.resolve_megaup,
    "pixeldrain": hoster_flows.resolve_pixeldrain,
}


def _page_identity(value: str) -> str:
    try:
        parts = urlparse(str(value or ""))
    except Exception:
        return ""
    host = (parts.hostname or "").casefold().rstrip(".").removeprefix("www.")
    return f"{host}{parts.path.rstrip('/')}?{parts.query}" if host else ""


def _resolve_hoster_page(
    session: Any, url: str, *, user_agent: str,
    free_browser_enabled: bool | None = None, free_browser_timeout: float | None = None,
    free_browser_clicks: int | None = None,
) -> dict[str, Any]:
    hoster = download_hoster_page_type(url)
    if not hoster:
        return {"status": "unsupported", "hoster": None, "urls": []}
    cached = _hoster_cache_get(hoster, url)
    if cached is not None:
        return cached
    remaining = _hoster_circuit_remaining(hoster)
    if remaining > 0:
        return {"status": "circuit_open", "hoster": hoster, "urls": [], "retry_after_seconds": round(remaining, 1)}

    if not isinstance(session, resolver_transport.SafeSession):
        session = resolver_transport.SafeSession(session)
    adapter = HOSTER_ADAPTERS.get(hoster) or {"mode": "legacy_html", "public": True}
    headers = {"User-Agent": user_agent, "Referer": url}
    candidates: list[str] = []
    raw_meta: dict[str, Any] = {}
    final_page = ""
    static = static_hoster_download_candidate(url)
    if static:
        candidates.append(static)

    if hoster == "gofile":
        gofile = _resolve_gofile_details(session, url, headers)
        links = list(gofile.get("urls") or [])
        candidates.extend(links)
        for key in ("transient_failure", "password_required", "authentication_required", "expired",
                    "listing_complete", "listing_truncated", "pages_read", "folders_read", "error", "reason",
                    "http_status"):
            if key in gofile:
                raw_meta[key] = gofile[key]
        if gofile.get("status") in {"interactive_required", "broken"}:
            raw_meta["status"] = gofile["status"]
            if gofile["status"] == "interactive_required":
                raw_meta["interactive_required"] = True
        # v0.1.159: GoFile's CDN answers 401/HTML without the ``accountToken`` cookie,
        # so every expanded link stayed non-ready. Attach a *guest* token cookie
        # (runtime-only; the in-memory result cache keeps it at most a few minutes).
        token = _gofile_guest_token(session, headers, guest_only=True) if links else None
        if token:
            raw_meta["target_metadata"] = {
                link: {"cookies": [{"name": "accountToken", "value": token, "domain": "gofile.io", "path": "/"}]}
                for link in links if _host_matches(link, "gofile.io")
            }
    elif hoster == "mocha":
        raw_meta = _resolve_mocha(session, url, headers)
        candidates.extend(raw_meta.get("urls") or [])
    elif hoster == "rootz":
        raw_meta = _resolve_rootz(session, url, headers)
        candidates.extend(raw_meta.get("urls") or [])
    elif hoster == "vikingfile":
        raw_meta = _resolve_vikingfile(session, url, headers)
        candidates.extend(raw_meta.get("urls") or [])
    elif hoster == "buffdrive":
        raw_meta = _resolve_buffdrive(session, url, headers)
        candidates.extend(raw_meta.get("urls") or [])
    elif hoster in _HOSTER_FLOW_RESOLVERS:
        # Dedicated public flows (hoster_flows): each answers a precise ``reason`` when it
        # stops (removed file, host CAPTCHA, Cloudflare check on the download step...).
        flow = _HOSTER_FLOW_RESOLVERS[hoster](
            session, url, user_agent=user_agent, allow=_probe_target_allowed,
            deadline=time.monotonic() + resolver_transport.remaining(_HOSTER_FLOW_BUDGET_SECONDS),
        )
        if flow.get("status") in {"broken", "interactive_required"}:
            candidates = []  # the host's own answer wins over a static endpoint guess
        candidates.extend(flow.get("urls") or [])
        raw_meta.update({k: v for k, v in flow.items() if k not in {"urls"}})
        if flow.get("status") == "interactive_required":
            raw_meta["interactive_required"] = True
    elif hoster == "filekeeper":
        # v0.1.189: Hydra 4.3 XFileSharing flow (countdown + op=download2 POST).
        flow = hoster_flows.resolve_filekeeper(
            session, url, user_agent=user_agent, allow=_probe_target_allowed,
            deadline=time.monotonic() + resolver_transport.remaining(_FILEKEEPER_BUDGET_SECONDS),
        )
        candidates.extend(flow.get("urls") or [])
        for key in ("http_status", "transient_failure", "challenge", "password_required", "countdown_seconds", "error"):
            if key in flow:
                raw_meta[key] = flow[key]
        if flow.get("status") in {"interactive_required", "broken"}:
            raw_meta["status"] = flow["status"]
            if flow["status"] == "interactive_required":
                raw_meta["interactive_required"] = True
    elif hoster in {"mediafire", "fuckingfast", "workupload", "krakenfiles", "datanodes", "swiftuploads", "up4ever", "fileme", "megadb", "qiwi", "fileditch", "1fichier", "mocha"}:
        try:
            status, text, final_page = _safe_get_text(session, url, headers)
        except CloudflareChallenge as exc:
            _hoster_record(hoster, resolved=False, transient_failure=False)
            return {"hoster": hoster, "adapter_mode": adapter.get("mode"),
                    **hoster_flows.cloudflare_challenge_result(exc.status_code)}
        raw_meta["http_status"] = status
        raw_meta["transient_failure"] = status == 429 or status >= 500
        # A removed file (404/410, error redirect, visible notice) is broken, not a
        # CAPTCHA; a page restricted to the publishing site says so. A bare « captcha »
        # word in CSS or a passive Cloudflare script is no challenge (MediaFire, Send).
        signals = hoster_flows.page_signals(text, status=status, final_url=final_page or url)
        if signals["reason"]:
            raw_meta["reason"] = signals["reason"]
        if signals["removed"]:
            raw_meta["status"] = "broken"
        elif signals["referrer_required"]:
            raw_meta["status"] = "interactive_required"
            raw_meta["interactive_required"] = True
        if text:
            if signals["challenge"]:
                raw_meta["challenge"] = True
            if hoster == "mediafire":
                candidates.extend(_extract_mediafire_candidates(text))
            elif hoster == "fuckingfast":
                found = _extract_fuckingfast_candidates(text)
                if not found:
                    # v0.1.189: current pages post to /f/<id>/go (htmx) instead of
                    # embedding window.open(".../dl/..."); Hydra 4.3 reads HX-Redirect.
                    flow = hoster_flows.resolve_fuckingfast_go(
                        session, final_page or url, text, user_agent=user_agent, allow=_probe_target_allowed,
                        deadline=time.monotonic() + 25.0,
                    )
                    found = list(flow.get("urls") or [])
                    if flow.get("status") in {"interactive_required", "broken"}:
                        raw_meta["status"] = flow["status"]
                    if flow.get("transient_failure"):
                        raw_meta["transient_failure"] = True
                    if flow.get("error"):
                        raw_meta["error"] = flow["error"]
                    raw_meta["htmx_go"] = bool(found)
                candidates.extend(found)
                if candidates:
                    raw_meta.pop("challenge", None)
            candidates.extend(_extract_generic_hoster_candidates(final_page or url, text))

        # DODI's torrent mirrors frequently land on a second free-tier gate after
        # Zovo (SwiftUploads / Up-4ever / File-me). Their real .torrent URL only
        # appears after a countdown and a Free Download action. Use Chromium only
        # when the cheap HTML pass found nothing. CAPTCHA is never bypassed.
        browser_enabled = _FREE_HOSTER_BROWSER_ENABLED if free_browser_enabled is None else bool(free_browser_enabled)
        if not candidates and free_wait_hoster_type(url) and browser_enabled:
            # Static hoster pages may mention CAPTCHA in FAQs even when no challenge
            # is active. Let Chromium inspect the live DOM instead of failing early.
            raw_meta.pop("challenge", None)
            browser = FreeDownloadBrowser(
                timeout=max(1.0, min(float(free_browser_timeout or _FREE_HOSTER_BROWSER_TIMEOUT), resolver_transport.remaining(120.0))),
                click_attempts=max(1, min(int(free_browser_clicks or _FREE_HOSTER_BROWSER_CLICKS), 10)),
                user_agent=user_agent,
            )
            try:
                browser_raw = browser.resolve(url, allow_url=_safe_public_http_url)
            finally:
                browser.close()
            candidates.extend(browser_raw.get("urls") or [])
            if isinstance(browser_raw.get("target_metadata"), dict):
                raw_meta.setdefault("target_metadata", {}).update(browser_raw.get("target_metadata") or {})
            raw_meta["browser_status"] = str(browser_raw.get("status") or "unresolved")
            raw_meta["browser_clicks"] = int(browser_raw.get("clicks") or 0)
            raw_meta.update(_browser_busy_meta(browser_raw))
            if browser_raw.get("challenge") or browser_raw.get("interactive_required"):
                raw_meta["challenge"] = True
                raw_meta["interactive_required"] = True
                raw_meta["status"] = "interactive_required"

    # A landing page is never its own download (MegaUp page URLs end with the archive
    # name and used to come back as « resolved »).
    page_keys = {_page_identity(url), _page_identity(final_page)}
    candidates = [c for c in _unique_public_urls(candidates) if _page_identity(c) not in page_keys]
    if not candidates and not raw_meta.get("status") and not raw_meta.get("challenge") \
            and not raw_meta.get("transient_failure") and not raw_meta.get("reason"):
        # Nothing found on a live page: say which path the host needs (registry), e.g.
        # 1fichier's wait form or MegaDB's source-site visit run by the client.
        from app.services.hoster_registry import entry as registry_entry
        known = registry_entry(urlparse(url).hostname or "")
        if known and not known["serverResolves"]:
            raw_meta["reason"] = known["strategy"]
            if known["owner"] == "client":
                raw_meta["status"] = "client_resolution_required"
    if raw_meta.get("status") in {"interactive_required", "broken", "client_resolution_required"} and not candidates:
        status_name = str(raw_meta.get("status"))
    elif candidates:
        status_name = "resolved"
    elif raw_meta.get("challenge"):
        status_name = "interactive_required"
    else:
        status_name = str(raw_meta.get("status") or "unresolved")
    result = {
        "status": status_name, "hoster": hoster, "adapter_mode": adapter.get("mode"),
        "urls": candidates, **{k: v for k, v in raw_meta.items() if k != "status"},
    }
    transient = bool(result.get("transient_failure"))
    _hoster_record(hoster, resolved=bool(candidates), transient_failure=transient)
    if candidates:
        _hoster_cache_put(hoster, url, result)
    return result

def _container_targets(
    session: Any, urls: list[str], *, container_url: str, user_agent: str, probe: bool, deadline: float,
) -> list[dict[str, Any]]:
    """Probe container outputs and, in the same call, resolve hoster share pages.

    PearCrypt/FileCrypt usually yield hoster *landing pages* (Astral: ``mocha.my/share``)
    rather than payloads. <=0.1.151 returned them as ``resolved_not_direct`` and left
    GameDeck to chain a second resolver call it does not know it needs. The hoster
    is now resolved here (same SSRF-guarded aria2-first/resolver-second flow); ready
    payload targets are listed first so ``primary`` is directly downloadable.
    """
    targets: list[dict[str, Any]] = []
    seen: set[str] = set()
    for candidate in urls:
        if not _safe_public_http_url(candidate) or candidate in seen:
            continue
        seen.add(candidate)
        target = _target(session, candidate, container_url=container_url, user_agent=user_agent, probe=probe, deadline=deadline)
        targets.append(target)
        if not probe or target.get("aria2c_ready") or _target_cloudflare_status(target) is not None or not download_hoster_page_type(candidate):
            continue
        if time.monotonic() > deadline:
            continue  # Never confuse another required part with an optional mirror.
        raw = _resolve_hoster_page(session, candidate, user_agent=user_agent)
        target["resolution_status"] = raw.get("status")
        for key in ("listing_complete", "listing_truncated", "challenge", "interactive_required", "transient_failure", "http_status", "retry_after_seconds"):
            if key in raw: target[key] = raw[key]
        for child_url in list(raw.get("urls") or []):
            if not child_url or child_url in seen or not _safe_public_http_url(child_url):
                continue
            seen.add(child_url)
            child = _hoster_child_target(
                session, raw, child_url, container_url=candidate, user_agent=user_agent, probe=probe, deadline=deadline,
            )
            child["via_hoster_page"] = candidate
            targets.append(child)
    targets.sort(key=lambda t: 0 if t.get("aria2c_ready") else 1)
    return targets


_ANKER_HOSTS = frozenset({"ankergames.net", "www.ankergames.net"})
_ANKER_RESOLVER_FRAGMENT = re.compile(r"(?:^|&)download-resolver-(\d+)(?:$|&)", re.I)


def _ankergames_resolver_parts(url: str) -> tuple[str, str] | None:
    try:
        parsed = urlparse(str(url or "").strip())
    except Exception:
        return None
    host = (parsed.hostname or "").casefold().rstrip(".")
    if parsed.scheme not in {"http", "https"} or host not in _ANKER_HOSTS:
        return None
    fragment = str(parsed.fragment or "")
    match = _ANKER_RESOLVER_FRAGMENT.search(fragment)
    if not match:
        return None
    page = parsed._replace(fragment="").geturl()
    return page, match.group(1)


def _anker_runtime_endpoints(page_url: str, text: str, resolver_id: str) -> list[dict[str, str]]:
    """Discover the site's current download action from its own public page JavaScript.

    No fixed private endpoint is guessed: only URLs/prefixes visibly embedded in the
    page are used. This survives routine frontend endpoint renames while failing closed
    if the site stops exposing an automatable action.
    """
    raw = html.unescape(str(text or "")).replace("\\/", "/")
    candidates: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(value: str, method: str = "GET") -> None:
        value = str(value or "").strip()
        if not value:
            return
        for token in ("${id}", "${downloadId}", "${download_id}", "${fileId}", "${resolverId}", "{id}", ":id"):
            value = value.replace(token, resolver_id)
        if value.endswith(("/", "=")) and resolver_id not in value:
            value += resolver_id
        full = urljoin(page_url, value)
        try:
            parsed = urlparse(full)
        except Exception:
            return
        host = (parsed.hostname or "").casefold().rstrip(".")
        if host not in _ANKER_HOSTS or parsed.scheme not in {"http", "https"}:
            return
        low = (parsed.path + "?" + parsed.query).casefold()
        # 0.1.331 (GameDeck GD-GSH-FAMILIES): only the download action itself. A page
        # also calls /api/game/<id>/credits, whose links (cs.rin.ru) were taken as a target.
        if not any(x in low for x in ("download", "generate", "resolver")) or "credit" in low:
            return
        key = (method.upper(), full)
        if key not in seen:
            seen.add(key)
            candidates.append({"method": method.upper(), "url": full})

    # Literal or template-string fetch/axios calls.
    call_re = re.compile(r"(?P<call>fetch|axios\.(?:get|post))\(\s*([`'\"])(?P<url>.*?)(?:\2)", re.I | re.S)
    for match in call_re.finditer(raw):
        value = match.group("url")
        if any(x in value.casefold() for x in ("download", "/api/", "generate", "resolver")):
            method = "POST" if match.group("call").casefold().endswith(".post") else "GET"
            # fetch(..., {method:'POST'})
            tail = raw[match.end(): match.end() + 500]
            if match.group("call").casefold() == "fetch" and re.search(r"method\s*:\s*['\"]POST['\"]", tail, re.I):
                method = "POST"
            add(value, method)

    # Common string-concatenation form: fetch('/api/download/' + id)
    concat_re = re.compile(
        r"(?P<call>fetch|axios\.(?:get|post))\(\s*['\"](?P<prefix>[^'\"]*(?:download|api|resolver)[^'\"]*)['\"]\s*\+\s*(?:id|downloadId|download_id|fileId|resolverId)",
        re.I,
    )
    for match in concat_re.finditer(raw):
        method = "POST" if match.group("call").casefold().endswith(".post") else "GET"
        add(match.group("prefix") + resolver_id, method)

    # HTML/data attributes occasionally expose the endpoint directly.
    for match in re.finditer(r"(?:data-(?:download-)?url|data-endpoint|action)\s*=\s*['\"]([^'\"]+)['\"]", raw, re.I):
        add(match.group(1), "GET")
    return candidates[:12]


def _json_urls(value: Any) -> list[str]:
    out: list[str] = []
    stack = [value]
    while stack and len(out) < 64:
        node = stack.pop()
        if isinstance(node, dict):
            for key, val in node.items():
                if isinstance(val, (dict, list)):
                    stack.append(val)
                elif isinstance(val, str) and str(key).casefold() in {
                    "url", "downloadurl", "download_url", "link", "href", "target", "location"
                }:
                    out.append(val)
        elif isinstance(node, list):
            stack.extend(node)
    return out


def _resolve_ankergames_dynamic(session: Any, container_url: str, *, user_agent: str) -> dict[str, Any]:
    parts = _ankergames_resolver_parts(container_url)
    if not parts:
        return {"status": "unsupported", "urls": [], "challenge": False}
    page_url, resolver_id = parts
    headers = {"User-Agent": user_agent, "Referer": page_url, "Accept": "text/html,application/json,*/*"}
    try:
        status, text, final_page = _safe_get_text(session, page_url, headers)
    except CloudflareChallenge as exc:
        return {**hoster_flows.cloudflare_challenge_result(exc.status_code), "resolver_id": resolver_id}
    if not text:
        return {"status": "unresolved", "urls": [], "challenge": status in {401, 403}, "http_status": status, "resolver_id": resolver_id}

    low = text[:200000].casefold()
    page_challenge = any(token in low for token in ("captcha", "cloudflare", "just a moment", "access denied", "sign in to continue"))
    urls: list[str] = []
    # If a direct/public mirror is already embedded near the page, keep it as a
    # fallback; generic extraction is conservative and ignores artwork/social links.
    urls.extend(_extract_generic_hoster_candidates(final_page or page_url, text))
    endpoints = _anker_runtime_endpoints(final_page or page_url, text, resolver_id)
    endpoint_results: list[dict[str, Any]] = []
    for row in endpoints:
        endpoint = row["url"]
        method = row["method"]
        if not _probe_target_allowed(endpoint):
            continue
        response = None
        try:
            timeout = 20.0
            if method == "POST":
                post = getattr(session, "post", None)
                if not callable(post):
                    continue
                kwargs = {"headers": {**headers, "Accept": "application/json,text/plain,*/*"}, "timeout": timeout, "allow_redirects": False, "json": {"id": resolver_id}}
                try:
                    response = post(endpoint, impersonate="chrome", **kwargs)
                except TypeError:
                    kwargs.pop("json", None)
                    kwargs["data"] = {"id": resolver_id}
                    try:
                        response = post(endpoint, **kwargs)
                    except TypeError:
                        kwargs.pop("allow_redirects", None)
                        response = post(endpoint, **kwargs)
            else:
                get = getattr(session, "get", None)
                if not callable(get):
                    continue
                kwargs = {"headers": {**headers, "Accept": "application/json,text/plain,*/*"}, "timeout": timeout, "allow_redirects": False, "stream": True}
                try:
                    response = get(endpoint, impersonate="chrome", **kwargs)
                except TypeError:
                    try:
                        response = get(endpoint, **kwargs)
                    except TypeError:
                        # Dynamic resolver endpoints are untrusted. Fail closed rather
                        # than dropping streaming and potentially buffering a file.
                        endpoint_results.append({"method": method, "url": endpoint, "error_type": "stream_not_supported"})
                        continue
            code = int(getattr(response, "status_code", 0) or 0)
            rh = _response_headers(response)
            low_headers = {str(k).casefold(): str(v) for k, v in rh.items()}
            location = str(low_headers.get("location") or "").strip()
            body = _read_capped(response, 1_000_000)
            found: list[str] = []
            if location:
                found.append(urljoin(endpoint, location))
            stripped = body.lstrip()
            if stripped[:1] in {"{", "["}:
                try:
                    found.extend(_json_urls(json.loads(stripped)))
                except Exception:
                    pass
            for match in re.finditer(r"https?://[^\s'\"<>]+", body, re.I):
                found.append(html.unescape(match.group(0)).rstrip("),.;]"))
            ctype = low_headers.get("content-type", "").casefold()
            if ctype and "html" not in ctype and not ctype.startswith("text/") and 200 <= code < 400:
                found.append(endpoint)
            found = _unique_public_urls(found)
            urls.extend(found)
            endpoint_results.append({"method": method, "url": endpoint, "status_code": code, "urls": len(found)})
            body_low = body[:100000].casefold()
            if any(token in body_low for token in ("captcha", "cloudflare", "just a moment", "access denied", "login required")):
                page_challenge = True
            if found:
                break
        except Exception as exc:
            endpoint_results.append({"method": method, "url": endpoint, "error_type": type(exc).__name__})
        finally:
            if response is not None:
                _close_quietly(response)
    urls = _unique_public_urls(urls)
    codes = [int(r.get("status_code") or 0) for r in endpoint_results]
    if urls:
        reason = None
    elif page_challenge:
        reason = "challenge_detected"
    elif not endpoints:
        reason = "download_action_not_found"
    elif any(c == 419 for c in codes):
        # Laravel « page expired »: the site's button sends the page session token, and
        # its own code says the verification then sits on the download page. A person
        # in a browser does both; GameSourceHub does not replay the session token.
        reason = "site_session_required"
    elif codes and all(c in {401, 403} for c in codes if c):
        reason = "download_action_refused"
    elif any(r.get("error_type") for r in endpoint_results):
        reason = "download_action_unreachable"
    else:
        reason = "download_action_no_link"
    return {
        "reason": reason,
        "status": "resolved" if urls else ("interactive_required" if page_challenge or reason == "site_session_required" else "unresolved"),
        "urls": urls,
        "challenge": page_challenge,
        "http_status": status,
        "resolver_id": resolver_id,
        "endpoint_candidates": len(endpoints),
        "endpoint_results": endpoint_results,
    }


def _cached_targets_are_gone(targets: list[dict[str, Any]]) -> bool:
    """True when every probed target of a cached result answered 404/410."""
    probed = [t for t in targets if isinstance(t.get("probe"), dict) and t["probe"].get("attempted")]
    if not targets or len(probed) != len(targets):
        return False
    return all(int((t.get("probe") or {}).get("status_code") or 0) in {404, 410} for t in targets)


def _browser_busy_meta(raw: dict[str, Any] | None) -> dict[str, Any]:
    """0.1.445 review: no server browser free right now (the global browser limit or memory).
    Transient on GameSourceHub's side, never a property of the link or the hoster: the
    answer keeps its status and adds ``reason: browser_busy``, ``retryable`` and a short
    ``retry_after_seconds`` (the client may try the same method again)."""
    if not isinstance(raw, dict) or raw.get("reason") != "browser_busy":
        return {}
    from app.services.browser_slots import client_wait_seconds
    return {"reason": "browser_busy", "retryable": True,
            "retry_after_seconds": int(max(5.0, min(60.0, client_wait_seconds())))}


def _hoster_result(source: str, url: str, hoster: str, targets: list[dict[str, Any]], *, strategy: str, raw_status: str = "unresolved", raw_meta: dict[str, Any] | None = None) -> dict[str, Any]:
    ready_targets = [x for x in targets if x.get("aria2c_ready")]
    primary = ready_targets[0] if ready_targets else (targets[0] if targets else None)
    if ready_targets and len(ready_targets) < len(targets):
        # 0.1.345 (ROMDeck GSH-ROM-78, constat 1): the file first; a share page kept
        # next to it (Pixeldrain /u/…) is a non-downloadable fallback, never a file.
        targets = ready_targets + [dict(x, targetRole="fallback_page", downloadable=False) for x in targets if not x.get("aria2c_ready")]
        for x in ready_targets:
            x.setdefault("targetRole", "file")
    result: dict[str, Any] = {
        "schema": SCHEMA, "source": source or None, "resolver": "hoster", "hoster": hoster,
        "strategy": strategy,
        "status": "ready" if ready_targets else (raw_status if raw_status not in {"resolved", "unresolved"} else "resolved_not_direct" if targets else raw_status),
        "container_url": url, "download_ready": bool(ready_targets),
        "targets": targets, "target_count": len(targets),
        "ready_target_count": len(ready_targets),
        "all_targets_ready": bool(targets and len(ready_targets) == len(targets)),
    }
    if raw_meta:
        for key in ("challenge", "http_status", "retry_after_seconds", "reason", "cache_hit", "interactive_required", "password_required", "authentication_required", "expired", "transient_failure", "listing_complete", "listing_truncated", "pages_read", "folders_read") :
            if raw_meta.get(key) is not None:
                result[key] = raw_meta.get(key)
    if primary:
        for key in ("final_url", "filename", "headers", "cookies", "expires_at", "aria2c_ready", "download_engine", "aria2c", "download_request"):
            result[key] = primary.get(key)
    return result


def _target_cloudflare_status(target: dict[str, Any]) -> int | None:
    for key in ("probe", "payload_sample"):
        evidence = target.get(key)
        if isinstance(evidence, dict) and evidence.get("reason") == UPSTREAM_CLOUDFLARE_CHALLENGE:
            return int(evidence.get("status_code") or 0)
    return None


def _target_runtime_state(target: dict[str, Any]) -> str:
    if any(target.get(k) for k in ('challenge', 'interactive_required', 'password_required', 'authentication_required')):
        return 'interactive'
    sample = target.get("payload_sample") if isinstance(target.get("payload_sample"), dict) else {}
    probe = target.get("probe") if isinstance(target.get("probe"), dict) else {}
    if sample.get("challenge") or _target_cloudflare_status(target) is not None:
        return "interactive"
    if target.get("aria2c_ready"):
        return "ready"
    status = int(sample.get("status_code") or probe.get("status_code") or 0)
    if status in {404, 410} or probe.get("reason") == "link_expired":
        return "broken"
    # A host's share page probed as a payload is HTML by nature: that says nothing about
    # the file behind it (a live MegaDB page was reported « link unavailable »).
    if download_hoster_page_type(str(target.get("final_url") or target.get("url") or "")):
        return "resolver"
    if sample.get("attempted") and (sample.get("looks_html") or sample.get("looks_json_error")):
        return "broken"
    return "resolver"


def _decorate_runtime_result(result: dict[str, Any]) -> dict[str, Any]:
    targets = [x for x in (result.get("targets") or []) if isinstance(x, dict)]
    for target in targets:
        for key in ("listing_truncated", "challenge", "interactive_required", "password_required", "authentication_required", "transient_failure"):
            if target.get(key): result[key] = True
        if target.get("listing_complete") is False: result["listing_complete"] = False
        if target.get("http_status") in {429, 503, 504}: result["http_status"] = target["http_status"]
        target["download_readiness"] = _target_runtime_state(target)
        cloudflare_status = _target_cloudflare_status(target)
        if cloudflare_status is not None:
            target.pop("aria2c", None)
            target.pop("download_request", None)
            if target.get("targetRole") != "fallback_page":
                result.update(challenge=True, reason=UPSTREAM_CLOUDFLARE_CHALLENGE, http_status=cloudflare_status)
    # A rejected Visit redirect is not evidence of a CAPTCHA. Retain an actual
    # detected challenge, but never suggest browser input can authorize a host.
    rejected = (result.get('resolver') == 'zovo' and not targets
        and result.get('browser_public_step_result') in {'destination_not_allowed','invalid_destination'}
        and result.get('browser_status') not in {'not_found','expired','link_expired'}
        and not any(result.get(k) for k in ('challenge','password_required','authentication_required')))
    # 0.1.403: a relay that leads to a site GameSourceHub does not follow (an ad link
    # shortener, a store page, a paste of mirrors) is not a refused link: in a browser the
    # person reaches the file. GameSourceHub still never follows that destination itself;
    # it says which site it is and that a person has to open the original link.
    person_host = result.get('browser_public_step_destination_host') if rejected else None
    if rejected and person_host:
        result.update(status='interactive_required', interactive_required=True, resolverReason='destination_needs_person',
                      download_ready=False, all_targets_ready=False, aria2c_ready=False,
                      personRoute={'contractVersion': 1, 'kind': 'open_original_link', 'destinationHost': person_host,
                                   'followedByGameSourceHub': False, 'humanChallengeApplicable': False})
        rejected = False
    elif rejected:
        result.update(status='destination_rejected', interactive_required=False,
                      download_ready=False, all_targets_ready=False, aria2c_ready=False)
    elif (result.get('resolver') == 'zovo' and targets and not result.get('download_ready')
          and all(t.get('download_readiness') == 'resolver' for t in targets)
          and not any(result.get(k) or any(t.get(k) for t in targets)
                      for k in ('challenge', 'password_required', 'authentication_required', 'transient_failure'))):
        # The relay led to an allowed host page GameSourceHub could not turn into a file (no
        # flow for that host, or its free flow showed no link): that page is public and was
        # reached through the public Visit step, so a person can continue there in a browser.
        page = next((str(t.get('container_url') or t.get('url') or '') for t in targets
                     if _safe_public_http_url(str(t.get('container_url') or t.get('url') or ''))
                     and not is_zovo(str(t.get('container_url') or t.get('url') or ''))), '')
        page_host = (urlparse(page).hostname or '').casefold() if page else ''
        if page_host:
            result.update(status='interactive_required', interactive_required=True,
                          resolverReason='destination_needs_person', download_ready=False,
                          all_targets_ready=False, aria2c_ready=False,
                          personRoute={'contractVersion': 1, 'kind': 'open_destination_page',
                                       'destinationHost': page_host, 'destinationUrl': page,
                                       'followedByGameSourceHub': True, 'humanChallengeApplicable': False})
    status = str(result.get('status') or '').casefold()
    interaction = (any(result.get(k) for k in ('challenge', 'interactive_required', 'password_required', 'authentication_required'))
        or status in {'browser_required', 'captcha_required', 'interactive_required', 'login_required'}
        or any(t.get('download_readiness') == 'interactive' and t.get('targetRole') != 'fallback_page' for t in targets))
    if interaction:
        state = 'interactive'
    elif result.get("download_ready") or any(t.get("download_readiness") == "ready" for t in targets):
        state = "ready"
    else:
        status = str(result.get("status") or "").casefold()
        if bool(result.get("challenge") or result.get("interactive_required") or result.get("password_required") or result.get("authentication_required")) or status in {
            "browser_required", "captcha_required", "interactive_required", "login_required"
        }:
            state = "interactive"
        elif status in {"broken", "not_found", "deleted", "expired", "link_expired"}:
            state = "broken"
        elif targets and all(t.get("download_readiness") == "broken" for t in targets):
            state = "broken"
        elif int(result.get("http_status") or 0) in {404, 410} and not targets:
            state = "broken"
        else:
            state = "interactive" if any(t.get("download_readiness") == "interactive" for t in targets) else "resolver"
    if result.get("listing_truncated") or result.get("listing_complete") is False:
        state = "resolver"
        result["download_ready"] = False
        result["all_targets_ready"] = False
        result["status"] = "incomplete_listing"
    if state in {'interactive', 'resolver'} and (interaction or result.get('status') == 'incomplete_listing'):
        result.update(download_ready=False, all_targets_ready=False, ready_target_count=0, aria2c_ready=False)
        for blocked in [result, *targets]:
            blocked.pop('aria2c', None)
            blocked.pop('download_request', None)
            blocked['download_engine'] = None
        for target in targets:
            target['aria2c_ready'] = False
            target['download_readiness'] = 'interactive' if interaction else 'resolver'
    if state == 'interactive' and str(result.get('status') or '').casefold() not in {'browser_required', 'captcha_required', 'login_required'}:
        result['status'] = 'interactive_required'
    result["contract_version"] = 2
    result["download_readiness"] = state
    status = str(result.get('status') or '').casefold()
    observed_statuses = [int((t.get('payload_sample') or {}).get('status_code') or (t.get('probe') or {}).get('status_code') or 0) for t in targets]
    http = int(result.get('http_status') or 0)
    if http not in {408,429,502,503,504}:
        http = next((n for n in observed_statuses if n in {408,429,502,503,504}), http)
    busy = result.get('reason') == 'browser_busy' and state != 'ready'
    transient = busy or result.get('transient_failure') or any((t.get('probe') or {}).get('reason') in {'head_failed','probe_budget_exhausted'} or (t.get('payload_sample') or {}).get('reason') in {'sample_failed','probe_budget_exhausted'} for t in targets)
    code = ('destination_not_allowed' if rejected else 'incomplete_listing' if status == 'incomplete_listing' else 'ready' if state == 'ready' else 'interactive_required' if state == 'interactive'
            else 'link_expired' if state == 'broken' else 'rate_limited' if http == 429 or status == 'rate_limited'
            else 'upstream_timeout' if http in {408, 502, 503, 504} or 'timeout' in status or status == 'circuit_open' or transient
            else 'unsupported_resolver')
    result['code'] = code
    result['message'] = {'destination_not_allowed': 'La destination du relais n’est pas prise en charge ou a été refusée. Choisir une autre méthode.', 'ready': 'Lien prêt.', 'interactive_required': 'Une action dans le navigateur est nécessaire.',
        'link_expired': 'Lien absent ou expiré.', 'rate_limited': 'Hébergeur temporairement limité.',
        'upstream_timeout': 'Hébergeur temporairement indisponible.',
        'incomplete_listing': 'La liste des fichiers est incomplète ; ne pas lancer une installation partielle.',
        'unsupported_resolver': 'Résolution automatique indisponible pour ce lien.'}[code]
    if busy and code == 'upstream_timeout':
        result['message'] = 'Navigateur du serveur occupé : réessayer dans quelques secondes.'
    result['retryable'] = code in {'rate_limited', 'upstream_timeout', 'incomplete_listing'}
    from app.services.download_contract import retry_delay
    delay = retry_delay(result)
    if delay is None:
        for target in targets:
            delay = retry_delay(target.get("payload_sample") or {})
            if delay is None: delay = retry_delay(target.get("probe") or {})
            if delay is not None: break
    result['retry_after'] = delay if result['retryable'] else None
    if rejected:
        result.pop('aria2c', None); result.pop('download_request', None)
        result['download_engine'] = None
    result['requiresInteraction'] = state == 'interactive'
    reason = None
    if state == 'interactive':
        reason = ('authentication_required' if result.get('authentication_required') else
                  'password_required' if result.get('password_required') else
                  'challenge_detected' if result.get('challenge') else
                  'browser_disabled' if result.get('browser_enabled') is False else
                  'destination_needs_person' if result.get('resolverReason') == 'destination_needs_person' else
                  'destination_not_exposed' if result.get('resolver') == 'zovo' and result.get('browser_status') == 'interactive_required' else
                  'browser_action_required')
    if result.get('resolverReason') == 'destination_needs_person' and isinstance(result.get('personRoute'), dict):
        if result['personRoute'].get('kind') == 'open_destination_page':
            result['message'] = ('GameSourceHub a atteint la page de l’hébergeur ('
                                 + str(result['personRoute'].get('destinationHost'))
                                 + ') sans en tirer le fichier : continuer sur cette page dans un navigateur.')
        else:
            result['message'] = ('Ce relais mène à un site que GameSourceHub ne suit pas ('
                                 + str(result['personRoute'].get('destinationHost') or 'site inconnu')
                                 + ') : le lien peut fonctionner, à ouvrir dans un navigateur.')
    result['interaction'] = {'required': state == 'interactive', 'reason': reason,
        'browserHandoffSupported': False, 'sessionTransferSupported': False}
    result['notReady'] = _not_ready(result, state, reason)
    if result['notReady']:
        _attach_human_step(result)
    result['resolutionObservation'] = {'checkedAt': datetime.now(timezone.utc).isoformat(),
        'scope': 'current_attempt', 'downloadReadiness': state, 'persistentAvailability': False}
    result['alternativeRecommended'] = state != 'ready'
    result['final_transport'] = 'unknown'
    if state == 'ready':
        urls = [str(t.get('final_url') or t.get('url') or '') for t in targets if t.get('download_readiness') == 'ready'] or [str(result.get('final_url') or '')]
        transports = {'torrent' if u.startswith('magnet:') or u.split('?',1)[0].lower().endswith('.torrent') else 'https' if u.startswith('https:') else 'http' if u.startswith('http:') else 'unknown' for u in urls}
        result['final_transport'] = next(iter(transports)) if len(transports) == 1 else 'unknown' 
    return result


def _attach_human_step(result: dict[str, Any]) -> None:
    """0.1.341 (GameDeck GD-GSH-WAW-20261117): a verdict that is not ready also fills the
    top-level ``reason`` (when the resolver left it empty) and ``humanStep`` with the host
    policy and the observed route, so a client reading those fields gets the same answer
    as ``notReady``. Existing values are never overwritten."""
    not_ready = result.get('notReady') or {}
    if not result.get('reason'):
        result['reason'] = not_ready.get('reason')
    if result.get('humanStep'):
        return
    url = str(result.get('container_url') or result.get('url') or result.get('input_url') or '')
    host = (urlparse(url).hostname or '').casefold() if url.startswith(('http://', 'https://')) else ''
    from app.services.hoster_registry import entry, human_route
    from app.services.release_automation import _HUMAN_POLICY_OWNERS, human_step
    known = entry(host) if host else None
    if not known and not not_ready.get('humanStep'):
        return
    strategy = known['strategy'] if known else None
    step = human_step({'level': 'interactive_likely', 'reason': strategy or 'recently_interactive'},
                      policy_human=bool(known and known['owner'] in _HUMAN_POLICY_OWNERS), strategy=strategy)
    if not_ready.get('humanStep') and not step.get('expected'):
        step.update(expected=True, basis='current_attempt', kind=step.get('kind') or 'observed_interaction')
    route = human_route(host) if host else None
    if route:
        step['route'] = route
    from app.services.hoster_registry import person_route_unsafe
    unsafe = person_route_unsafe(host) if host else None
    if unsafe:
        step.update(lastResort=True, personRouteSafe=False, personRouteRisk=unsafe, companionDeviceSuggested=False)
    step['scope'] = 'current_attempt'
    person = result.get('personRoute')
    if isinstance(person, dict):
        # 0.1.403: the step is the person's own browser on the original link; the
        # GameSourceHub challenge session stays on the relay and has nothing to show.
        step.update(destinationHost=person.get('destinationHost'), humanChallengeApplicable=False,
                    personAction=person.get('kind') or 'open_original_link')
        if person.get('destinationUrl'):
            step['destinationUrl'] = person['destinationUrl']
    result['humanStep'] = step


# 0.1.331 (GameDeck GD-GSH-FAMILIES): every verdict that is not « ready » says why, in a
# reviewed code and a French label, also when no person is required.
_NOT_READY_LABELS = {
    'site_session_required': 'Le site demande d’utiliser sa propre page dans un navigateur ; la page de téléchargement porte une vérification.',
    'download_action_not_found': 'La page ne présente plus d’action de téléchargement reconnue.',
    'download_action_refused': 'Le site a refusé la demande de téléchargement.',
    'download_action_unreachable': 'L’action de téléchargement du site n’a pas répondu.',
    'download_action_no_link': 'Le site a répondu sans fournir de lien de téléchargement.',
    'page_unreachable': 'La page de la source n’a pas pu être lue.',
    'no_direct_target': 'Un lien a été trouvé, mais aucun fichier directement téléchargeable.',
    'folder_not_expanded': 'Le dossier partagé n’a pas pu être listé entièrement.',
    'share_not_ready': 'Le partage n’est pas encore prêt chez l’hébergeur.',
    'cloud_mail_public_listing_requires_browser': 'La liste des fichiers ne s’obtient que dans un navigateur.',
    'client_resolution_required': 'Cette méthode est résolue par le client.',
    'link_unavailable': 'Lien absent ou expiré.',
    'rate_limited': 'Hébergeur temporairement limité.',
    'upstream_timeout': 'Hébergeur temporairement indisponible.',
    'incomplete_listing': 'La liste des fichiers est incomplète.',
    'destination_not_allowed': 'La destination n’est pas prise en charge.',
    'destination_needs_person': 'Ce relais mène à un site que GameSourceHub ne suit pas : ouvrir le lien dans un navigateur.',
    'no_automatic_result': 'La résolution automatique n’a rien obtenu pour ce lien.',
    'browser_busy': 'Navigateur du serveur occupé : réessayer dans quelques secondes.',
}
_INTERACTION_LABELS = {
    'authentication_required': 'Une connexion au site est requise.',
    'password_required': 'Un mot de passe est requis pour ce lien.',
    'challenge_detected': 'Le site présente une protection qui nécessite une intervention.',
    'browser_disabled': 'Le navigateur automatique est désactivé côté GameSourceHub.',
    'destination_not_exposed': 'Le navigateur automatique n’a pas obtenu le lien final.',
    'browser_action_required': 'Une étape navigateur reste à faire pour cette méthode.',
}


def _not_ready(result: dict[str, Any], state: str, interaction_reason: str | None) -> dict[str, Any] | None:
    if state == 'ready':
        return None
    code = str(result.get('code') or '')
    status = str(result.get('status') or '').casefold()
    specific = result.get('resolverReason') or result.get('reason')
    if specific not in _NOT_READY_LABELS:
        specific = None
    if specific:
        reason = specific
    elif state == 'interactive':
        reason = interaction_reason or 'browser_action_required'
    elif code in {'rate_limited', 'upstream_timeout', 'incomplete_listing', 'destination_not_allowed'}:
        reason = code
    elif state == 'broken':
        reason = 'link_unavailable'
    elif status == 'client_resolution_required':
        reason = 'client_resolution_required'
    elif status == 'resolved_not_direct':
        reason = 'no_direct_target'
    elif not result.get('targets') and int(result.get('http_status') or 0) >= 400:
        reason = 'page_unreachable'
    else:
        reason = 'no_automatic_result'
    label = _NOT_READY_LABELS.get(reason) or _INTERACTION_LABELS.get(reason) or _NOT_READY_LABELS['no_automatic_result']
    return {'contractVersion': 1, 'reason': reason, 'label': label, 'humanStep': state == 'interactive',
            'retryable': bool(result.get('retryable')), 'scope': 'current_attempt'}


def _attach_runtime_download_options(result: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Describe resolver targets with the same multipart/mirror contract as catalog.json."""
    runtime_uris: list[DownloadURI] = []
    unique_targets = []; seen_target_ids = set(); duplicate_targets = 0
    package_type = normalize_package_type(payload.get("package_type") or payload.get("content_type"))
    for target in [x for x in (result.get("targets") or []) if isinstance(x, dict)]:
        final_url = str(target.get("final_url") or target.get("url") or "").strip()
        if not final_url:
            continue
        uri = DownloadURI(
            url=final_url,
            kind=infer_uri_kind(final_url),
            label=str(target.get("label") or target.get("filename") or "") or None,
            size_bytes=target.get("content_length"),
            host=target.get("host") or urlparse(final_url).hostname,
            filename=target.get("filename") or infer_filename_from_url(final_url),
            package_type=package_type,
            requires_existing_game=payload.get("requires_existing_game"),
            install_mode=payload.get("install_mode"),
            target_version=payload.get("target_version"),
            requires_version=payload.get("requires_version"),
            aria2c_ready=True if target.get("aria2c_ready") is True else None,
        )
        apply_download_readiness(uri)
        uri.classify_package(
            item_title=str(payload.get("title") or "") or None,
            explicit_type=package_type if package_type != "unknown" else None,
        )
        from app.services.download_contract import apply_file_evidence
        apply_file_evidence(uri, title=payload.get('title'))
        from app.catalog import _download_uri_identity
        uri_id = _download_uri_identity(uri)
        if uri_id in seen_target_ids:
            duplicate_targets += 1
            continue
        seen_target_ids.add(uri_id)
        unique_targets.append(target)
        target["uri_id"] = uri_id
        target['role'] = uri._contract_role
        target['package_type'] = uri.package_type
        target['requires_existing_game'] = uri.requires_existing_game
        if uri.filename and not target.get("filename"): target["filename"] = uri.filename
        runtime_uris.append(uri)
    if runtime_uris:
        result['targets'] = unique_targets
        result['duplicateTargetEntriesRemoved'] = duplicate_targets
        result["download_options"] = build_download_options(runtime_uris, title=payload.get('title'))
        result["download_options"]["runtime_targets"] = True
        from app.services.download_contract import annotate_options
        annotate_options(result['download_options'], [t for t in result.get('targets') or [] if isinstance(t,dict)], title=payload.get('title'))
        if result.get('requiresInteraction') or result.get('code') == 'incomplete_listing':
            result['download_options']['best_option_id'] = None
            for option in result['download_options']['options']:
                option.update(readiness='interactive' if result.get('requiresInteraction') else 'unavailable', defaultSelected=False)
                if result.get('code') == 'incomplete_listing': option['completeness'] = 'partial'
    return result


def _zovo_allowed_url(url: str, allowed_hosts: set[str]) -> bool:
    if not _safe_public_http_url(url) or not _probe_target_allowed(url):
        return False
    return zovo_destination_allowed(
        url,
        allowed_hosts,
        extra_predicate=lambda candidate: bool(is_filecrypt(candidate) or is_multiup(candidate) or download_hoster_page_type(candidate)),
    )


_RUNTIME_RESOLUTION_BUDGET_SECONDS = 80.0  # GameDeck waits 90 s for /resolve
_FREE_BROWSER_MIN_SECONDS = 10.0
_PROBE_MARGIN_SECONDS = 8.0


def _free_browser_budget(configured: Any, budget_deadline: float | None) -> tuple[bool | None, float | None]:
    """Clamp the free-hoster browser to what is left of the resolve request."""
    if budget_deadline is None:
        return None, configured
    remaining = budget_deadline - time.monotonic() - _PROBE_MARGIN_SECONDS
    if remaining < _FREE_BROWSER_MIN_SECONDS:
        return False, None
    try:
        wanted = float(configured or _FREE_HOSTER_BROWSER_TIMEOUT)
    except (TypeError, ValueError):
        wanted = _FREE_HOSTER_BROWSER_TIMEOUT
    return None, max(_FREE_BROWSER_MIN_SECONDS, min(wanted, remaining))


def _zovo_candidate_targets(
    session: Any, candidate: str, *, container_url: str, title: str | None,
    probe: bool, deadline: float, config: dict[str, Any] | None = None,
    budget_deadline: float | None = None,
) -> list[dict[str, Any]]:
    """Resolve a Zovo destination through the existing safe FileCrypt/hoster stack."""
    if is_multiup(candidate):
        raw = resolve_multiup(candidate, session=session, user_agent=_DEFAULT_UA,
                              url_allowed=lambda u: _safe_public_http_url(u) and _probe_target_allowed(u))
        if raw.get("urls"):
            return _container_targets(session, [str(x) for x in raw["urls"]], container_url=candidate,
                                      user_agent=_DEFAULT_UA, probe=probe, deadline=deadline)
        return [_target(session, candidate, container_url=container_url, user_agent=_DEFAULT_UA, probe=probe, deadline=deadline)]
    if is_filecrypt(candidate):
        raw = resolve_filecrypt(
            candidate,
            session=session,
            decrypt_endpoint="https://filecrypt.czrsd.com/upload-dlc",
            container_name=title,
            referrer=container_url,
        )
        if raw.get("urls"):
            return _container_targets(
                session, [str(x) for x in raw.get("urls") or []], container_url=candidate,
                user_agent=_DEFAULT_UA, probe=probe, deadline=deadline,
            )
        # Keep the FileCrypt page visible as a non-ready target when decrypt failed;
        # GameDeck/admin then gets an explicit resolver verdict instead of a fake READY.
        return [_target(session, candidate, container_url=container_url, user_agent=_DEFAULT_UA, probe=probe, deadline=deadline)]

    hoster = download_hoster_page_type(candidate)
    if hoster:
        first_urls: list[str] = []
        static = static_hoster_download_candidate(candidate)
        if static:
            first_urls.append(static)
        if candidate not in first_urls:
            first_urls.append(candidate)
        targets = [
            _target(session, value, container_url=candidate, user_agent=_DEFAULT_UA, probe=probe, deadline=deadline)
            for value in first_urls if _safe_public_http_url(value)
        ]
        if any(x.get("aria2c_ready") for x in targets):
            return targets
        budget_off, browser_timeout = _free_browser_budget((config or {}).get("free_hoster_browser_timeout"), budget_deadline)
        enabled = (config or {}).get("free_hoster_browser_enabled")
        raw = _resolve_hoster_page(
            session, candidate, user_agent=_DEFAULT_UA,
            free_browser_enabled=(False if budget_off is False else enabled),
            free_browser_timeout=browser_timeout,
            free_browser_clicks=(config or {}).get("free_hoster_browser_clicks"),
        )
        seen = {str(x.get("final_url") or "") for x in targets}
        for child in raw.get("urls") or []:
            child = str(child or "").strip()
            if not child or child in seen or not _safe_public_http_url(child):
                continue
            seen.add(child)
            targets.append(_hoster_child_target(
                session, raw, child, container_url=candidate, user_agent=_DEFAULT_UA,
                probe=probe, deadline=deadline,
            ))
        return targets

    return [_target(session, candidate, container_url=container_url, user_agent=_DEFAULT_UA, probe=probe, deadline=deadline)]


def _open_session(opened: list[Any]) -> Any:
    session = resolver_transport.SafeSession(curl_requests.Session())
    opened.append(session)
    return session


def resolve_download(payload: dict[str, Any]) -> dict[str, Any]:
    """Resolve one container/hoster/payload URL for GameDeck (see ``capabilities``).

    Every HTTP session opened for the request is closed afterwards: curl sessions own
    native handles, and the endpoint can be called thousands of times by GameDeck.
    """
    from app.services import link_health
    url=str(payload.get('url') or payload.get('container_url') or '').strip()
    if not link_health.RECHECK.get() and link_health.blocked([url]):
        return {'schema':SCHEMA,'status':'known_unusable','code':'known_unusable_link',
            'download_ready':False,'aria2c_ready':False,'targets':[],'target_count':0,
            'requiresInteraction':False,'retryable':False,'message':'Ce lien a été retiré après un échec confirmé. Choisir une autre méthode.'}
    opened: list[Any] = []
    token = resolver_transport.DEADLINE.set(time.monotonic() + _RUNTIME_RESOLUTION_BUDGET_SECONDS)
    try:
        try:
            raw = _resolve_download(payload, opened)
        except (TimeoutError, OSError, RequestException, getattr(curl_requests, "RequestsError", RequestException)) as exc:
            raw = {"schema": SCHEMA, "status": "upstream_timeout", "download_ready": False,
                   "targets": [], "target_count": 0, "ready_target_count": 0, "all_targets_ready": False,
                   "error_type": type(exc).__name__, "transient_failure": True}
        result = _decorate_runtime_result(raw)
        from app.services.link_health import observe_resolver
        observe_resolver(url, result, str(payload.get('source') or ''))
        if result.get('download_ready') and result.get('filename'):
            # 0.1.371 (GSH-ROM-92): the hoster's file name, kept for Title ID/version.
            try:
                from app.services.observed_files import record as record_filename
                record_filename(url, result.get('filename'), source=str(payload.get('source') or ''))
            except Exception:
                pass
        try:
            from app.services.resolution_outlook import record as record_outlook
            record_outlook(url, result)
        except Exception:
            pass
        result=_attach_runtime_download_options(result, payload)
        from app.services.link_health import safe_result
        return safe_result(url, result)
    finally:
        for session in opened:
            _close_quietly(session)
        resolver_transport.DEADLINE.reset(token)


def _resolve_download(payload: dict[str, Any], opened: list[Any]) -> dict[str, Any]:
    requested_source = str(payload.get("source") or "").strip().casefold()
    # Legacy callers of the PearCrypt/FileCrypt resolver omit « source » (astralgames).
    source = requested_source or "astralgames"
    url = str(payload.get("url") or payload.get("container_url") or "").strip()
    title = str(payload.get("title") or "").strip() or None
    if not isinstance(payload.get("probe", True), bool):
        raise ValueError("probe doit être un booléen")
    probe = payload.get("probe", True)
    mode = str(payload.get("mode") or payload.get("resolver") or "").strip().casefold()

    # 0.1.407: sources resolve their own links through their extension (ROMSFUN first, as before).
    early = source_packages.click_resolver('early', mode, url)
    if early is not None:
        return early.resolve(payload, opened)

    # Community source share pages are resolved only after the client chooses one.
    if mode == 'browser':
        from app.services.community_resolution import browser_result, resolve_browser_share
        try:
            # A public cloud.mail.ru share is listed for any source; others stay a browser step.
            return resolve_browser_share(payload, opened, source=source, url=url)
        except Exception:
            return browser_result(source, url)
    late = source_packages.click_resolver('after_browser', mode, url)
    if late is not None:
        return late.resolve(payload, opened)
    if mode == 'appnetica' or ((urlparse(url).hostname or '').casefold()=='appnetica.com' and urlparse(url).path.startswith('/file/')):
        from app.services.community_resolution import resolve_appnetica
        return resolve_appnetica(payload,opened)
    from app.services.community_resolution import cloud_mail_weblink
    if mode not in {"aria2", "aria2c", "probe", "direct"} and cloud_mail_weblink(url):
        # Public cloud.mail.ru share: its own public listing API, any source (hoster registry).
        from app.services.community_resolution import resolve_browser_share
        return resolve_browser_share(payload, opened, source=source, url=url)

    if mode == "fitgirl_paste" or (urlparse(url).hostname or "").casefold() == "paste.fitgirl-repacks.site":
        if not _safe_public_http_url(url) or (urlparse(url).hostname or "").casefold() != "paste.fitgirl-repacks.site":
            raise ValueError("URL FitGirl paste non sûre")
        return {"schema": SCHEMA, "source": source, "resolver": "fitgirl_paste",
                "status": "browser_required", "interactive_required": True, "download_ready": False,
                "targets": [], "target_count": 0, "ready_target_count": 0, "all_targets_ready": False,
                "reason": "client_side_encrypted_paste"}

    # Generic transport probe for GameDeck/admin callers. This never invokes a site
    # bypass: it only answers whether aria2 can consume the public URL as a payload.
    if mode in {"aria2", "aria2c", "probe", "direct"}:
        if not _safe_public_http_url(url):
            raise ValueError("URL aria2 non sûre")
        session = _open_session(opened)
        referrer = _clean_header_value(payload.get("referrer") or payload.get("page_url"), url, limit=2048)
        if not _safe_public_http_url(referrer):
            referrer = url
        target = _target(
            session, url, container_url=referrer,
            user_agent=_clean_header_value(payload.get("user_agent"), _DEFAULT_UA),
            probe=probe, deadline=time.monotonic() + _PROBE_BUDGET_SECONDS,
        )
        result: dict[str, Any] = {
            "schema": SCHEMA, "source": source, "resolver": "aria2",
            "strategy": "aria2_probe", "container_url": url,
            "status": "ready" if target.get("aria2c_ready") else "not_ready",
            "download_ready": bool(target.get("aria2c_ready")),
            "targets": [target], "target_count": 1,
            "ready_target_count": 1 if target.get("aria2c_ready") else 0,
            "all_targets_ready": bool(target.get("aria2c_ready")),
        }
        for key in ("final_url", "filename", "headers", "cookies", "expires_at", "aria2c_ready", "download_engine", "aria2c", "download_request"):
            result[key] = target.get(key)
        return result

    # DODI publishes Zovo shortlinks instead of payload URLs. Resolve them only at
    # install time. GameSourceHub never accepts arbitrary Zovo ad destinations: the
    # DOM is inspected after the countdown and only a public allowlisted host / known
    # hoster / FileCrypt endpoint can enter the normal resolver chain.
    if is_zovo(url):
        if source not in {"dodi", ""}:
            raise ValueError("Les shortlinks Zovo sont réservés à la source DODI")
        config = source_packages.effective_config("dodi")
        allowed_hosts = parse_allowed_hosts(config.get("zovo_allowed_hosts"))
        session = _open_session(opened)
        deadline = time.monotonic() + _PROBE_BUDGET_SECONDS
        budget_deadline = time.monotonic() + _RUNTIME_RESOLUTION_BUDGET_SECONDS
        candidate_urls: list[str] = []
        raw_status = "unresolved"
        raw_meta: dict[str, Any] = {}

        # Cheap/safe first pass: if Zovo ever changes to a standard HTTP redirect we
        # resolve without Chromium. Never follow the Location until it passed the same
        # allowlist + public-DNS checks as the browser path.
        try:
            response = session.get(url, headers={"User-Agent": _DEFAULT_UA}, timeout=12, allow_redirects=False)
            location = str((getattr(response, "headers", {}) or {}).get("Location") or "").strip()
            if location:
                location = urljoin(url, location)
                if _zovo_allowed_url(location, allowed_hosts):
                    candidate_urls.append(location)
                    raw_status = "resolved_http_redirect"
        except Exception as exc:
            raw_meta["http_error_type"] = type(exc).__name__

        if not candidate_urls:
            if not bool(config.get("zovo_browser_enabled", True)):
                return {
                    "schema": SCHEMA, "source": "dodi", "resolver": "zovo",
                    "strategy": "safe_dom_shortlink_resolution", "status": "interactive_required",
                    "container_url": url, "download_ready": False, "targets": [],
                    "target_count": 0, "ready_target_count": 0, "all_targets_ready": False,
                    "interactive_required": True, "browser_enabled": False,
                }
            step_diagnostic={'status':'not_attempted','httpStatus':None}
            def public_step(step):
                try:
                    budget=resolver_transport.remaining(6)
                except TimeoutError:
                    step_diagnostic.update(status='timeout',httpStatus=None)
                    raise
                return follow_public_visit(session,url,step,lambda value:_zovo_allowed_url(value,allowed_hosts),
                                           user_agent=_DEFAULT_UA,timeout=budget,diagnostic=step_diagnostic)
            browser = ZovoBrowser(
                timeout=max(1.0, min(float(config.get("zovo_browser_timeout") or 18), resolver_transport.remaining(60.0))),
                click_attempts=max(1, min(int(config.get("zovo_click_attempts") or 4), 8)),
                public_step=public_step,
                user_agent=_DEFAULT_UA,
            )
            try:
                raw = browser.resolve(url, allow_url=lambda value: _zovo_allowed_url(value, allowed_hosts))
            finally:
                browser.close()
            candidate_urls = [str(x) for x in (raw.get("urls") or []) if _zovo_allowed_url(str(x), allowed_hosts)]
            raw_status = str(raw.get("status") or "unresolved")
            raw_meta.update({
                "browser_status": raw_status,
                "browser_public_steps": min(8,max(0,int(raw.get("public_steps") or 0))),
                "browser_public_step_contract_version": 1,
                "browser_public_step_result": step_diagnostic['status'],
                "browser_public_step_http_status": step_diagnostic['httpStatus'],
                "browser_public_step_destination_host": step_diagnostic.get('destinationHost'),
                "challenge": bool(raw.get("challenge")),
                "interactive_required": bool(raw.get("interactive_required")),
                "blocked_destination_count": len(raw.get("blocked_urls") or []),
            })
            if raw.get("reason") == "link_unavailable":
                raw_meta["reason"] = "link_unavailable"
            # Facts the Zovo page showed, passed on as observed (never inferred).
            for flag in ("public_step_exhausted", "retired_shortener_domain", "observed_not_found", "observed_unavailable"):
                if raw.get(flag) is True:
                    raw_meta[flag] = True
            if isinstance(raw.get("countdown_seconds"), int) and not isinstance(raw.get("countdown_seconds"), bool) \
                    and 0 <= raw["countdown_seconds"] <= 600:
                raw_meta["countdown_seconds"] = raw["countdown_seconds"]
            raw_meta.update(_browser_busy_meta(raw))

        targets: list[dict[str, Any]] = []
        seen_targets: set[str] = set()
        for candidate in candidate_urls[:4]:
            for target in _zovo_candidate_targets(
                session, candidate, container_url=url, title=title, probe=probe, deadline=deadline, config=config,
                budget_deadline=budget_deadline,
            ):
                identity = str(target.get("final_url") or target.get("url") or "")
                if identity and identity not in seen_targets:
                    seen_targets.add(identity)
                    targets.append(target)
        ready = [x for x in targets if x.get("aria2c_ready")]
        primary = ready[0] if ready else (targets[0] if targets else None)
        status = "ready" if ready else ("resolved_not_direct" if targets else raw_status)
        result: dict[str, Any] = {
            "schema": SCHEMA, "source": "dodi", "resolver": "zovo",
            "strategy": "safe_dom_shortlink_resolution", "status": status,
            "container_url": url, "download_ready": bool(ready),
            "targets": targets, "target_count": len(targets),
            "ready_target_count": len(ready),
            "all_targets_ready": bool(targets and len(ready) == len(targets)),
            "candidate_count": len(candidate_urls), **raw_meta,
        }
        if primary:
            for key in ("final_url", "filename", "headers", "cookies", "expires_at", "aria2c_ready", "download_engine", "aria2c", "download_request"):
                result[key] = primary.get(key)
        return result

    # Anker publishes stable page+resolver-id references, not file URLs. Resolve the
    # site's own current public action only when GameDeck actually asks to install.
    if _ankergames_resolver_parts(url):
        session = _open_session(opened)
        raw = _resolve_ankergames_dynamic(session, url, user_agent=_DEFAULT_UA)
        deadline = time.monotonic() + _PROBE_BUDGET_SECONDS
        targets = _container_targets(
            session, [str(x) for x in (raw.get("urls") or [])], container_url=url,
            user_agent=_DEFAULT_UA, probe=probe, deadline=deadline,
        )
        ready = [x for x in targets if x.get("aria2c_ready")]
        primary = ready[0] if ready else (targets[0] if targets else None)
        status = "ready" if ready else ("resolved_not_direct" if targets else str(raw.get("status") or "unresolved"))
        result: dict[str, Any] = {
            "schema": SCHEMA, "source": source or "ankergames", "resolver": "ankergames",
            "strategy": "jit_page_action_discovery", "status": status,
            "container_url": url, "download_ready": bool(ready),
            "targets": targets, "target_count": len(targets),
            "ready_target_count": len(ready),
            "all_targets_ready": bool(targets and len(ready) == len(targets)),
            "challenge": bool(raw.get("challenge")), "http_status": raw.get("http_status"),
            "resolver_id": raw.get("resolver_id"), "resolverReason": None if ready else raw.get("reason"),
            "interactive_required": not ready and raw.get("reason") == "site_session_required",
            "endpoint_candidates": raw.get("endpoint_candidates", 0),
            "endpoint_results": raw.get("endpoint_results") or [],
        }
        if primary:
            for key in ("final_url", "filename", "headers", "cookies", "expires_at", "aria2c_ready", "download_engine", "aria2c", "download_request"):
                result[key] = primary.get(key)
        return result

    if is_multiup(url):
        # 0.1.305: public mirror list, no CAPTCHA; each mirror then follows the
        # normal hoster chain (GoFile, 1fichier, ...) with its own verdict.
        session = _open_session(opened)
        deadline = time.monotonic() + _PROBE_BUDGET_SECONDS
        raw = resolve_multiup(url, session=session, user_agent=_DEFAULT_UA,
                              url_allowed=lambda u: _safe_public_http_url(u) and _probe_target_allowed(u))
        targets = _container_targets(session, [str(x) for x in raw.get("urls") or []], container_url=url,
                                     user_agent=_DEFAULT_UA, probe=probe, deadline=deadline)
        primary = next((x for x in targets if x.get("aria2c_ready")), targets[0] if targets else None)
        result = {
            "schema": SCHEMA, "source": requested_source or None, "resolver": "multiup",
            "status": "ready" if primary and primary.get("aria2c_ready") else ("resolved_not_direct" if targets else str(raw.get("status") or "unresolved")),
            "container_url": url, "download_ready": bool(primary and primary.get("aria2c_ready")),
            "targets": targets, "target_count": len(targets),
            "ready_target_count": sum(1 for x in targets if x.get("aria2c_ready")),
            "all_targets_ready": bool(targets and all(x.get("aria2c_ready") for x in targets)),
            "challenge": bool(raw.get("challenge")), "http_status": raw.get("http_status"),
            "mirrors": [{"host": m["host"], "validity": m["validity"]} for m in raw.get("mirrors") or []],
            "invalidMirrorCount": raw.get("invalid_mirrors", 0),
        }
        if raw.get("challenge"):
            result["requiresInteraction"] = True
        if primary:
            for key in ("final_url", "filename", "headers", "cookies", "expires_at", "aria2c_ready", "download_engine", "aria2c", "download_request"):
                result[key] = primary.get(key)
        return result

    if is_filecrypt(url):
        config_source = source if source in {"steamrip", "astralgames"} else "steamrip"
        config = source_packages.effective_config(config_source)
        endpoint = str(config.get("filecrypt_dcrypt_endpoint") or "https://filecrypt.czrsd.com/upload-dlc").strip()
        session = _open_session(opened)
        public_access = None
        if source == 'gnarly':
            from app.services.gnarly_link_access import lookup
            public_access = lookup(session, url)
        raw = resolve_filecrypt(
            url, session=session, decrypt_endpoint=endpoint, container_name=title,
            referrer=_clean_header_value(payload.get("referrer"), "", limit=2048) or None,
            public_access=public_access,
        )
        user_agent = _DEFAULT_UA
        deadline = time.monotonic() + _PROBE_BUDGET_SECONDS
        targets = _container_targets(
            session, [str(x) for x in (raw.get("urls") or [])], container_url=url,
            user_agent=user_agent, probe=probe, deadline=deadline,
        )
        primary = next((x for x in targets if x.get("aria2c_ready")), targets[0] if targets else None)
        raw_status = str(raw.get("status") or "unresolved")
        status = "ready" if targets and any(x.get("aria2c_ready") for x in targets) else ("resolved_not_direct" if targets else raw_status)
        result: dict[str, Any] = {
            "schema": SCHEMA, "source": source, "resolver": "filecrypt", "status": status,
            "container_url": url, "download_ready": bool(primary and primary.get("aria2c_ready")),
            "targets": targets, "target_count": len(targets),
            "ready_target_count": sum(1 for x in targets if x.get("aria2c_ready")),
            "all_targets_ready": bool(targets and all(x.get("aria2c_ready") for x in targets)),
            "challenge": bool(raw.get("challenge")), "http_status": raw.get("http_status"),
            "dlc_http_status": raw.get("dlc_http_status"),
            "decrypt_http_status": raw.get("decrypt_http_status"),
            "decrypt_backend": raw.get("decrypt_backend"),
            "decrypt_mode": raw.get("decrypt_mode"),
            "reason": raw.get('reason'),
            "password_required": bool(raw.get('password_required')),
            "publicPasswordAttempted": bool(raw.get('public_password_attempted')),
        }
        if raw.get("error_type"):
            result["error_type"] = raw.get("error_type")
        if raw.get("error"):
            result["error"] = raw.get("error")
        if primary:
            for key in ("final_url", "filename", "headers", "cookies", "expires_at", "aria2c_ready", "aria2c", "download_request"):
                result[key] = primary.get(key)
        return result

    hoster = download_hoster_page_type(url)
    if hoster:
        if not _safe_public_http_url(url):
            raise ValueError("URL d'hébergeur non sûre")
        session = _open_session(opened)
        deadline = time.monotonic() + _PROBE_BUDGET_SECONDS

        # v0.1.143: aria2-first. Try a deterministic endpoint (when one exists), then
        # the original URL itself. Many hosters only need redirects/referer/cookies and
        # aria2 handles those natively. HTML is still rejected by _target/_aria2_ready.
        first_urls: list[str] = []
        static = static_hoster_download_candidate(url)
        if static:
            first_urls.append(static)
        if url not in first_urls:
            first_urls.append(url)
        first_targets = [
            _target(session, candidate, container_url=url, user_agent=_DEFAULT_UA, probe=probe, deadline=deadline)
            for candidate in first_urls if _safe_public_http_url(candidate)
        ]
        if any(x.get("aria2c_ready") for x in first_targets) or (
            first_targets and _target_cloudflare_status(first_targets[-1]) is not None
        ):
            return _hoster_result(requested_source, url, hoster, first_targets, strategy="aria2_first")

        # Resolver-second: only spend API/HTML parsing work after aria2 proved unable
        # to consume the public URL directly. Avoid probing duplicates twice.
        raw = _resolve_hoster_page(session, url, user_agent=_DEFAULT_UA)
        deadline = time.monotonic() + min(_PROBE_BUDGET_SECONDS, max(0, resolver_transport.remaining(_PROBE_BUDGET_SECONDS)))
        seen = {str(x.get("final_url") or "") for x in first_targets}
        resolved_targets = list(first_targets)
        for candidate in raw.get("urls") or []:
            if not _safe_public_http_url(candidate) or candidate in seen:
                continue
            seen.add(candidate)
            resolved_targets.append(_hoster_child_target(
                session, raw, candidate, container_url=url, user_agent=_DEFAULT_UA, probe=probe, deadline=deadline,
            ))
        return _hoster_result(
            requested_source, url, hoster, resolved_targets, strategy="resolver_second",
            raw_status=str(raw.get("status") or "unresolved"), raw_meta=raw,
        )

    if source != "astralgames":
        raise ValueError(f"Resolver source non supportée: {source}")
    if not _is_pearcrypt(url):
        raise ValueError("Seules les URL PearCrypt /container/ ou FileCrypt /Container/ sont acceptées par ce resolver")

    config = source_packages.effective_config("astralgames")
    try:
        plugin = source_packages.create("astralgames", config)
    except LookupError as exc:
        raise ValueError("Resolver PearCrypt indisponible : extension astralgames non installée") from exc
    try:
        # v0.1.152: share the scan's durable PearCrypt cache. A container already
        # resolved by a Full (or by a previous click) answers without Chromium, and a
        # click that does need Chromium now feeds the next Full instead of being lost.
        cache_loader = getattr(plugin, "_load_container_result_cache", None)
        if callable(cache_loader):
            try:
                cache_loader(include_negative=False)
            except Exception:
                pass
        raw = plugin._resolve_pearcrypt(url, title=title)
        cache_hit = bool(raw.get("persistent_cache"))

        user_agent = str(config.get("pearcrypt_user_agent") or _DEFAULT_UA).strip() or _DEFAULT_UA
        deadline = time.monotonic() + _PROBE_BUDGET_SECONDS
        # v0.1.144 made the Astral plugin's HTTP session per-thread (``_session()``)
        # and dropped ``plugin.s``: every *successful* runtime PearCrypt resolution
        # then crashed with AttributeError (HTTP 500 for GameDeck).
        session_getter = getattr(plugin, "_session", None)
        plugin_session = session_getter() if callable(session_getter) else getattr(plugin, "s", None)
        targets = _container_targets(
            plugin_session, [str(x) for x in (raw.get("urls") or [])], container_url=url,
            user_agent=user_agent, probe=probe, deadline=deadline,
        )
        if cache_hit and probe and _cached_targets_are_gone(targets):
            # The cached target disappeared (404/410): forget it and resolve live once.
            evict = getattr(plugin, "_evict_container_result", None)
            if callable(evict):
                evict(url)
            raw = plugin._resolve_pearcrypt(url, title=title)
            cache_hit = False
            targets = _container_targets(
                plugin_session, [str(x) for x in (raw.get("urls") or [])], container_url=url,
                user_agent=user_agent, probe=probe, deadline=max(deadline, time.monotonic() + 15.0),
            )
        if (raw.get("urls") and not cache_hit) or getattr(plugin, "_container_cache_evicted", None):
            saver = getattr(plugin, "_save_container_result_cache", None)
            if callable(saver):
                try:
                    saver()
                except Exception:
                    pass
        primary = next((x for x in targets if x.get("aria2c_ready")), targets[0] if targets else None)

        raw_status = str(raw.get("status") or "unresolved")
        if targets and any(x.get("aria2c_ready") for x in targets):
            status = "ready"
        elif targets:
            status = "resolved_not_direct"
        else:
            status = raw_status

        result: dict[str, Any] = {
            "schema": SCHEMA,
            "source": source,
            "resolver": "pearcrypt",
            "status": status,
            "container_url": url,
            "download_ready": bool(primary and primary.get("aria2c_ready")),
            "targets": targets,
            "target_count": len(targets),
            "ready_target_count": sum(1 for x in targets if x.get("aria2c_ready")),
            "all_targets_ready": bool(targets and all(x.get("aria2c_ready") for x in targets)),
            "cloudflare": bool(raw.get("cloudflare")),
            "challenge": bool(raw.get("challenge")),
            "http_status": raw.get("http_status"),
            "browser_status": raw.get("browser_status"),
            "cache_hit": cache_hit,
        }
        if raw.get("error_type"):
            result["error_type"] = raw.get("error_type")
        if raw.get("error"):
            result["error"] = raw.get("error")
        if not targets:
            result.update(_browser_busy_meta(raw))
        if primary:
            for key in ("final_url", "filename", "headers", "cookies", "expires_at", "aria2c_ready", "aria2c", "download_request"):
                result[key] = primary.get(key)
        return result
    finally:
        closer = getattr(plugin, "_close_container_browser", None)
        if callable(closer):
            closer()

