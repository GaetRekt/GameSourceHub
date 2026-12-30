"""Low-overhead, single-line, secret-aware operational logging.

The startup/recovery paths must be observable in Docker without duplicating each
warning or accidentally logging provider tokens embedded in network exceptions.
"""
from __future__ import annotations

import logging
import re
import sys
from typing import Any


class _CurrentStdoutHandler(logging.Handler):
    """Resolve stdout at emit time (works with redirected logs and test capture)."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
            sys.stdout.write(message + "\n")
            sys.stdout.flush()
        except Exception:
            self.handleError(record)


_LOGGER = logging.getLogger("gamesourcehub")
if not any(isinstance(h, _CurrentStdoutHandler) for h in _LOGGER.handlers):
    handler = _CurrentStdoutHandler()
    handler.setFormatter(logging.Formatter("[GameSourceHub] %(message)s"))
    _LOGGER.addHandler(handler)
_LOGGER.setLevel(logging.INFO)
_LOGGER.propagate = False

# Expected forms in requests/httpx/urllib exceptions and plugin errors.
_CREDENTIAL_IN_URL = re.compile(r"(?i)(https?://)[^/\s@]+@")
_BEARER = re.compile(r"(?i)\b(bearer\s+)[^\s,;]+")
_BASIC = re.compile(r"(?i)\b(basic\s+)[^\s,;]+")
_KEY_VALUE = re.compile(
    r"(?i)(\b(?:token|access_token|refresh_token|auth|authorization|"
    r"password|passwd|api[_-]?key|client[_-]?secret|secret|cookie|"
    r"signature|sig|x-amz-signature|x-amz-security-token|x-goog-signature)\b\s*[=:]\s*)"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;\]})&]+)"
)
_MAX_MESSAGE = 2000


def _safe_log_text(value: Any) -> str:
    raw = str(value).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    raw = _CREDENTIAL_IN_URL.sub(r"\1[REDACTED]@", raw)
    raw = _BEARER.sub(r"\1[REDACTED]", raw)
    raw = _BASIC.sub(r"\1[REDACTED]", raw)
    raw = _KEY_VALUE.sub(lambda match: match.group(1) + "[REDACTED]", raw)
    return raw[:_MAX_MESSAGE] + ("…[truncated]" if len(raw) > _MAX_MESSAGE else "")


def get_logger(name: str | None = None) -> logging.Logger:
    """Get the GameSourceHub logger or a named child."""
    return _LOGGER if not name else _LOGGER.getChild(name)


def warn(component: str, message: str, *, exc: BaseException | None = None, **extra: Any) -> None:
    """Print exactly one redacted Docker-friendly warning, even on errors."""
    parts = [f"{component}: {message}"]
    if exc is not None:
        parts.append(f"{type(exc).__name__}: {exc}")
    if extra:
        detail = " · ".join(f"{key}={value}" for key, value in extra.items() if value is not None)
        if detail:
            parts.append(detail)
    _LOGGER.warning("⚠️ %s", _safe_log_text(" · ".join(parts)))
