"""Public hoster flows ported from Hydra 4.3 (v0.1.189).

Hydra 4.3 resolves several hosters with small, deterministic HTTP exchanges that
GameSourceHub did not know:

* **FileKeeper** (XFileSharing): the landing page carries a ``data-code`` form; after
  its countdown a ``op=download2`` POST redirects off-site to the real file.  The
  generic HTML scan of 0.1.188 could never find that URL.
* **FuckingFast**: the current page no longer embeds ``window.open(".../dl/...")``; its
  button posts (htmx) to ``/f/<id>/go`` and the answer names the file in the
  ``HX-Redirect`` header.  ``fuckingfast.net`` is the second official domain.
* **GoFile**: every API call needs ``X-Website-Token`` = sha256(UA::lang::token::slot::salt),
  the salt being published in GoFile's own ``wt.obf.js``.  GameSourceHub never executes
  provider JavaScript: the salt is read with a narrow pattern (as GameDeck does) and a
  known value is used as fallback.

Every hop is checked by the caller-supplied SSRF guard, bodies are capped, redirects
are manual, and no cookie/token ever leaves the request except the documented
runtime fields.  CAPTCHA/password pages are reported, never bypassed.
"""
from __future__ import annotations

import hashlib
import html
import re
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qsl, quote, unquote, urljoin, urlsplit

from app.net import UPSTREAM_CLOUDFLARE_CHALLENGE, has_cloudflare_challenge

FILEKEEPER_ORIGIN = "https://filekeeper.net"
_FILEKEEPER_MAX_REDIRECTS = 5
_FILEKEEPER_MAX_COUNTDOWN = 30.0
_FUCKINGFAST_HOSTS = ("fuckingfast.co", "fuckingfast.net")
_GO_PATH_RE = re.compile(r'hx-post\s*=\s*["\'](/f/[A-Za-z0-9_-]{1,160}/go)["\']', re.I)
_FF_CHALLENGE_MARKERS = ("cf-turnstile", "challenge-platform/h/", "cf_chl_", "just a moment")

GOFILE_LANGUAGE = "en-US"
# Last salt known to GameDeck (2026).  Discovery from GoFile's own script wins.
_GOFILE_SALT_FALLBACK = "12af056dacea0b"
_GOFILE_SALT_TTL = 6 * 3600.0
_GOFILE_SALT_LOCK = threading.Lock()
_GOFILE_SALT: dict[str, Any] = {"value": "", "at": 0.0, "source": "fallback"}
_GOFILE_HOME = "https://gofile.io/"
_GOFILE_SCRIPTS = ("https://gofile.io/dist/js/wt.obf.js", "https://gofile.io/js/wt.obf.js")
_GOFILE_SCRIPT_RE = re.compile(r'<script[^>]+src=["\']([^"\']*wt[^"\'/]*\.js)["\']', re.I)


def _headers_of(response: Any) -> dict[str, str]:
    return {str(k).casefold(): str(v) for k, v in dict(getattr(response, "headers", {}) or {}).items()}


def _close(response: Any) -> None:
    try:
        close = getattr(response, "close", None)
        if callable(close):
            close()
    except Exception:
        pass


def _read(response: Any, cap: int) -> str:
    iterator = getattr(response, "iter_content", None)
    if callable(iterator):
        try:
            chunks: list[bytes] = []
            size = 0
            for chunk in iterator(chunk_size=65536):
                if not chunk:
                    continue
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8", "replace")
                part = bytes(chunk[: cap - size])
                chunks.append(part)
                size += len(part)
                if size >= cap:
                    break
            return b"".join(chunks).decode("utf-8", "replace")
        except TypeError:
            pass
    raw = getattr(response, "content", None)
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw[:cap]).decode("utf-8", "replace")
    return str(getattr(response, "text", "") or "")[:cap]


def _call(method: Callable[..., Any], url: str, **kwargs: Any) -> Any:
    try:
        return method(url, impersonate="chrome", **kwargs)
    except TypeError:
        return method(url, **kwargs)


def _remaining(deadline: float | None, cap: float) -> float:
    if deadline is None:
        return cap
    return max(0.0, min(cap, deadline - time.monotonic()))


# --------------------------------------------------------------------------- FileKeeper

def is_filekeeper_url(url: str) -> bool:
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return False
    host = (parts.hostname or "").casefold().rstrip(".")
    return parts.scheme.casefold() in {"http", "https"} and host in {"filekeeper.net", "www.filekeeper.net"}


def _filekeeper_origin(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme == "https" and (parts.hostname or "").casefold() in {"filekeeper.net", "www.filekeeper.net"} \
        and parts.port in (None, 443)


def _data_attr(text: str, name: str) -> str | None:
    # XFileSharing templates normally use double quotes, but themes/minifiers may
    # switch to single quotes. Keep this narrow: quoted attributes only.
    m = re.search(r'data-' + re.escape(name) + r'\s*=\s*(["\'])(.*?)\1', text, re.I | re.S)
    return html.unescape(m.group(2)) if m else None


def _filekeeper_request(
    session: Any, url: str, *, headers: dict[str, str], allow: Callable[[str], bool], deadline: float | None,
    method: str = "GET", data: dict[str, str] | None = None,
) -> tuple[int, str, str, bool]:
    """Follow FileKeeper's own redirects; stop as soon as one leaves the site.

    Returns ``(status, body, url, left_site)``; ``url`` is the off-site target when
    ``left_site``.  Mirrors Hydra's ``FileKeeperApi.request`` (cookies kept by session).
    """
    current = url
    for _hop in range(_FILEKEEPER_MAX_REDIRECTS + 1):
        if not allow(current):
            return 0, "", current, False
        timeout = _remaining(deadline, 20.0)
        if timeout <= 0.5:
            return 0, "", current, False
        fn = getattr(session, "post" if method == "POST" else "get", None)
        if not callable(fn):
            return 0, "", current, False
        kwargs: dict[str, Any] = {"headers": headers, "timeout": timeout, "allow_redirects": False, "stream": True}
        if method == "POST":
            kwargs["data"] = data or {}
        response = _call(fn, current, **kwargs)
        try:
            status = int(getattr(response, "status_code", 0) or 0)
            location = _headers_of(response).get("location", "").strip()
            if location and status in {301, 302, 303, 307, 308}:
                nxt = urljoin(current, location)
                if not _filekeeper_origin(nxt):
                    return status, "", nxt, True
                # The site moves the file code into a cookie and redirects with a GET.
                current, method, data = nxt, "GET", None
                continue
            return status, _read(response, 1_000_000), current, False
        finally:
            _close(response)
    return 0, "", current, False


def resolve_filekeeper(
    session: Any, url: str, *, user_agent: str, allow: Callable[[str], bool], deadline: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Hydra 4.3 ``FileKeeperApi.getDownloadUrl`` for GameSourceHub's resolver."""
    page_url = str(url or "").strip()
    if not is_filekeeper_url(page_url):
        return {"status": "unsupported", "urls": []}
    if page_url.startswith("http://"):
        page_url = "https://" + page_url[len("http://"):]
    headers = {"User-Agent": user_agent}
    status, text, final, left = _filekeeper_request(session, page_url, headers=headers, allow=allow, deadline=deadline)
    meta: dict[str, Any] = {"http_status": status, "transient_failure": status == 429 or status >= 500}
    if status == 404:
        return {**meta, "status": "broken", "urls": [], "error": "FileKeeper: file not found or deleted"}
    if left or not (200 <= status < 300):
        return {**meta, "status": "unresolved", "urls": [], "error": f"FileKeeper returned HTTP {status}"}
    code = _data_attr(text, "code")
    if not code:
        challenge = any(x in text[:150000].casefold() for x in ("cf-turnstile", "challenge-platform", "cf_chl_"))
        return {**meta, "status": "interactive_required" if challenge else "unresolved", "challenge": challenge,
                "urls": [], "error": "FileKeeper download form not found"}
    if str(_data_attr(text, "has-password") or "").casefold() == "true":
        return {**meta, "status": "interactive_required", "password_required": True, "urls": [],
                "error": "FileKeeper file is password protected"}
    if str(_data_attr(text, "has-captcha") or "").casefold() == "true":
        return {**meta, "status": "interactive_required", "challenge": True, "urls": [],
                "error": "FileKeeper requires a captcha for this file"}
    try:
        countdown = float(_data_attr(text, "countdown") or 0)
    except ValueError:
        countdown = 0.0
    countdown = max(0.0, min(countdown, _FILEKEEPER_MAX_COUNTDOWN))
    if countdown:
        if deadline is not None and time.monotonic() + countdown + 3.0 > deadline:
            return {**meta, "status": "unresolved", "urls": [], "transient_failure": True,
                    "error": "FileKeeper countdown exceeds the resolver budget"}
        sleep(countdown)  # honour the page countdown in case the server enforces it
    form = {
        "op": "download2",
        "id": code,
        "rand": _data_attr(text, "rand") or "",
        "referer": _data_attr(text, "referer") or "",
        "method_free": _data_attr(text, "method") or "Free download",
        "down_direct": "1",
    }
    post_headers = {**headers, "Content-Type": "application/x-www-form-urlencoded", "Referer": final}
    status, _body, target, left = _filekeeper_request(
        session, final, headers=post_headers, allow=allow, deadline=deadline, method="POST", data=form,
    )
    meta["http_status"] = status
    if not left or not target.startswith("https://") or not allow(target):
        return {**meta, "status": "unresolved", "urls": [], "countdown_seconds": countdown,
                "error": "FileKeeper did not return a download link"}
    return {**meta, "status": "resolved", "urls": [target], "countdown_seconds": countdown}


# ------------------------------------------------------------------------- FuckingFast

def fuckingfast_host(url: str) -> str | None:
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return None
    host = (parts.hostname or "").casefold().rstrip(".").removeprefix("www.")
    return host if host in _FUCKINGFAST_HOSTS else None


def fuckingfast_go_path(url: str, text: str) -> str | None:
    """``/f/<id>/go`` for this page, only when the page's own button posts there.

    Hydra matches the button's file id so a slow navigation cannot read another page.
    """
    try:
        file_id = next((x for x in (urlsplit(url).path or "").split("/") if x), "")
    except ValueError:
        return None
    if not file_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", file_id):
        return None
    expected = f"/f/{file_id}/go"
    for m in _GO_PATH_RE.finditer(str(text or "")):
        if m.group(1) == expected:
            return expected
    return None


def resolve_fuckingfast_go(
    session: Any, page_url: str, text: str, *, user_agent: str, allow: Callable[[str], bool],
    deadline: float | None = None,
) -> dict[str, Any]:
    """Hydra 4.3 FuckingFast flow: POST ``/f/<id>/go`` (htmx) → ``HX-Redirect``."""
    host = fuckingfast_host(page_url)
    if not host:
        return {"status": "unsupported", "urls": []}
    low = str(text or "")[:150000].casefold()
    if "file not found or deleted" in low:
        return {"status": "broken", "urls": [], "error": "FuckingFast: file not found or deleted"}
    if "rate limit" in low:
        return {"status": "unresolved", "urls": [], "transient_failure": True, "error": "FuckingFast: rate limit"}
    go_path = fuckingfast_go_path(page_url, text)
    if not go_path:
        challenge = any(x in low for x in _FF_CHALLENGE_MARKERS)
        return {"status": "interactive_required" if challenge else "unresolved", "challenge": challenge, "urls": []}
    page = page_url.split("#", 1)[0]
    go_url = f"https://{host}{go_path}"
    timeout = _remaining(deadline, 20.0)
    post = getattr(session, "post", None)
    if timeout <= 0.5 or not callable(post) or not allow(go_url):
        return {"status": "unresolved", "urls": []}
    headers = {"User-Agent": user_agent, "HX-Request": "true", "HX-Current-URL": page, "Referer": page}
    response = _call(post, go_url, headers=headers, timeout=timeout, allow_redirects=False, stream=True)
    try:
        status = int(getattr(response, "status_code", 0) or 0)
        redirect = _headers_of(response).get("hx-redirect", "").strip()
    finally:
        _close(response)
    if status == 429:
        return {"status": "unresolved", "urls": [], "http_status": status, "transient_failure": True,
                "error": "FuckingFast: rate limit"}
    target = urljoin(go_url, redirect) if redirect else ""
    # Hydra only trusts an HX-Redirect that stays on FuckingFast (https).
    if not target.startswith("https://") or not fuckingfast_host(target) or not allow(target):
        return {"status": "unresolved", "urls": [], "http_status": status,
                "error": f"FuckingFast: no download link (HTTP {status})"}
    return {"status": "resolved", "urls": [target], "http_status": status}


# ----------------------------------------------------------------------------- GoFile

def extract_gofile_salt(script: str) -> str:
    """Read the website-token salt from GoFile's script without executing it."""
    text = str(script or "")
    for pattern in (r'::([0-9a-f]{12,32})["\'`]', r'["\'`]([0-9a-f]{14})["\'`]'):
        hits = re.findall(pattern, text, re.I)
        if hits:
            return str(hits[-1]).lower()  # minified bundles often carry stale examples first
    return ""


def _gofile_discovered_script_url(session: Any, *, user_agent: str, allow: Callable[[str], bool]) -> str | None:
    """Discover GoFile's current WT script from its own homepage, without JS execution."""
    get = getattr(session, "get", None)
    if not callable(get) or not allow(_GOFILE_HOME):
        return None
    try:
        response = _call(get, _GOFILE_HOME, headers={"User-Agent": user_agent, "Accept": "text/html,application/xhtml+xml"},
                         timeout=8, allow_redirects=False, stream=True)
    except Exception:
        return None
    try:
        if int(getattr(response, "status_code", 0) or 0) != 200:
            return None
        match = _GOFILE_SCRIPT_RE.search(_read(response, 512 * 1024))
    finally:
        _close(response)
    if not match:
        return None
    candidate = urljoin(_GOFILE_HOME, html.unescape(match.group(1)).strip())
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return None
    host = (parts.hostname or "").casefold().rstrip(".")
    if parts.scheme != "https" or not (host == "gofile.io" or host.endswith(".gofile.io")) or not allow(candidate):
        return None
    return candidate


def gofile_salt(session: Any, *, user_agent: str, allow: Callable[[str], bool]) -> str:
    now = time.monotonic()
    with _GOFILE_SALT_LOCK:
        if _GOFILE_SALT["value"] and now - float(_GOFILE_SALT["at"]) < _GOFILE_SALT_TTL:
            return str(_GOFILE_SALT["value"])
    salt, source = "", "fallback"
    get = getattr(session, "get", None)
    if callable(get):
        # Try the stable official locations first; only spend a homepage request when
        # GoFile moved them. This keeps the normal path cheap on ARM/SBC deployments.
        script_urls = list(_GOFILE_SCRIPTS)
        discovered_attempted = False
        index = 0
        while index < len(script_urls):
            script = script_urls[index]; index += 1
            if not script or not allow(script):
                continue
            try:
                response = _call(get, script, headers={"User-Agent": user_agent, "Referer": _GOFILE_HOME,
                                                       "Accept": "application/javascript,text/javascript,*/*;q=0.8"},
                                 timeout=10, allow_redirects=False, stream=True)
            except Exception:
                # GoFile unreachable (connection refused/timed out): every other script
                # location would wait as long. Keep the known salt and let the API call
                # report the outage instead of spending 30 s here first.
                break
            try:
                if int(getattr(response, "status_code", 0) or 0) == 200:
                    body = _read(response, 768 * 1024)
                    if not body.lstrip().startswith("<"):
                        salt = extract_gofile_salt(body)
            finally:
                _close(response)
            if salt:
                source = script
                break
            if index >= len(script_urls) and not discovered_attempted:
                discovered_attempted = True
                discovered = _gofile_discovered_script_url(session, user_agent=user_agent, allow=allow)
                if discovered and discovered not in script_urls:
                    script_urls.append(discovered)
    with _GOFILE_SALT_LOCK:
        _GOFILE_SALT.update(value=salt or _GOFILE_SALT_FALLBACK, at=now, source=source)
        return str(_GOFILE_SALT["value"])


def gofile_salt_source() -> str:
    with _GOFILE_SALT_LOCK:
        return str(_GOFILE_SALT.get("source") or "fallback")


def gofile_website_token(account_token: str, *, user_agent: str, salt: str, now: float | None = None) -> str:
    slot = int((time.time() if now is None else now) // 14400)
    raw = f"{user_agent}::{GOFILE_LANGUAGE}::{account_token}::{slot}::{salt}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def reset_for_tests() -> None:
    with _GOFILE_SALT_LOCK:
        _GOFILE_SALT.update(value="", at=0.0, source="fallback")


# ------------------------------------------------------------------------ Page signals

# Visible removal notices on hoster landing pages (MediaFire, MegaUp, Send, XFileSharing
# and YetiShare themes). Only checked on the rendered text, never inside scripts/styles.
_REMOVED_TEXT_RE = re.compile(
    r"file\s+(?:not\s+found|was\s+(?:deleted|removed)|has\s+been\s+(?:deleted|removed)|is\s+no\s+longer\s+available|"
    r"does\s+not\s+exist|you\s+(?:requested|were\s+looking\s+for)\s+(?:could\s+not\s+be|was\s+not)\s+found)|"
    r"no\s+such\s+file|invalid\s+or\s+deleted\s+file|the\s+file\s+you\s+are\s+trying\s+to\s+download\s+is\s+no\s+longer|"
    r"requested\s+file\s+relocated|this\s+file\s+(?:has\s+been|was)\s+(?:deleted|removed)",
    re.I,
)
_ERROR_QUERY_RE = re.compile(r"removed|deleted|not\s*found|expired|inactivity|no\s*longer|does\s*not\s*exist", re.I)
_REFERRER_RE = re.compile(r"referr?er\s+not\s+allowed|does\s+not\s+have\s+approval\s+to\s+link", re.I)
# Markers of an *active* challenge: challenge-page scripts, or a widget element in the
# markup. A bare « captcha » word is not one (MediaFire ships ``#form_captcha`` CSS on
# every page; hosts load a Turnstile only for their bug-report form).
# Cloudflare also loads a passive ``/cdn-cgi/challenge-platform/scripts/jsd/main.js`` on
# ordinary pages (seen on MediaFire and Send pages that download fine); only the
# interstitial's own markers count.
_CHALLENGE_SCRIPT_MARKERS = ("cf_chl_", "<title>just a moment", "challenge-platform/h/", "challenges.cloudflare.com/turnstile")
_CHALLENGE_ELEMENT_RE = re.compile(
    r"<(?:div|span|iframe|form)\b[^>]*(?:class\s*=\s*[\"'][^\"']*\b(?:cf-turnstile|g-recaptcha|h-captcha)\b|"
    r"\bdata-sitekey\s*=|src\s*=\s*[\"'][^\"']*(?:recaptcha|hcaptcha|turnstile))",
    re.I,
)
_SCRIPT_STYLE_RE = re.compile(r"(?is)<(script|style|noscript)\b.*?</\1\s*>")
_TAG_RE = re.compile(r"(?s)<[^>]+>")


def visible_text(text: str, cap: int = 400_000) -> str:
    body = _SCRIPT_STYLE_RE.sub(" ", str(text or "")[:cap])
    return re.sub(r"\s+", " ", html.unescape(_TAG_RE.sub(" ", body))).strip()


def page_signals(text: str, *, status: int = 0, final_url: str = "") -> dict[str, Any]:
    """What a hoster landing page says about its file, without guessing.

    ``reason`` is one of ``file_removed`` (HTTP 404/410, an error redirect or a visible
    removal notice), ``source_referrer_required`` (the host only serves visits from the
    publishing site), ``challenge_page`` (an active CAPTCHA/Cloudflare check) or ``None``.
    """
    raw = str(text or "")
    try:
        parts = urlsplit(str(final_url or ""))
    except ValueError:
        parts = urlsplit("")
    error_target = parts.path.casefold().startswith(("/error", "/error.php")) or "errno=" in (parts.query or "")
    error_query = html.unescape(re.sub(r"\+", " ", parts.query or ""))
    shown = visible_text(raw)
    out: dict[str, Any] = {"removed": False, "referrer_required": False, "challenge": False, "reason": None}
    if _REFERRER_RE.search(error_query) or _REFERRER_RE.search(shown[:20000]):
        out.update(referrer_required=True, reason="source_referrer_required")
        return out
    if int(status or 0) in {404, 410} or (error_target and (_ERROR_QUERY_RE.search(error_query) or "errno=" in (parts.query or ""))) \
            or _REMOVED_TEXT_RE.search(shown[:20000]):
        out.update(removed=True, reason="file_removed")
        return out
    if active_challenge(raw):
        out.update(challenge=True, reason="challenge_page")
    return out


def active_challenge(text: str) -> bool:
    """An active CAPTCHA/Cloudflare check on the page. Cloudflare's passive script
    (``/cdn-cgi/challenge-platform/scripts/...``), present on ordinary pages, is not one."""
    raw = str(text or "")[:400_000]
    low = raw.casefold()
    return any(marker in low for marker in _CHALLENGE_SCRIPT_MARKERS) \
        or bool(_CHALLENGE_ELEMENT_RE.search(_SCRIPT_STYLE_RE.sub(" ", raw)))


def _response_text(response: Any) -> str:
    text = getattr(response, "text", None)
    if isinstance(text, str):
        return text
    return _read(response, 2_000_000)


def _response_status(response: Any) -> int:
    try:
        return int(getattr(response, "status_code", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _safe_name(value: str) -> str | None:
    name = html.unescape(str(value or "")).strip().rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    if not name or len(name) > 255 or any(ord(c) < 32 for c in name):
        return None
    return name


def _remote_failure(status: int, *, retry_after: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"status": "unresolved", "urls": [], "http_status": status}
    if status == 429 or status >= 500 or status == 0:
        out["transient_failure"] = True
        out["reason"] = "rate_limited" if status == 429 else "upstream_unavailable"
    return out


def cloudflare_challenge_result(status: int) -> dict[str, Any]:
    return {"status": "interactive_required", "urls": [], "http_status": status,
            "challenge": True, "reason": UPSTREAM_CLOUDFLARE_CHALLENGE}


# ------------------------------------------------------------------------- Send (XFS)

SENDNOW_HOSTS = ("send.now", "send.cm")
_SENDNOW_PATH_RE = re.compile(r"^/(?:d/)?([A-Za-z0-9]{3,24})(?:/|$)")
_SENDNOW_CDN_RE = re.compile(r"^dl[0-9]{1,6}\.usercdn\.com$")
_HIDDEN_INPUT_RE = re.compile(r"<input\b[^>]*>", re.I)


def sendnow_host(url: str) -> str | None:
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return None
    host = (parts.hostname or "").casefold().rstrip(".").removeprefix("www.")
    return host if host in SENDNOW_HOSTS and parts.scheme in {"http", "https"} else None


def _form_fields(block: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for tag in _HIDDEN_INPUT_RE.findall(block):
        if not re.search(r"type\s*=\s*[\"']?hidden", tag, re.I):
            continue
        name = re.search(r"name\s*=\s*[\"']([^\"']{1,64})[\"']", tag, re.I)
        value = re.search(r"value\s*=\s*[\"']([^\"']{0,512})[\"']", tag, re.I)
        if name:
            fields[name.group(1)] = html.unescape(value.group(1)) if value else ""
    return fields


def parse_sendnow_page(text: str) -> dict[str, Any]:
    """Free-download form and the facts the page itself declares (name, size, SHA-256)."""
    raw = str(text or "")
    out: dict[str, Any] = {"form": None}
    m = re.search(r"<form\b[^>]*\bid\s*=\s*[\"']F1[\"'][^>]*>(.*?)(?:</form>|$)", raw[:600_000], re.I | re.S)
    block = m.group(1)[:20_000] if m else ""
    fields = _form_fields(block) if block else {}
    if fields.get("op") == "download2" and re.fullmatch(r"[A-Za-z0-9]{4,24}", fields.get("id") or ""):
        out["form"] = fields
    # « <a href="https://send.now/<id>" …>Name.rar - 2110469580</a> » in the share snippet.
    if fields.get("id"):
        size_m = re.search(r">([^<>]{1,255}?) - ([0-9]{1,15})</a>", raw)
        if size_m:
            out["filename"] = _safe_name(size_m.group(1))
            out["size"] = int(size_m.group(2))
    sha = re.search(r"SHA-256:\s*(?:&nbsp;|\s|<[^>]+>)*([0-9a-f]{64})\b", raw, re.I)
    if sha:
        out["sha256"] = sha.group(1).lower()
    low = raw[:400_000].casefold()
    out["countdown"] = bool(re.search(r"id\s*=\s*[\"']countdown|class\s*=\s*[\"'][^\"']*\bseconds\b", low))
    return out


def resolve_sendnow(
    session: Any, url: str, *, user_agent: str, allow: Callable[[str], bool], deadline: float | None = None,
) -> dict[str, Any]:
    """Send (send.now / send.cm) free download: the page's own form, then one redirect.

    Observed on 22 December 2026: the landing page carries the XFileSharing form ``F1``
    (``op=download2``, file id, ``rand``) with no CAPTCHA and no countdown; posting it back
    answers 302 to ``https://dl<N>.usercdn.com/d/<token>/<name>``, which serves the file
    (byte ranges accepted) only with ``Referer: https://send.now/``. The page also states
    the exact size and SHA-256; both are returned as declared by the host, not verified.
    A CAPTCHA or countdown on the page stops the flow as interactive.
    """
    host = sendnow_host(url)
    if not host:
        return {"status": "unsupported", "urls": []}
    page = "https://send.now" + (urlsplit(url).path or "/")
    if not _SENDNOW_PATH_RE.match(urlsplit(page).path or ""):
        return {"status": "unsupported", "urls": []}
    headers = {"User-Agent": user_agent, "Accept": "text/html,application/xhtml+xml"}
    timeout = _remaining(deadline, 20.0)
    if timeout <= 0.5 or not allow(page):
        return {"status": "unresolved", "urls": [], "transient_failure": True, "reason": "upstream_unavailable"}
    response = session.get(page, headers=headers, timeout=timeout, allow_redirects=True)
    try:
        status = _response_status(response)
        text = _response_text(response) if status else ""
        final = str(getattr(response, "url", "") or page)
    finally:
        _close(response)
    signals = page_signals(text, status=status, final_url=final)
    if signals["removed"]:
        return {"status": "broken", "urls": [], "http_status": status, "reason": "file_removed"}
    if status != 200:
        return _remote_failure(status)
    if signals["challenge"]:
        return {"status": "interactive_required", "urls": [], "http_status": status, "challenge": True,
                "reason": "challenge_page"}
    facts = parse_sendnow_page(text)
    form = facts.get("form")
    if not form:
        return {"status": "unresolved", "urls": [], "http_status": status, "reason": "download_form_not_found"}
    if facts.get("countdown"):
        return {"status": "interactive_required", "urls": [], "http_status": status,
                "reason": "countdown_page", "interactive_required": True}
    post_url = final if sendnow_host(final) else page
    timeout = _remaining(deadline, 20.0)
    if timeout <= 0.5 or not allow(post_url):
        return {"status": "unresolved", "urls": [], "transient_failure": True, "reason": "upstream_unavailable"}
    post_headers = {**headers, "Referer": post_url, "Origin": "https://send.now",
                    "Content-Type": "application/x-www-form-urlencoded"}
    response = session.post(post_url, data=form, headers=post_headers, timeout=timeout, allow_redirects=False)
    try:
        code = _response_status(response)
        location = _headers_of(response).get("location", "").strip()
        body = _response_text(response) if code == 200 else ""
    finally:
        _close(response)
    if code not in {301, 302, 303, 307, 308} or not location:
        if code == 200 and page_signals(body, status=code)["challenge"]:
            return {"status": "interactive_required", "urls": [], "http_status": code, "challenge": True,
                    "reason": "challenge_page"}
        if code == 429 or code >= 500:
            return _remote_failure(code)
        return {"status": "unresolved", "urls": [], "http_status": code, "reason": "download_action_no_link"}
    target = urljoin(post_url, location)
    tp = urlsplit(target)
    t_host = (tp.hostname or "").casefold()
    if tp.scheme != "https" or not _SENDNOW_CDN_RE.fullmatch(t_host) or not allow(target):
        return {"status": "unresolved", "urls": [], "http_status": code, "reason": "unexpected_redirect_host",
                "redirect_host": t_host[:120]}
    meta: dict[str, Any] = {"headers": {"Referer": "https://send.now/"}}
    name = _safe_name(unquote(tp.path.rsplit("/", 1)[-1])) or facts.get("filename")
    if name:
        meta["filename"] = name
    if isinstance(facts.get("size"), int):
        meta["content_length_hint"] = facts["size"]
    if facts.get("sha256"):
        meta["declared_sha256"] = facts["sha256"]
    return {"status": "resolved", "urls": [target], "http_status": code, "target_metadata": {target: meta},
            "declared_size": facts.get("size"), "declared_sha256": facts.get("sha256")}


# -------------------------------------------------------------------- Google Drive

GDRIVE_DOWNLOAD = "https://drive.usercontent.google.com/download"
_GDRIVE_ID_RE = re.compile(r"[A-Za-z0-9_-]{20,128}")


def google_drive_file_id(url: str) -> str | None:
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return None
    host = (parts.hostname or "").casefold().rstrip(".")
    if host not in {"drive.google.com", "docs.google.com", "drive.usercontent.google.com"}:
        return None
    m = re.match(r"^/(?:file/)?d/([A-Za-z0-9_-]+)", parts.path or "")
    if m and _GDRIVE_ID_RE.fullmatch(m.group(1)):
        return m.group(1)
    for key, value in parse_qsl(parts.query or "", keep_blank_values=False):
        if key == "id" and _GDRIVE_ID_RE.fullmatch(value):
            return value
    return None


def _gdrive_filename(headers: dict[str, str]) -> str | None:
    disposition = headers.get("content-disposition", "")
    m = re.search(r"filename\*=UTF-8''([^;]+)", disposition, re.I) or re.search(r'filename="?([^";]+)"?', disposition, re.I)
    return _safe_name(unquote(m.group(1))) if m else None


def resolve_google_drive(
    session: Any, url: str, *, user_agent: str, allow: Callable[[str], bool], deadline: float | None = None,
) -> dict[str, Any]:
    """Public Google Drive file: the download endpoint, then its « Download anyway » form.

    Observed on 22 December 2026: ``drive.usercontent.google.com/download?id=…&export=download``
    either serves the file (small files) or a « Virus scan warning » page whose GET form
    (``id``, ``export``, ``confirm``, ``uuid``) leads to the file; deleted files answer 404.
    Private files, folders and exhausted download quotas are reported, never worked around.
    """
    try:
        path = urlsplit(str(url or "")).path or ""
    except ValueError:
        path = ""
    if "/folders/" in path or "/drive/folders" in path:
        return {"status": "unresolved", "urls": [], "reason": "folder_not_expanded"}
    file_id = google_drive_file_id(url)
    if not file_id:
        return {"status": "unsupported", "urls": []}
    start = f"{GDRIVE_DOWNLOAD}?id={quote(file_id, safe='')}&export=download"
    timeout = _remaining(deadline, 20.0)
    if timeout <= 0.5 or not allow(start):
        return {"status": "unresolved", "urls": [], "transient_failure": True, "reason": "upstream_unavailable"}
    headers = {"User-Agent": user_agent, "Accept": "*/*", "Range": "bytes=0-0"}
    response = session.get(start, headers=headers, timeout=timeout, allow_redirects=True, stream=True)
    try:
        status = _response_status(response)
        rh = _headers_of(response)
        ctype = rh.get("content-type", "").casefold()
        final = str(getattr(response, "url", "") or start)
        is_html = "html" in ctype
        text = _read(response, 200_000) if is_html else ""
    finally:
        _close(response)
    if status in {404, 410}:
        return {"status": "broken", "urls": [], "http_status": status, "reason": "file_removed"}
    if status in {401, 403} or "accounts.google.com" in final:
        return {"status": "interactive_required", "urls": [], "http_status": status,
                "authentication_required": True, "reason": "private_file"}
    if status == 429 or status >= 500 or status == 0:
        return _remote_failure(status)
    if status in {200, 206} and not is_html:
        meta: dict[str, Any] = {}
        name = _gdrive_filename(rh)
        if name:
            meta["filename"] = name
        m = re.search(r"/([0-9]{1,15})$", rh.get("content-range", ""))
        if m:
            meta["content_length_hint"] = int(m.group(1))
        return {"status": "resolved", "urls": [start], "http_status": status, "target_metadata": {start: meta}}
    shown = visible_text(text)
    if re.search(r"too many users have viewed or downloaded|quota (?:for this file )?(?:has been|is) exceeded", shown, re.I):
        return {"status": "unresolved", "urls": [], "http_status": status, "transient_failure": True,
                "reason": "download_quota_exceeded"}
    if re.search(r"you need access|request access|sign in", shown, re.I):
        return {"status": "interactive_required", "urls": [], "http_status": status,
                "authentication_required": True, "reason": "private_file"}
    m = re.search(r"<form\b[^>]*\bid\s*=\s*[\"']download-form[\"'][^>]*>(.*?)</form>", text, re.I | re.S)
    action = re.search(r"<form\b[^>]*\bid\s*=\s*[\"']download-form[\"'][^>]*action\s*=\s*[\"']([^\"']+)[\"']", text, re.I)
    if not m:
        return {"status": "unresolved", "urls": [], "http_status": status, "reason": "download_form_not_found"}
    fields = _form_fields(m.group(1))
    target_base = urljoin(start, html.unescape(action.group(1))) if action else GDRIVE_DOWNLOAD
    if urlsplit(target_base).hostname != "drive.usercontent.google.com" or fields.get("id") != file_id:
        return {"status": "unresolved", "urls": [], "http_status": status, "reason": "unexpected_form"}
    query = [(k, fields[k]) for k in ("id", "export", "confirm", "uuid", "at") if fields.get(k)]
    target = target_base.split("?", 1)[0] + "?" + "&".join(f"{k}={quote(v, safe='')}" for k, v in query)
    if not allow(target):
        return {"status": "unresolved", "urls": [], "reason": "unexpected_form"}
    meta = {}
    name_m = re.search(r'class\s*=\s*["\']uc-name-size["\'][^>]*>\s*<a[^>]*>([^<]{1,255})</a>', text, re.I)
    if name_m and _safe_name(name_m.group(1)):
        meta["filename"] = _safe_name(name_m.group(1))
    return {"status": "resolved", "urls": [target], "http_status": status, "target_metadata": {target: meta},
            "confirm_form": True}


# ------------------------------------------------------------------------- MegaUp

_MEGAUP_LINK_RE = re.compile(r"https://download\.megaup\.net/\?url=[A-Za-z0-9%+/=_.-]{16,4000}")
_MEGAUP_WAIT_RE = re.compile(r"var\s+seconds\s*=\s*([0-9]{1,3})\s*;")
_MEGAUP_MAX_WAIT = 10.0


def is_megaup_page(url: str) -> bool:
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return False
    return (parts.hostname or "").casefold().rstrip(".").removeprefix("www.") == "megaup.net" \
        and len([x for x in (parts.path or "").split("/") if x]) >= 1


def parse_megaup_page(text: str) -> dict[str, Any]:
    raw = str(text or "")
    out: dict[str, Any] = {}
    link = _MEGAUP_LINK_RE.search(raw)
    if link:
        out["link"] = html.unescape(link.group(0))
    wait = _MEGAUP_WAIT_RE.search(raw)
    if wait:
        out["countdown"] = float(wait.group(1))
    info = re.search(r"<strong>\s*([^<>]{1,255}?)\s*\(([0-9.,]+\s*[KMGT]?B)\)\s*</strong>", raw, re.I)
    if info:
        out["filename"] = _safe_name(info.group(1))
        out["declared_size_text"] = info.group(2)
    return out


def resolve_megaup(
    session: Any, url: str, *, user_agent: str, allow: Callable[[str], bool], deadline: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """MegaUp: public page with a short countdown, then ``download.megaup.net/?url=…``.

    Observed on 22 December 2026: the page (no CAPTCHA) embeds the download link revealed
    after a 2 s countdown, but ``download.megaup.net`` answers HTTP 403 with
    ``cf-mitigated: challenge`` (Cloudflare managed challenge). That step needs a browser a
    person controls; it is reported as interactive, never presented as a file. The page URL
    itself (which ends with the archive name) is never returned as a download.
    """
    if not is_megaup_page(url):
        return {"status": "unsupported", "urls": []}
    timeout = _remaining(deadline, 20.0)
    if timeout <= 0.5 or not allow(url):
        return {"status": "unresolved", "urls": [], "transient_failure": True, "reason": "upstream_unavailable"}
    response = session.get(url, headers={"User-Agent": user_agent, "Accept": "text/html"}, timeout=timeout,
                           allow_redirects=True)
    try:
        status = _response_status(response)
        if has_cloudflare_challenge(response):
            return cloudflare_challenge_result(status)
        text = _response_text(response) if status else ""
        final = str(getattr(response, "url", "") or url)
    finally:
        _close(response)
    signals = page_signals(text, status=status, final_url=final)
    if signals["removed"]:
        return {"status": "broken", "urls": [], "http_status": status, "reason": "file_removed"}
    if signals["challenge"]:
        return {"status": "interactive_required", "urls": [], "http_status": status, "challenge": True,
                "reason": "challenge_page"}
    if status != 200:
        return _remote_failure(status)
    facts = parse_megaup_page(text)
    if not facts.get("link"):
        return {"status": "unresolved", "urls": [], "http_status": status, "reason": "download_link_not_found"}
    link = facts["link"]
    if not allow(link):
        return {"status": "unresolved", "urls": [], "reason": "unexpected_redirect_host"}
    wait = max(0.0, min(float(facts.get("countdown") or 0.0), _MEGAUP_MAX_WAIT))
    if deadline is not None and time.monotonic() + wait + 3.0 > deadline:
        return {"status": "unresolved", "urls": [], "transient_failure": True, "reason": "countdown_exceeds_budget"}
    if wait:
        sleep(wait)  # the page enables its link only after this countdown
    timeout = _remaining(deadline, 15.0)
    response = session.get(link, headers={"User-Agent": user_agent, "Referer": url, "Accept": "*/*"},
                           timeout=timeout, allow_redirects=False, stream=True)
    try:
        code = _response_status(response)
        rh = _headers_of(response)
        challenge = has_cloudflare_challenge(response)
        if not challenge and code in {200, 403, 503} and "html" in rh.get("content-type", "").casefold():
            challenge = active_challenge(_read(response, 65536))
    finally:
        _close(response)
    meta: dict[str, Any] = {}
    if facts.get("filename"):
        meta["filename"] = facts["filename"]
    if challenge:
        return {"status": "interactive_required", "urls": [], "http_status": code, "challenge": True,
                "reason": "download_step_challenge", "challenge_host": "download.megaup.net"}
    location = rh.get("location", "").strip()
    if code in {301, 302, 303, 307, 308} and location:
        target = urljoin(link, location)
        if target.startswith("https://") and allow(target):
            return {"status": "resolved", "urls": [target], "http_status": code, "target_metadata": {target: meta}}
        return {"status": "unresolved", "urls": [], "http_status": code, "reason": "unexpected_redirect_host"}
    if code in {200, 206} and "html" not in rh.get("content-type", "").casefold():
        return {"status": "resolved", "urls": [link], "http_status": code, "target_metadata": {link: meta}}
    if code in {404, 410}:
        return {"status": "broken", "urls": [], "http_status": code, "reason": "file_removed"}
    failure = _remote_failure(code)
    failure.setdefault("reason", "download_action_no_link")
    return failure


# ------------------------------------------------------------------------- Pixeldrain

_PIXELDRAIN_ID_RE = re.compile(r"^/(u|l)/([A-Za-z0-9]{4,32})")


def pixeldrain_share(url: str) -> tuple[str, str] | None:
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return None
    host = (parts.hostname or "").casefold().rstrip(".")
    if not (host.startswith("pixeldrain.") or host == "pixeldra.in"):
        return None
    m = _PIXELDRAIN_ID_RE.match(parts.path or "")
    return (m.group(1), m.group(2)) if m else None


def resolve_pixeldrain(
    session: Any, url: str, *, user_agent: str, allow: Callable[[str], bool], deadline: float | None = None,
) -> dict[str, Any]:
    """Pixeldrain public API: ``/api/file/<id>/info`` and ``/api/list/<id>``.

    Observed on 22 December 2026: the info call answers name, size, SHA-256 and an
    ``availability`` code (empty when the file downloads freely). A file behind the
    host's own CAPTCHA (``…captcha_required``) is interactive; a missing file is broken.
    """
    share = pixeldrain_share(url)
    if not share:
        return {"status": "unsupported", "urls": []}
    kind, ident = share
    headers = {"User-Agent": user_agent, "Accept": "application/json"}
    api = f"https://pixeldrain.com/api/{'list' if kind == 'l' else 'file'}/{ident}" + ("" if kind == "l" else "/info")
    timeout = _remaining(deadline, 15.0)
    if timeout <= 0.5 or not allow(api):
        return {"status": "unresolved", "urls": [], "transient_failure": True, "reason": "upstream_unavailable"}
    response = session.get(api, headers=headers, timeout=timeout, allow_redirects=False)
    try:
        status = _response_status(response)
        try:
            payload = response.json()
        except Exception:
            payload = {}
    finally:
        _close(response)
    payload = payload if isinstance(payload, dict) else {}
    if status == 404 or payload.get("value") in {"not_found", "file_not_found"}:
        return {"status": "broken", "urls": [], "http_status": status, "reason": "file_removed"}
    if status == 429 or status >= 500 or status == 0:
        return _remote_failure(status)
    files = payload.get("files") if kind == "l" else [payload]
    if not isinstance(files, list) or (status != 200 and not files):
        return {"status": "unresolved", "urls": [], "http_status": status, "reason": "download_action_no_link"}
    urls: list[str] = []
    meta: dict[str, Any] = {}
    blocked: list[str] = []
    for row in files[:512]:
        if not isinstance(row, dict):
            continue
        fid = str(row.get("id") or "")
        if not re.fullmatch(r"[A-Za-z0-9]{4,32}", fid):
            continue
        availability = str(row.get("availability") or "").casefold()
        if availability:
            blocked.append(availability)
            continue
        target = f"https://pixeldrain.com/api/file/{fid}?download"
        info: dict[str, Any] = {}
        if _safe_name(str(row.get("name") or "")):
            info["filename"] = _safe_name(str(row.get("name")))
        if isinstance(row.get("size"), int) and row["size"] >= 0:
            info["content_length_hint"] = row["size"]
        if re.fullmatch(r"[0-9a-f]{64}", str(row.get("hash_sha256") or "")):
            info["declared_sha256"] = row["hash_sha256"]
        urls.append(target)
        meta[target] = info
    if urls:
        out = {"status": "resolved", "urls": urls, "http_status": status, "target_metadata": meta}
        if blocked:
            out.update(listing_complete=False, listing_truncated=True)
        return out
    if blocked:
        captcha = any("captcha" in b for b in blocked)
        if captcha:
            return {"status": "interactive_required", "urls": [], "http_status": status, "challenge": True,
                    "reason": "host_captcha_required", "availability": blocked[0][:64]}
        return {"status": "broken", "urls": [], "http_status": status, "reason": "file_unavailable",
                "availability": blocked[0][:64]}
    return {"status": "unresolved", "urls": [], "http_status": status, "reason": "download_action_no_link"}
