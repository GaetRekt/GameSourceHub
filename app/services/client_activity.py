from __future__ import annotations

import re
import json
import os
import threading
import time
from collections import OrderedDict
from typing import Any
from urllib.parse import urlsplit

from fastapi import Request

from app import db

_GD_VERSION_RE = re.compile(r"(?:gamedeck)[/\s-]*([0-9][0-9A-Za-z._+-]*)", re.I)
_EXPLICIT_CLIENT_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_EXPLICIT_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,95}$")

# v0.1.192: image requests are usually emitted by Steam's Chromium/WebView and may
# not carry the GameDeck User-Agent/custom headers. Remember authenticated/explicit
# GameDeck traffic per LAN IP for a short time so subsequent media requests from the
# same endpoint can be attributed without adding tokens/query identifiers to image URLs.
_RECENT_CLIENT_TTL_SECONDS = 30 * 60
_RECENT_CLIENTS_MAX = 512
_recent_clients_lock = threading.Lock()
_recent_clients: "OrderedDict[str, tuple[float, str, str, bool]]" = OrderedDict()


def _trim(value: Any, limit: int) -> str:
    return str(value or "").replace("\r", " ").replace("\n", " ").strip()[:limit]


def _host(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return _trim(urlsplit(text).hostname or "", 255)
    except Exception:
        return ""


def _remember_recent_client(remote: str, client: str, version: str) -> None:
    if not remote or client != "gamedeck":
        return
    now = time.monotonic()
    with _recent_clients_lock:
        previous = _recent_clients.get(remote)
        ambiguous = False
        if previous is not None and now - previous[0] <= _RECENT_CLIENT_TTL_SECONDS:
            prev_version = str(previous[2] or "")
            # Several GameDeck instances can sit behind the same NAT/proxy address.
            # Never attribute a SteamWebView request to the wrong release when two
            # explicit GameDeck versions were recently observed on that address.
            ambiguous = bool(previous[3]) or bool(prev_version and version and prev_version != version)
        _recent_clients[remote] = (now, client, version, ambiguous)
        _recent_clients.move_to_end(remote)
        while len(_recent_clients) > _RECENT_CLIENTS_MAX:
            _recent_clients.popitem(last=False)


def _recent_client(remote: str) -> tuple[str, str, bool] | None:
    if not remote:
        return None
    now = time.monotonic()
    with _recent_clients_lock:
        row = _recent_clients.get(remote)
        if row is None:
            return None
        if now - row[0] > _RECENT_CLIENT_TTL_SECONDS:
            _recent_clients.pop(remote, None)
            return None
        _recent_clients.move_to_end(remote)
        return row[1], row[2], bool(row[3])


def request_identity(request: Request, *, infer_recent: bool = False) -> dict[str, str]:
    ua = _trim(request.headers.get("user-agent"), 512)
    legacy_version = _trim(request.headers.get("x-gamedeck-version"), 96)
    explicit_version = _trim(request.headers.get("x-gsh-client-version") or legacy_version, 96)
    explicit_client = _trim(request.headers.get("x-gsh-client") or request.headers.get("x-gamesource-client"), 64).casefold()
    if explicit_client and not _EXPLICIT_CLIENT_RE.fullmatch(explicit_client):
        explicit_client = ""
    if explicit_version and not _EXPLICIT_VERSION_RE.fullmatch(explicit_version):
        explicit_version = ""
    match = _GD_VERSION_RE.search(ua)
    version = explicit_version or (_trim(match.group(1), 96) if match else "")
    if explicit_client:
        client = explicit_client
        identity_source = "header"
    elif legacy_version or "gamedeck" in ua.casefold():
        client = "gamedeck"
        identity_source = "user_agent"
    else:
        client = "api"
        version = ""  # version-only header cannot claim GameDeck identity
        identity_source = "api"
    remote = _trim(getattr(getattr(request, "client", None), "host", ""), 128)
    if client == "api" and remote in {"127.0.0.1", "::1"}:
        # 0.1.305: loopback has no reverse proxy in front of it, so an anonymous
        # loopback call is an administrative probe inside the container. Keep it in
        # the journal but out of the client traffic figures (6 GB of "catalog
        # downloads" were maintenance reads of the export files).
        client = "internal"
        identity_source = "loopback"
    if client == "gamedeck":
        _remember_recent_client(remote, client, version)
    elif infer_recent and str(os.getenv("GSH_INFER_MEDIA_CLIENT_IP", "0")).strip().casefold() in {"1", "true", "on", "yes"}:
        recent = _recent_client(remote)
        if recent is not None:
            client, version, ambiguous = recent
            if ambiguous:
                # We know a GameDeck was recently seen, but not which version/client
                # owns this WebView request. Preserve the client class while dropping
                # the potentially false version attribution.
                version = ""
                identity_source = "recent_ip_ambiguous"
            else:
                identity_source = "recent_ip"
    # User-Agent is attacker-controlled. Keep only a product token (or the normalized
    # GameDeck marker) so a caller cannot smuggle credentials/query material into logs.
    if client == "gamedeck":
        stored_ua = f"GameDeck/{version}" if version else "GameDeck"
    else:
        stored_ua = _trim((ua.split(None, 1)[0] if ua else "api"), 128)
    return {
        "client": client, "client_version": version, "user_agent": stored_ua,
        "remote_addr": remote, "identity_source": identity_source,
    }


def resolver_target_host(payload: dict[str, Any]) -> str:
    return _host(payload.get("url") or payload.get("container_url"))


def resolved_host(result: dict[str, Any] | None) -> str:
    if not isinstance(result, dict):
        return ""
    direct = _host(result.get("final_url"))
    if direct:
        return direct
    for target in result.get("targets") or []:
        if isinstance(target, dict):
            host = _host(target.get("final_url"))
            if host:
                return host
    return ""


# v0.1.164: at most this many rows per (client IP, action) and per minute. A public
# resolver (GSH_PUBLIC_RESOLVER=1) must not let anyone turn the activity journal into an
# unbounded SQLite write load; a real GameDeck needs a handful of calls per install.
RATE_LIMIT_PER_MINUTE = 60
MEDIA_RATE_LIMIT_PER_MINUTE = 240
_RATE_WINDOW_SECONDS = 60.0
_RATE_KEYS_MAX = 2048
_rate_lock = threading.Lock()
_rate: "OrderedDict[tuple[str, str], list[float]]" = OrderedDict()


def _admit(remote: str, action: str, status_code: int = 200) -> tuple[bool, int]:
    """Sample successes and failures independently so a burst of healthy covers
    cannot hide all subsequent 404/502 diagnostics. Error logging stays bounded.
    """
    now = time.monotonic()
    category = "error" if int(status_code or 0) >= 400 else "normal"
    key = (remote, action, category)
    with _rate_lock:
        state = _rate.get(key)
        if state is None or now - state[0] >= _RATE_WINDOW_SECONDS:
            suppressed = int(state[2]) if state else 0
            _rate[key] = [now, 1, 0]
            _rate.move_to_end(key)
            while len(_rate) > _RATE_KEYS_MAX:
                _rate.popitem(last=False)
            return True, suppressed
        _rate.move_to_end(key)
        limit = (min(RATE_LIMIT_PER_MINUTE, MEDIA_RATE_LIMIT_PER_MINUTE) if category == "error"
                 else MEDIA_RATE_LIMIT_PER_MINUTE if action in {"media_asset", "media_game"}
                 else RATE_LIMIT_PER_MINUTE)
        if state[1] < limit:
            state[1] += 1
            suppressed, state[2] = int(state[2]), 0
            return True, suppressed
        state[2] += 1
        return False, 0


def _reset_rate_limit_for_tests() -> None:
    with _rate_lock:
        _rate.clear()
    with _recent_clients_lock:
        _recent_clients.clear()


def log_request(
    request: Request,
    *,
    action: str,
    status_code: int,
    duration_ms: int = 0,
    source: str = "",
    resolver: str = "",
    target_host: str = "",
    final_host: str = "",
    outcome: str = "",
    readiness: str = "",
    detail: str = "",
    resource_id: str = "",
    cache_status: str = "",
    bytes_sent: int = 0,
    resource_bytes: int = 0,
    media_kind: str = "",
    game_id: str = "",
    game_title: str = "",
    infer_recent_client: bool = False,
) -> None:
    if getattr(request, 'scope', {}).get('state', {}).get('gsh_defer_activity'):
        values = dict(locals())
        values.pop('request')
        request.scope['state']['gsh_pending_activity'] = values
        route = getattr(request.scope.get('route'), 'path', '')
        if route:
            request.scope['state']['gsh_activity_route'] = route
        return
    ident = request_identity(request, infer_recent=infer_recent_client)
    admitted, suppressed = _admit(ident.get("remote_addr", ""), _trim(action, 64), status_code)
    if not admitted:
        return
    if suppressed:
        try:
            structured = json.loads(detail)
            if not isinstance(structured, dict) or structured.get('v') != 1:
                raise ValueError()
            structured['suppressed'] = suppressed
            detail = json.dumps(structured, separators=(',', ':'))
        except (ValueError, TypeError):
            detail = f"{detail}; {suppressed} requête(s) similaire(s) non journalisée(s)".lstrip("; ")
    row = {
        **ident,
        "action": _trim(action, 64),
        "method": _trim(request.method, 16),
        "path": _trim(request.url.path, 512),
        "source": _trim(source, 96),
        "resolver": _trim(resolver, 96),
        "target_host": _trim(target_host, 255),
        "final_host": _trim(final_host, 255),
        "status_code": int(status_code or 0),
        "duration_ms": max(0, int(duration_ms or 0)),
        "outcome": _trim(outcome, 96),
        "readiness": _trim(readiness, 32),
        "resource_id": _trim(resource_id, 256),
        "cache_status": _trim(cache_status, 32),
        "bytes_sent": max(0, int(bytes_sent or 0)),
        "resource_bytes": max(0, int(resource_bytes or 0)),
        "media_kind": _trim(media_kind, 64),
        "game_id": _trim(game_id, 192),
        "game_title": _trim(game_title, 256),
        # Never pass URLs, headers, cookies, bearer tokens or response bodies here.
        "detail": _trim(detail, 500),
    }
    try:
        db.add_client_request(row)
    except Exception:
        # Observability must never break a GameDeck install/resolver request.
        pass


def render_logs_text(limit: int = 10000) -> str:
    rows = db.list_client_requests(limit=max(1, min(int(limit), 10000)))
    lines = ["GameSourceHub GameDeck/API activity", f"rows={len(rows)}", ""]
    for row in reversed(rows):
        parts = [
            f"[{row.get('created_at')}]",
            str(row.get("client") or "api"),
            str(row.get("client_version") or "-") ,
            str(row.get("action") or "-"),
            f"HTTP {int(row.get('status_code') or 0)}",
            f"{int(row.get('duration_ms') or 0)}ms",
        ]
        if row.get("source"):
            parts.append(f"source={row['source']}")
        if row.get("resolver"):
            parts.append(f"resolver={row['resolver']}")
        if row.get("target_host"):
            parts.append(f"target={row['target_host']}")
        if row.get("final_host"):
            parts.append(f"final={row['final_host']}")
        if row.get("readiness"):
            parts.append(f"readiness={row['readiness']}")
        if row.get("cache_status"):
            parts.append(f"cache={row['cache_status']}")
        if row.get("media_kind"):
            parts.append(f"kind={row['media_kind']}")
        if row.get("game_title"):
            parts.append(f"game={row['game_title']}")
        elif row.get("game_id"):
            parts.append(f"game_id={row['game_id']}")
        if row.get("resource_id"):
            parts.append(f"resource={row['resource_id']}")
        if int(row.get("bytes_sent") or 0):
            parts.append(f"bytes={int(row['bytes_sent'])}")
        resource_bytes = int(row.get("resource_bytes") or 0)
        if resource_bytes and resource_bytes != int(row.get("bytes_sent") or 0):
            parts.append(f"resource_bytes={resource_bytes}")
        if row.get("identity_source") == "recent_ip":
            parts.append("identity=inferred_from_recent_ip")
        elif row.get("identity_source") == "recent_ip_ambiguous":
            parts.append("identity=inferred_from_ambiguous_ip")
        if row.get("outcome"):
            parts.append(f"outcome={row['outcome']}")
        if row.get("remote_addr"):
            parts.append(f"ip={row['remote_addr']}")
        if row.get("detail"):
            parts.append(f"detail={row['detail']}")
        lines.append(" · ".join(parts))
    return "\n".join(lines) + "\n"
