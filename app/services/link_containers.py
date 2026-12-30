from __future__ import annotations

"""Container-link extraction helpers for PearCrypt and FileCrypt.

The public catalogue should contain final hoster URLs whenever they can be obtained at
scrape time.  Runtime resolvers remain a fail-safe for CAPTCHA/password protected
containers or transient upstream failures.

FileCrypt is handled without a browser: fetch the container's DLC file and submit the
DLC payload to the current userscript backend, with dcrypt.it as fallback. PearCrypt is
HTTP-first, with an optional Selenium/Chromium
fallback that mirrors the tiny userscript workflow (open page -> click link button ->
read the dialog).  Browser support is deliberately lazy so non-Docker installs keep
working when Selenium/Chromium are absent.
"""

import html as html_lib
import ipaddress
import json
import os
import re
import signal
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup


FILECRYPT_SUFFIXES = (
    "filecrypt.cc", "filecrypt.to", "filecrypt.co", "filecrypt.org", "filecrypt.is",
)
FILECRYPT_PRIMARY_ENDPOINT = "https://filecrypt.czrsd.com/upload-dlc"
FILECRYPT_DCRYPT_UPLOAD = "https://dcrypt.it/decrypt/upload"
FILECRYPT_DCRYPT_PASTE = "https://dcrypt.it/decrypt/paste"
_DLC_ID_RE = re.compile(r"DownloadDLC\(\s*['\"]?([^'\")\s]+)", re.I)
_URL_RE = re.compile(r"https?://[^\s<>'\"`]+", re.I)


def _host(url: str) -> str:
    try:
        return (urlparse(str(url or "")).hostname or "").casefold().rstrip(".")
    except Exception:
        return ""


def is_filecrypt(url: str) -> bool:
    host = _host(url)
    if not host:
        return False
    return any(host == suffix or host.endswith("." + suffix) for suffix in FILECRYPT_SUFFIXES)


PEARCRYPT_HOSTS = {"pearcrypt.lol", "www.pearcrypt.lol"}


def is_pearcrypt(url) -> bool:
    """A PearCrypt ``/container/`` link (moved from the astralgames source in 0.1.407)."""
    try:
        return (urlparse(str(url)).hostname or "").lower() in PEARCRYPT_HOSTS and "/container/" in urlparse(str(url)).path
    except Exception:
        return False


def _safe_external_http_url(url: str) -> bool:
    try:
        parsed = urlparse(str(url or ""))
        if parsed.scheme not in {"http", "https"}:
            return False
        host = (parsed.hostname or "").casefold().rstrip(".")
        if not host or host == "localhost" or host.endswith((".localhost", ".local", ".lan", ".internal", ".home", ".home.arpa")):
            return False
        try:
            addr = ipaddress.ip_address(host.strip("[]"))
        except ValueError:
            return True
        return bool(addr.is_global)
    except Exception:
        return False

def _normalize_urls(values: Iterable[Any], *, reject_hosts: set[str] | None = None, limit: int = 200) -> list[str]:
    reject_hosts = {str(x).casefold().rstrip(".") for x in (reject_hosts or set())}
    out: list[str] = []
    for value in values:
        text = html_lib.unescape(str(value or "")).replace("\\/", "/").strip()
        if not text.startswith(("http://", "https://")):
            continue
        try:
            parsed = urlparse(text)
            host = (parsed.hostname or "").casefold().rstrip(".")
        except Exception:
            continue
        if not host or host in reject_hosts or not _safe_external_http_url(text):
            continue
        if text not in out:
            out.append(text)
        if len(out) >= limit:
            break
    return out


def _extract_filecrypt_dlc_id(raw: str) -> str | None:
    soup = BeautifulSoup(raw or "", "html.parser")
    for node in soup.select(".dlcdownload, [onclick*='DownloadDLC'], [onclick*='downloaddlc']"):
        # Current variants may expose the DLC id in a custom attribute rather than
        # only in onclick. Inspect all attributes without relying on their order.
        for key, value in node.attrs.items():
            if isinstance(value, list):
                value = " ".join(str(x) for x in value)
            text = str(value or "").strip()
            m = _DLC_ID_RE.search(text)
            if m:
                return m.group(1).strip()
            if key.casefold() not in {"class", "id", "style", "title", "type", "aria-label"}:
                if re.fullmatch(r"[A-Za-z0-9._-]{5,200}", text):
                    return text
    m = _DLC_ID_RE.search(raw or "")
    if m:
        return m.group(1).strip()
    m = re.search(r"/DLC/([A-Za-z0-9._-]{4,200})\.dlc(?:[?'\"<]|$)", raw or "", re.I)
    return m.group(1) if m else None


def _extract_filecrypt_metadata(raw: str) -> tuple[str | None, str | None]:
    soup = BeautifulSoup(raw or "", "html.parser")
    container = soup.select_one(".window.container.online") or soup
    name_node = container.select_one("h2") if hasattr(container, "select_one") else None
    name = re.sub(r"\s+", " ", name_node.get_text(" ", strip=True)).strip() if name_node else None
    size = None
    try:
        text = container.get_text(" ", strip=True)
        m = re.search(r"\b([0-9]+(?:[.,][0-9]+)?\s*(?:TB|GB|MB|KB))\b", text, re.I)
        size = m.group(1) if m else None
    except Exception:
        pass
    return name or None, size or None

def _session_get(session: Any, url: str, *, headers: dict[str, str], timeout: float):
    from app.services.resolver_transport import request, SafeSession
    base = session.session if isinstance(session, SafeSession) else session
    return request(base, "GET", url, headers=headers, timeout=timeout, impersonate="chrome")


def _session_post(session: Any, url: str, *, headers: dict[str, str] | None = None,
                  data: Any = None, files: Any = None, timeout: float = 30.0, allow_redirects: bool = True):
    from app.services.resolver_transport import request, SafeSession
    base = session.session if isinstance(session, SafeSession) else session
    kwargs = dict(headers=headers or {}, data=data, timeout=timeout, impersonate="chrome")
    if not allow_redirects: kwargs['allow_redirects'] = False
    if files is not None: kwargs["files"] = files
    return request(base, "POST", url, **kwargs)


def _challenge_page(raw: str, status: int | None = None) -> bool:
    soup = BeautifulSoup(str(raw or ''), 'html.parser')
    for node in soup.select('script,style,noscript,[hidden],input[type=hidden]'):
        node.decompose()
    low = soup.get_text(' ', strip=True).casefold()
    return bool(
        soup.select_one('iframe[src*=captcha],.g-recaptcha,.cf-turnstile,[data-sitekey]')
        or
        int(status or 0) in {401, 403, 429, 503}
        or any(x in low for x in (
            "just a moment",
            "verify you are human", "captcha",
        ))
    )


def resolve_filecrypt(
    url: str,
    *,
    session: Any,
    decrypt_endpoint: str = FILECRYPT_PRIMARY_ENDPOINT,
    timeout: float = 30.0,
    user_agent: str = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/128 Safari/537.36",
    container_name: str | None = None,
    container_size: str | None = None,
    referrer: str | None = None,
    public_access: dict | None = None,
    max_depth: int = 2,
    _visited: set[str] | None = None,
) -> dict[str, Any]:
    """Resolve a FileCrypt container to the underlying hoster URLs.

    This follows the same public DLC flow as the referenced userscript, but server-side
    CORS is irrelevant. The current userscript backend (filecrypt.czrsd.com/upload-dlc)
    is preferred; dcrypt.it upload/paste remain independent compatibility fallbacks.
    Nested FileCrypt containers are expanded with a small depth/visited guard.
    """
    result: dict[str, Any] = {
        "resolver": "filecrypt", "container_url": url, "status": "unresolved",
        "urls": [], "http_status": None, "challenge": False,
    }
    visited = _visited if _visited is not None else set()
    canonical = str(url or "").strip()
    if canonical in visited:
        result["status"] = "loop_detected"
        return result
    visited.add(canonical)
    if not is_filecrypt(url):
        result["status"] = "unsupported"
        return result
    headers = {"User-Agent": user_agent, "Referer": url}
    try:
        response = _session_get(session, url, headers=headers, timeout=timeout)
        status = int(getattr(response, "status_code", 0) or 0)
        result["http_status"] = status
        if status in {404, 410}:
            result["status"] = "broken"
            return result
        if status >= 500 or status == 429:
            result.update(status="upstream_timeout" if status != 429 else "rate_limited", transient_failure=True)
            return result
        raw = str(getattr(response, "text", "") or "")
        if _challenge_page(raw, status):
            result.update(status='browser_or_captcha_required', challenge=True, reason='challenge_detected')
            return result
        from app.services.public_link_access import normalize
        access = normalize(public_access, url)
        soup = BeautifulSoup(raw, 'html.parser')
        password_form = next((f for f in soup.select('form') if f.select_one('input[type=password][name]')), None)
        if password_form:
            if not access or access['status'] != 'provided':
                result.update(status='interactive_required', reason='password_required', password_required=True)
                return result
            action = urljoin(url, password_form.get('action') or url)
            if urlparse(action).scheme != 'https' or urlparse(action).netloc != urlparse(url).netloc or password_form.get('method', 'get').casefold() != 'post':
                result.update(status='interactive_required', reason='password_form_not_qualified')
                return result
            field = password_form.select_one('input[type=password][name]')
            if len(password_form.select('input[type=password]')) != 1 or field['name'].casefold() not in {'password','pass','container_password'} or password_form.select_one('input[type=email],input[name=username],input[name=login]'):
                result.update(status='interactive_required', reason='password_form_not_qualified')
                return result
            fields = {i['name']: str(i.get('value', '')) for i in password_form.select('input[type=hidden][name]') if len(i['name']) <= 128 and len(str(i.get('value', ''))) <= 4096}
            if len(fields) > 20:
                result.update(status='interactive_required', reason='password_form_not_qualified')
                return result
            fields[field['name']] = access['value']
            response = _session_post(session, action, headers=headers, data=fields, timeout=timeout, allow_redirects=False)
            if int(getattr(response, 'status_code', 0) or 0) in {301,302,303,307,308}:
                target = urljoin(action, getattr(response, 'headers', {}).get('Location', ''))
                if urlparse(target).scheme != 'https' or urlparse(target).netloc != urlparse(url).netloc:
                    result.update(status='interactive_required', reason='password_redirect_not_qualified')
                    return result
                response = _session_get(session, target, headers=headers, timeout=timeout)
            status = int(getattr(response, 'status_code', 0) or 0)
            raw = str(getattr(response, 'text', '') or '')
            result.update(http_status=status, public_password_attempted=True)
            if _challenge_page(raw, status):
                result.update(status='browser_or_captcha_required', challenge=True, reason='challenge_detected')
                return result
            after = BeautifulSoup(raw, 'html.parser')
            if after.select_one('form input[type=password]'):
                rejected = re.search(r'\b(?:wrong|incorrect|invalid)\s+password\b', after.get_text(' ', strip=True), re.I)
                result.update(status='interactive_required', reason='password_rejected' if rejected else 'password_submission_inconclusive', password_required=True)
                return result
            if not raw.strip():
                result.update(status='interactive_required', reason='password_submission_inconclusive')
                return result
        parsed_name, parsed_size = _extract_filecrypt_metadata(raw)
        effective_name = str(container_name or parsed_name or "FileCrypt container").strip()
        effective_size = str(container_size or parsed_size or "").strip()
        if _challenge_page(raw, status):
            result.update(status="browser_or_captcha_required", challenge=True)
            return result
        dlc_id = _extract_filecrypt_dlc_id(raw)
        if not dlc_id:
            # Rare containers expose already-resolved links in the HTML.  Keep this
            # conservative and reject FileCrypt self-links.
            direct = _normalize_urls(
                _URL_RE.findall(raw), reject_hosts={_host(url)}, limit=200,
            )
            if direct:
                result.update(status="resolved_html", urls=direct)
            else:
                result["status"] = "dlc_id_missing"
            return result

        origin = f"{urlparse(url).scheme or 'https'}://{urlparse(url).netloc}"
        dlc_url = urljoin(origin + "/", f"DLC/{dlc_id}.dlc")
        dlc_response = _session_get(
            session, dlc_url,
            headers={"User-Agent": user_agent, "Referer": url},
            timeout=timeout,
        )
        dlc_status = int(getattr(dlc_response, "status_code", 0) or 0)
        result["dlc_http_status"] = dlc_status
        if not 200 <= dlc_status < 400:
            result["status"] = "dlc_fetch_failed"
            return result
        dlc_bytes = bytes(getattr(dlc_response, "content", b"") or b"")
        content = getattr(dlc_response, "text", None)
        if content is None:
            content = dlc_bytes.decode("utf-8", "replace")
        content = str(content or "").strip()
        if not dlc_bytes and content:
            dlc_bytes = content.encode("utf-8")
        if not dlc_bytes and not content:
            result["status"] = "empty_dlc"
            return result

        def parse_decrypt_response(resp: Any) -> tuple[list[Any], Any]:
            payload = None
            try:
                payload = resp.json()
            except Exception:
                text = str(getattr(resp, "text", "") or "")
                match = re.search(r"<textarea[^>]*>([\s\S]*?)</textarea>", text, re.I)
                if match:
                    try:
                        payload = json.loads(html_lib.unescape(match.group(1)))
                    except Exception:
                        payload = None
            rows: list[Any] = []
            if isinstance(payload, dict):
                success = payload.get("success")
                if isinstance(success, dict):
                    rows = success.get("links") or []
                elif isinstance(payload.get("links"), list):
                    rows = payload.get("links") or []
            return rows, payload

        configured = str(decrypt_endpoint or "").strip() or FILECRYPT_PRIMARY_ENDPOINT
        if configured in {FILECRYPT_DCRYPT_UPLOAD, FILECRYPT_DCRYPT_PASTE}:
            # v0.1.139 persisted the old dcrypt default. Migrate that default to the
            # userscript backend while keeping dcrypt as fallback.
            endpoints = [FILECRYPT_PRIMARY_ENDPOINT, configured]
        else:
            endpoints = [configured]
        for fallback in (FILECRYPT_PRIMARY_ENDPOINT, FILECRYPT_DCRYPT_UPLOAD, FILECRYPT_DCRYPT_PASTE):
            if fallback not in endpoints:
                endpoints.append(fallback)

        links: list[Any] = []
        attempts: list[dict[str, Any]] = []
        for endpoint in endpoints:
            try:
                low_endpoint = endpoint.casefold().rstrip("/")
                if "filecrypt.czrsd.com" in low_endpoint and low_endpoint.endswith("/upload-dlc"):
                    decrypt = _session_post(
                        session, endpoint,
                        headers={
                            "User-Agent": user_agent, "Referer": url,
                            "Origin": f"{urlparse(url).scheme or 'https'}://{urlparse(url).netloc}",
                        },
                        data={
                            "link": url,
                            "referrer": str(referrer or "unknown"),
                            "name": effective_name,
                            "size": effective_size,
                        },
                        files={"dlcfile": ("file.dlc", dlc_bytes, "application/octet-stream")},
                        timeout=timeout,
                    )
                    mode, backend = "czrsd_upload", "czrsd"
                elif low_endpoint.endswith("/upload"):
                    decrypt = _session_post(
                        session, endpoint,
                        headers={"User-Agent": user_agent, "Referer": "https://dcrypt.it/"},
                        files={"dlcfile": (f"{dlc_id}.dlc", dlc_bytes, "application/octet-stream")},
                        timeout=timeout,
                    )
                    mode, backend = "dcrypt_upload", "dcrypt"
                else:
                    decrypt = _session_post(
                        session, endpoint,
                        headers={
                            "User-Agent": user_agent,
                            "Content-Type": "application/x-www-form-urlencoded",
                            "Origin": "https://dcrypt.it",
                            "Referer": "https://dcrypt.it/",
                        },
                        data={"content": content}, timeout=timeout,
                    )
                    mode, backend = "dcrypt_paste", "dcrypt"
                decrypt_status = int(getattr(decrypt, "status_code", 0) or 0)
                rows, _payload = parse_decrypt_response(decrypt)
                attempts.append({"backend": backend, "endpoint": endpoint, "mode": mode, "http_status": decrypt_status, "links": len(rows)})
                if 200 <= decrypt_status < 400 and rows:
                    links = rows
                    result["decrypt_http_status"] = decrypt_status
                    result["decrypt_mode"] = mode
                    result["decrypt_backend"] = backend
                    result["decrypt_endpoint"] = endpoint
                    break
            except Exception as exc:
                attempts.append({"endpoint": endpoint, "error_type": type(exc).__name__})
        result["decrypt_attempts"] = attempts
        if not links:
            result["status"] = "decrypt_failed" if attempts and all(not a.get("links") for a in attempts) else "decrypt_no_links"
            result.update(dlc_id=dlc_id, dlc_url=dlc_url)
            return result
        urls = _normalize_urls(links, reject_hosts={_host(url)}, limit=200)
        nested_rows: list[dict[str, Any]] = []
        if urls and max_depth > 0:
            flattened: list[str] = []
            for candidate in urls:
                if not is_filecrypt(candidate):
                    if candidate not in flattened:
                        flattened.append(candidate)
                    continue
                child = resolve_filecrypt(
                    candidate, session=session, decrypt_endpoint=decrypt_endpoint, timeout=timeout,
                    user_agent=user_agent, container_name=container_name, container_size=container_size,
                    referrer=url, max_depth=max_depth - 1, _visited=visited,
                )
                nested_rows.append(child)
                if child.get("urls"):
                    for final in child.get("urls") or []:
                        if final not in flattened:
                            flattened.append(final)
                elif candidate not in flattened:
                    flattened.append(candidate)
            urls = flattened
        if nested_rows:
            result["nested_filecrypt"] = nested_rows
        if urls:
            result.update(status="resolved", urls=urls, dlc_id=dlc_id, dlc_url=dlc_url)
        else:
            result.update(status="decrypt_no_links", dlc_id=dlc_id, dlc_url=dlc_url)
    except Exception as exc:
        result.update(status="error", error_type=type(exc).__name__, error='Container request failed')
    return result


@dataclass
class PearCryptBrowser:
    """Lazy reusable Chromium session matching the PearCrypt userscript behaviour."""

    timeout: float = 20.0
    dialog_timeout: float = 6.0
    user_agent: str = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/128 Safari/537.36"
    cookies: list[dict[str, Any]] | None = None
    # 0.1.445: who the browser slot is for. A scan sets ``slot_owner`` to ``scan:<slug>``
    # (its own admission hold is then not counted against the browser), a longer
    # ``slot_timeout`` and its ``cancel_check``; client resolves keep the short client wait.
    slot_owner: str = "pearcrypt"
    slot_timeout: float | None = None
    cancel_check: Any = None
    _driver: Any = None
    _slot: Any = None
    _close_generation: int = 0

    def _start(self):
        if self._driver is not None:
            return self._driver
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.chrome.service import Service

        options = Options()
        options.page_load_strategy = "eager"
        options.add_argument("--headless=new")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--disable-gpu")
        options.add_argument("--disable-extensions")
        options.add_argument("--disable-background-networking")
        options.add_argument("--disable-default-apps")
        options.add_argument("--disable-sync")
        options.add_argument("--no-first-run")
        options.add_argument("--window-size=1280,900")
        options.add_argument(f"--user-agent={self.user_agent}")
        options.add_experimental_option("prefs", {
            "download_restrictions": 3,
            "profile.default_content_setting_values.notifications": 2,
            "profile.managed_default_content_settings.images": 2,
        })
        # 0.1.445: one of the server's few browser slots, for the life of the driver.
        from app.services import browser_slots
        browser_slots.apply_lean(options)
        generation = self._close_generation

        def stop_waiting() -> None:
            # ``close()`` while this waits for a slot (a scan's stall watchdog, the end of
            # a scan): give up instead of starting a browser nobody will close.
            if self._close_generation != generation:
                raise browser_slots.BrowserBusy("closed")
            if callable(self.cancel_check):
                self.cancel_check()

        timeout = self.slot_timeout if self.slot_timeout is not None else browser_slots.client_wait_seconds()
        slot = browser_slots.acquire(self.slot_owner or "pearcrypt", timeout=timeout, cancel_check=stop_waiting)
        service = Service("/usr/bin/chromedriver")
        try:
            driver = webdriver.Chrome(service=service, options=options)
        except BaseException:
            slot.release()
            raise
        if self._close_generation != generation:
            try:
                driver.quit()
            finally:
                slot.release()
            raise browser_slots.BrowserBusy("closed")
        self._slot = slot
        self._driver = driver
        driver.set_page_load_timeout(max(5.0, float(self.timeout)))
        self._bound_driver_commands(driver)
        return driver

    def _bound_driver_commands(self, driver: Any) -> None:
        """Never let one chromedriver command block a worker forever.

        Selenium's HTTP client has *no* timeout by default (``ClientConfig.timeout`` is
        ``socket.getdefaulttimeout()``, i.e. None). A hung renderer then blocks
        ``execute_script``/``get`` indefinitely: the Astral Full of 24/10 (job 71)
        stopped emitting events mid-resolution and sat for 9 h until a restart.
        """
        page_timeout = max(5.0, float(self.timeout))
        try:
            driver.set_script_timeout(min(page_timeout, 30.0))
        except Exception:
            pass
        try:
            config = getattr(getattr(driver, "command_executor", None), "_client_config", None)
            if config is not None:
                config.timeout = page_timeout + 15.0
        except Exception:
            pass

    def _install_cookies(self, driver: Any):
        rows = list(self.cookies or [])
        if not rows:
            return
        try:
            driver.get("https://pearcrypt.lol/")
        except Exception:
            return
        for row in rows:
            try:
                cookie = {
                    "name": str(row.get("name") or ""),
                    "value": str(row.get("value") or ""),
                    "path": str(row.get("path") or "/"),
                }
                domain = str(row.get("domain") or ".pearcrypt.lol").strip()
                if domain:
                    cookie["domain"] = domain
                if cookie["name"] and cookie["value"]:
                    driver.add_cookie(cookie)
            except Exception:
                continue

    def resolve(self, url: str) -> dict[str, Any]:
        result: dict[str, Any] = {
            "resolver": "pearcrypt", "container_url": url, "status": "unresolved",
            "urls": [], "browser": True,
        }
        try:
            try:
                driver = self._start()
            except Exception as exc:
                from app.services.browser_slots import is_busy
                result.update(status="browser_unavailable", error_type=type(exc).__name__, error=str(exc))
                if is_busy(exc):
                    # No slot for now (other browsers, memory): transient, not a broken
                    # Chromium. ``startup_error`` would make a scan stop using PearCrypt.
                    result.update(reason="browser_busy", retryable=True)
                else:
                    result["startup_error"] = True
                return result
            if not getattr(self, "_cookies_installed", False):
                self._install_cookies(driver)
                self._cookies_installed = True
            driver.get(url)
            deadline = time.monotonic() + max(5.0, float(self.timeout))
            clicked = False
            while time.monotonic() < deadline:
                state = driver.execute_script(
                    """
                    const btn = document.querySelector('button:has(svg.lucide-link2)');
                    if (btn) { btn.click(); return 'clicked'; }
                    const body = (document.body?.innerText || '').toLowerCase();
                    if (body.includes('verify you are human') || body.includes('turnstile') || body.includes('captcha')) return 'challenge';
                    return 'waiting';
                    """
                )
                if state == "challenge":
                    result.update(status="browser_challenge", challenge=True)
                    return result
                if state == "clicked":
                    clicked = True
                    break
                time.sleep(0.15)
            if not clicked:
                result["status"] = "browser_button_missing"
                return result

            # Once the link button has been found, an empty dialog is normally a
            # backend/challenge failure rather than a reason to burn the whole page
            # timeout. Bound this second wait separately.
            deadline=min(deadline,time.monotonic()+max(2.0,min(float(self.dialog_timeout),15.0)))
            while time.monotonic() < deadline:
                values = driver.execute_script(
                    """
                    const d = document.querySelector('[role="dialog"][data-state="open"], [role="dialog"]');
                    if (!d) return [];
                    const vals = [];
                    for (const a of d.querySelectorAll('a[href]')) vals.push(a.href);
                    for (const e of d.querySelectorAll('div[data-radix-scroll-area-viewport] div.rounded-md')) vals.push((e.textContent||'').trim());
                    vals.push(d.innerText || '');
                    return vals;
                    """
                ) or []
                candidates: list[str] = []
                for value in values:
                    text = str(value or "")
                    if text.startswith(("http://", "https://")):
                        candidates.append(text)
                    candidates.extend(_URL_RE.findall(text))
                urls = _normalize_urls(candidates, reject_hosts={_host(url)}, limit=200)
                if urls:
                    result.update(status="resolved_browser", urls=urls)
                    return result
                time.sleep(0.15)
            result["status"] = "browser_dialog_empty"
        except Exception as exc:
            result.update(status="browser_error", error_type=type(exc).__name__, error=str(exc))
        return result

    @staticmethod
    def _linux_descendant_pids(root_pid: int) -> list[int]:
        """Best-effort process tree discovery without adding psutil.

        Chromium is normally a child/grandchild of chromedriver.  When Selenium's
        HTTP shutdown path wedges, ``driver.quit()`` can block for minutes.  Reading
        ``/proc`` lets us terminate only that chromedriver tree after a short grace
        period, without broad ``pkill chromium`` calls that could hit unrelated jobs.
        """
        if root_pid <= 1 or not os.path.isdir('/proc'):
            return []
        children: dict[int, list[int]] = {}
        try:
            names = os.listdir('/proc')
        except OSError:
            return []
        for name in names:
            if not name.isdigit():
                continue
            pid = int(name)
            try:
                raw = Path(f'/proc/{pid}/stat').read_text(encoding='utf-8', errors='ignore')
                # /proc/<pid>/stat: pid (comm) state ppid ...; comm may contain spaces.
                tail = raw.rsplit(')', 1)[1].strip().split()
                ppid = int(tail[1])
            except Exception:
                continue
            children.setdefault(ppid, []).append(pid)
        out: list[int] = []
        stack = list(children.get(root_pid, []))
        seen: set[int] = set()
        while stack:
            pid = stack.pop()
            if pid in seen:
                continue
            seen.add(pid)
            out.append(pid)
            stack.extend(children.get(pid, []))
        return out

    @classmethod
    def _kill_driver_tree(cls, root_pid: int | None) -> int:
        if not root_pid or int(root_pid) <= 1:
            return 0
        pids = cls._linux_descendant_pids(int(root_pid)) + [int(root_pid)]
        killed = 0
        for sig in (signal.SIGTERM, signal.SIGKILL):
            for pid in reversed(pids):
                try:
                    os.kill(pid, sig)
                    killed += 1
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            if sig == signal.SIGTERM:
                time.sleep(0.12)
        return killed

    def close(self, *, timeout: float = 2.0) -> dict[str, Any]:
        """Close Selenium without allowing a wedged chromedriver to stall a scan.

        ``driver.quit()`` is deliberately executed in a daemon thread.  If it has not
        returned within ``timeout``, terminate the specific chromedriver/Chromium
        process tree and let the caller continue.  The return value is diagnostic only;
        existing callers may ignore it.
        """
        self._close_generation += 1
        driver, self._driver = self._driver, None
        slot, self._slot = self._slot, None
        if driver is None:
            if slot is not None:
                slot.release()
            return {"closed": False, "timed_out": False, "forced_kills": 0}
        process = getattr(getattr(driver, 'service', None), 'process', None)
        root_pid = getattr(process, 'pid', None)
        done = threading.Event()

        def _quit() -> None:
            try:
                driver.quit()
            except Exception:
                pass
            finally:
                done.set()

        worker = threading.Thread(target=_quit, name='pearcrypt-browser-quit', daemon=True)
        worker.start()
        # Respect small caller budgets instead of imposing a hidden 100 ms floor. The
        # quit worker is daemonized, so once its dedicated process tree has been dealt
        # with there is no reason to join it a second time. Under CPU contention that
        # extra join made a nominal 50 ms shutdown occasionally take ~350 ms.
        requested_timeout = float(timeout if timeout is not None else 2.0)
        grace = max(0.01, min(requested_timeout, 10.0))
        worker.join(grace)
        timed_out = not done.is_set()
        forced = self._kill_driver_tree(root_pid) if timed_out else 0
        if slot is not None:
            slot.release()
        return {"closed": True, "timed_out": timed_out, "forced_kills": forced, "pid": root_pid}


