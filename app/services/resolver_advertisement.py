from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from app import db
from app.paths import state_root

SCHEMA = "gamesourcehub-runtime-resolver-v1"
CONFIG_KEY = "runtime_resolver"
RESOLVE_ENDPOINT = "/api/download-resolver/resolve"
CAPABILITIES_ENDPOINT = "/api/download-resolver/capabilities"
_POLICIES = {"fallback", "prefer_remote", "remote_only"}
_TRUTHY = {"1", "true", "yes", "on"}


def _env_true(name: str) -> bool:
    return str(os.getenv(name) or "").strip().casefold() in _TRUTHY


def _with_env_override(settings: dict[str, Any] | None) -> dict[str, Any]:
    """Return settings with the deployment-level public URL applied.

    ``GSH_RESOLVER_PUBLIC_URL`` is an operator override, not merely a startup default.
    Every catalogue writer/patcher must therefore see it even when it was handed a
    freshly saved UI settings dict.  v0.1.164 only applied it in ``get_settings()``,
    which let a Publication save temporarily republish the UI URL until the next
    restart/rebuild.
    """
    out = dict(settings or {})
    env_url = str(os.getenv("GSH_RESOLVER_PUBLIC_URL") or "").strip()
    if env_url:
        out["base_url"] = env_url
        out["enabled"] = True
    return out


def normalize_base_url(value: Any) -> str:
    raw = str(value or "").strip().rstrip("/")
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
    except Exception as exc:  # pragma: no cover - urlsplit is deliberately permissive
        raise ValueError("URL publique du resolver invalide") from exc
    if parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("L'URL publique GameSourceHub doit être une URL http(s) absolue")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Ne mets jamais d'identifiant ou de token dans l'URL publique du resolver")
    if parsed.query or parsed.fragment:
        raise ValueError("L'URL publique du resolver ne doit pas contenir de query-string ni de fragment")
    return raw


def normalize_settings(payload: dict[str, Any] | None, *, current: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = dict(payload or {})
    cur = dict(current or {})
    enabled = bool(payload.get("enabled", cur.get("enabled", False)))
    base_url = normalize_base_url(payload.get("base_url", cur.get("base_url", "")))
    policy = str(payload.get("policy", cur.get("policy", "fallback")) or "fallback").strip().casefold()
    if policy not in _POLICIES:
        raise ValueError("Politique resolver inconnue")
    # An advertised service without a base URL would make the catalog ambiguous.
    if enabled and not base_url:
        raise ValueError("Renseigne l'URL publique de GameSourceHub avant d'activer le resolver catalogue")
    return {"enabled": enabled, "base_url": base_url, "policy": policy}


def effective_settings(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Normalize the effective resolver settings, with environment override applied.

    Invalid operator configuration fails closed (no advertisement) rather than falling
    back to a potentially unintended stored public endpoint.
    """
    source = db.get_app_config(CONFIG_KEY, {}) or {} if settings is None else settings
    try:
        return normalize_settings(_with_env_override(dict(source or {})))
    except ValueError:
        return {"enabled": False, "base_url": "", "policy": "fallback"}


def get_settings() -> dict[str, Any]:
    return effective_settings(None)


def save_settings(payload: dict[str, Any]) -> dict[str, Any]:
    current = db.get_app_config(CONFIG_KEY, {}) or {}
    settings = normalize_settings(payload, current=current)
    db.set_app_config(CONFIG_KEY, settings)
    return settings


def stored_settings_error() -> str:
    """Why a stored/env value was ignored (``get_settings`` falls back to disabled)."""
    stored = db.get_app_config(CONFIG_KEY, {}) or {}
    try:
        normalize_settings(_with_env_override(stored))
    except ValueError as exc:
        return str(exc)
    return ""


def settings_warnings(settings: dict[str, Any] | None = None) -> list[str]:
    """Configurations that are valid for GameSourceHub but unusable by GameDeck."""
    cfg = effective_settings(settings)
    if not cfg.get("enabled"):
        return []
    out: list[str] = []
    if str(cfg.get("base_url") or "").casefold().startswith("http://"):
        out.append(
            "GameDeck n'appelle que des resolvers HTTPS (rc368) : cette adresse http:// sera ignorée. "
            "Expose GameSourceHub en HTTPS (reverse proxy) ou adapte GameDeck."
        )
    if _auth_mode() == "bearer":
        out.append(
            "GSH_AUTH_TOKEN est actif sans GSH_PUBLIC_RESOLVER=1 : GameDeck rc368 n'envoie pas de jeton, "
            "le resolver lui répondra 401."
        )
    return out


def _auth_mode() -> str:
    # Catalogs never contain credentials. This flag only tells GameDeck whether the
    # endpoint is callable anonymously or needs a separately configured Bearer token.
    if not str(os.getenv("GSH_AUTH_TOKEN") or "").strip() or _env_true("GSH_PUBLIC_RESOLVER"):
        return "none"
    return "bearer"


def advertisement(settings: dict[str, Any] | None = None) -> dict[str, Any] | None:
    cfg = effective_settings(settings)
    if not cfg.get("enabled"):
        return None
    base = normalize_base_url(cfg.get("base_url"))
    if not base:
        return None
    policy = str(cfg.get("policy") or "fallback").casefold()
    if policy not in _POLICIES:
        policy = "fallback"
    return {
        "schema": SCHEMA,
        "contractVersion": 2,
        "baseUrl": base,
        "resolveEndpoint": RESOLVE_ENDPOINT,
        "capabilitiesEndpoint": CAPABILITIES_ENDPOINT,
        "resolveUrl": base + RESOLVE_ENDPOINT,
        "capabilitiesUrl": base + CAPABILITIES_ENDPOINT,
        "policy": policy,
        "fallbackOnly": policy == "fallback",
        "readiness": ["runtime", "resolver"],
        "auth": {"mode": _auth_mode(), "credentialsInCatalog": False},
    }


GAMEDECK_COMPAT_KEY = "downloadResolver"


def gamedeck_compat_block(adv: dict[str, Any] | None) -> dict[str, Any] | None:
    """Alias read by GameDeck 2.2.0-rc365 → rc368 (``manifest_resolver_meta``).

    Those builds look for a top-level ``download_resolver``/``downloadResolver`` object
    with ``resolve_url`` and ``contract_version``; they do not know ``runtimeResolver``.
    Publishing both lets every deployed GameDeck use the advertised instance without an
    update. GameDeck only accepts HTTPS resolvers, so an http:// URL gets no alias.
    """
    if not adv or not str(adv.get("resolveUrl") or "").casefold().startswith("https://"):
        return None
    return {
        "resolve_url": adv["resolveUrl"],
        "capabilities_url": adv["capabilitiesUrl"],
        "contract_version": adv["contractVersion"],
        "policy": adv["policy"],
    }


def apply_to_catalog_object(raw: dict[str, Any], settings: dict[str, Any] | None = None) -> bool:
    before = (raw.get("runtimeResolver"), raw.get(GAMEDECK_COMPAT_KEY))
    adv = advertisement(settings)
    compat = gamedeck_compat_block(adv)
    for key, value in (("runtimeResolver", adv), (GAMEDECK_COMPAT_KEY, compat)):
        if value is None:
            raw.pop(key, None)
        else:
            raw[key] = value
    return before != (raw.get("runtimeResolver"), raw.get(GAMEDECK_COMPAT_KEY))


def _targets(root: Path) -> list[tuple[Path, str]]:
    return [
        (root / "exports" / "unified" / "catalog.json", "catalog"),
        (root / "exports" / "unified" / "catalog.index.json", "index"),
        (root / "data" / "unified" / "catalog.json", "catalog"),
    ]


def refresh_existing_catalogs(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Patch only the service headers; never rebuild or mutate release rows.

    v0.1.164: delegated to the exporter so the patch runs under the unified generation
    lock, is skipped from the file tail when already current, and keeps the export
    format. ``catalogSet`` is synchronised in the same pass.
    """
    from app.services.exporter import refresh_unified_catalog_headers

    root = state_root()
    return refresh_unified_catalog_headers(_targets(root), root=root, resolver_settings=settings)
