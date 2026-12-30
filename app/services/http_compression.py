"""Bounded gzip for text responses (0.1.305).

Discovery JSON is large and highly repetitive: /api/discovery/home was 668 kB
uncompressed and took ~1.9 s over HTTPS while the server computed it in ~130 ms.
Clients (GameDeck, ROMDeck, browsers) all accept gzip.

Deliberately conservative:
- only text content types (JSON, HTML, CSS, JS, plain text);
- only bodies of known length between MIN_BYTES and MAX_BYTES (no streaming
  response is buffered, no multi-hundred-MB export is compressed on the ARM host);
- never Range/206 answers, never an already encoded body, never a 304/HEAD;
- ETag is kept unchanged (revalidation stays compatible), Vary: Accept-Encoding added.
"""
from __future__ import annotations

import gzip

MIN_BYTES = 1024
MAX_BYTES = 8 * 1024 * 1024
LEVEL = 5
THREAD_BYTES = 64 * 1024
_TEXT = ("application/json", "text/html", "text/css", "application/javascript",
         "text/javascript", "text/plain", "application/manifest+json", "image/svg+xml")


def _accepts_gzip(scope) -> bool:
    for name, value in scope.get("headers") or ():
        if name == b"accept-encoding":
            for part in value.decode("latin-1").lower().split(","):
                token, _, params = part.strip().partition(";")
                if token.strip() in ("gzip", "*") and params.replace(" ", "") not in ("q=0", "q=0.0"):
                    return True
    return False


def _has_range(scope) -> bool:
    return any(name == b"range" for name, _ in scope.get("headers") or ())


class GzipTextMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope.get("type") != "http" or scope.get("method") not in ("GET", "POST")
                or _has_range(scope) or not _accepts_gzip(scope)):
            await self.app(scope, receive, send)
            return
        start = None
        chunks: list[bytes] = []
        passthrough = False

        async def wrapped(message):
            nonlocal start, passthrough
            if message["type"] == "http.response.start":
                headers = {k.lower(): v for k, v in message.get("headers") or ()}
                ctype = headers.get(b"content-type", b"").decode("latin-1").split(";")[0].strip().lower()
                try:
                    length = int(headers.get(b"content-length", b"-1"))
                except ValueError:
                    length = -1
                if (message.get("status") != 200 or b"content-encoding" in headers
                        or ctype not in _TEXT or not MIN_BYTES <= length <= MAX_BYTES):
                    passthrough = True
                    await send(message)
                else:
                    start = message
                return
            if passthrough or message["type"] != "http.response.body":
                await send(message)
                return
            chunks.append(message.get("body", b""))
            if message.get("more_body"):
                return
            body = b"".join(chunks)
            if len(body) >= THREAD_BYTES:
                # 0.1.445: a large body is compressed off the event loop (4.5 ms for the 665 kB
                # home), which also streams downloads and answers health checks. Same bytes.
                import anyio
                packed = await anyio.to_thread.run_sync(lambda: gzip.compress(body, compresslevel=LEVEL, mtime=0))
            else:
                packed = gzip.compress(body, compresslevel=LEVEL, mtime=0)
            headers = [(k, v) for k, v in start.get("headers") or () if k.lower() not in (b"content-length", b"vary")]
            vary = [v for k, v in start.get("headers") or () if k.lower() == b"vary"]
            if len(packed) >= len(body):
                headers.append((b"content-length", str(len(body)).encode()))
                packed = body
            else:
                headers.append((b"content-encoding", b"gzip"))
                headers.append((b"content-length", str(len(packed)).encode()))
            merged = ", ".join(v.decode("latin-1") for v in vary)
            if "accept-encoding" not in merged.lower():
                merged = (merged + ", " if merged else "") + "Accept-Encoding"
            headers.append((b"vary", merged.encode("latin-1")))
            await send({**start, "headers": headers})
            await send({"type": "http.response.body", "body": packed})

        await self.app(scope, receive, wrapped)
