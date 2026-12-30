"""MultiUp mirror pages (0.1.305).

MultiUp (multiup.io/.org) publishes one file on several hosters. Its public flow is
deterministic and has no CAPTCHA: the landing page carries a CSRF form, the POST
answers the mirror list whose anchors expose ``link``/``nameHost``/``validity``.
Observed live on 15 November 2026 (GoFile, 1fichier, megaup, mixdrop, dailyuploads).

Only the mirror list is read: no download starts here. Mirrors flagged ``invalid``
by MultiUp itself are dropped; ``unknown``/``valid`` are kept, never trusted as
verified payloads (the normal hoster chain and probe decide afterwards).
"""
from __future__ import annotations

import html
import re
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit

MULTIUP_HOSTS = ("multiup.io", "multiup.org")
_ID_RE = re.compile(r"^/(?:[a-z]{2}/)?(?:download|mirror)/([0-9a-f]{32})(?:/|$)", re.I)
_CSRF_RE = re.compile(r'name="_csrf_token"\s+value="([^"]{8,400})"', re.I)
_FORM_RE = re.compile(r'<form[^>]+action="(/[a-z]{2}/mirror/[0-9a-f]{32}[^"]*)"[^>]*method="post"', re.I)
_ANCHOR_RE = re.compile(r"<a\b[^>]*\blink=\"([^\"]+)\"[^>]*>", re.I | re.S)
_ATTR_RE = re.compile(r'\b(nameHost|validity)="([^"]*)"', re.I)
# Interstitial markers only: Cloudflare's passive ``challenge-platform/scripts/jsd`` loader
# sits on ordinary pages and is no challenge.
_CHALLENGE_RE = re.compile(r"cf-turnstile|challenge-platform/h/|cf_chl_|h-captcha|g-recaptcha|<title>\s*just a moment", re.I)
MAX_BODY = 2_000_000
MAX_MIRRORS = 40


def _host(url: str) -> str:
    try:
        return (urlsplit(str(url or "")).hostname or "").casefold().rstrip(".")
    except ValueError:
        return ""


def is_multiup(url: str) -> bool:
    host = _host(url)
    if not any(host == h or host.endswith("." + h) for h in MULTIUP_HOSTS):
        return False
    return bool(_ID_RE.match(urlsplit(str(url)).path or ""))


def file_id(url: str) -> str | None:
    match = _ID_RE.match(urlsplit(str(url or "")).path or "")
    return match.group(1).lower() if match else None


def parse_mirrors(body: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for match in _ANCHOR_RE.finditer(body or ""):
        link = html.unescape(match.group(1)).strip()
        attrs = {k.casefold(): v for k, v in _ATTR_RE.findall(match.group(0))}
        host = _host(link)
        if not link.startswith("https://") or not host or any(host == h or host.endswith("." + h) for h in MULTIUP_HOSTS):
            continue
        if link in seen:
            continue
        seen.add(link)
        out.append({"url": link, "host": attrs.get("namehost", host)[:96], "validity": attrs.get("validity", "unknown")[:24].casefold()})
        if len(out) >= MAX_MIRRORS:
            break
    return out


def _mirror_rank(mirror: dict[str, str]) -> tuple[int, int]:
    """Mirrors GameSourceHub resolves itself first, then unknown hosts, then those that need
    the client, a person or an account; MultiUp's own « valid » before « unknown ».

    The resolver walks mirrors in order within one time budget: a GoFile or Pixeldrain copy
    listed after five 1fichier/Rapidgator copies used to be reached last, or not at all.
    """
    from app.services.hoster_registry import entry
    known = entry(_host(mirror.get("url") or ""))
    if known is None:
        rank = 1
    elif known["serverResolves"]:
        rank = 0
    elif known["owner"] == "client":
        rank = 2
    elif known["owner"] == "human":
        rank = 3
    else:
        rank = 4
    return rank, 0 if mirror.get("validity") == "valid" else 1


def order_mirrors(mirrors: list[dict[str, str]]) -> list[dict[str, str]]:
    return sorted(mirrors, key=_mirror_rank)  # stable: MultiUp's order within a rank


def _text(response: Any) -> str:
    body = getattr(response, "text", "") or ""
    return body[:MAX_BODY]


def resolve_multiup(url: str, *, session: Any, user_agent: str, url_allowed: Callable[[str], bool], timeout: float = 15.0) -> dict[str, Any]:
    """Return mirror URLs without starting any download."""
    result: dict[str, Any] = {"resolver": "multiup", "container_url": url, "status": "unresolved", "urls": [], "mirrors": []}
    fid = file_id(url)
    if not fid or not url_allowed(url):
        result.update(status="invalid_url")
        return result
    headers = {"User-Agent": user_agent, "Accept": "text/html,application/xhtml+xml"}
    # 0.1.336 (GameDeck GD-GSH-FAMILIES): multiup.org/download/<id> now redirects to
    # Cloudflare's abuse notice (a 164-byte stream.rar); the multiup.io page of the same
    # id still lists the mirrors. Always read the multiup.io page.
    landing = f"https://multiup.io/download/{fid}"
    response = session.get(landing, headers=headers, timeout=timeout, allow_redirects=False)
    status = int(getattr(response, "status_code", 0) or 0)
    result["http_status"] = status
    body = _text(response)
    if status in (404, 410):
        result.update(status="not_found")
        return result
    if status != 200:
        result.update(status="http_error")
        return result
    if _CHALLENGE_RE.search(body):
        result.update(status="interactive_required", challenge=True)
        return result
    mirrors = parse_mirrors(body)
    if not mirrors:
        form = _FORM_RE.search(body)
        token = _CSRF_RE.search(body)
        if not form or not token:
            result.update(status="layout_changed")
            return result
        action = urljoin(landing, html.unescape(form.group(1)))
        if not url_allowed(action) or file_id(action) != fid:
            result.update(status="layout_changed")
            return result
        post = session.post(action, data={"_csrf_token": html.unescape(token.group(1))},
                            headers={**headers, "Referer": landing, "Origin": f"https://{_host(landing)}"},
                            timeout=timeout, allow_redirects=False)
        result["mirror_http_status"] = int(getattr(post, "status_code", 0) or 0)
        mirror_body = _text(post)
        if _CHALLENGE_RE.search(mirror_body):
            result.update(status="interactive_required", challenge=True)
            return result
        mirrors = parse_mirrors(mirror_body)
    kept = order_mirrors([m for m in mirrors if m["validity"] != "invalid" and url_allowed(m["url"])])
    result["mirrors"] = kept
    result["invalid_mirrors"] = sum(m["validity"] == "invalid" for m in mirrors)
    result["urls"] = [m["url"] for m in kept]
    result["status"] = "resolved" if kept else ("all_mirrors_invalid" if mirrors else "no_mirrors")
    return result
