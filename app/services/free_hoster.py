from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

# Public file hosts DODI currently reaches after Zovo.  They are intentionally kept
# separate from the generic hoster registry because their free tier usually needs a
# countdown and a user-visible Free Download action before the payload URL exists.
FREE_WAIT_HOSTERS = {
    "swiftuploads": frozenset({"swiftuploads.com", "www.swiftuploads.com"}),
    "up4ever": frozenset({"up-4ever.net", "www.up-4ever.net"}),
    "fileme": frozenset({"file-me.top", "www.file-me.top"}),
}

_CLICK_RE = re.compile(
    r"\b(?:free\s+download|slow\s+download|download\s+free|get\s+(?:download\s+)?link|"
    r"generate\s+(?:download\s+)?link|create\s+(?:download\s+)?link|continue\s+download|download)\b",
    re.I,
)
_REJECT_CLICK_RE = re.compile(r"premium|sign\s*up|register|login|buy|upgrade|advert|sponsor", re.I)
_CHALLENGE_TEXT_RE = re.compile(r"verify\s+(?:you\s+are\s+)?human|complete\s+the\s+captcha|captcha\s+required", re.I)
_TORRENT_CT_RE = re.compile(r"application/(?:x-)?bittorrent", re.I)
_TORRENT_NAME_RE = re.compile(r"(?:filename\*?\s*=\s*)?(?:UTF-8''|[\"']?)([^;\"']+\.torrent)\b", re.I)


def hoster_type(url: str) -> str | None:
    try:
        host = (urlparse(str(url or "").strip()).hostname or "").casefold().rstrip(".")
    except Exception:
        return None
    for name, hosts in FREE_WAIT_HOSTERS.items():
        if host in hosts or any(host.endswith("." + h) for h in hosts):
            return name
    return None


def _same_site(a: str, b: str) -> bool:
    try:
        ha = (urlparse(a).hostname or "").casefold().rstrip(".")
        hb = (urlparse(b).hostname or "").casefold().rstrip(".")
    except Exception:
        return False
    if not ha or not hb:
        return False
    # The known hosts use ordinary subdomains; this deliberately does not try to be
    # a general public-suffix implementation.
    return ha == hb or ha.endswith("." + hb) or hb.endswith("." + ha)


def _torrent_hint(url: str, headers: dict[str, Any] | None = None, mime: str | None = None) -> tuple[bool, str | None]:
    value = str(url or "")
    if re.search(r"\.torrent(?:$|[?#])", value, re.I):
        filename = value.rsplit("/", 1)[-1].split("?", 1)[0].split("#", 1)[0]
        return True, filename or None
    headers = {str(k).casefold(): str(v) for k, v in (headers or {}).items()}
    content_type = str(mime or headers.get("content-type") or "")
    disposition = str(headers.get("content-disposition") or "")
    if _TORRENT_CT_RE.search(content_type):
        m = _TORRENT_NAME_RE.search(disposition)
        return True, (m.group(1).strip() if m else None)
    m = _TORRENT_NAME_RE.search(disposition)
    return (bool(m), m.group(1).strip() if m else None)


@dataclass
class FreeDownloadBrowser:
    """Resolve a free-tier countdown/download page without saving the payload.

    The browser is allowed to wait and click only same-site Free Download controls.
    Popups are closed.  A result is accepted only when it is a public URL approved by
    ``allow_url`` and either looks like a torrent payload or was observed by Chrome as
    ``application/x-bittorrent`` / ``Content-Disposition: *.torrent``.

    CAPTCHA/human-verification is *not* bypassed: callers get ``interactive_required``.
    """

    timeout: float = 40.0
    click_attempts: int = 5
    user_agent: str = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/128 Safari/537.36"
    _driver: Any = None
    _slot: Any = None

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
        options.set_capability("goog:loggingPrefs", {"performance": "ALL"})
        options.add_experimental_option("prefs", {
            # We only discover the final transfer URL/headers. Never write an unknown
            # file from an ad-supported host into the GameSourceHub container.
            "download_restrictions": 3,
            "profile.default_content_setting_values.notifications": 2,
            "profile.default_content_setting_values.popups": 2,
        })
        # 0.1.445: one of the server's few browser slots, for the life of the driver.
        from app.services import browser_slots
        browser_slots.apply_lean(options)
        self._slot = browser_slots.acquire("free_hoster", timeout=browser_slots.client_wait_seconds())
        try:
            driver = webdriver.Chrome(service=Service("/usr/bin/chromedriver"), options=options)
        except BaseException:
            self._slot.release()
            self._slot = None
            raise
        self._driver = driver
        # v0.1.186: the page load is part of the overall budget (see resolve()).
        driver.set_page_load_timeout(max(5.0, min(float(self.timeout) * 0.6, 30.0)))
        try:
            driver.set_script_timeout(5)
        except Exception:
            pass
        self._driver = driver
        return driver

    @staticmethod
    def _body_text(driver: Any) -> str:
        try:
            return str(driver.execute_script("return (document.body?.innerText || '').slice(0,16000)") or "")
        except Exception:
            return ""

    @staticmethod
    def _challenge_present(driver: Any, body: str) -> bool:
        try:
            active = bool(driver.execute_script(
                """
                return !!document.querySelector(
                  'iframe[src*="recaptcha" i],iframe[src*="hcaptcha" i],iframe[src*="turnstile" i],'+
                  '.g-recaptcha,.h-captcha,.cf-turnstile,[data-sitekey],input[name*="captcha" i]'
                );
                """
            ))
        except Exception:
            active = False
        return active or bool(_CHALLENGE_TEXT_RE.search(body or ""))

    @staticmethod
    def _dom_candidates(driver: Any, page_url: str) -> list[str]:
        try:
            values = driver.execute_script(
                """
                const out=[];
                for (const n of document.querySelectorAll('a[href],[data-url],[data-href],[data-download],[data-download-url]')) {
                  for (const k of ['href','data-url','data-href','data-download','data-download-url']) {
                    const v=n.getAttribute(k); if (v) out.push(v);
                  }
                  if (n.href) out.push(n.href);
                }
                return out;
                """
            ) or []
        except Exception:
            values = []
        out: list[str] = []
        for raw in values:
            full = urljoin(page_url, str(raw or "").strip())
            if full.startswith(("http://", "https://")) and full not in out:
                out.append(full)
        return out

    @staticmethod
    def _click_free(driver: Any, page_url: str, already: set[str]) -> bool:
        try:
            rows = driver.execute_script(
                """
                return [...document.querySelectorAll('a,button,input[type="submit"],input[type="button"],[role="button"]')]
                  .map((e,i)=>({i,text:(e.innerText||e.value||e.textContent||'').trim(),href:e.href||'',disabled:!!e.disabled,
                                cls:String(e.className||''),id:String(e.id||'')}));
                """
            ) or []
        except Exception:
            return False
        for row in rows:
            text = str(row.get("text") or "").strip()
            if not text or not _CLICK_RE.search(text) or _REJECT_CLICK_RE.search(text):
                continue
            marker = f"{row.get('i')}:{text}:{row.get('href')}"
            if marker in already or row.get("disabled"):
                continue
            href = str(row.get("href") or "").strip()
            if href and not _same_site(page_url, href):
                continue
            already.add(marker)
            try:
                driver.execute_script(
                    "const e=[...document.querySelectorAll('a,button,input[type=submit],input[type=button],[role=button]')][arguments[0]];"
                    "if(e){e.scrollIntoView({block:'center'}); e.click(); return true;} return false;",
                    int(row.get("i")),
                )
                return True
            except Exception:
                continue
        return False

    @staticmethod
    def _performance_candidates(driver: Any) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        try:
            logs = driver.get_log("performance") or []
        except Exception:
            return out
        for row in logs:
            try:
                message = json.loads(row.get("message") or "{}").get("message") or {}
            except Exception:
                continue
            if message.get("method") != "Network.responseReceived":
                continue
            response = (message.get("params") or {}).get("response") or {}
            url = str(response.get("url") or "").strip()
            headers = response.get("headers") or {}
            mime = str(response.get("mimeType") or "")
            ok, filename = _torrent_hint(url, headers, mime)
            if ok and url:
                out.append({"url": url, "filename": filename, "headers": headers, "mime": mime})
        return out

    @staticmethod
    def _cookies(driver: Any, candidate: str) -> list[dict[str, str]]:
        try:
            host = (urlparse(candidate).hostname or "").casefold().rstrip(".")
            rows = driver.get_cookies() or []
        except Exception:
            return []
        out = []
        for row in rows:
            domain = str(row.get("domain") or "").casefold().lstrip(".")
            if not domain or not (host == domain or host.endswith("." + domain)):
                continue
            name, value = str(row.get("name") or ""), str(row.get("value") or "")
            if name and value:
                out.append({"name": name, "value": value, "domain": domain, "path": str(row.get("path") or "/")})
        return out[:32]

    def resolve(self, url: str, *, allow_url: Callable[[str], bool]) -> dict[str, Any]:
        result: dict[str, Any] = {
            "resolver": "free_hoster", "container_url": url, "status": "unresolved", "urls": [],
            "target_metadata": {}, "browser": True, "clicks": 0, "hoster": hoster_type(url),
        }
        if not result["hoster"]:
            result["status"] = "unsupported"
            return result
        # v0.1.186: one deadline for the whole resolution. It used to start after
        # driver.get(), whose own timeout equalled the budget: an ad-heavy page could
        # double the time and outlive GameDeck's 90 s resolve request.
        deadline = time.monotonic() + max(10.0, float(self.timeout))
        try:
            try:
                driver = self._start()
            except Exception as exc:
                result.update(status="browser_unavailable", error_type=type(exc).__name__)
                from app.services.browser_slots import is_busy
                if is_busy(exc):
                    result.update(reason="browser_busy", retryable=True)
                return result
            try:
                driver.get(url)
            except Exception as exc:
                # page_load_strategy=eager: a page still loading ads after the timeout
                # is usually interactive already; keep working on it.
                if "timeout" not in type(exc).__name__.casefold():
                    raise
                result["page_load_timeout"] = True
            main = driver.current_window_handle
            clicked: set[str] = set()
            seen: set[str] = set()
            while time.monotonic() < deadline:
                body = self._body_text(driver)
                if self._challenge_present(driver, body):
                    result.update(status="interactive_required", interactive_required=True, challenge=True)
                    return result

                candidates: list[tuple[str, str | None, dict[str, Any] | None]] = []
                for row in self._performance_candidates(driver):
                    candidates.append((str(row["url"]), row.get("filename"), row))
                current = str(getattr(driver, "current_url", "") or "")
                for candidate in self._dom_candidates(driver, current or url):
                    ok, filename = _torrent_hint(candidate)
                    # DOM links are accepted only when they explicitly look like a
                    # torrent; generic same-host /download links are clicked, not
                    # returned blindly.
                    if ok:
                        candidates.append((candidate, filename, None))

                for candidate, filename, evidence in candidates:
                    if candidate in seen or not allow_url(candidate):
                        continue
                    seen.add(candidate)
                    meta = {
                        "filename": filename,
                        "headers": {"Referer": current or url, "User-Agent": self.user_agent},
                        "cookies": self._cookies(driver, candidate),
                    }
                    if evidence:
                        meta["observed_content_type"] = str(evidence.get("mime") or "")
                    result["urls"].append(candidate)
                    result["target_metadata"][candidate] = {k: v for k, v in meta.items() if v not in (None, "", [], {})}
                if result["urls"]:
                    result["status"] = "resolved_browser"
                    return result

                # Close advertising popups before performing another in-page action.
                try:
                    for handle in list(driver.window_handles):
                        if handle == main:
                            continue
                        driver.switch_to.window(handle)
                        popup_url = str(getattr(driver, "current_url", "") or "")
                        ok, filename = _torrent_hint(popup_url)
                        if ok and allow_url(popup_url):
                            result["urls"].append(popup_url)
                            result["target_metadata"][popup_url] = {
                                "filename": filename,
                                "headers": {"Referer": url, "User-Agent": self.user_agent},
                                "cookies": self._cookies(driver, popup_url),
                            }
                        driver.close()
                    driver.switch_to.window(main)
                    if result["urls"]:
                        result["status"] = "resolved_popup"
                        return result
                except Exception:
                    try:
                        driver.switch_to.window(main)
                    except Exception:
                        pass

                if int(result["clicks"]) < max(1, int(self.click_attempts)):
                    if self._click_free(driver, str(getattr(driver, "current_url", "") or url), clicked):
                        result["clicks"] = int(result["clicks"]) + 1
                time.sleep(0.5)

            result["status"] = "timeout"
            return result
        except Exception as exc:
            result.update(status="browser_error", error_type=type(exc).__name__)
            return result

    def close(self) -> None:
        driver, self._driver = self._driver, None
        slot, self._slot = self._slot, None
        try:
            if driver is not None:
                try:
                    driver.quit()
                except Exception:
                    pass
        finally:
            if slot is not None:
                slot.release()


__all__ = ["FREE_WAIT_HOSTERS", "hoster_type", "FreeDownloadBrowser"]
