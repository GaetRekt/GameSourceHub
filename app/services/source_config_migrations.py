from __future__ import annotations

from typing import Any

from app import db

# One-time marker deliberately lives outside source config.  Once an installation has
# been upgraded, a later explicit user choice of 6 h remains authoritative instead of
# being silently rewritten on every startup.
_ASTRAL_PEARCRYPT_TTL_MARKER = "migration:astralgames:pearcrypt-cache-ttl:v151"
_ANKER_REQUEST_INTERVAL_MARKER = "migration:ankergames:request-interval:v154"
_ONLINEFIX_CACHE_TTL_MARKER = "migration:online-fix:full-cache-ttl:v154"


def migrate_source_config_defaults(slug: str) -> dict[str, Any]:
    """Apply narrow, non-destructive source-config default migrations.

    Historical UI defaults can already be persisted in SQLite, so changing a
    ``FieldSpec`` alone does not upgrade existing installations.  Keep these
    migrations extremely narrow and one-shot: Astral 6 h -> 24 h (v0.1.151),
    Online-Fix cache 24 h -> 72 h and Anker request interval 0.35 s -> 0.55 s
    (v0.1.154). After each marker exists, an
    explicit user choice of the old value remains authoritative.
    """
    state = db.get_source_config(slug)
    cfg = dict(state.get("config") or {})
    migrated: dict[str, Any] = {
        "slug": slug,
        "changed": False,
        "config": cfg,
        "enabled": bool(state.get("enabled", True)),
    }
    if slug == "online-fix":
        marker = db.get_app_config(_ONLINEFIX_CACHE_TTL_MARKER, False)
        if marker:
            return migrated
        raw = cfg.get("full_checkpoint_max_age_hours")
        try:
            hours = float(raw) if raw is not None and str(raw).strip() else None
        except (TypeError, ValueError):
            hours = None
        if hours == 24.0:
            cfg["full_checkpoint_max_age_hours"] = 72
            db.set_source_config(slug, bool(state.get("enabled", True)), cfg)
            migrated.update(changed=True, previous=24, current=72, config=cfg)
        db.set_app_config(_ONLINEFIX_CACHE_TTL_MARKER, True)
        return migrated

    if slug == "ankergames":
        marker = db.get_app_config(_ANKER_REQUEST_INTERVAL_MARKER, False)
        if marker:
            return migrated
        raw = cfg.get("request_interval")
        try:
            interval = float(raw) if raw is not None and str(raw).strip() else None
        except (TypeError, ValueError):
            interval = None
        # 0.35 s was the historical persisted default. Real 0.1.153 diagnostics
        # showed 100-118 throttles per ~2.1k-page Full and ~43 minutes runtime.
        # Migrate that exact old default once; after the marker exists a user may
        # explicitly choose 0.35 again and it remains authoritative.
        if interval == 0.35:
            cfg["request_interval"] = 0.55
            db.set_source_config(slug, bool(state.get("enabled", True)), cfg)
            migrated.update(changed=True, previous=0.35, current=0.55, config=cfg)
        db.set_app_config(_ANKER_REQUEST_INTERVAL_MARKER, True)
        return migrated

    if slug != "astralgames":
        return migrated

    marker = db.get_app_config(_ASTRAL_PEARCRYPT_TTL_MARKER, False)
    if marker:
        return migrated

    raw = cfg.get("container_cache_ttl_hours")
    try:
        hours = float(raw) if raw is not None and str(raw).strip() else None
    except (TypeError, ValueError):
        hours = None

    if hours == 6.0:
        cfg["container_cache_ttl_hours"] = 24
        db.set_source_config(slug, bool(state.get("enabled", True)), cfg)
        migrated.update(changed=True, previous=6, current=24, config=cfg)

    # Mark the migration even when no legacy value exists.  That is important: after
    # this version has run, an explicit future 6 h value is a real user choice.
    db.set_app_config(_ASTRAL_PEARCRYPT_TTL_MARKER, True)
    return migrated
