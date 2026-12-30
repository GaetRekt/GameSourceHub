"""HTTP access control for the admin UI/API.

GameSourceHub stores provider secrets (IGDB client secret, Steam Web API key,
Gitea/GitHub token) and exposes endpoints that export them, replace the results
state or push to a remote repository. Two independent protections are provided:

* **Authentication** (opt-in): set ``GSH_AUTH_TOKEN``. Every route except
  ``/healthz`` then requires either ``Authorization: Bearer <token>`` or HTTP Basic
  auth whose password is the token (the browser shows its native login prompt, so
  the bundled UI works unchanged). ``GSH_AUTH_USER`` optionally pins the Basic
  username. ``GSH_PUBLIC_DOWNLOADS=1`` keeps ``GET /download/exports/...`` public
  for consumers that read the generated JSON directly; ``GSH_PUBLIC_RESOLVER=1``
  does the same for ``/api/download-resolver/*`` (GameDeck runtime resolution).

* **Cross-site request protection** (on by default): state-changing requests
  (POST/PUT/PATCH/DELETE) coming from a browser page of *another* origin are
  rejected. Without it, any website visited on the same LAN could trigger scans,
  publications, restores, or point the publisher at a foreign URL while keeping the
  stored token. Non-browser clients (curl, scripts, schedulers) send no ``Origin``
  header and are unaffected. Extra allowed origins: ``GSH_TRUSTED_ORIGINS``
  (comma-separated). Escape hatch: ``GSH_CSRF_PROTECTION=0``.
"""
from __future__ import annotations

import base64
import binascii
import os
import secrets
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
PUBLIC_PATHS = frozenset({"/healthz"})
_FALSEY = {"0", "false", "no", "off"}
_TRUTHY = {"1", "true", "yes", "on"}


def auth_token() -> str:
    return str(os.getenv("GSH_AUTH_TOKEN") or "").strip()


def auth_enabled() -> bool:
    return bool(auth_token())


def _csrf_enabled() -> bool:
    return str(os.getenv("GSH_CSRF_PROTECTION") or "1").strip().lower() not in _FALSEY


def _public_downloads() -> bool:
    return str(os.getenv("GSH_PUBLIC_DOWNLOADS") or "").strip().lower() in _TRUTHY


def _public_media() -> bool:
    return str(os.getenv("GSH_PUBLIC_MEDIA") or "").strip().lower() in _TRUTHY


def _public_discovery() -> bool:
    # Only read-only browsing: never opens the admin configuration or user library.
    return str(os.getenv("GSH_PUBLIC_DISCOVERY") or "").strip().lower() in _TRUTHY


def _public_resolver() -> bool:
    # GameDeck resolves PearCrypt containers at install time. Opt-in only: the
    # resolver performs outbound requests with the server-side PearCrypt cookies.
    return str(os.getenv("GSH_PUBLIC_RESOLVER") or "").strip().lower() in _TRUTHY


def _normalize_netloc(netloc: str, scheme: str = "") -> str:
    netloc = str(netloc or "").strip().lower()
    if not netloc:
        return ""
    default = {"http": ":80", "https": ":443"}.get(scheme.lower())
    if default and netloc.endswith(default):
        netloc = netloc[: -len(default)]
    return netloc


def _allowed_hosts(request: Request, scheme: str) -> set[str]:
    hosts: set[str] = set()
    host = request.headers.get("host")
    if host:
        hosts.add(_normalize_netloc(host, scheme))
    # Do not trust X-Forwarded-Host / X-Original-Host here. Those headers are only
    # safe when a known reverse proxy strips and rewrites them, which GameSourceHub
    # cannot prove. Preserve the original Host at the proxy or configure
    # GSH_TRUSTED_ORIGINS explicitly instead.
    for origin in str(os.getenv("GSH_TRUSTED_ORIGINS") or "").split(","):
        origin = origin.strip()
        if not origin:
            continue
        parts = urlsplit(origin if "://" in origin else f"//{origin}")
        hosts.add(_normalize_netloc(parts.netloc, parts.scheme or scheme))
    hosts.discard("")
    return hosts


def cross_site_rejection(request: Request) -> str | None:
    """Return a reason when an unsafe request comes from another browser origin."""
    if request.method.upper() in SAFE_METHODS or not _csrf_enabled():
        return None
    origin = request.headers.get("origin")
    if origin is not None:
        origin = origin.strip()
        if not origin or origin.lower() == "null":
            return "origine opaque refusée"
        parts = urlsplit(origin)
        candidate = _normalize_netloc(parts.netloc, parts.scheme)
        if candidate and candidate in _allowed_hosts(request, parts.scheme):
            return None
        return f"origine {origin} différente de l'hôte de GameSourceHub"
    # Older browsers may omit Origin on some requests, but every current browser sends
    # Fetch Metadata. Non-browser clients send neither header.
    site = str(request.headers.get("sec-fetch-site") or "").strip().lower()
    if site in {"cross-site", "same-site"}:
        return f"requête {site} refusée"
    return None


def _basic_password(header: str) -> tuple[str, str] | None:
    try:
        decoded = base64.b64decode(header, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    user, sep, password = decoded.partition(":")
    if not sep:
        return None
    return user, password


def is_authorized(request: Request) -> bool:
    token = auth_token()
    if not token:
        return True
    header = str(request.headers.get("authorization") or "")
    scheme, _, value = header.partition(" ")
    value = value.strip()
    scheme = scheme.strip().lower()
    if scheme == "bearer" and value:
        return secrets.compare_digest(value.encode("utf-8"), token.encode("utf-8"))
    if scheme == "basic" and value:
        creds = _basic_password(value)
        if creds is None:
            return False
        user, password = creds
        expected_user = str(os.getenv("GSH_AUTH_USER") or "").strip()
        user_ok = secrets.compare_digest(user.encode("utf-8"), expected_user.encode("utf-8")) if expected_user else True
        password_ok = secrets.compare_digest(password.encode("utf-8"), token.encode("utf-8"))
        return user_ok and password_ok
    return False


def _requires_auth(request: Request) -> bool:
    if not auth_enabled():
        return False
    path = request.url.path
    if path in PUBLIC_PATHS:
        return False
    if _public_downloads() and request.method.upper() in {"GET", "HEAD"} and path.startswith("/download/exports/"):
        return False
    if _public_downloads() and request.method.upper() in {"GET", "HEAD"} and path.startswith(("/api/store-downloads/", "/api/rom-store-downloads/")):
        return False
    if _public_resolver() and path.startswith("/api/download-resolver/"):
        return False
    # 0.1.403: GameDeck and ROMDeck report dead links where they resolve them.
    if _public_resolver() and (path == "/api/link-reports" or (path.startswith("/api/link-reports/lr_") and request.method.upper() in {"GET", "HEAD"})):
        return False
    if _public_media() and request.method.upper() in {"GET", "HEAD"} and path.startswith("/api/media/"):
        return False
    if _public_discovery() and request.method.upper() in {"GET", "HEAD"} and path.startswith(("/api/discovery/", "/api/rom-discovery/")):
        return False
    return True


async def security_middleware(request: Request, call_next) -> Response:
    if _requires_auth(request) and not is_authorized(request):
        return Response(
            "Authentification requise",
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="GameSourceHub", charset="UTF-8"', "Cache-Control": "no-store"},
            media_type="text/plain; charset=utf-8",
        )
    reason = cross_site_rejection(request)
    if reason:
        return JSONResponse(
            status_code=403,
            content={
                "detail": (
                    f"Requête bloquée (protection anti-CSRF) : {reason}. "
                    "Derrière un reverse proxy, transmets l'en-tête Host d'origine ou ajoute "
                    "l'URL publique dans GSH_TRUSTED_ORIGINS."
                )
            },
        )
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    # Do not leak the internal admin URL to scraped source sites opened from the UI.
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response
