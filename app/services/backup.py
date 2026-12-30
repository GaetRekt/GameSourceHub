from __future__ import annotations

from copy import deepcopy
from typing import Any

from app import db
from app.catalog import utc_now
from app.plugins import PLUGINS
from app.services.maintenance import get_settings, set_settings
from app.services.resolver_advertisement import get_settings as get_runtime_resolver_settings, save_settings as save_runtime_resolver_settings

SCHEMA = "gamesourcehub-config-backup-v1"


def _schedule_payload(s: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": s.get("name"),
        "source_slug": s.get("source_slug"),
        "enabled": bool(s.get("enabled", True)),
        "mode": s.get("mode") or "incremental",
        "trigger_type": s.get("trigger_type") or "interval",
        "trigger": deepcopy(s.get("trigger") or {}),
        "timezone": s.get("timezone") or "Europe/Paris",
        "auto_publish": bool(s.get("auto_publish")),
        "publish_files": list(s.get("publish_files") or []),
        "retry_count": int(s.get("retry_count") or 0),
        "retry_delay_minutes": int(s.get("retry_delay_minutes") or 15),
        "jitter_minutes": int(s.get("jitter_minutes") or 0),
        "busy_retry_minutes": int(s.get("busy_retry_minutes") or 5),
        "respect_source_enabled": bool(s.get("respect_source_enabled", True)),
    }


def export_config(*, include_secrets: bool = False) -> dict[str, Any]:
    sources: dict[str, Any] = {}
    for slug, cls in PLUGINS.items():
        state = db.get_source_config(slug)
        cfg = dict(state.get("config") or {})
        if not include_secrets:
            for f in cls.fields:
                if f.secret:
                    cfg.pop(f.key, None)
        sources[slug] = {"enabled": bool(state.get("enabled", True)), "config": cfg}

    publisher = dict(db.get_app_config("publisher", {}) or {})
    if not include_secrets:
        publisher.pop("token", None)
    identity_provider = {
        "steam_web_api_key": db.get_app_config("identity.steam_web_api_key", "") or "",
        "igdb_client_id": db.get_app_config("identity.igdb_client_id", "") or "",
        "igdb_client_secret": db.get_app_config("identity.igdb_client_secret", "") or "",
    }
    if not include_secrets:
        identity_provider.pop("steam_web_api_key", None)
        identity_provider.pop("igdb_client_secret", None)
    from app.services import catalog_discovery, media_cache
    return {
        "schema": SCHEMA,
        "exported_at": utc_now(),
        "include_secrets": bool(include_secrets),
        "sources": sources,
        "publisher": publisher,
        "runtime_resolver": get_runtime_resolver_settings(),
        "media_service": media_cache.get_settings(),
        "federated_catalogs": catalog_discovery.secondary_catalogs(),
        "identity_provider": identity_provider,
        "identity_review_policy": db.get_app_config("identity.review_policy", {}) or {},
        "maintenance": get_settings(),
        "schedules": [_schedule_payload(s) for s in db.list_schedules()],
    }


def import_config(payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("schema") != SCHEMA:
        raise ValueError("Format de sauvegarde GameSourceHub inconnu")
    result = {"sources": 0, "schedules_created": 0, "schedules_updated": 0, "publisher": False, "runtime_resolver": False, "maintenance": False}

    for slug, incoming in (payload.get("sources") or {}).items():
        if slug not in PLUGINS or not isinstance(incoming, dict):
            continue
        current = db.get_source_config(slug)
        cfg = dict(current.get("config") or {})
        incoming_cfg = incoming.get("config") or {}
        secret_keys = {f.key for f in PLUGINS[slug].fields if f.secret}
        for k, v in incoming_cfg.items():
            # Secret omitted => preserve local one. Secret explicitly present => import it.
            if k in secret_keys and v in (None, "", "••••••••", "********"):
                continue
            cfg[k] = v
        db.set_source_config(slug, bool(incoming.get("enabled", current.get("enabled", True))), cfg)
        result["sources"] += 1

    if isinstance(payload.get("publisher"), dict):
        current_pub = dict(db.get_app_config("publisher", {}) or {})
        incoming_pub = dict(payload.get("publisher") or {})
        if str(incoming_pub.get("token") or "").strip() in ("", "••••••••", "********"):
            incoming_pub.pop("token", None)
        current_pub.update(incoming_pub)
        db.set_app_config("publisher", current_pub)
        result["publisher"] = True

    if isinstance(payload.get("runtime_resolver"), dict):
        # v0.1.164: an invalid value used to abort the import half-way (sources and
        # publisher already written). Report it and keep importing; then publish the
        # restored advertisement in the existing catalogues right away.
        try:
            restored = save_runtime_resolver_settings(payload.get("runtime_resolver") or {})
        except ValueError as exc:
            result["runtime_resolver_error"] = str(exc)
        else:
            result["runtime_resolver"] = True
            try:
                from app.services.resolver_advertisement import refresh_existing_catalogs
                refresh_existing_catalogs(restored)
            except Exception:
                pass

    # Added for GameDeck rc415: a config backup must restore every advertised
    # integration, not silently drop the user's media/federation settings. Old
    # backups without these keys leave the current configuration unchanged.
    needs_header_refresh = False
    if isinstance(payload.get("media_service"), dict):
        from app.services import media_cache
        try:
            media_cache.save_settings(payload["media_service"])
        except (ValueError, TypeError) as exc:
            result["media_service_error"] = str(exc)
        else:
            result["media_service"] = True
            needs_header_refresh = True

    if "federated_catalogs" in payload:
        from app.services import catalog_discovery
        try:
            catalog_discovery.save_secondary_catalogs(payload["federated_catalogs"])
        except (ValueError, TypeError) as exc:
            result["federated_catalogs_error"] = str(exc)
        else:
            result["federated_catalogs"] = True
            needs_header_refresh = True

    if needs_header_refresh:
        try:
            from app.services.catalog_discovery import refresh_existing_catalogs
            result["gamedeck_catalogs_patched"] = refresh_existing_catalogs()
        except Exception as exc:
            # Settings are still durable; the existing export regenerates/patches
            # headers at next startup. Do not abort a partial config restore.
            result["gamedeck_catalogs_patch_error"] = type(exc).__name__

    if isinstance(payload.get("identity_provider"), dict):
        incoming_identity = dict(payload.get("identity_provider") or {})
        incoming_steam_key = str(incoming_identity.get("steam_web_api_key") or "").strip()
        if incoming_steam_key not in ("", "••••••••", "********"):
            db.set_app_config("identity.steam_web_api_key", incoming_steam_key)
        if incoming_identity.get("igdb_client_id") is not None:
            db.set_app_config("identity.igdb_client_id", str(incoming_identity.get("igdb_client_id") or "").strip())
        incoming_secret = str(incoming_identity.get("igdb_client_secret") or "").strip()
        if incoming_secret not in ("", "••••••••", "********"):
            db.set_app_config("identity.igdb_client_secret", incoming_secret)
        result["identity_provider"] = True

    if isinstance(payload.get("identity_review_policy"), dict):
        from app.services.identity_review import save_policy
        save_policy(payload.get("identity_review_policy") or {})
        result["identity_review_policy"] = True

    if isinstance(payload.get("maintenance"), dict):
        set_settings(payload["maintenance"])
        result["maintenance"] = True

    from app.services.scheduler import next_run, normalize_schedule_payload, prepare_schedule_runtime

    existing = {(s.get("source_slug"), s.get("name")): s for s in db.list_schedules()}
    for raw in payload.get("schedules") or []:
        if not isinstance(raw, dict):
            continue
        key = (raw.get("source_slug"), raw.get("name"))
        current = existing.get(key)
        data = normalize_schedule_payload(raw, current)
        if current:
            db.update_schedule(current["id"], data)
            updated = db.get_schedule(current["id"])
            if updated:
                prepare_schedule_runtime(updated, force_recalculate=True)
            result["schedules_updated"] += 1
        else:
            data["next_run_at"] = next_run(data) if data.get("enabled") else None
            sid = db.create_schedule(data)
            from app.services.scheduler import wake as wake_scheduler
            wake_scheduler()
            existing[key] = db.get_schedule(sid) or data
            result["schedules_created"] += 1
    return result
