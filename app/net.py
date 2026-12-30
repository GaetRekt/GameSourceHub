from __future__ import annotations

import email.utils
import math
import random
import threading
import time
from typing import Any, Callable

UPSTREAM_CLOUDFLARE_CHALLENGE = "upstream_cloudflare_challenge"


class CloudflareChallenge(RuntimeError):
    """Cloudflare replaced the requested page with a verification step."""

    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__("Cloudflare exige une vérification sur cette source. Scan arrêté, catalogue précédent conservé.")


def has_cloudflare_challenge(response: Any) -> bool:
    headers = getattr(response, "headers", {}) or {}
    return any(name.casefold() == "cf-mitigated" and value.strip().casefold() == "challenge"
               for name, value in headers.items())


def request_failure_info(exc: BaseException | None) -> dict[str, Any] | None:
    """Classify expected upstream failures without copying URLs or credentials."""
    if exc is None:
        return None
    if isinstance(exc, CloudflareChallenge):
        return {"reason": UPSTREAM_CLOUDFLARE_CHALLENGE, "message": str(exc), "retryable": False,
                "http_status": exc.status_code, "error_type": type(exc).__name__}
    name = type(exc).__name__.casefold()
    message = str(exc).casefold()
    response = getattr(exc, "response", None)
    try:
        status = int(getattr(response, "status_code", None) or getattr(exc, "status_code", 0) or 0)
    except (ValueError, TypeError):
        status = 0
    if not status:
        import re
        match = re.search(r"\bhttp(?:\s+error)?\s*:?\s*([45]\d\d)\b", message)
        status = int(match.group(1)) if match else 0
    if "dns" in name or any(x in message for x in ("could not resolve host", "name or service not known", "temporary failure in name resolution", "nodename nor servname")):
        reason = "dns_resolution_failed"
        detail = "Résolution DNS du site impossible. Vérifie le domaine configuré et réessaie lorsqu’il répond."
        retryable = True
    elif "timeout" in name or "timed out" in message:
        reason = "upstream_timeout"
        detail = "Le site ne répond pas dans le délai prévu. Réessaie plus tard."
        retryable = True
    elif status in {401, 403}:
        reason = "upstream_auth_required" if status == 401 else "upstream_access_refused"
        detail = "Le site refuse la requête ou exige une connexion ; vérifier les accès de cette source."
        retryable = False
    elif status == 429 or 500 <= status <= 599:
        reason = "upstream_rate_limited" if status == 429 else "upstream_unavailable"
        detail = "Site temporairement indisponible ou limité. Réessaie plus tard."
        retryable = True
    elif "connectionerror" in name or "connecterror" in name:
        reason = "upstream_connection_failed"
        detail = "Connexion au site impossible. Vérifie sa disponibilité puis réessaie."
        retryable = True
    else:
        return None
    return {"reason": reason, "message": detail, "retryable": retryable,
            "http_status": status or None, "error_type": type(exc).__name__}


class RequestPacer:
    """Small host-local rate limiter for scraper plugins.

    It intentionally does not try to bypass throttling. Requests are spaced by a
    configurable minimum interval and server-side 429/Retry-After signals extend
    the cooldown for every worker sharing the pacer.
    """

    def __init__(self, min_interval: float = 0.0, *, jitter: float = 0.0, adaptive: bool = False, max_interval: float | None = None):
        self.min_interval = max(0.0, float(min_interval or 0.0))
        self.jitter = max(0.0, float(jitter or 0.0))
        self.adaptive = bool(adaptive)
        self.max_interval = max(self.min_interval, float(max_interval if max_interval is not None else max(5.0, self.min_interval)))
        self._adaptive_interval = self.min_interval
        self._throttles = 0
        self._successes = 0
        self._lock = threading.Lock()
        self._next_at = 0.0

    def wait(self) -> None:
        # Do not reserve future slots before sleeping. A concurrent 429 may extend
        # ``_next_at`` while another worker is already waiting; reserving up-front
        # would let that worker wake at the old deadline and ignore Retry-After.
        # Re-check after every sleep so one shared pacer really enforces cooldowns
        # across all scraper workers.
        while True:
            with self._lock:
                now = time.monotonic()
                wait_for = max(0.0, self._next_at - now)
                if wait_for <= 0.0:
                    spacing = self._adaptive_interval if self.adaptive else self.min_interval
                    if self.jitter:
                        spacing += random.uniform(0.0, self.jitter)
                    self._next_at = now + spacing
                    return
            time.sleep(wait_for)

    def penalize(self, seconds: float) -> None:
        seconds = max(0.0, float(seconds or 0.0))
        with self._lock:
            self._next_at = max(self._next_at, time.monotonic() + seconds)

    def record_throttle(self) -> None:
        """Raise the steady request spacing after a 429.

        Retry-After still controls the immediate cooldown; this additional adaptive
        spacing prevents the scraper from immediately returning to the rate that just
        triggered throttling. It slowly relaxes again after successful requests.
        """
        if not self.adaptive:
            return
        with self._lock:
            self._throttles += 1
            base = max(0.05, self.min_interval)
            current = max(base, self._adaptive_interval)
            self._adaptive_interval = min(self.max_interval, max(current * 1.35, current + min(0.25, base)))

    def record_success(self) -> None:
        if not self.adaptive:
            return
        with self._lock:
            self._successes += 1
            if self._adaptive_interval > self.min_interval:
                # Gentle decay: sustained healthy traffic eventually returns to the
                # configured base interval without oscillating after one good request.
                self._adaptive_interval = max(self.min_interval, self.min_interval + (self._adaptive_interval - self.min_interval) * 0.97)

    def stats(self) -> dict[str, float | int | bool]:
        with self._lock:
            return {
                "adaptive": self.adaptive,
                "base_interval": round(self.min_interval, 3),
                "current_interval": round(self._adaptive_interval if self.adaptive else self.min_interval, 3),
                "max_interval": round(self.max_interval, 3),
                "throttles": self._throttles,
                "successes": self._successes,
            }


def retry_after_seconds(response: Any, default: float) -> float:
    raw = None
    try:
        raw = response.headers.get("Retry-After")
    except Exception:
        pass
    if raw:
        try:
            value = float(raw)
            if math.isfinite(value):
                return max(0.0, value)
        except Exception:
            try:
                dt = email.utils.parsedate_to_datetime(str(raw))
                return max(0.0, dt.timestamp() - time.time())
            except Exception:
                pass
    return max(0.0, float(default))


def _close_response(response: Any) -> None:
    try:
        close = getattr(response, "close", None)
        if callable(close):
            close()
    except Exception:
        pass


def transient_request_error(exc: BaseException) -> bool:
    """0.1.454: network failures worth another try (timeouts, cut or refused connections).

    A certificate that does not verify will not verify on the next try either, and any
    other exception (a bug, a parsing error) is not retried at all.
    """
    try:
        import requests
    except Exception:  # pragma: no cover - requests is a runtime dependency
        requests = None  # type: ignore[assignment]
    if requests is not None:
        if isinstance(exc, requests.exceptions.SSLError):
            return "certificate verify failed" not in str(exc).casefold()
        if isinstance(exc, (requests.Timeout, requests.ConnectionError,
                            requests.exceptions.ChunkedEncodingError)):
            return True
    if (type(exc).__module__ or "").startswith("curl_cffi"):
        # curl_cffi names its errors like requests (ReadTimeout, ConnectionError, DNSError
        # under ConnectionError): match by class name along the hierarchy.
        names = [cls.__name__.casefold() for cls in type(exc).__mro__
                 if (cls.__module__ or "").startswith("curl_cffi")]
        if any("certificate" in name for name in names):
            return False
        if "certificate verify failed" in str(exc).casefold():
            return False
        return any(token in name for name in names
                   for token in ("timeout", "reset", "connect", "chunkedencoding"))
    return False


def polite_request(
    call: Callable[[], Any],
    pacer: RequestPacer,
    *,
    attempts: int = 3,
    log: Callable[[str], None] | None = None,
    label: str = "requête",
    on_retry: Callable[[dict[str, Any]], None] | None = None,
) -> Any:
    """Execute an HTTP call with bounded retries and cooperative throttling.

    429 and transient 5xx responses are retried with backoff. 401/403 are returned
    immediately instead of hammering a site that is refusing the request.
    """

    attempts = max(1, min(int(attempts or 1), 5))
    last_exc: Exception | None = None

    def emit_retry(**event: Any) -> None:
        if on_retry is None:
            return
        try:
            on_retry(dict(event))
        except Exception:
            # Diagnostics/telemetry must never make an HTTP request fail.
            pass
    for attempt in range(1, attempts + 1):
        pacer.wait()
        try:
            response = call()
        except CloudflareChallenge:
            raise
        except Exception as exc:
            last_exc = exc
            if not transient_request_error(exc):
                # 0.1.454: a programming or parsing error is not the site's fault;
                # retrying it only delays the failure and slows the shared pace.
                emit_retry(reason="exception_retry", error_type=type(exc).__name__, error=str(exc),
                           attempt=attempt, attempts=attempts, cooldown_seconds=0.0, will_retry=False)
                raise
            if attempt >= attempts:
                raise
            name = type(exc).__name__.lower()
            message = str(exc).lower()
            sticky = any(token in name or token in message for token in ("timeout", "reset", "refused", "disconnected", "temporarily"))
            cooldown = min(20.0 if sticky else 12.0, (1.4 if sticky else 0.8) * (2 ** (attempt - 1)))
            pacer.penalize(cooldown)
            emit_retry(reason="exception_retry", error_type=type(exc).__name__, error=str(exc),
                       attempt=attempt, attempts=attempts, cooldown_seconds=round(cooldown, 3), will_retry=True)
            if log:
                log(f"⚠️ {label}: {type(exc).__name__}, retry {attempt}/{attempts - 1} dans ~{cooldown:.1f}s")
            continue

        status = int(getattr(response, "status_code", 200) or 200)
        if status == 429:
            record_throttle = getattr(pacer, "record_throttle", None)
            if callable(record_throttle):
                record_throttle()
            will_retry = attempt < attempts
            # Even the final exhausted attempt must cool down the shared pacer;
            # otherwise the next page/job can immediately hit the same host again.
            cooldown = min(60.0, retry_after_seconds(response, 2.0 * attempt))
            pacer.penalize(cooldown)
            emit_retry(reason="http_429", http_status=429, attempt=attempt, attempts=attempts,
                       cooldown_seconds=round(cooldown, 3), will_retry=will_retry)
            if not will_retry:
                return response
            if log:
                log(f"⏳ {label}: HTTP 429, respect de Retry-After / cooldown ~{cooldown:.1f}s")
            _close_response(response)
            continue
        if status in {500, 502, 503, 504}:
            will_retry = attempt < attempts
            fallback = min(20.0, 1.2 * (2 ** (attempt - 1))) if will_retry else 0.0
            cooldown = min(60.0, retry_after_seconds(response, fallback))
            if cooldown:
                pacer.penalize(cooldown)
            emit_retry(reason=f"http_{status}", http_status=status, attempt=attempt, attempts=attempts,
                       cooldown_seconds=round(cooldown, 3), will_retry=will_retry)
            if not will_retry:
                return response
            if log:
                log(f"⚠️ {label}: HTTP {status}, retry dans ~{cooldown:.1f}s")
            _close_response(response)
            continue
        if 200 <= status < 400:
            record_success = getattr(pacer, "record_success", None)
            if callable(record_success):
                record_success()
        return response

    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"{label}: requête impossible")


_LOGIN_HINTS = (
    "авторизац", "войти", "login", "sign in", "sign-in", "log in",
    "authentication required", "please log in", "create an account",
)
_CHALLENGE_HINTS = (
    "just a moment", "attention required", "cf-browser-verification",
    "checking your browser", "cloudflare", "enable javascript",
    "captcha", "cf-challenge",
)


def response_body_sample(response: Any, limit: int = 4000) -> str:
    text = getattr(response, "text", None)
    if isinstance(text, str) and text:
        return text[:limit].casefold()
    content = getattr(response, "content", b"") or b""
    try:
        return content[:limit].decode("utf-8", "ignore").casefold()
    except Exception:
        return ""


def looks_like_login(response: Any) -> bool:
    status = int(getattr(response, "status_code", 0) or 0)
    url = str(getattr(response, "url", "") or "").casefold()
    if any(token in url for token in ("/login", "/signin", "/auth", "/ucp.php?mode=login")):
        return True
    if status in {401, 403} and any(token in response_body_sample(response) for token in _LOGIN_HINTS):
        return True
    body = response_body_sample(response)
    hits = sum(1 for token in _LOGIN_HINTS if token in body)
    return hits >= 2


def looks_like_challenge(response: Any) -> bool:
    status = int(getattr(response, "status_code", 0) or 0)
    headers = getattr(response, "headers", {}) or {}
    server = str(headers.get("Server") or headers.get("server") or "").casefold()
    if "cloudflare" in server and status in {403, 503, 429}:
        return True
    body = response_body_sample(response)
    return any(token in body for token in _CHALLENGE_HINTS)


class HostCircuitBreaker:
    """Skip a host for the rest of a scan after repeated identical refusals."""

    def __init__(self, *, fail_threshold: int = 3, cooldown: float = 180.0):
        self.fail_threshold = max(1, int(fail_threshold))
        self.cooldown = max(5.0, float(cooldown))
        self._lock = threading.Lock()
        self._fails: dict[str, int] = {}
        self._open_until: dict[str, float] = {}

    def allow(self, host: str) -> bool:
        key = (host or "").casefold()
        if not key:
            return True
        with self._lock:
            until = self._open_until.get(key, 0.0)
            if until and time.monotonic() < until:
                return False
            if until:
                self._open_until.pop(key, None)
                self._fails.pop(key, None)
            return True

    def record_success(self, host: str) -> None:
        key = (host or "").casefold()
        if not key:
            return
        with self._lock:
            self._fails.pop(key, None)
            self._open_until.pop(key, None)

    def record_failure(self, host: str) -> bool:
        """Return True when the circuit just opened."""
        key = (host or "").casefold()
        if not key:
            return False
        with self._lock:
            n = self._fails.get(key, 0) + 1
            self._fails[key] = n
            if n >= self.fail_threshold:
                already_open = self._open_until.get(key, 0.0) > time.monotonic()
                self._open_until[key] = time.monotonic() + self.cooldown
                return not already_open
            return False

    def open(self, host: str) -> bool:
        """Open one host immediately and return True only on the transition."""
        key = (host or "").casefold()
        if not key:
            return False
        with self._lock:
            now = time.monotonic()
            already_open = self._open_until.get(key, 0.0) > now
            self._fails[key] = max(self._fails.get(key, 0), self.fail_threshold)
            self._open_until[key] = now + self.cooldown
            return not already_open

    def open_hosts(self) -> list[str]:
        now = time.monotonic()
        with self._lock:
            return sorted(host for host, until in self._open_until.items() if until > now)
