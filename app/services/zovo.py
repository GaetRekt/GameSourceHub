from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlparse
from .zovo_public_step import public_visit_url

# 0.1.305: zovo.ink and zovo2.top are the same shortener family (owner's list).
ZOVO_HOSTS = frozenset({"zovo.to", "www.zovo.to", "zovo.ink", "www.zovo.ink", "zovo2.top", "www.zovo2.top"})
# Observed 22 December 2026: zovo.ink and zovo2.top show a registrar's "Domain
# registration has expired" parking page and answer 404 on every short-link path.
# Their links are dead; the browser must not open a parked (and possibly re-sold)
# domain on their behalf. zovo.to still serves the shortener.
RETIRED_ZOVO_HOSTS = frozenset({"zovo.ink", "www.zovo.ink", "zovo2.top", "www.zovo2.top"})

# DODI currently sends its short links to a small family of torrent/file hosts.
# Keep this intentionally narrow: anything else stays unresolved instead of being
# trusted automatically. Users can extend it in the DODI source config.
DEFAULT_ALLOWED_HOSTS = frozenset({
    "filekeeper.net", "www.filekeeper.net",
    "datanodes.to", "www.datanodes.to",
    "filecrypt.cc", "filecrypt.to", "filecrypt.co", "filecrypt.org", "filecrypt.is",
    "swiftuploads.com", "www.swiftuploads.com",
    "up-4ever.net", "www.up-4ever.net",
    "file-me.top", "www.file-me.top",
    "1337x.to", "www.1337x.to",
    # 0.1.305: destinations explicitly listed by the owner (15 November 2026). Being
    # allowed only lets the hop enter the normal resolver chain, which still reports
    # CAPTCHA/premium/unknown pages as non-ready: nothing is bypassed.
    "filecrypt.cc", "pearcrypt.lol", "shortnest.com", "zeilink.net",
    "multiup.io", "multiup.org", "akirabox.to", "rootz.so", "ranoz.gg",
    "fuckingfast.co", "fuckingfast.net", "bowfile.com", "filemirage.com",
    "gofile.io", "pixeldrain.com", "1fichier.com", "mediafire.com", "mega.nz",
    "ddownload.com", "rapidgator.net", "datavaults.co", "buzzheavier.com", "bzzhr.to",
})

_VISIT_TEXT_RE = re.compile(r"^(?:visit|continue|continue to|go to|open|proceed|get link|access)$", re.I)
_CHALLENGE_RE = re.compile(r"captcha|verify you are human|cloudflare|turnstile", re.I)
# Zovo's own not-found page (HTTP 404), observed 22 December 2026:
# "404 / Link not found / This link doesn't exist or has been disabled."
_NOT_FOUND_RE = re.compile(r"(?m)^\s*link not found\s*$")
_NOT_FOUND_TEXT = "this link doesn't exist or has been disabled."
_COUNTDOWN_RE = re.compile(r"\bwait\s+(\d{1,3})\s+seconds?\b", re.I)


def is_zovo(url: str) -> bool:
    try:
        parsed = urlparse(str(url or "").strip())
    except Exception:
        return False
    return parsed.scheme in {"http", "https"} and (parsed.hostname or "").casefold() in ZOVO_HOSTS


def is_retired_zovo(url: str) -> bool:
    """True for a link on a Zovo domain that no longer serves the shortener."""
    try:
        parsed = urlparse(str(url or "").strip())
    except Exception:
        return False
    return parsed.scheme in {"http", "https"} and (parsed.hostname or "").casefold() in RETIRED_ZOVO_HOSTS


def page_not_found(text: str) -> bool:
    """Zovo's exact not-found notice, as rendered in the page (case/apostrophe-insensitive)."""
    lower = str(text or "").casefold().replace("\u2019", "'")
    return _NOT_FOUND_TEXT in lower and bool(_NOT_FOUND_RE.search(lower))


def countdown_seconds(state: dict[str, Any] | None) -> int | None:
    """Seconds announced by the page's own countdown button ("Wait 10 seconds"), if shown."""
    if not isinstance(state, dict):
        return None
    for value in (state.get("countdown"), state.get("text")):
        match = _COUNTDOWN_RE.search(str(value or ""))
        if match:
            seconds = int(match.group(1))
            return seconds if 0 < seconds <= 120 else None
    return None


def parse_allowed_hosts(raw: Any) -> set[str]:
    out = set(DEFAULT_ALLOWED_HOSTS)
    if raw in (None, "", [], {}):
        return out
    if isinstance(raw, str):
        values = re.split(r"[\s,;]+", raw)
    elif isinstance(raw, (list, tuple, set)):
        values = [str(x) for x in raw]
    else:
        values = [str(raw)]
    for value in values:
        value = value.strip().casefold().lstrip(".")
        if not value:
            continue
        if "://" in value:
            try:
                value = (urlparse(value).hostname or "").casefold().lstrip(".")
            except Exception:
                continue
        if value and "." in value:
            out.add(value)
    return out


def host_allowed(host: str | None, allowed: set[str]) -> bool:
    value = str(host or "").casefold().rstrip(".")
    if not value:
        return False
    return any(value == rule or value.endswith("." + rule) for rule in allowed)


def destination_allowed(url: str, allowed: set[str], *, extra_predicate: Callable[[str], bool] | None = None) -> bool:
    try:
        parsed = urlparse(str(url or "").strip())
    except Exception:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    if (parsed.hostname or "").casefold() in ZOVO_HOSTS:
        return False
    if host_allowed(parsed.hostname, allowed):
        return True
    if callable(extra_predicate):
        try:
            return bool(extra_predicate(url))
        except Exception:
            return False
    return False


@dataclass
class ZovoBrowser:
    """Conservative Zovo short-link resolver.

    Downloads are disabled. Unknown popup/redirect destinations are closed/rejected;
    only a destination accepted by ``allow_url`` is returned. This avoids turning an
    ad/malware redirect into a GameDeck payload.
    """

    timeout: float = 18.0
    click_attempts: int = 4
    user_agent: str = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/128 Safari/537.36"
    _driver: Any = None
    public_step: Any = None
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
        options.add_experimental_option("prefs", {
            # Never let Zovo or a popup write a file while GameSourceHub is resolving.
            "download_restrictions": 3,
            "profile.default_content_setting_values.notifications": 2,
            "profile.managed_default_content_settings.images": 2,
            "profile.default_content_setting_values.popups": 2,
        })
        # 0.1.445: one of the server's few browser slots, for the life of the driver.
        from app.services import browser_slots
        browser_slots.apply_lean(options)
        self._slot = browser_slots.acquire("zovo", timeout=browser_slots.client_wait_seconds())
        service = Service("/usr/bin/chromedriver")
        try:
            driver = webdriver.Chrome(service=service, options=options)
        except BaseException:
            self._slot.release()
            self._slot = None
            raise
        self._driver = driver
        driver.set_page_load_timeout(max(5.0, float(self.timeout)))
        try:
            driver.set_script_timeout(max(5.0, min(float(self.timeout), 30.0)))
        except Exception:
            pass
        try:
            cfg = getattr(getattr(driver, "command_executor", None), "_client_config", None)
            if cfg is not None:
                cfg.timeout = max(10.0, float(self.timeout) + 12.0)
        except Exception:
            pass
        self._driver = driver
        return driver

    @staticmethod
    def _body_state(driver: Any) -> dict[str, Any]:
        return driver.execute_script(
            """
            const text = (document.body?.innerText || '').trim();
            const lower = text.toLowerCase();
            const buttons = [...document.querySelectorAll('a[href], button, [role="button"]')]
              .map((e, i) => ({i, text:(e.innerText||e.textContent||'').trim(), href:e.href||'', tag:e.tagName, visible:!!e.getClientRects().length && getComputedStyle(e).visibility!=='hidden'}))
              .filter(x => x.text);
            const wait = document.querySelector('[aria-label^="Wait"]');
            const countdown = wait ? (wait.getAttribute('aria-label') || '').slice(0, 80) : '';
            return {text: text.slice(0, 8000), lower: lower.slice(0, 8000), buttons, countdown};
            """
        ) or {"text": "", "lower": "", "buttons": []}

    @staticmethod
    def _candidate_urls(driver: Any) -> list[str]:
        values = driver.execute_script(
            """
            const out = [];
            const nodes = [...document.querySelectorAll('a[href], button, [role="button"], [data-url], [data-href], [data-destination], [data-target]')];
            const names = ['visit','continue','continue to','go to','open','proceed','get link','access'];
            function norm(s){ return (s||'').trim().toLowerCase().replace(/\\s+/g,' '); }
            for (const n of nodes) {
              const t = norm(n.innerText || n.textContent);
              const interesting = names.some(x => t === x || t === x + ' »' || t === x + ' →' || t.includes(x));
              if (!interesting && !n.hasAttribute('data-destination')) continue;
              for (const key of ['href','data-url','data-href','data-destination','data-target']) {
                const v = n.getAttribute(key);
                if (v) out.push(v);
              }
              if (n.href) out.push(n.href);
            }
            return out;
            """
        ) or []
        out: list[str] = []
        for value in values:
            text = str(value or '').strip()
            if text.startswith('//'):
                text = 'https:' + text
            if text.startswith(('http://', 'https://')) and text not in out:
                out.append(text)
        return out

    def resolve(self, url: str, *, allow_url: Callable[[str], bool]) -> dict[str, Any]:
        result: dict[str, Any] = {
            "resolver": "zovo", "container_url": url, "status": "unresolved",
            "urls": [], "browser": True, "blocked_urls": [], "clicks": 0,
        }
        if is_retired_zovo(url):
            # No browser, no request: the domain no longer belongs to the shortener.
            result.update(status="not_found", reason="link_unavailable", observed_unavailable=True,
                          retired_shortener_domain=True)
            return result
        try:
            try:
                driver = self._start()
            except Exception as exc:
                result.update(status="browser_unavailable", error_type=type(exc).__name__, error=str(exc))
                from app.services.browser_slots import is_busy
                if is_busy(exc):
                    result.update(reason="browser_busy", retryable=True)  # transient, no slot now
                else:
                    result["startup_error"] = True
                return result

            driver.get(url)
            deadline = time.monotonic() + max(6.0, float(self.timeout))
            blocked: list[str] = []; attempted=set(); step_exhausted = False
            # Never click the interstitial or let Chromium open an ad/payload destination.
            # A visible /go relay may be followed through a bounded HTTP callback.
            # We wait for Zovo's own countdown/JS to materialise the real Visit href
            # in the DOM, then return that URL to the server-side resolver chain.
            # This prevents ad popups or a malicious first-click target from ever being
            # opened by GameSourceHub's Chromium process.
            while time.monotonic() < deadline:
                current = str(getattr(driver, 'current_url', '') or '')
                if allow_url(current):
                    result.update(status="resolved_browser", urls=[current], blocked_urls=blocked)
                    return result
                state = self._body_state(driver)
                body = str(state.get("lower") or "")
                if _CHALLENGE_RE.search(body):
                    result.update(status="browser_challenge", challenge=True, blocked_urls=blocked)
                    return result
                # Exact retired-link notice observed on Zovo's own page (HTTP200).
                # Do not invent an HTTP status, CAPTCHA or actionable browser step.
                if re.search(r"(?m)^\s*unavailable\s*$", body) and "this link is no longer available." in body:
                    result.update(status="not_found", reason="link_unavailable", observed_unavailable=True, blocked_urls=blocked)
                    return result
                if page_not_found(body):
                    result.update(status="not_found", reason="link_unavailable", observed_not_found=True, blocked_urls=blocked)
                    return result
                seconds = countdown_seconds(state)
                if seconds is not None:
                    result["countdown_seconds"] = seconds
                for candidate in self._candidate_urls(driver):
                    if is_zovo(candidate):
                        continue
                    if allow_url(candidate):
                        result.update(status="resolved_dom", urls=[candidate], blocked_urls=blocked)
                        return result
                    if candidate not in blocked:
                        blocked.append(candidate)
                step=public_visit_url(url,state)
                if callable(self.public_step) and step and step not in attempted and len(attempted)<max(1,min(int(self.click_attempts),8)):
                    attempted.add(step);result['public_steps']=len(attempted)
                    destination=self.public_step(step)
                    if destination and allow_url(destination):
                        result.update(status="resolved_http_step",urls=[destination],blocked_urls=blocked)
                        return result
                    # The Visit link carries a single-use token: once its redirect was
                    # read and not followed, waiting longer cannot expose another one.
                    step_exhausted = public_visit_url(url, self._body_state(driver)) in attempted
                # Some shorteners only expose the href in inline JSON/script after the
                # countdown. Scan source, still under the same strict URL allowlist.
                try:
                    source = str(driver.page_source or '')
                except Exception:
                    source = ''
                for candidate in re.findall(r'https?://[^\s"\'<>]+', source, re.I):
                    candidate = candidate.replace('\\/', '/').rstrip('\\,}]')
                    if is_zovo(candidate):
                        continue
                    if allow_url(candidate):
                        result.update(status="resolved_source", urls=[candidate], blocked_urls=blocked)
                        return result
                if step_exhausted:
                    result.update(status="interactive_required", interactive_required=True,
                                  public_step_exhausted=True, blocked_urls=blocked)
                    return result
                time.sleep(0.25)

            result.update(status="interactive_required", interactive_required=True, blocked_urls=blocked)
            return result
        except Exception as exc:
            result.update(status="browser_error", error_type=type(exc).__name__, error=str(exc))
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


__all__ = [
    "ZOVO_HOSTS", "RETIRED_ZOVO_HOSTS", "DEFAULT_ALLOWED_HOSTS", "is_zovo", "is_retired_zovo",
    "page_not_found", "countdown_seconds", "parse_allowed_hosts",
    "host_allowed", "destination_allowed", "ZovoBrowser",
]
