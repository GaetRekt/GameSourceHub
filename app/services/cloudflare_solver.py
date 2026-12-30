"""Optional FlareSolverr-compatible solver for sources behind a Cloudflare check.

0.1.451: the owner can point a source at their own FlareSolverr or Byparr service, the
same way Prowlarr does with its indexer proxy. Nothing is sent anywhere until an address
is set in the source's settings. The solver opens the page in its own browser and hands
back the page, its cookies and the browser identity; the source keeps reading with them.
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import requests

MAX_TIMEOUT_MS = 60000
# 0.1.452: a solver found on the Docker network is used without any setting.
DISCOVERY_CANDIDATES = ("http://gsh-byparr:8191", "http://byparr:8191", "http://flaresolverr:8191")
DISCOVERY_TTL = 300.0
GLOBAL_KEY = "scan.cloudflare_solver_url"
OFF = {"off", "0", "non", "no", "false", "désactivé"}
_discovered: tuple[float, str] | None = None
# A solver is one browser: pages wait for it in turn, whatever the number of readers.
_LOCK = threading.Lock()


class SolverError(RuntimeError):
    """The solver could not return the page."""


def solver_endpoint(value: Any) -> str:
    """Return the solver's /v1 address, or '' when none is set.

    The address is the owner's own service, usually on the local network, so private
    hosts are allowed; credentials in the address and other schemes are not.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    parts = urlsplit(text)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise ValueError("Adresse du solveur Cloudflare invalide (http(s)://hôte:port attendu)")
    path = parts.path.rstrip("/")
    if not path.endswith("/v1"):
        path += "/v1"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def solve(endpoint: str, url: str, *, timeout_ms: int = MAX_TIMEOUT_MS, max_bytes: int | None = None) -> dict[str, Any]:
    """Ask the solver for ``url``. Returns url, status, html, cookies and user_agent."""
    timeout_ms = max(10000, min(int(timeout_ms or MAX_TIMEOUT_MS), 180000))
    with _LOCK:
        try:
            r = requests.post(endpoint, json={"cmd": "request.get", "url": url, "maxTimeout": timeout_ms},
                              timeout=timeout_ms / 1000 + 30)
        except requests.RequestException as exc:
            raise SolverError(f"Solveur Cloudflare injoignable ({type(exc).__name__})") from exc
    try:
        data = r.json()
    except ValueError as exc:
        raise SolverError(f"Réponse illisible du solveur Cloudflare (HTTP {r.status_code})") from exc
    solution = data.get("solution") if isinstance(data, dict) else None
    if not isinstance(solution, dict) or str(data.get("status") or "").casefold() != "ok":
        message = str((data or {}).get("message") or "")[:200] if isinstance(data, dict) else ""
        raise SolverError("Le solveur Cloudflare n’a pas obtenu la page" + (f" : {message}" if message else ""))
    html = solution.get("response")
    if not isinstance(html, str):
        raise SolverError("Le solveur Cloudflare n’a renvoyé aucune page")
    if max_bytes is not None and len(html.encode("utf-8", errors="replace")) > max_bytes:
        raise SolverError("Page source trop volumineuse")
    cookies = [c for c in solution.get("cookies") or [] if isinstance(c, dict) and c.get("name")]
    try:
        status = int(solution.get("status") or 0)
    except (TypeError, ValueError):
        status = 0
    return {"url": str(solution.get("url") or url), "status": status, "html": html,
            "cookies": cookies, "user_agent": str(solution.get("userAgent") or "")}


def _reachable(base: str) -> bool:
    try:
        r = requests.get(base.rstrip("/") + "/", timeout=2)
        return r.status_code < 500
    except requests.RequestException:
        return False


def discover(*, refresh: bool = False) -> str:
    """The /v1 address of a FlareSolverr/Byparr service reachable by a usual name, or ''."""
    global _discovered
    now = time.monotonic()
    if not refresh and _discovered and now - _discovered[0] < DISCOVERY_TTL:
        return _discovered[1]
    found = ""
    for base in DISCOVERY_CANDIDATES:
        if _reachable(base):
            found = solver_endpoint(base)
            break
    _discovered = (now, found)
    return found


def global_setting() -> str:
    """The owner's global choice: an address, 'off', or '' for automatic."""
    try:
        from app import db
        return str(db.get_app_config(GLOBAL_KEY, "") or "").strip()
    except Exception:
        return ""


def effective_endpoint(source_value: Any = "") -> str:
    """Solver to use for a source: its own address, else the global setting, else the
    GSH_CLOUDFLARE_SOLVER_URL variable, else one found on the network. 'off' at the
    source or global level turns it off."""
    own = str(source_value or "").strip()
    if own.casefold() in OFF:
        return ""
    if own:
        return solver_endpoint(own)
    glob = global_setting()
    if glob.casefold() in OFF:
        return ""
    if glob:
        return solver_endpoint(glob)
    env = os.environ.get("GSH_CLOUDFLARE_SOLVER_URL", "").strip()
    if env:
        return "" if env.casefold() in OFF else solver_endpoint(env)
    return discover()


def status() -> dict[str, Any]:
    glob = global_setting()
    mode = "off" if glob.casefold() in OFF else ("address" if glob else "automatic")
    try:
        endpoint = effective_endpoint("")
    except ValueError:
        endpoint = ""
    # 0.1.454: where the solver in use comes from, for the console (additive field).
    env = os.environ.get("GSH_CLOUDFLARE_SOLVER_URL", "").strip()
    if mode == "off":
        origin = "off"
    elif mode == "address":
        origin = "setting"
    elif env:
        origin = "off" if env.casefold() in OFF else "environment"
    else:
        origin = "network" if endpoint else "none"
    return {"contractVersion": 1, "mode": mode, "setting": glob if mode == "address" else "",
            "endpoint": endpoint, "available": bool(endpoint and _reachable(endpoint.rsplit("/v1", 1)[0])),
            "candidates": list(DISCOVERY_CANDIDATES), "origin": origin}
